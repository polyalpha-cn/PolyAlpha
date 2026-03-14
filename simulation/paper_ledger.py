"""
simulation/paper_ledger.py - 模拟盘账本（SQLite）

核心职责：
  1. 根据套利机会自动计算 Kelly 仓位大小（含时间价值折扣）
  2. 将虚拟仓位写入 SQLite（paper_ledger.db）
  3. 跟踪资金曲线（每次建仓/平仓后自动快照）
  4. 提供每日/周聚合统计，供 daily_settle.py / weekly_optimize.py 消费

Kelly 公式（二元预测市场）：
  净赔率 b = (1 - entry_price) / entry_price
  Kelly f* = (win_prob - entry_price) / (1 - entry_price)
  即 = edge / odds_against_win

时间价值折扣：
  time_factor = min(1.0, target_days / actual_days)
  持仓 7 天以内 → 全仓；14 天 → 半仓；28 天 → 1/4 仓
  核心逻辑：优先选"胜率高且结算快"的标的，提升资金周转率
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional

from config import AppConfig, CONFIG

logger = logging.getLogger(__name__)


# ─────────────────────────────────────────────
# DDL：建表语句
# ─────────────────────────────────────────────

_DDL = """
CREATE TABLE IF NOT EXISTS positions (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    market_id           TEXT    NOT NULL,
    question            TEXT    NOT NULL,
    direction           TEXT    NOT NULL,       -- 'YES' | 'NO' | 'BOTH'
    entry_price         REAL    NOT NULL,       -- 建仓价格
    size_usdc           REAL    NOT NULL,       -- 仓位大小（USDC）
    win_probability     REAL    NOT NULL,       -- 胜率估计（来自 LLM 或市场价）
    confidence_score    REAL    NOT NULL,       -- 引擎综合置信度
    kelly_full          REAL,                  -- 满 Kelly 比例
    kelly_applied       REAL,                  -- 实际应用比例（含时间折扣）
    triggered_layers    TEXT,                  -- JSON 数组，如 "[1, 2]"
    strategy            TEXT DEFAULT 'UNKNOWN', -- 策略标签：TAIL/BONDING/SPREAD/L1+L2 等
    reasoning           TEXT,                  -- LLM 结构化套利推理摘要
    domain              TEXT DEFAULT '',        -- 科技细分领域：AI/Crypto/Science/Tech
    is_hallucination    INTEGER DEFAULT 0,      -- 1=被标注为幻觉
    rationale           TEXT,                  -- 完整套利逻辑说明
    days_to_close       REAL,                  -- 建仓时距结算天数
    annualized_roi      REAL,                  -- 年化收益率估计
    entry_time          TEXT    NOT NULL,       -- ISO8601 UTC
    expected_close_time TEXT,                  -- 预期结算时间
    last_price          REAL,                  -- 最新 mark-to-market 价格
    last_price_updated  TEXT,                  -- 最新价格更新时间
    close_time          TEXT,                  -- 平仓时间
    close_price         REAL,                  -- 结算价（WON=1.0, LOST=0.0）
    pnl_usdc            REAL,                  -- 已实现盈亏（USDC）
    pnl_pct             REAL,                  -- 已实现盈亏百分比
    status              TEXT    NOT NULL DEFAULT 'OPEN',
                                               -- 'OPEN'|'WON'|'LOST'|'EXPIRED'
    -- 滑点 & Gas 成本（真实成本模型）
    effective_entry_price REAL,                -- Walk-the-Book 含滑点的真实成交价
    slippage_pct        REAL    DEFAULT 0,     -- 滑点百分比
    gas_fee_usdc        REAL    DEFAULT 0.02,  -- 虚拟 Polygon Gas 费用（USDC）
    -- 信号时效性
    is_stale            INTEGER DEFAULT 0      -- 1=信号超时失效（>500ms），不计入盈利排行
);

CREATE TABLE IF NOT EXISTS snapshots (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    snapshot_time   TEXT    NOT NULL,
    cash_usdc       REAL    NOT NULL,          -- 可用现金
    invested_usdc   REAL    NOT NULL,          -- 在仓总成本
    total_equity    REAL    NOT NULL,          -- 总权益（保守，不含浮盈）
    unrealized_pnl  REAL    NOT NULL,          -- 浮动盈亏（MTM 估算）
    realized_pnl    REAL    NOT NULL,          -- 累计已实现盈亏
    open_count      INTEGER NOT NULL,
    total_count     INTEGER NOT NULL,
    win_count       INTEGER NOT NULL,
    loss_count      INTEGER NOT NULL,
    win_rate        REAL                       -- NULL 表示尚无已平仓记录
);

-- ── 用例标准格式的 paper_trades 表 ──────────────────────────────────────
-- 与 positions 并存，格式与参考用例 SQL 完全匹配，便于导出和工具集成
CREATE TABLE IF NOT EXISTS paper_trades (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    market_id   TEXT,
    market_name TEXT,
    strategy    TEXT,           -- 'TAIL'|'BONDING'|'SPREAD'|'L1'|'L2'|'L3'|'MULTI'
    direction   TEXT,           -- 'YES'|'NO'|'BOTH'
    entry_price REAL,
    exit_price  REAL,           -- 平仓后更新
    quantity    REAL,           -- 买入 token 数量（size_usdc / entry_price）
    pnl         REAL,           -- 平仓后更新
    timestamp   TEXT DEFAULT (datetime('now')),
    reasoning   TEXT,
    domain      TEXT DEFAULT ''
);

-- ── portfolio 快照表（用例标准格式）──────────────────────────────────────
CREATE TABLE IF NOT EXISTS portfolio (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    total_value REAL,           -- 总权益
    cash        REAL,           -- 可用现金
    positions   TEXT,           -- JSON：当前在仓明细
    updated_at  TEXT DEFAULT (datetime('now'))
);

-- ── 策略绩效追踪表 ──────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS strategy_performance (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    strategy        TEXT    NOT NULL,
    period_start    TEXT,
    period_end      TEXT,
    trade_count     INTEGER,
    win_count       INTEGER,
    loss_count      INTEGER,
    win_rate        REAL,
    total_pnl_usdc  REAL,
    avg_pnl_pct     REAL,
    computed_at     TEXT DEFAULT (datetime('now'))
);

-- ── 市场价格历史（BONDING 策略用：检测价格骤降）──────────────────────────
CREATE TABLE IF NOT EXISTS market_history (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    market_id       TEXT    NOT NULL,
    scan_time       TEXT    NOT NULL,
    yes_price       REAL,
    no_price        REAL,
    volume_24h_usd  REAL,
    liquidity_usd   REAL
);

-- ── 回测结果汇总表 ──────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS backtest_runs (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    run_time        TEXT    NOT NULL,
    strategy        TEXT,           -- NULL = 全策略
    market_count    INTEGER,
    trade_count     INTEGER,
    win_count       INTEGER,
    win_rate        REAL,
    total_pnl_usdc  REAL,
    initial_capital REAL,
    final_capital   REAL,
    notes           TEXT
);

-- ── 回测逐笔记录 ────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS backtest_trades (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id      INTEGER REFERENCES backtest_runs(id),
    market_id   TEXT,
    market_name TEXT,
    strategy    TEXT,
    direction   TEXT,
    entry_price REAL,
    close_price REAL,
    size_usdc   REAL,
    pnl_usdc    REAL,
    outcome     TEXT            -- 'WON'|'LOST'|'SKIPPED'
);

-- ── 运行元数据（点火式同步：记录每次 main.py 运行的开始/结束）───────────
CREATE TABLE IF NOT EXISTS run_metadata (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    start_time  TEXT    NOT NULL,
    end_time    TEXT,
    status      TEXT    NOT NULL DEFAULT 'running',   -- 'running' | 'finished'
    scan_count  INTEGER DEFAULT 0
);

-- ── 实时日志（保留最近 100 条，前端轮询展示）────────────────────────────
CREATE TABLE IF NOT EXISTS run_logs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id      INTEGER,
    log_time    TEXT    NOT NULL,
    level       TEXT    NOT NULL,
    logger      TEXT,
    message     TEXT    NOT NULL
);

-- ── 每日复盘与策略分析（main.py 结束时自动生成）──────────────────────────
CREATE TABLE IF NOT EXISTS daily_reviews (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id              INTEGER,
    date                TEXT NOT NULL,               -- YYYY-MM-DD
    review_text         TEXT,                       -- 扫描总结
    strategy_analysis   TEXT,                       -- 策略分析
    created_at          TEXT DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_pos_status      ON positions (status);
CREATE INDEX IF NOT EXISTS idx_pos_market      ON positions (market_id);
CREATE INDEX IF NOT EXISTS idx_pos_entry       ON positions (entry_time);
CREATE INDEX IF NOT EXISTS idx_snap_time       ON snapshots (snapshot_time);
CREATE INDEX IF NOT EXISTS idx_mhist_market    ON market_history (market_id, scan_time);
CREATE INDEX IF NOT EXISTS idx_pt_strategy     ON paper_trades (strategy);
CREATE INDEX IF NOT EXISTS idx_strat_perf      ON strategy_performance (strategy, computed_at);
CREATE INDEX IF NOT EXISTS idx_bt_run          ON backtest_trades (run_id);
"""

# ── 现有数据库迁移（为旧版 positions 表补充 strategy 列）──────────────────
_MIGRATION_DDL = [
    "ALTER TABLE positions ADD COLUMN strategy TEXT DEFAULT 'UNKNOWN'",
    # strategy 列迁移后才能安全创建此索引
    "CREATE INDEX IF NOT EXISTS idx_pos_strategy ON positions (strategy)",
    "ALTER TABLE positions ADD COLUMN reasoning TEXT",
    "ALTER TABLE positions ADD COLUMN domain TEXT DEFAULT ''",
    "ALTER TABLE positions ADD COLUMN is_hallucination INTEGER DEFAULT 0",
    "ALTER TABLE paper_trades ADD COLUMN reasoning TEXT",
    "ALTER TABLE paper_trades ADD COLUMN domain TEXT DEFAULT ''",
    # v2：滑点、Gas、信号时效性
    "ALTER TABLE positions ADD COLUMN effective_entry_price REAL",
    "ALTER TABLE positions ADD COLUMN slippage_pct REAL DEFAULT 0",
    "ALTER TABLE positions ADD COLUMN gas_fee_usdc REAL DEFAULT 0.02",
    "ALTER TABLE positions ADD COLUMN is_stale INTEGER DEFAULT 0",
    # v3：主动退出原因（止盈/止损/换仓）
    "ALTER TABLE positions ADD COLUMN exit_reason TEXT",
    "CREATE INDEX IF NOT EXISTS idx_pos_exit_reason ON positions (exit_reason)",
]


# ─────────────────────────────────────────────
# 仓位记录数据模型
# ─────────────────────────────────────────────

@dataclass
class PositionRecord:
    """建仓后返回给调用方的仓位摘要"""
    id: int
    market_id: str
    question: str
    direction: str
    entry_price: float
    size_usdc: float
    win_probability: float
    confidence_score: float
    kelly_full: float
    kelly_applied: float
    triggered_layers: list[int]
    days_to_close: Optional[float]
    annualized_roi: Optional[float]
    entry_time: str

    @property
    def expected_payout(self) -> float:
        """满仓赢时的毛收益（USDC）"""
        return self.size_usdc / self.entry_price if self.entry_price > 0 else 0.0

    @property
    def expected_profit(self) -> float:
        """满仓赢时的净利润（USDC）"""
        return self.expected_payout - self.size_usdc


# ─────────────────────────────────────────────
# 账本主类
# ─────────────────────────────────────────────

class PaperLedger:
    """
    SQLite 模拟盘账本。

    基本用法：
        ledger = PaperLedger(CONFIG)
        pos = ledger.record_position(opportunity)   # 建仓
        ledger.close_position_by_market(market_id, 1.0, "WON")  # 平仓
        ledger.print_summary()                       # 打印当前状态
    """

    def __init__(self, cfg: AppConfig = CONFIG):
        self.cfg = cfg
        self.db_path = cfg.simulation.ledger_path
        # 确保 db 所在目录存在
        db_dir = os.path.dirname(self.db_path)
        if db_dir:
            os.makedirs(db_dir, exist_ok=True)
        os.makedirs(cfg.simulation.logs_dir, exist_ok=True)
        self._init_db()
        logger.info(f"PaperLedger 初始化：{self.db_path}")

    # ──────────────────────────────────────────
    # 数据库工具
    # ──────────────────────────────────────────

    @contextmanager
    def _conn(self):
        """自动提交/回滚的 SQLite 连接上下文"""
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._conn() as conn:
            conn.executescript(_DDL)
        # 迁移旧库：为 positions 表补充新增列（不存在时添加）
        self._migrate_db()

    def _migrate_db(self) -> None:
        """为已有数据库执行向后兼容的列迁移"""
        with self._conn() as conn:
            for stmt in _MIGRATION_DDL:
                try:
                    conn.execute(stmt)
                    logger.info(f"[DB迁移] 执行: {stmt}")
                except Exception:
                    # 列已存在时 SQLite 会报错，忽略即可
                    pass

    # ──────────────────────────────────────────
    # 资金状态
    # ──────────────────────────────────────────

    def get_cash(self) -> float:
        """
        可用现金 = 初始资金 + 已平仓累计盈亏 - 在仓总成本
        """
        initial = self.cfg.simulation.initial_capital_usdc
        with self._conn() as conn:
            realized = conn.execute(
                "SELECT COALESCE(SUM(pnl_usdc), 0) FROM positions "
                "WHERE status IN ('WON','LOST','EXPIRED')"
            ).fetchone()[0]
            invested = conn.execute(
                "SELECT COALESCE(SUM(size_usdc), 0) FROM positions WHERE status = 'OPEN'"
            ).fetchone()[0]
        return float(initial + realized - invested)

    def get_portfolio_value(self) -> float:
        """
        总权益（保守估值）= 初始资金 + 累计已实现盈亏
        不含浮盈，确保不高估账户价值。
        """
        initial = self.cfg.simulation.initial_capital_usdc
        with self._conn() as conn:
            realized = conn.execute(
                "SELECT COALESCE(SUM(pnl_usdc), 0) FROM positions "
                "WHERE status IN ('WON','LOST','EXPIRED')"
            ).fetchone()[0]
        return float(initial + realized)

    def get_open_positions(self) -> list[dict]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM positions WHERE status = 'OPEN' ORDER BY entry_time DESC"
            ).fetchall()
        return [dict(r) for r in rows]

    def get_all_positions(self, days: int = 7) -> list[dict]:
        """返回最近 N 天内建仓的所有仓位（含已平仓）"""
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM positions "
                "WHERE entry_time >= datetime('now', ?) "
                "ORDER BY entry_time DESC",
                (f"-{days} days",),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_closed_positions(self, days: int = 7) -> list[dict]:
        """返回最近 N 天内已平仓的仓位"""
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM positions "
                "WHERE status IN ('WON','LOST','EXPIRED') "
                "  AND close_time >= datetime('now', ?) "
                "ORDER BY close_time DESC",
                (f"-{days} days",),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_snapshots(self, days: int = 30) -> list[dict]:
        """返回最近 N 天的组合快照（用于绘制收益曲线）"""
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM snapshots "
                "WHERE snapshot_time >= datetime('now', ?) "
                "ORDER BY snapshot_time ASC",
                (f"-{days} days",),
            ).fetchall()
        return [dict(r) for r in rows]

    # ──────────────────────────────────────────
    # Kelly 仓位计算（核心）
    # ──────────────────────────────────────────

    def _compute_kelly_size(self, opp) -> tuple[float, float, float]:
        """
        计算本次套利机会的仓位大小。

        返回 (size_usdc, kelly_full, kelly_applied)
        若无正向边际或资金不足，返回 (0.0, ...)

        Kelly 公式：
          b  = (1 - p) / p          # 净赔率：每投 1 元，赢则得 b 元
          f* = (w - p) / (1 - p)    # w=胜率，p=买入价
               = edge / odds_against_win

        时间折扣：
          time_factor = min(1.0, target_days / actual_days)
        """
        direction = opp.recommended_side
        if direction == "YES":
            entry_price = opp.market.yes_price
            raw_win_prob = (
                opp.llm_signal.yes_probability
                if opp.llm_signal
                else min(entry_price + 0.02, 0.99)
            )
        else:
            entry_price = opp.market.no_price
            raw_win_prob = (
                opp.llm_signal.no_probability
                if opp.llm_signal
                else min(entry_price + 0.02, 0.99)
            )

        # LLM置信度折扣：LLM天然倾向高估胜率，直接代入Kelly会导致过度下注
        # 折扣系数 llm_confidence_penalty（默认0.70）对LLM输出的概率进行缩水：
        #   LLM给出80% → 实际代入56%（0.80 × 0.70 = 0.56）
        # 无LLM信号时（市场价+2%估算）不施加折扣（已足够保守）
        penalty = self.cfg.simulation.llm_confidence_penalty
        if opp.llm_signal:
            win_prob = raw_win_prob * penalty
            if raw_win_prob != win_prob:
                logger.debug(
                    f"[Kelly] LLM胜率折扣: {raw_win_prob:.2%} × {penalty:.0%} = {win_prob:.2%}"
                )
        else:
            win_prob = raw_win_prob

        edge = win_prob - entry_price
        if edge <= 0.01:  # 折扣后边际优势不足，不下注
            return 0.0, 0.0, 0.0

        kelly_full = edge / max(1.0 - entry_price, 1e-6)
        # 四分之一Kelly（cfg.simulation.kelly_fraction=0.25）：
        # 应对参数不确定性，LLM胜率估计误差在Kelly公式中会被指数级放大
        kelly_applied = kelly_full * self.cfg.simulation.kelly_fraction

        # 时间价值折扣：资金周转率优化
        days = opp.market.days_to_close
        if days and days > 0:
            target = self.cfg.simulation.target_days_to_close
            time_factor = min(1.0, target / days)
            kelly_applied *= time_factor
            if days > target:
                logger.debug(
                    f"时间折扣: {days:.1f}天/{target:.0f}天目标 "
                    f"→ Kelly × {time_factor:.2f}"
                )

        # 换算为 USDC 并施加硬性约束
        portfolio_value = self.get_portfolio_value()
        size_usdc = kelly_applied * portfolio_value

        sim = self.cfg.simulation
        size_usdc = max(
            sim.min_position_usdc,
            min(
                size_usdc,
                sim.max_position_usdc,
                portfolio_value * sim.max_position_pct,
            ),
        )

        # 现金充足性检查（不允许超出可用现金）
        cash = self.get_cash()
        size_usdc = min(size_usdc, max(cash, 0.0))

        if size_usdc < sim.min_position_usdc:
            return 0.0, kelly_full, kelly_applied

        return size_usdc, kelly_full, kelly_applied

    # ──────────────────────────────────────────
    # 建仓
    # ──────────────────────────────────────────

    def record_position(self, opp) -> Optional[PositionRecord]:
        """
        根据套利机会自动计算 Kelly 仓位并写入账本。

        :return: PositionRecord（成功）或 None（无正向边际 / 现金不足）
        """
        size_usdc, kelly_full, kelly_applied = self._compute_kelly_size(opp)
        if size_usdc <= 0:
            logger.info(
                f"[模拟盘] 跳过（无正向边际/资金不足）: {opp.market.question[:60]}"
            )
            return None

        direction = opp.recommended_side
        raw_entry_price = opp.market.yes_price if direction != "NO" else opp.market.no_price

        if opp.llm_signal:
            win_prob = (
                opp.llm_signal.yes_probability
                if direction == "YES"
                else opp.llm_signal.no_probability
            )
        else:
            win_prob = min(raw_entry_price + 0.02, 0.99)

        # ── Walk-the-Book：使用含滑点的真实成交价 ──
        # 若 opp 已预计算 effective_entry_price，直接使用；否则实时计算
        eff_ep = getattr(opp, "effective_entry_price", 0.0)
        slippage_pct = getattr(opp, "slippage_pct", 0.0)
        if eff_ep <= 0 and direction != "BOTH":
            eff_ep, slippage_pct = opp.market.calc_effective_price(direction, size_usdc)
        entry_price = eff_ep if eff_ep > 0 else raw_entry_price

        # ── 虚拟 Gas 费 ──
        gas_fee = getattr(opp, "gas_fee_usdc", self.cfg.simulation.virtual_gas_fee_usdc)

        # ── 信号时效性检测 ──
        now = datetime.now(timezone.utc)
        detected_at = getattr(opp, "detected_at", None)
        is_stale = False
        if detected_at:
            delay_ms = (now - detected_at).total_seconds() * 1000
            is_stale = delay_ms > self.cfg.scan.stale_signal_ms
            if is_stale:
                logger.warning(
                    f"[模拟盘] 信号已超时失效（延迟 {delay_ms:.0f}ms > "
                    f"{self.cfg.scan.stale_signal_ms}ms），标记为失效，不计入盈利排行: "
                    f"{opp.market.question[:50]}"
                )

        days = opp.market.days_to_close
        annualized_roi = (
            ((1.0 / entry_price) - 1.0) * (365.0 / days)
            if days and days > 0 and entry_price > 0
            else None
        )

        now_iso = now.isoformat()
        expected_close = (
            opp.market.close_time.isoformat() if opp.market.close_time else None
        )

        # 获取策略标签（兼容旧版无 strategy_name 属性的 opp）
        strategy_tag = getattr(opp, "strategy_name", "UNKNOWN") or "UNKNOWN"
        reasoning = getattr(opp, 'reasoning', '') or opp.rationale or ''
        domain = getattr(opp, 'domain', '') or ''

        with self._conn() as conn:
            cursor = conn.execute(
                """
                INSERT INTO positions
                  (market_id, question, direction, entry_price, size_usdc,
                   win_probability, confidence_score, kelly_full, kelly_applied,
                   triggered_layers, strategy, reasoning, domain, rationale,
                   days_to_close, annualized_roi,
                   entry_time, expected_close_time, status,
                   effective_entry_price, slippage_pct, gas_fee_usdc, is_stale)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'OPEN',?,?,?,?)
                """,
                (
                    opp.market.condition_id,
                    opp.market.question,
                    direction,
                    raw_entry_price,      # 原始 Ask 价格（用于显示）
                    size_usdc,
                    win_prob,
                    opp.confidence_score,
                    kelly_full,
                    kelly_applied,
                    json.dumps(opp.triggered_layers),
                    strategy_tag,
                    reasoning,
                    domain,
                    opp.rationale,
                    days,
                    annualized_roi,
                    now_iso,
                    expected_close,
                    entry_price,          # 含滑点的真实成交价
                    slippage_pct,
                    gas_fee,
                    1 if is_stale else 0,
                ),
            )
            pos_id = cursor.lastrowid

            # 同步写入 paper_trades 表（用例兼容格式）
            quantity = size_usdc / entry_price if entry_price > 0 else 0.0
            conn.execute(
                """
                INSERT INTO paper_trades
                  (market_id, market_name, strategy, direction,
                   entry_price, quantity, timestamp, reasoning, domain)
                VALUES (?,?,?,?,?,?,?,?,?)
                """,
                (
                    opp.market.condition_id,
                    opp.market.question[:200],
                    strategy_tag,
                    direction,
                    entry_price,
                    quantity,
                    now_iso,
                    reasoning,
                    domain,
                ),
            )

        self.take_snapshot()
        self._update_portfolio_snapshot()

        stale_tag = " [失效信号]" if is_stale else ""
        logger.info(
            f"[模拟盘] 建仓 #{pos_id}: {direction} ${size_usdc:.2f} USDC "
            f"@ Ask={raw_entry_price:.4f} → 成交={entry_price:.4f}（滑点+{slippage_pct:.2%}）"
            f" Gas=${gas_fee:.2f}"
            f" | Kelly全={kelly_full:.1%} 应用={kelly_applied:.1%}"
            + (f" | 年化={annualized_roi:.0%}" if annualized_roi else "")
            + stale_tag
            + f" | {opp.market.question[:50]}…"
        )

        return PositionRecord(
            id=pos_id,
            market_id=opp.market.condition_id,
            question=opp.market.question,
            direction=direction,
            entry_price=entry_price,
            size_usdc=size_usdc,
            win_probability=win_prob,
            confidence_score=opp.confidence_score,
            kelly_full=kelly_full,
            kelly_applied=kelly_applied,
            triggered_layers=opp.triggered_layers,
            days_to_close=days,
            annualized_roi=annualized_roi,
            entry_time=now_iso,
        )

    # ──────────────────────────────────────────
    # 平仓 / Mark-to-Market
    # ──────────────────────────────────────────

    def mark_to_market(self, position_id: int, current_price: float) -> None:
        """更新仓位的最新市场价格（用于浮动盈亏估算）"""
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._conn() as conn:
            conn.execute(
                "UPDATE positions SET last_price=?, last_price_updated=? WHERE id=?",
                (current_price, now_iso, position_id),
            )

    def close_position(
        self,
        position_id: int,
        close_price: float,
        status: str,
    ) -> Optional[dict]:
        """
        平仓并计算 P&L。

        :param close_price: 结算价（WON=1.0, LOST=0.0, EXPIRED=最后市场价）
        :param status: "WON" | "LOST" | "EXPIRED"
        :return: 平仓后的仓位 dict
        """
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM positions WHERE id=? AND status='OPEN'",
                (position_id,),
            ).fetchone()
            if not row:
                logger.warning(f"仓位 #{position_id} 不存在或已平仓，跳过")
                return None

            pos = dict(row)
            size = pos["size_usdc"]
            ep = pos["entry_price"]

            # 使用含滑点的真实成交价计算 P&L（若已记录）
            eff_ep = pos.get("effective_entry_price") or ep
            if eff_ep <= 0:
                eff_ep = ep
            gas = float(pos.get("gas_fee_usdc") or 0)

            if status == "WON":
                # 买入 size/eff_ep 份 token，每份结算 $1
                # 净盈 = 毛收益 - 成本 - gas
                pnl_usdc = (size / eff_ep) - size - gas
            elif status == "LOST":
                pnl_usdc = -size - gas
            else:  # EXPIRED：按最新价格线性估算
                pnl_usdc = (close_price / eff_ep - 1.0) * size - gas

            pnl_pct = pnl_usdc / size if size > 0 else 0.0
            now_iso = datetime.now(timezone.utc).isoformat()

            conn.execute(
                """UPDATE positions
                   SET status=?, close_time=?, close_price=?, pnl_usdc=?, pnl_pct=?
                   WHERE id=?""",
                (status, now_iso, close_price, pnl_usdc, pnl_pct, position_id),
            )

        self.take_snapshot()
        self._update_portfolio_snapshot()

        # 同步更新 paper_trades 表
        with self._conn() as conn:
            conn.execute(
                """UPDATE paper_trades
                   SET exit_price=?, pnl=?
                   WHERE market_id=? AND exit_price IS NULL
                   ORDER BY rowid DESC LIMIT 1""",
                (close_price, pnl_usdc, pos["market_id"]),
            )

        logger.info(
            f"[模拟盘] 平仓 #{position_id} [{status}] "
            f"P&L: {'+'if pnl_usdc >= 0 else ''}{pnl_usdc:.2f} USDC ({pnl_pct:.1%})"
        )
        return {**pos, "status": status, "pnl_usdc": pnl_usdc, "pnl_pct": pnl_pct}

    def close_position_by_market(
        self,
        market_id: str,
        close_price: float,
        status: str,
    ) -> list[dict]:
        """按 market_id 批量平仓（同一市场可能有多笔虚拟仓位）"""
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT id FROM positions WHERE market_id=? AND status='OPEN'",
                (market_id,),
            ).fetchall()
        results = []
        for row in rows:
            result = self.close_position(row["id"], close_price, status)
            if result:
                results.append(result)
        return results

    # ──────────────────────────────────────────
    # 组合快照
    # ──────────────────────────────────────────

    def take_snapshot(self) -> None:
        """记录当前组合状态（建仓/平仓后自动调用）"""
        with self._conn() as conn:
            stats = conn.execute(
                """
                SELECT
                  COUNT(CASE WHEN status='OPEN'  THEN 1 END)                       AS open_count,
                  COUNT(*)                                                           AS total_count,
                  COUNT(CASE WHEN status='WON'   THEN 1 END)                       AS win_count,
                  COUNT(CASE WHEN status='LOST'  THEN 1 END)                       AS loss_count,
                  COALESCE(SUM(CASE WHEN status='OPEN' THEN size_usdc END), 0)     AS invested,
                  COALESCE(SUM(CASE WHEN status IN ('WON','LOST','EXPIRED')
                                   THEN pnl_usdc END), 0)                          AS realized_pnl
                FROM positions
                """
            ).fetchone()

            mtm_rows = conn.execute(
                "SELECT size_usdc, entry_price, last_price FROM positions "
                "WHERE status='OPEN' AND last_price IS NOT NULL"
            ).fetchall()

        unrealized = sum(
            (r["last_price"] / r["entry_price"] - 1.0) * r["size_usdc"]
            for r in mtm_rows
        )

        initial = self.cfg.simulation.initial_capital_usdc
        realized = float(stats["realized_pnl"])
        invested = float(stats["invested"])
        cash = initial + realized - invested
        total_equity = initial + realized  # 保守估值

        closed = int(stats["win_count"]) + int(stats["loss_count"])
        win_rate = int(stats["win_count"]) / closed if closed > 0 else None

        now_iso = datetime.now(timezone.utc).isoformat()
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO snapshots
                  (snapshot_time, cash_usdc, invested_usdc, total_equity,
                   unrealized_pnl, realized_pnl, open_count, total_count,
                   win_count, loss_count, win_rate)
                VALUES (?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    now_iso, cash, invested, total_equity,
                    unrealized, realized,
                    int(stats["open_count"]), int(stats["total_count"]),
                    int(stats["win_count"]), int(stats["loss_count"]),
                    win_rate,
                ),
            )

    # ──────────────────────────────────────────
    # 统计 / 报告
    # ──────────────────────────────────────────

    def get_daily_stats(self, date_str: str) -> dict:
        """
        返回指定日期（YYYY-MM-DD）的交易统计。
        :param date_str: 例如 "2025-01-15"
        """
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM positions WHERE date(entry_time) = ? ORDER BY entry_time",
                (date_str,),
            ).fetchall()
        positions = [dict(r) for r in rows]
        closed = [p for p in positions if p["status"] in ("WON", "LOST", "EXPIRED")]
        wins = [p for p in closed if p["status"] == "WON"]
        total_pnl = sum(p["pnl_usdc"] or 0.0 for p in closed)
        return {
            "date": date_str,
            "total_positions": len(positions),
            "closed_count": len(closed),
            "win_count": len(wins),
            "loss_count": len(closed) - len(wins),
            "win_rate": len(wins) / len(closed) if closed else None,
            "total_pnl_usdc": total_pnl,
            "positions": positions,
        }

    # ──────────────────────────────────────────
    # 市场价格历史（BONDING 策略支持）
    # ──────────────────────────────────────────

    def record_market_prices(self, markets: list) -> None:
        """
        将本次扫描到的市场价格批量写入 market_history 表。
        应在每轮扫描后由 main.py 调用，供 BONDING 策略检测价格骤降。
        :param markets: Market 对象列表
        """
        now_iso = datetime.now(timezone.utc).isoformat()
        rows = [
            (m.condition_id, now_iso, m.yes_price, m.no_price,
             m.volume_24h_usd, m.liquidity_usd)
            for m in markets
        ]
        with self._conn() as conn:
            conn.executemany(
                """INSERT INTO market_history
                   (market_id, scan_time, yes_price, no_price, volume_24h_usd, liquidity_usd)
                   VALUES (?,?,?,?,?,?)""",
                rows,
            )
            # 只保留最近 50 次记录，防止无限增长
            conn.execute(
                """DELETE FROM market_history
                   WHERE id NOT IN (
                       SELECT id FROM market_history
                       ORDER BY scan_time DESC LIMIT ?
                   )""",
                (len(rows) * 50,),
            )

    def get_market_price_history(
        self, market_id: str, limit: int = 5
    ) -> list[dict]:
        """
        查询指定市场的最近 N 次价格记录（按时间倒序，最新在前）。
        供 BONDING 策略检测价格骤降使用。
        """
        with self._conn() as conn:
            rows = conn.execute(
                """SELECT yes_price, no_price, volume_24h_usd, liquidity_usd, scan_time
                   FROM market_history
                   WHERE market_id = ?
                   ORDER BY scan_time DESC LIMIT ?""",
                (market_id, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    # ──────────────────────────────────────────
    # portfolio 表快照（用例兼容格式）
    # ──────────────────────────────────────────

    def _update_portfolio_snapshot(self) -> None:
        """写入一条 portfolio 快照（建仓/平仓后自动调用）"""
        total_value = self.get_portfolio_value()
        cash = self.get_cash()
        open_pos = self.get_open_positions()
        # 只保存 ID、方向、大小、价格，避免 JSON 过大
        positions_summary = [
            {
                "id": p["id"],
                "market_id": p["market_id"],
                "direction": p["direction"],
                "size_usdc": p["size_usdc"],
                "entry_price": p["entry_price"],
                "strategy": p.get("strategy", "UNKNOWN"),
            }
            for p in open_pos
        ]
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._conn() as conn:
            conn.execute(
                """INSERT INTO portfolio (total_value, cash, positions, updated_at)
                   VALUES (?,?,?,?)""",
                (total_value, cash, json.dumps(positions_summary, ensure_ascii=False), now_iso),
            )

    # ──────────────────────────────────────────
    # 策略绩效统计
    # ──────────────────────────────────────────

    def get_strategy_stats(self, days: int = 30) -> dict[str, dict]:
        """
        按策略分组统计近 N 天的胜率、盈亏等指标。

        返回格式：
        {
          "TAIL":    {"count": 10, "wins": 7, "losses": 3, "win_rate": 0.70, "pnl_usdc": 120.5},
          "BONDING": {...},
          ...
        }
        """
        with self._conn() as conn:
            rows = conn.execute(
                """SELECT strategy,
                          COUNT(*) AS count,
                          SUM(CASE WHEN status='WON'  THEN 1 ELSE 0 END) AS wins,
                          SUM(CASE WHEN status='LOST' THEN 1 ELSE 0 END) AS losses,
                          COALESCE(SUM(pnl_usdc), 0)                     AS pnl_usdc,
                          COALESCE(AVG(pnl_pct), 0)                      AS avg_pnl_pct
                   FROM positions
                   WHERE status IN ('WON','LOST','EXPIRED')
                     AND close_time >= datetime('now', ?)
                   GROUP BY strategy""",
                (f"-{days} days",),
            ).fetchall()

        result: dict[str, dict] = {}
        for r in rows:
            strategy = r["strategy"] or "UNKNOWN"
            closed = int(r["wins"]) + int(r["losses"])
            result[strategy] = {
                "count": int(r["count"]),
                "wins": int(r["wins"]),
                "losses": int(r["losses"]),
                "win_rate": int(r["wins"]) / closed if closed > 0 else None,
                "pnl_usdc": float(r["pnl_usdc"]),
                "avg_pnl_pct": float(r["avg_pnl_pct"]),
            }
        return result

    def save_strategy_performance(self, days: int = 7) -> None:
        """将当前策略绩效快照写入 strategy_performance 表（供历史追踪）"""
        from datetime import date, timedelta
        stats = self.get_strategy_stats(days=days)
        period_end = date.today().isoformat()
        period_start = (date.today() - timedelta(days=days)).isoformat()
        now_iso = datetime.now(timezone.utc).isoformat()

        with self._conn() as conn:
            for strategy, s in stats.items():
                conn.execute(
                    """INSERT INTO strategy_performance
                       (strategy, period_start, period_end, trade_count,
                        win_count, loss_count, win_rate, total_pnl_usdc,
                        avg_pnl_pct, computed_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?)""",
                    (
                        strategy, period_start, period_end,
                        s["count"], s["wins"], s["losses"],
                        s["win_rate"], s["pnl_usdc"], s["avg_pnl_pct"],
                        now_iso,
                    ),
                )

    def get_weekly_stats(self) -> dict:
        """过去 7 天的聚合统计（供 weekly_optimize.py 使用）"""
        closed = self.get_closed_positions(days=7)
        all_pos = self.get_all_positions(days=7)
        wins = [p for p in closed if p["status"] == "WON"]
        losses = [p for p in closed if p["status"] == "LOST"]
        total_pnl = sum(p["pnl_usdc"] or 0.0 for p in closed)
        total_invested = sum(p["size_usdc"] for p in closed) if closed else 0.0

        # 按触发层分组
        layer_stats: dict[str, dict] = {}
        for p in closed:
            layers = json.loads(p.get("triggered_layers") or "[]")
            key = "+".join(f"L{l}" for l in sorted(layers)) if layers else "unknown"
            if key not in layer_stats:
                layer_stats[key] = {"count": 0, "wins": 0, "pnl_usdc": 0.0}
            layer_stats[key]["count"] += 1
            if p["status"] == "WON":
                layer_stats[key]["wins"] += 1
            layer_stats[key]["pnl_usdc"] += p["pnl_usdc"] or 0.0

        portfolio_value = self.get_portfolio_value()
        initial = self.cfg.simulation.initial_capital_usdc
        return {
            "period_days": 7,
            "total_positions": len(all_pos),
            "closed_count": len(closed),
            "open_count": len(all_pos) - len(closed),
            "win_count": len(wins),
            "loss_count": len(losses),
            "win_rate": len(wins) / len(closed) if closed else None,
            "total_pnl_usdc": total_pnl,
            "total_invested_usdc": total_invested,
            "avg_pnl_pct": (total_pnl / total_invested * 100) if total_invested > 0 else 0.0,
            "layer_stats": layer_stats,
            "strategy_stats": self.get_strategy_stats(days=7),
            "portfolio_value": portfolio_value,
            "total_return_pct": (portfolio_value - initial) / initial * 100,
        }

    # ──────────────────────────────────────────
    # 每日复盘保存
    # ──────────────────────────────────────────

    def save_run_review(self, run_id: int, review_text: str, strategy_analysis: str = "") -> None:
        """
        保存本次运行的复盘内容到 daily_reviews 表。
        :param run_id: 关联的 run_metadata ID
        :param review_text: 扫描总结（如扫描次数、发现机会数等）
        :param strategy_analysis: 策略分析（可选）
        """
        date_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._conn() as conn:
            conn.execute(
                """INSERT INTO daily_reviews (run_id, date, review_text, strategy_analysis, created_at)
                   VALUES (?, ?, ?, ?, ?)""",
                (run_id, date_str, review_text, strategy_analysis, now_iso),
            )
        logger.info(f"[复盘] 已保存 run_id={run_id} 的每日复盘")

    # ──────────────────────────────────────────
    # 终端显示
    # ──────────────────────────────────────────

    # ──────────────────────────────────────────
    # v3：组合管理辅助方法
    # ──────────────────────────────────────────

    def estimate_position_size(self, opp) -> float:
        """公开接口：估算套利机会的 Kelly 仓位大小（USDC），用于换仓评估。"""
        size, _, _ = self._compute_kelly_size(opp)
        return size

    def edge_realized_pct(self, position: dict, current_price: float) -> float:
        """
        计算已实现套利空间的百分比。

        定义：
          original_edge = win_probability - entry_price  （建仓时的信息优势）
          edge_captured = current_price - entry_price    （市场已向我们定价移动了多少）
          realized_pct  = edge_captured / original_edge

        返回值解读：
          ≥ 0.80 → 触发止盈（已捕获 80% 套利空间）
          ≤ -0.50 → 触发止损（套利空间已完全反向）
          0.0 → 市场没有向我们移动（处于盈亏平衡）
        """
        entry_price = (
            position.get("effective_entry_price") or position.get("entry_price") or 0.0
        )
        win_prob = position.get("win_probability") or 0.0
        original_edge = win_prob - entry_price
        if original_edge < 0.005 or entry_price <= 0:
            return 0.0
        return (current_price - entry_price) / original_edge

    def remaining_expected_profit(self, position: dict, current_price: float) -> float:
        """
        计算若继续持有至结算，相对于当前退出的额外预期利润（USDC）。

        公式：
          tokens_held = size_usdc / entry_price
          remaining   = tokens_held × (win_probability - current_price)

        正值 → 持有比现在退出更划算；
        负值 → 应该立即退出（市场价已超越胜率估计）。
        """
        entry_price = (
            position.get("effective_entry_price") or position.get("entry_price") or 0.0
        )
        win_prob = position.get("win_probability") or 0.0
        size_usdc = position.get("size_usdc") or 0.0
        if entry_price <= 0 or size_usdc <= 0:
            return 0.0
        tokens_held = size_usdc / entry_price
        return tokens_held * (win_prob - current_price)

    def remaining_annualized_roi(
        self, position: dict, current_price: float
    ) -> Optional[float]:
        """
        计算持仓在当前价格下继续持有至结算的剩余预期年化 ROI。

        用于换仓评估：对所有持仓按此指标排序，找出机会成本最低的"最差持仓"。

        返回 None 表示无法计算（无截止时间等）。
        """
        remaining_profit = self.remaining_expected_profit(position, current_price)
        size_usdc = position.get("size_usdc") or 0.0
        if size_usdc <= 0:
            return None

        # 优先使用 expected_close_time 计算剩余天数
        days_remaining: Optional[float] = None
        exp_close = position.get("expected_close_time")
        if exp_close:
            try:
                ct = datetime.fromisoformat(exp_close.replace("Z", "+00:00"))
                now = datetime.now(timezone.utc)
                days_remaining = max((ct - now).total_seconds() / 86400, 0.1)
            except Exception:
                pass

        if days_remaining is None:
            # 回退：用建仓时的 days_to_close 折半估算（假设已过去一半时间）
            dtc = position.get("days_to_close")
            if dtc and dtc > 0:
                days_remaining = max(dtc * 0.5, 0.1)

        if days_remaining is None:
            return None

        return (remaining_profit / size_usdc) * (365.0 / days_remaining)

    def get_worst_position(self, market_prices: dict) -> Optional[dict]:
        """
        在所有在仓头寸中，找出剩余预期年化 ROI 最低的持仓（换仓目标候选）。

        :param market_prices: {market_id: current_price_float}
        :return: 最差持仓的 dict，或 None（无可评估持仓）

        排除 BOTH 方向（套利锁定型，二级市场无法单边退出）。
        无截止时间的持仓按绝对剩余利润/仓位比排序。
        """
        open_positions = self.get_open_positions()
        if not open_positions:
            return None

        scored: list[tuple[float, dict]] = []
        for pos in open_positions:
            direction = pos.get("direction", "YES")
            if direction == "BOTH":
                continue  # 套利锁定型，不参与换仓

            mid = pos["market_id"]
            current_price = market_prices.get(mid)
            if current_price is None or current_price <= 0:
                continue  # 无法定价，跳过（避免误操作）

            roi = self.remaining_annualized_roi(pos, current_price)
            if roi is None:
                # 无截止时间：用剩余利润/仓位的简单比例替代
                rem = self.remaining_expected_profit(pos, current_price)
                roi = rem / max(pos.get("size_usdc", 1), 1)

            scored.append((roi, pos))

        if not scored:
            return None

        scored.sort(key=lambda x: x[0])  # 升序：ROI 最低者排首
        return scored[0][1]

    def force_close_position(
        self,
        position_id: int,
        exit_price: float,
        exit_reason: str,
    ) -> Optional[dict]:
        """
        主动平仓（二级市场退出，非结算触发）。

        使用 close_position 的 EXPIRED 路径计算 P&L：
          pnl_usdc = (exit_price / eff_entry - 1.0) × size - gas

        exit_reason 选项：
          "TAKE_PROFIT" — 止盈退出（已捕获足够边际）
          "STOP_LOSS"   — 止损退出（价格反向超出阈值）
          "REBALANCE"   — 换仓退出（为更优机会腾出资金）

        :return: 平仓后的仓位 dict（含 pnl_usdc、exit_reason），或 None
        """
        result = self.close_position(position_id, exit_price, "EXPIRED")
        if result is None:
            return None

        # 补记 exit_reason
        with self._conn() as conn:
            conn.execute(
                "UPDATE positions SET exit_reason=? WHERE id=?",
                (exit_reason, position_id),
            )

        logger.info(
            f"[力平] #{position_id} [{exit_reason}] "
            f"exit_price={exit_price:.4f} | "
            f"P&L={result.get('pnl_usdc', 0):+.2f} USDC"
        )
        return {**result, "exit_reason": exit_reason}

    def print_summary(self) -> None:
        """在终端打印当前组合状态"""
        pv = self.get_portfolio_value()
        cash = self.get_cash()
        initial = self.cfg.simulation.initial_capital_usdc
        total_return = (pv - initial) / initial * 100
        open_pos = self.get_open_positions()
        invested = sum(p["size_usdc"] for p in open_pos)

        print("\n" + "─" * 58)
        print("  [模拟盘] 组合概览")
        print(f"  初始资金 : ${initial:>10,.2f} USDC")
        print(f"  当前权益 : ${pv:>10,.2f} USDC  ({total_return:+.2f}%)")
        print(f"  可用现金 : ${cash:>10,.2f} USDC")
        print(f"  在仓资金 : ${invested:>10,.2f} USDC  ({len(open_pos)} 笔)")

        if open_pos:
            print("  在仓明细:")
            for p in open_pos[:5]:  # 最多显示 5 笔
                mtm_info = ""
                if p.get("last_price"):
                    fp = (p["last_price"] / p["entry_price"] - 1) * 100
                    mtm_info = f"  浮动 {fp:+.1f}%"
                print(
                    f"    #{p['id']} {p['direction']} ${p['size_usdc']:.2f} "
                    f"@ {p['entry_price']:.4f}{mtm_info} | {p['question'][:35]}…"
                )
            if len(open_pos) > 5:
                print(f"    … 还有 {len(open_pos)-5} 笔")
        print("─" * 58)
