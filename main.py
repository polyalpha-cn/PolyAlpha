"""
main.py - Polymarket 多维套利扫描主循环 v3.0
           资产组合管理增强版（Portfolio Manager）

扫描流程（每轮）：
  1. 拉取活跃市场，建立价格缓存字典
  2. 持仓管理：Mark-to-Market → 结算检测 → 止盈/止损（释放资金）
  3. 扫描套利机会（Layer 1/2/3 + SPREAD/NEG_RISK/TAIL）
  4. 组合过滤：Duration Hurdle Rate + 动态置信度门槛
  5. 逐机会处理：现金充裕→直接建仓，不足→换仓评估
  6. 组合概览打印

【四大核心机制】
  ① 止盈/止损     - 持仓监控，主动退出，不做"死钱"
  ② Hurdle Rate  - 过滤低 ROI 长周期机会，资金只进时间高效市场
  ③ Dry Powder   - 动态置信度门槛，现金越少标准越高
  ④ Rebalancing  - 新优秀机会 > 最差旧持仓时，换仓升级

【安全保证】
  实盘模式订单发送前必须经过 ExecutionGuard.request_approval()，
  用户在终端明确输入 "CONFIRM" 才会签名广播，绝不自动下单。
"""

import logging
import os
import sqlite3
import sys
import time
from datetime import datetime, timezone
from typing import Optional

from config import CONFIG
from api.polymarket_client import GammaClient, ClobClient, Market
from strategy.arbitrage_engine import ArbitrageEngine, ArbitrageOpportunity
from strategy.cloud_sync import CloudSyncClient
from alerts.notifier import send_alert, alert_on_error

# ─────────────────────────────────────────────
# 日志配置
# ─────────────────────────────────────────────

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler("arb_scanner.log", encoding="utf-8"),
    ],
)
logger = logging.getLogger("main")


# ─────────────────────────────────────────────
# 数据库日志记录（polymarket.db，供仪表盘实时监控）
# ─────────────────────────────────────────────

DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "polymarket.db")

_current_run_id: Optional[int] = None

# 防抖计数器：记录每个持仓连续触发止损信号的扫描轮数
# position_id → 连续止损信号计数；价格恢复或止盈后清零
_stop_loss_counter: dict[int, int] = {}

# PolyAlpha 云端同步客户端（在 main() 中初始化）
_sync_client: Optional[CloudSyncClient] = None


def get_db_connection():
    return sqlite3.connect(DB_PATH)


def init_run_metadata() -> int:
    """插入一条新的运行记录，返回 run_id"""
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS run_metadata (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            start_time TEXT NOT NULL,
            end_time TEXT,
            status TEXT NOT NULL DEFAULT 'running',
            scan_count INTEGER DEFAULT 0
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS run_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_id INTEGER,
            log_time TEXT NOT NULL,
            level TEXT NOT NULL,
            logger TEXT,
            message TEXT NOT NULL
        )
    """)
    start_time = datetime.now(timezone.utc).isoformat()
    cursor.execute(
        "INSERT INTO run_metadata (start_time, status) VALUES (?, 'running')",
        (start_time,),
    )
    run_id = cursor.lastrowid
    conn.commit()
    conn.close()
    return run_id


def finish_run_metadata(run_id: int) -> None:
    conn = get_db_connection()
    cursor = conn.cursor()
    end_time = datetime.now(timezone.utc).isoformat()
    cursor.execute(
        "UPDATE run_metadata SET status='finished', end_time=? WHERE id=?",
        (end_time, run_id),
    )
    conn.commit()
    conn.close()


def log_to_db(run_id: int, level: str, message: str) -> None:
    """将关键事件写入 run_logs 表（供仪表盘实时展示）"""
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        log_time = datetime.now(timezone.utc).isoformat()
        cursor.execute(
            "INSERT INTO run_logs (run_id, log_time, level, message) VALUES (?,?,?,?)",
            (run_id, log_time, level, message),
        )
        conn.commit()
        conn.close()
    except Exception:
        pass  # 日志写入失败不应影响主流程


# ─────────────────────────────────────────────
# 启动 Banner
# ─────────────────────────────────────────────

def print_banner() -> None:
    from pathlib import Path

    mode = "模拟盘（SIMULATION）" if CONFIG.simulation.simulation_mode else "实盘（LIVE）"

    kb_type = CONFIG.kb.kb_type
    if kb_type == "openclaw":
        kb_root = Path(os.path.expanduser(CONFIG.kb.openclaw_kb_root))
        if kb_root.exists():
            sub_kbs = [
                d.name for d in kb_root.iterdir()
                if d.is_dir() and (d / "chroma_db").exists() and d.name != "venv"
            ]
            kb_info = f"OpenClaw（{', '.join(sub_kbs) or '无子库'}）"
        else:
            kb_info = "OpenClaw（路径不存在）"
    elif kb_type == "chromadb":
        kb_info = f"ChromaDB（{CONFIG.kb.chroma_persist_dir}）"
    else:
        kb_info = f"JSON（{CONFIG.kb.kb_path}）"

    pf = CONFIG.portfolio
    print(f"""
╔══════════════════════════════════════════════════════════════════╗
║     Polymarket 多维套利扫描框架  v3.0  (Portfolio Manager)      ║
║     Layer1: 结算捡漏  Layer2: 语义套利  Layer3: 知识库信息优势  ║
║  模式  : {mode:<51}║
║  知识库: {kb_info:<50}║
║  止盈  : 边际捕获≥{pf.take_profit_edge_pct:.0%}                                      ║
║  止损  : 价格跌幅≥{pf.stop_loss_price_drop_pct:.0%} 或边际反向≥{pf.stop_loss_edge_reversal_pct:.0%}             ║
║  Hurdle: 基础≥{pf.hurdle_rate_annual:.0%}/年  长周期(>{pf.long_duration_days}天)≥{pf.hurdle_rate_annual * pf.long_duration_roi_multiplier:.0%}/年      ║
║  干粉  : 保留≥{pf.dry_powder_min_pct:.0%}现金  紧张时门槛升至{pf.confidence_threshold_tight:.0%}置信度       ║
╠══════════════════════════════════════════════════════════════════╣
║  PolyAlpha Node                                                  ║
║  UI模式: {"本地Dashboard已启用" if CONFIG.node.enable_local_ui else "Headless（无Dashboard）":<45}║
║  云同步: {"已启用 → " + CONFIG.node.center_server_url[:42] if CONFIG.node.enable_cloud_sync else "已禁用（ENABLE_CLOUD_SYNC=false）":<45}║
╚══════════════════════════════════════════════════════════════════╝
""")


# ─────────────────────────────────────────────
# 机会摘要打印
# ─────────────────────────────────────────────

def print_opportunity_summary(opp: ArbitrageOpportunity, idx: int, total: int) -> None:
    layers_str = "+".join(f"L{l}" for l in opp.triggered_layers) or opp.strategy_name
    days_str = f"{opp.market.days_to_close:.1f}天" if opp.market.days_to_close is not None else "未知"
    roi = CONFIG.engine_ref.compute_opportunity_annualized_roi(opp) if hasattr(CONFIG, "engine_ref") else None
    roi_str = f"  年化ROI≈{roi:.0%}" if roi else ""

    print(f"\n{'─' * 62}")
    print(f"  套利机会 [{idx}/{total}]  策略={layers_str}  置信度={opp.confidence_score:.0%}{roi_str}")
    print(f"  问题  : {opp.market.question}")
    print(f"  推荐  : 买入 {opp.recommended_side}")
    print(f"  价格  : YES={opp.market.yes_price:.4f}  NO={opp.market.no_price:.4f}"
          f"  价差={opp.market.spread:.3f}")
    print(f"  流动性: ${opp.market.liquidity_usd:,.0f}  距结算: {days_str}")


def ask_process_opportunity(opp: ArbitrageOpportunity) -> bool:
    try:
        ans = input("  >> 是否对此机会构建订单预览？(y/n/q退出): ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        return False
    if ans == "q":
        logger.info("用户输入 q，退出主循环")
        sys.exit(0)
    return ans == "y"


def ask_position_size() -> float:
    default = 50.0
    try:
        raw = input(f"  >> 投入金额（USDC，直接回车使用默认 ${default:.0f}）: ").strip()
        if not raw:
            return default
        val = float(raw)
        if val <= 0:
            raise ValueError("金额必须为正数")
        return val
    except (ValueError, EOFError):
        print(f"  [提示] 输入无效，使用默认值 ${default:.0f}")
        return default


# ─────────────────────────────────────────────
# 1. 动态置信度门槛
# ─────────────────────────────────────────────

def get_dynamic_confidence_threshold(ledger) -> tuple[float, str]:
    """
    根据当前现金比例，动态返回建仓置信度门槛和状态标签。

    分级规则：
      现金 > 40%   → 正常门槛（70%），积极建仓
      现金 20-40%  → 中等门槛（80%），线性插值过渡
      现金 < 20%   → 严格门槛（90%），仅允许极优机会

    返回 (threshold_float, tier_label_str)
    """
    pf = CONFIG.portfolio
    cash = ledger.get_cash()
    total = ledger.get_portfolio_value()
    cash_pct = cash / total if total > 1 else 1.0

    if cash_pct >= 0.40:
        return pf.confidence_threshold_normal, f"充裕({cash_pct:.0%})"
    elif cash_pct >= pf.dry_powder_min_pct:
        t = (0.40 - cash_pct) / (0.40 - pf.dry_powder_min_pct)
        threshold = pf.confidence_threshold_normal + t * (
            pf.confidence_threshold_tight - pf.confidence_threshold_normal
        )
        return threshold, f"适中({cash_pct:.0%})"
    else:
        return pf.confidence_threshold_tight, f"紧张({cash_pct:.0%})"


# ─────────────────────────────────────────────
# 2. 组合过滤器（Hurdle Rate + 动态置信度）
# ─────────────────────────────────────────────

def apply_portfolio_filters(
    opportunities: list,
    ledger,
    engine: ArbitrageEngine,
) -> list:
    """
    对扫描到的机会应用两层组合过滤器：

    Layer A — 动态置信度门槛（Dry Powder）：
      现金越少 → 置信度门槛越高 → 只接受更优机会

    Layer B — Duration Hurdle Rate：
      短期（≤30天）：年化 ROI ≥ 50%
      长期（>30天）：年化 ROI ≥ 100%（资金时间成本加倍）

    返回通过所有过滤器的机会列表（保持原有置信度排序）。
    """
    if not ledger:
        return opportunities  # 实盘模式：不做自动过滤，保留人工决策权

    conf_threshold, tier = get_dynamic_confidence_threshold(ledger)
    passed, rej_conf, rej_hurdle = [], 0, 0

    for opp in opportunities:
        # ── 过滤 A：置信度门槛 ──
        if opp.confidence_score < conf_threshold:
            rej_conf += 1
            logger.debug(
                f"[过滤-置信度] {opp.confidence_score:.0%} < {conf_threshold:.0%}"
                f"（干粉{tier}）: {opp.market.question[:45]}"
            )
            continue

        # ── 过滤 B：Duration Hurdle Rate ──
        if not engine.passes_duration_hurdle(opp):
            rej_hurdle += 1
            days = opp.market.days_to_close
            roi = engine.compute_opportunity_annualized_roi(opp)
            logger.info(
                f"[过滤-Hurdle] {days:.1f}天 ROI≈{roi:.0%if roi else 'N/A'}: "
                f"{opp.market.question[:45]}"
            )
            continue

        passed.append(opp)

    logger.info(
        f"[组合过滤] 输入={len(opportunities)}  通过={len(passed)}  "
        f"置信度拒绝={rej_conf}  Hurdle拒绝={rej_hurdle}  "
        f"干粉状态={tier}  置信度门槛={conf_threshold:.0%}"
    )
    log_to_db(
        _current_run_id, "INFO",
        f"[组合过滤] 通过={len(passed)}/{len(opportunities)} "
        f"干粉{tier} 门槛={conf_threshold:.0%}",
    )
    return passed


# ─────────────────────────────────────────────
# 3. 持仓管理（止盈 / 止损 / 结算检测）
# ─────────────────────────────────────────────

def manage_open_positions(
    gamma: GammaClient,
    engine: ArbitrageEngine,
    ledger,
    market_cache: dict,
    run_id: int,
) -> int:
    """
    遍历所有在仓头寸，依次执行：
      1. 获取最新市场价格（优先从当前扫描缓存，次则单独拉取）
      2. Mark-to-Market 价格更新
      3. 结算检测：价格≥0.99 → WON，价格≤0.01 → LOST
      4. 止盈/止损评估（engine.evaluate_position_exit）
      5. 执行平仓并记录原因

    :return: 本轮触发平仓的数量
    """
    open_positions = ledger.get_open_positions()
    if not open_positions:
        return 0

    pf_cfg = CONFIG.portfolio
    logger.info(f"[持仓管理] 检查 {len(open_positions)} 个在仓头寸…")
    exits_taken = 0
    individual_fetches = 0

    # 超出缓存覆盖的持仓数量（用于日志预警）
    uncached_count = sum(1 for p in open_positions if p["market_id"] not in market_cache)
    if uncached_count > 0:
        logger.warning(
            f"[持仓管理] {uncached_count} 个持仓不在本轮缓存中，"
            f"将逐一拉取（上限 {pf_cfg.max_individual_price_fetches} 次）"
        )

    for pos in open_positions:
        market_id = pos["market_id"]
        direction = pos.get("direction", "YES")
        pos_id = pos["id"]

        # ── 获取最新市场数据（优先复用批量缓存）──
        current_market: Optional[Market] = market_cache.get(market_id)
        if current_market is None:
            if individual_fetches >= pf_cfg.max_individual_price_fetches:
                logger.warning(f"  跳过 #{pos_id}（单独拉取已达上限 {pf_cfg.max_individual_price_fetches} 次）")
                continue
            try:
                if individual_fetches > 0:
                    time.sleep(pf_cfg.individual_fetch_delay_sec)
                current_market = gamma.fetch_market_by_id(market_id)
                individual_fetches += 1
            except Exception as e:
                logger.warning(f"  拉取市场 {market_id[:12]}… 失败: {e}")
                continue

        if current_market is None:
            logger.debug(f"  跳过 #{pos_id}（无法获取市场数据）")
            continue

        # Ask 价格（用于结算边界检测：结算时 Ask 先到边界）
        ask_price = (
            current_market.yes_price if direction == "YES" else current_market.no_price
        )
        # Bid 价格（用于 MTM 和止盈/止损评估：实际可卖出价更保守）
        bid = current_market.bid_price(direction)

        # ── Mark-to-Market 更新（用 Bid，反映真实可变现价值）──
        ledger.mark_to_market(pos_id, bid)

        # ── 结算检测（用 Ask，因为结算时市场 Ask → 1.0 / 0.0）──
        if ask_price >= 0.99:
            logger.info(f"  [WON] #{pos_id} Ask={ask_price:.4f} → 视为结算胜出")
            result = ledger.close_position(pos_id, 1.0, "WON")
            if result:
                pnl = result.get("pnl_usdc", 0)
                print(f"  [WON] 结算 #{pos_id}: P&L {pnl:+.2f} USDC | {pos['question'][:40]}")
                log_to_db(run_id, "INFO", f"[WON] #{pos_id} P&L={pnl:+.2f} USDC")
                exits_taken += 1
                _stop_loss_counter.pop(pos_id, None)
                if _sync_client:
                    _sync_client.report_position_close(result, exit_type="WON")
            continue

        if ask_price <= 0.01:
            logger.info(f"  [LOST] #{pos_id} Ask={ask_price:.4f} → 视为结算出局")
            result = ledger.close_position(pos_id, 0.0, "LOST")
            if result:
                pnl = result.get("pnl_usdc", 0)
                print(f"  [LOST] 结算 #{pos_id}: P&L {pnl:+.2f} USDC | {pos['question'][:40]}")
                log_to_db(run_id, "INFO", f"[LOST] #{pos_id} P&L={pnl:+.2f} USDC")
                exits_taken += 1
                _stop_loss_counter.pop(pos_id, None)
                if _sync_client:
                    _sync_client.report_position_close(result, exit_type="LOST")
            continue

        # ── 止盈 / 止损评估（evaluate_position_exit 内部已使用 Bid 价格）──
        exit_signal = engine.evaluate_position_exit(pos, current_market)

        if not exit_signal["should_exit"]:
            # 价格未触发信号 → 重置防抖计数器（价格已恢复）
            if pos_id in _stop_loss_counter:
                logger.debug(f"  [防抖] #{pos_id} 价格回升，重置止损计数器")
                _stop_loss_counter.pop(pos_id, None)

            entry = pos.get("effective_entry_price") or pos.get("entry_price") or 0
            if entry > 0:
                mtm_pct = (bid / entry - 1) * 100
                edge_pct = ledger.edge_realized_pct(pos, bid)
                logger.debug(
                    f"  持有 #{pos_id} | 浮盈(Bid)={mtm_pct:+.1f}% "
                    f"| 边际已实现={edge_pct:.0%} "
                    f"| Bid={bid:.4f} 入场={entry:.4f}"
                )
            continue

        exit_type = exit_signal["exit_type"]   # "TAKE_PROFIT" | "STOP_LOSS"
        exit_price = exit_signal["exit_price"]
        reason = exit_signal["reason"]

        # ── 防抖：止损信号必须连续 N 轮才执行 ──
        if exit_type == "STOP_LOSS":
            _stop_loss_counter[pos_id] = _stop_loss_counter.get(pos_id, 0) + 1
            count = _stop_loss_counter[pos_id]
            needed = pf_cfg.stop_loss_debounce_scans
            if count < needed:
                logger.info(
                    f"  [防抖] #{pos_id} 止损信号 {count}/{needed} 轮，等待确认 "
                    f"（Bid={bid:.4f}，原因：{reason}）"
                )
                continue
            # 已满足防抖轮数，正式执行止损
            logger.info(f"  [STOP_LOSS] 连续 {count} 轮确认，执行平仓 #{pos_id}")
            _stop_loss_counter.pop(pos_id, None)
        else:
            # TAKE_PROFIT：无需防抖，立即执行；同时清除可能残留的止损计数
            _stop_loss_counter.pop(pos_id, None)

        # ── 执行退出 ──
        logger.info(f"  [{exit_type}] 触发 #{pos_id}: {reason}")

        result = ledger.force_close_position(pos_id, exit_price, exit_type)
        if result:
            pnl = result.get("pnl_usdc", 0)
            msg = (
                f"[{exit_type}] #{pos_id} "
                f"入场={pos.get('entry_price', 0):.4f} → 退出(Bid)={exit_price:.4f} "
                f"P&L {pnl:+.2f} USDC | {pos['question'][:40]}"
            )
            print(f"  {msg}")
            log_to_db(run_id, "INFO", msg)
            exits_taken += 1
            if _sync_client:
                _sync_client.report_position_close(result, exit_type=exit_type)

            send_alert(
                title=f"[{exit_type}] 持仓已平仓",
                message=f"#{pos_id} P&L={pnl:+.2f} USDC | {pos['question'][:60]}",
                level="INFO" if pnl >= 0 else "WARNING",
            )

    if exits_taken:
        logger.info(f"[持仓管理] 本轮平仓 {exits_taken} 笔，资金已释放")

    return exits_taken


# ─────────────────────────────────────────────
# 4. 换仓评估与执行
# ─────────────────────────────────────────────

def evaluate_and_execute_rebalance(
    new_opp: ArbitrageOpportunity,
    ledger,
    engine: ArbitrageEngine,
    gamma: GammaClient,
    market_cache: dict,
    run_id: int,
) -> bool:
    """
    当现金不足以建仓新机会时，评估是否应卖出最差旧持仓来腾出资金。

    决策模型（净改善必须为正且超过安全边际）：
      new_expected_profit - worst_remaining_profit - exit_friction > safety_margin
      → 执行换仓：force_close(worst) → record_position(new_opp)

    :return: True 表示换仓成功执行
    """
    pf = CONFIG.portfolio
    open_positions = ledger.get_open_positions()
    if not open_positions:
        return False

    # ── 收集所有持仓的当前价格 ──
    market_prices: dict[str, float] = {}
    for pos in open_positions:
        mid = pos["market_id"]
        m: Optional[Market] = market_cache.get(mid)
        if m is None:
            try:
                m = gamma.fetch_market_by_id(mid)
            except Exception:
                pass
        if m:
            direction = pos.get("direction", "YES")
            # 使用 Bid 价格（实际可卖出价），避免高估旧仓剩余价值产生"换仓幻觉"
            market_prices[mid] = m.bid_price(direction)
        else:
            # 无实时价格：用入场价（保守：假设零浮盈）
            market_prices[mid] = (
                pos.get("effective_entry_price") or pos.get("entry_price") or 0.0
            )

    # ── 找出最差持仓（剩余年化 ROI 最低）──
    worst_pos = ledger.get_worst_position(market_prices)
    if worst_pos is None:
        logger.debug("[换仓] 无可评估持仓（BOTH方向仓位不参与换仓）")
        return False

    worst_price = market_prices.get(worst_pos["market_id"], 0.0)
    if worst_price <= 0:
        return False

    # ── 计算新机会的 Kelly 预期仓位和预期利润 ──
    size_new = ledger.estimate_position_size(new_opp)
    if size_new <= 0:
        return False

    direction_new = new_opp.recommended_side
    entry_new = (
        new_opp.market.yes_price if direction_new == "YES" else new_opp.market.no_price
    )
    if entry_new <= 0:
        return False

    win_prob_new = (
        (
            new_opp.llm_signal.yes_probability
            if direction_new == "YES"
            else new_opp.llm_signal.no_probability
        )
        if new_opp.llm_signal
        else min(entry_new + 0.02, 0.99)
    )
    tokens_new = size_new / entry_new
    new_expected_profit = tokens_new * (win_prob_new - entry_new)

    # ── 计算最差持仓的剩余预期利润 ──
    worst_remaining = ledger.remaining_expected_profit(worst_pos, worst_price)

    # ── 摩擦成本：卖出旧仓的滑点估算 + Gas ──
    worst_size = worst_pos.get("size_usdc", 0.0)
    exit_friction = worst_size * pf.rebalance_exit_friction_pct + 0.02  # gas

    # ── 净改善评估 ──
    improvement = new_expected_profit - worst_remaining - exit_friction
    min_improvement = max(
        pf.rebalance_min_improvement_usdc,
        size_new * pf.rebalance_safety_margin_pct,
    )

    worst_roi = ledger.remaining_annualized_roi(worst_pos, worst_price)
    new_roi = engine.compute_opportunity_annualized_roi(new_opp)

    logger.info(
        f"[换仓评估]\n"
        f"  ▶ 新机会: {new_opp.market.question[:55]}\n"
        f"    预期利润={new_expected_profit:.2f} USDC  年化≈{new_roi:.0%if new_roi else 'N/A'}\n"
        f"  ◀ 最差持仓: #{worst_pos['id']} {worst_pos.get('question', '')[:50]}\n"
        f"    剩余利润={worst_remaining:.2f} USDC  年化≈{worst_roi:.0%if worst_roi else 'N/A'}\n"
        f"  摩擦={exit_friction:.2f}  净改善={improvement:.2f}（需>{min_improvement:.2f}）"
    )

    if improvement <= min_improvement:
        logger.info("[换仓] 净改善不足，维持现有持仓")
        return False

    # ── 执行换仓 ──
    logger.info(
        f"[换仓执行] 净改善={improvement:.2f} USDC 超过门槛，"
        f"卖出 #{worst_pos['id']} @ {worst_price:.4f}"
    )
    exit_result = ledger.force_close_position(worst_pos["id"], worst_price, "REBALANCE")
    if exit_result is None:
        logger.warning("[换仓] 旧仓平仓失败，放弃换仓")
        return False

    pnl_exit = exit_result.get("pnl_usdc", 0)
    log_to_db(run_id, "INFO", f"[REBALANCE-SELL] #{worst_pos['id']} P&L={pnl_exit:+.2f}")
    if _sync_client:
        _sync_client.report_position_close(exit_result, exit_type="REBALANCE")

    # ── 建立新仓 ──
    pos_new = ledger.record_position(new_opp)
    if pos_new:
        msg = (
            f"[REBALANCE] 换仓完成: "
            f"卖出 #{worst_pos['id']} P&L={pnl_exit:+.2f} → "
            f"买入 #{pos_new.id} {direction_new} ${pos_new.size_usdc:.2f} USDC"
        )
        print(f"  {msg}")
        log_to_db(run_id, "INFO", msg)
        send_alert(title="[REBALANCE] 换仓成功", message=msg, level="INFO")
        if _sync_client:
            _sync_client.report_position_open(pos_new, opp=new_opp)
        return True
    else:
        logger.warning("[换仓] 新仓建立失败（资金或边际不足），换仓回滚风险，请检查账本")
        return False


# ─────────────────────────────────────────────
# 单轮扫描（主流程）
# ─────────────────────────────────────────────

def run_one_scan(
    gamma: GammaClient,
    engine: ArbitrageEngine,
    clob: ClobClient,
    ledger=None,
) -> None:
    """
    单轮完整扫描流程：

    Step 1. 拉取活跃市场，建立 condition_id → Market 缓存字典
    Step 2. 记录市场价格历史（供 BONDING 策略检测骤降）
    Step 3. 持仓管理（释放资金后再建新仓，避免资金双占）
    Step 4. 扫描套利机会（三层 + SPREAD/NEG_RISK/TAIL）
    Step 5. 组合过滤（Hurdle Rate + 动态置信度）
    Step 6. 逐机会建仓（现金不足 → 换仓评估）
    """
    # Step 1: 拉取市场
    markets = gamma.fetch_active_markets(limit=CONFIG.scan.max_markets_per_scan)
    if not markets:
        logger.warning("未获取到任何市场数据，跳过本轮扫描")
        return

    # 建立快速查找缓存（供持仓管理和换仓评估复用，避免重复 API 调用）
    market_cache: dict[str, Market] = {m.condition_id: m for m in markets}

    # Step 2: 记录价格历史
    if ledger is not None:
        ledger.record_market_prices(markets)

    # Step 3: 持仓管理（先释放，再建仓）
    exits_this_round = 0
    if ledger is not None:
        try:
            exits_this_round = manage_open_positions(
                gamma, engine, ledger, market_cache, _current_run_id
            )
        except Exception as e:
            logger.error(f"持仓管理异常（已跳过）: {e}", exc_info=True)

    # Step 4: 扫描套利机会
    opportunities = engine.scan(markets)

    if not opportunities:
        logger.info("本轮扫描未发现符合条件的套利机会")
        if exits_this_round:
            logger.info(f"（本轮共平仓 {exits_this_round} 笔，资金已释放）")
        return

    print(f"\n[本轮扫描] 共发现 {len(opportunities)} 个套利机会（按置信度排序）")
    log_to_db(_current_run_id, "INFO", f"发现 {len(opportunities)} 个套利机会")

    # Step 5: 组合过滤（仅模拟盘）
    if ledger is not None:
        opportunities = apply_portfolio_filters(opportunities, ledger, engine)
        if not opportunities:
            logger.info("[组合过滤] 所有机会均未通过过滤，本轮跳过建仓")
            return
        print(f"[组合过滤后] {len(opportunities)} 个机会进入建仓队列")

    # Step 6: 逐机会处理
    for idx, opp in enumerate(opportunities, 1):
        print_opportunity_summary(opp, idx, len(opportunities))

        # ── 模拟盘：自动建仓逻辑 ──
        if ledger is not None:
            cash = ledger.get_cash()
            size_est = ledger.estimate_position_size(opp)

            if size_est <= 0:
                print("  [跳过] 无正向边际")
                continue

            if cash >= size_est:
                # 现金充裕，直接建仓
                pos = ledger.record_position(opp)
                if pos:
                    roi_str = f"  年化ROI≈{pos.annualized_roi:.0%}" if pos.annualized_roi else ""
                    print(
                        f"  [SIM] 建仓 #{pos.id}: {opp.recommended_side} "
                        f"${pos.size_usdc:.2f} USDC "
                        f"Kelly全={pos.kelly_full:.1%}→应用={pos.kelly_applied:.1%} "
                        f"策略={opp.strategy_name} 领域={opp.domain}"
                        f"{roi_str}"
                    )
                    if _sync_client:
                        _sync_client.report_position_open(pos, opp=opp)
                else:
                    print("  [SIM] 建仓失败（资金/边际不足）")
            else:
                # 现金不足，评估换仓
                conf_thr, tier = get_dynamic_confidence_threshold(ledger)
                print(
                    f"  [SIM] 现金不足（${cash:.0f} < 需要 ${size_est:.0f}）"
                    f"  干粉状态={tier}，尝试换仓…"
                )
                try:
                    rebalanced = evaluate_and_execute_rebalance(
                        opp, ledger, engine, gamma, market_cache, _current_run_id
                    )
                    if not rebalanced:
                        print("  [SIM] 换仓条件不满足，此机会跳过")
                except Exception as e:
                    logger.error(f"换仓评估异常: {e}", exc_info=True)

            continue  # 模拟盘不需要走下方实盘分支

        # ── 实盘模式：保留人工确认流程 ──
        if not ask_process_opportunity(opp):
            print("  [跳过]")
            continue

        size = ask_position_size()
        preview = engine.build_order_preview(opp, size_usdc=size)
        clob.place_order(preview)


# ─────────────────────────────────────────────
# 主循环
# ─────────────────────────────────────────────

def main() -> None:
    global _current_run_id, _sync_client

    _current_run_id = init_run_metadata()
    print(f"[DB] 已创建运行记录 run_id={_current_run_id}")

    print_banner()

    single_run = os.environ.get("SINGLE_RUN", "").lower() == "true"

    try:
        CONFIG.validate()
    except EnvironmentError as e:
        logger.error(f"启动失败：\n{e}")
        sys.exit(1)

    # ── PolyAlpha 云端同步客户端初始化 ──
    _sync_client = CloudSyncClient(CONFIG)

    # ── Headless 模式提示 ──
    if CONFIG.node.enable_local_ui:
        logger.info(
            "[PolyAlpha] enable_local_ui=true — 请单独运行 `python3 dashboard.py` "
            "或使用 `bash start_dashboard.sh` 启动本地 Dashboard"
        )
    else:
        logger.info(
            "[PolyAlpha] Headless 模式运行中，Dashboard 未启动 "
            "（如需本地 UI，设置 ENABLE_LOCAL_UI=true）"
        )

    gamma = GammaClient(CONFIG)
    clob = ClobClient(CONFIG)

    ledger = None
    if CONFIG.simulation.simulation_mode:
        from simulation.paper_ledger import PaperLedger
        ledger = PaperLedger(CONFIG)
        pf = CONFIG.portfolio
        logger.info(
            f"[模拟盘] 初始资金=${CONFIG.simulation.initial_capital_usdc:,.0f} USDC | "
            f"Kelly={CONFIG.simulation.kelly_fraction} | "
            f"目标持仓≤{CONFIG.simulation.target_days_to_close:.0f}天 | "
            f"账本={CONFIG.simulation.ledger_path}"
        )
        logger.info(
            f"[组合管理] "
            f"止盈=边际{pf.take_profit_edge_pct:.0%} | "
            f"止损=跌幅{pf.stop_loss_price_drop_pct:.0%}或边际反向{pf.stop_loss_edge_reversal_pct:.0%} | "
            f"Hurdle={pf.hurdle_rate_annual:.0%}/年 | "
            f"干粉≥{pf.dry_powder_min_pct:.0%}"
        )
        ledger.print_summary()

    engine = ArbitrageEngine(cfg=CONFIG, clob=clob)

    logger.info(
        f"扫描间隔: {CONFIG.scan.scan_interval_seconds}s | "
        f"每轮最大市场数: {CONFIG.scan.max_markets_per_scan} | "
        f"LLM 模型: {CONFIG.llm.model}"
        + (" | SINGLE_RUN 模式" if single_run else "")
    )

    scan_count = 0
    try:
        while True:
            scan_count += 1
            logger.info(f"===== 第 {scan_count} 轮扫描开始 =====")
            log_to_db(_current_run_id, "INFO", f"===== 第 {scan_count} 轮扫描开始 =====")

            try:
                run_one_scan(gamma, engine, clob, ledger=ledger)
            except KeyboardInterrupt:
                print("\n[退出] 检测到 Ctrl+C，程序安全退出")
                sys.exit(0)
            except Exception as e:
                logger.error(f"本轮扫描异常（已跳过）: {e}", exc_info=True)
                log_to_db(
                    _current_run_id, "ERROR",
                    f"扫描异常: {type(e).__name__}: {e}",
                )
                send_alert(
                    title="main.py 扫描异常",
                    message=f"{type(e).__name__}: {e}",
                    level="ERROR",
                )

            # 模拟盘：每轮扫描后打印组合概览
            if ledger:
                ledger.print_summary()

            logger.info(
                f"===== 第 {scan_count} 轮扫描结束 ====="
                + (f"，{CONFIG.scan.scan_interval_seconds}s 后开始下一轮" if not single_run else "")
            )
            log_to_db(_current_run_id, "INFO", f"===== 第 {scan_count} 轮扫描结束 =====")

            if single_run:
                logger.info("SINGLE_RUN 模式，退出")
                break

            try:
                time.sleep(CONFIG.scan.scan_interval_seconds)
            except KeyboardInterrupt:
                print("\n[退出] 程序安全退出")
                sys.exit(0)

    finally:
        if ledger and _current_run_id:
            try:
                open_pos = ledger.get_open_positions()
                review_text = f"本次运行共完成 {scan_count} 轮扫描"
                if open_pos:
                    review_text += f"，当前在仓 {len(open_pos)} 笔"
                # 统计本次运行的退出事件
                try:
                    from simulation.paper_ledger import PaperLedger
                    with ledger._conn() as conn:
                        exit_stats = conn.execute(
                            "SELECT exit_reason, COUNT(*) as cnt, "
                            "COALESCE(SUM(pnl_usdc),0) as total_pnl "
                            "FROM positions WHERE exit_reason IS NOT NULL "
                            "AND close_time >= datetime('now','-1 day') "
                            "GROUP BY exit_reason"
                        ).fetchall()
                    if exit_stats:
                        parts = [
                            f"{r['exit_reason']}×{r['cnt']}({r['total_pnl']:+.1f})"
                            for r in exit_stats
                        ]
                        review_text += f"，主动退出: {', '.join(parts)}"
                except Exception:
                    pass
                ledger.save_run_review(_current_run_id, review_text, "")
                log_to_db(_current_run_id, "INFO", f"复盘已保存: {review_text}")
            except Exception:
                pass

        finish_run_metadata(_current_run_id)
        print(f"[DB] 已更新运行记录 run_id={_current_run_id} 为 finished")


if __name__ == "__main__":
    main()
