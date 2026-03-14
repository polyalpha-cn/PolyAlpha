"""
backtest/backtest_engine.py - 策略回测引擎

基于 Polymarket Gamma API 的已结算市场进行历史回测：

1. 从 Gamma API 拉取已结算（closed=true + resolved=true）的历史市场
2. 对每个市场模拟入场：用策略判断是否触发 + 推断历史入场价
3. 根据实际结算结果（resolutionPrice）计算 P&L
4. 将结果写入 paper_ledger.db 的 backtest_runs / backtest_trades 表
5. 打印回测摘要

【价格推断说明】
Gamma API 不直接提供历史价格序列，此处用以下规则估算入场价：
- TAIL/L1    : 以结算价的 0.70-0.85 为入场价（已有趋势时的价格区间）
- BONDING    : 以结算价的 0.30-0.45 为入场价（逆势抄底的典型位置）
- SPREAD     : 直接使用 API 的 bestAsk/bestBid 近似值（若无则使用 0.50）
- 其他       : 使用 midPrice 或 0.50

这是一种"统计模拟"，适合验证策略逻辑的方向性，不适合精确 P&L 计算。

运行方式：
  python -m backtest.backtest_engine                    # 回测全策略
  python -m backtest.backtest_engine --strategy TAIL    # 只回测 TAIL
  python -m backtest.backtest_engine --limit 200        # 拉取 200 个历史市场
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone

import requests

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from config import CONFIG, AppConfig
from api.polymarket_client import Market, GammaClient
from strategy.strategies import TailStrategy, BondingStrategy, SpreadStrategy, StrategySignal
from simulation.paper_ledger import PaperLedger

logger = logging.getLogger(__name__)


# ─────────────────────────────────────────────
# 回测结果数据模型
# ─────────────────────────────────────────────

@dataclass
class BacktestTradeRecord:
    market_id: str
    market_name: str
    strategy: str
    direction: str
    entry_price: float
    close_price: float
    size_usdc: float
    pnl_usdc: float
    outcome: str    # 'WON' | 'LOST' | 'SKIPPED'


@dataclass
class BacktestResult:
    strategy_filter: str
    market_count: int
    trade_count: int
    win_count: int
    loss_count: int
    initial_capital: float
    final_capital: float
    trades: list[BacktestTradeRecord] = field(default_factory=list)

    @property
    def win_rate(self) -> float | None:
        total = self.win_count + self.loss_count
        return self.win_count / total if total > 0 else None

    @property
    def total_pnl(self) -> float:
        return self.final_capital - self.initial_capital

    @property
    def total_return_pct(self) -> float:
        return (self.total_pnl / self.initial_capital * 100) if self.initial_capital > 0 else 0.0


# ─────────────────────────────────────────────
# 历史市场抓取
# ─────────────────────────────────────────────

class HistoricalMarketFetcher:
    """
    从 Gamma API 拉取已结算市场，附带 resolutionPrice 信息。
    """

    BASE_URL = "https://gamma-api.polymarket.com"

    def __init__(self, cfg: AppConfig = CONFIG):
        self.cfg = cfg
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": "polymarket-arb-backtest/1.0"})

    def fetch(self, limit: int = 300) -> list[dict]:
        """
        拉取最近已结算市场。
        返回原始 dict 列表，包含 resolutionPrice、tokens、volume 等字段。
        """
        markets = []
        offset = 0
        page_size = 100

        logger.info(f"正在从 Gamma API 拉取已结算市场（目标 {limit} 个）…")

        while len(markets) < limit:
            try:
                resp = self.session.get(
                    f"{self.BASE_URL}/markets",
                    params={
                        "closed": "true",
                        "active": "false",
                        "limit": page_size,
                        "offset": offset,
                    },
                    timeout=15,
                )
                resp.raise_for_status()
                raw_list = resp.json()
                if isinstance(raw_list, dict):
                    raw_list = raw_list.get("markets", [])
                if not raw_list:
                    break
                markets.extend(raw_list)
                if len(raw_list) < page_size:
                    break
                offset += page_size
                time.sleep(0.3)
            except Exception as e:
                logger.error(f"拉取历史市场失败: {e}")
                break

        logger.info(f"共拉取到 {len(markets)} 个历史市场")
        return markets[:limit]

    @staticmethod
    def parse_resolved(raw: dict) -> tuple[Market | None, str | None]:
        """
        将原始 dict 解析为 (Market, winner_direction)。
        winner_direction: "YES" | "NO" | None（无法判断结算方向）
        """
        try:
            tokens = raw.get("tokens", [])
            yes_price = no_price = 0.5
            for tok in tokens:
                outcome = tok.get("outcome", "").lower()
                price = float(tok.get("price", 0.5))
                if outcome == "yes":
                    yes_price = price
                elif outcome == "no":
                    no_price = price

            close_str = raw.get("endDate") or raw.get("closeTime")
            close_time = None
            if close_str:
                try:
                    close_time = datetime.fromisoformat(close_str.replace("Z", "+00:00"))
                except ValueError:
                    pass

            market = Market(
                condition_id=raw.get("conditionId", raw.get("id", "")),
                question=raw.get("question", ""),
                description=raw.get("description", raw.get("question", "")),
                category=raw.get("category", ""),
                yes_price=yes_price,
                no_price=no_price,
                liquidity_usd=float(raw.get("liquidity", 0) or 0),
                volume_24h_usd=float(raw.get("volume24hr", 0) or 0),
                close_time=close_time,
                active=False,
                raw=raw,
            )

            # 确定结算方向
            res_price = raw.get("resolutionPrice") or raw.get("resolutionValue")
            winner = (raw.get("winner") or raw.get("outcome") or "").upper()
            if winner in ("YES", "NO"):
                winner_direction = winner
            elif res_price is not None:
                winner_direction = "YES" if float(res_price) >= 0.99 else "NO"
            else:
                winner_direction = None

            return market, winner_direction
        except Exception as e:
            logger.debug(f"解析历史市场失败: {e}")
            return None, None


# ─────────────────────────────────────────────
# 入场价推断
# ─────────────────────────────────────────────

def _infer_entry_price(strategy: str, direction: str, market: Market) -> float:
    """
    推断历史入场价（由于 Gamma API 无历史价格序列，此处使用统计规则）。

    规则说明：
    - TAIL/L1  : 市场确立趋势时通常在 0.65-0.80，取中值 0.72
    - BONDING  : 逆势区间 0.20-0.45，取中值 0.33
    - SPREAD   : 使用 API 提供的当前价格（近似入场价）
    - L2       : LLM 发现的背离，通常低于公允价，取 0.60
    - 其他     : 使用当前 API 价格
    """
    price = market.yes_price if direction == "YES" else market.no_price

    if "TAIL" in strategy or "L1" in strategy:
        # TAIL 入场时价格应已在趋势线以上
        return max(price, 0.65)
    elif "BONDING" in strategy:
        # BONDING 在逆势区入场
        return min(price, 0.40)
    elif "L2" in strategy:
        return max(price, 0.55)
    else:
        return price


# ─────────────────────────────────────────────
# 回测引擎
# ─────────────────────────────────────────────

class BacktestEngine:
    """
    策略回测引擎。

    使用方式：
        engine = BacktestEngine(cfg=CONFIG)
        result = engine.run(strategy_filter="TAIL", limit=200)
        engine.print_report(result)
        engine.save_to_db(result)  # 写入 backtest_runs / backtest_trades
    """

    def __init__(self, cfg: AppConfig = CONFIG, ledger: PaperLedger | None = None):
        self.cfg = cfg
        self.ledger = ledger or PaperLedger(cfg)
        self.fetcher = HistoricalMarketFetcher(cfg)
        self.tail = TailStrategy(cfg)
        self.bonding = BondingStrategy(cfg)
        self.spread = SpreadStrategy(cfg)

    def run(
        self,
        strategy_filter: str | None = None,
        limit: int = 300,
        initial_capital: float = 10_000.0,
        position_size_usdc: float = 50.0,
    ) -> BacktestResult:
        """
        执行回测。

        :param strategy_filter: 只回测指定策略（None=全部）。
                                可选值："TAIL"、"BONDING"、"SPREAD"
        :param limit:           拉取历史市场数量上限
        :param initial_capital: 初始虚拟资金（USDC）
        :param position_size_usdc: 每笔仓位大小（USDC）
        :return:                BacktestResult
        """
        raw_markets = self.fetcher.fetch(limit=limit)
        result = BacktestResult(
            strategy_filter=strategy_filter or "ALL",
            market_count=len(raw_markets),
            trade_count=0,
            win_count=0,
            loss_count=0,
            initial_capital=initial_capital,
            final_capital=initial_capital,
        )

        logger.info(
            f"开始回测：{len(raw_markets)} 个历史市场 | "
            f"策略={strategy_filter or '全部'} | "
            f"初始资金=${initial_capital:,.0f}"
        )

        for raw in raw_markets:
            market, winner_direction = self.fetcher.parse_resolved(raw)
            if not market or not winner_direction:
                continue  # 无法判断结算方向，跳过

            # 对每个市场尝试触发对应策略
            signals = self._evaluate_strategies(market, strategy_filter)
            if not signals:
                continue

            # 取置信度最高的信号
            signals.sort(key=lambda s: s.confidence, reverse=True)
            sig = signals[0]

            # BOTH 方向（SPREAD 正向套利）：分别计算 YES 和 NO 两笔
            if sig.direction == "BOTH":
                half_size = position_size_usdc / 2
                for d in ("YES", "NO"):
                    ep = _infer_entry_price(sig.strategy, d, market)
                    self._record_trade(result, market, sig.strategy, d, ep, winner_direction,
                                       half_size)
            else:
                ep = _infer_entry_price(sig.strategy, sig.direction, market)
                self._record_trade(result, market, sig.strategy, sig.direction, ep,
                                   winner_direction, position_size_usdc)

        logger.info(
            f"回测完成：{result.trade_count} 笔交易  "
            f"胜率={result.win_rate:.1%}  "
            f"总P&L=${result.total_pnl:+.2f}  "
            f"总收益={result.total_return_pct:+.2f}%"
            if result.win_rate is not None else
            f"回测完成：{result.trade_count} 笔交易（无已结算样本）"
        )
        return result

    def _evaluate_strategies(
        self,
        market: Market,
        strategy_filter: str | None,
    ) -> list[StrategySignal]:
        """对单个市场评估所有（或指定）策略，返回触发的信号列表"""
        signals: list[StrategySignal] = []
        run_all = strategy_filter is None

        if run_all or strategy_filter == "TAIL":
            sig = self.tail.evaluate(market)
            if sig:
                signals.append(sig)

        if run_all or strategy_filter == "BONDING":
            sig = self.bonding.evaluate(market, price_history=None)  # 无历史数据
            if sig:
                signals.append(sig)

        if run_all or strategy_filter == "SPREAD":
            sig = self.spread.evaluate(market)
            if sig:
                signals.append(sig)

        return signals

    @staticmethod
    def _record_trade(
        result: BacktestResult,
        market: Market,
        strategy: str,
        direction: str,
        entry_price: float,
        winner_direction: str,
        size_usdc: float,
    ) -> None:
        """计算单笔交易 P&L 并追加到 result"""
        if entry_price <= 0:
            return

        won = direction == winner_direction
        if won:
            pnl_usdc = (size_usdc / entry_price) - size_usdc
            outcome = "WON"
        else:
            pnl_usdc = -size_usdc
            outcome = "LOST"

        result.trade_count += 1
        result.final_capital += pnl_usdc
        if won:
            result.win_count += 1
        else:
            result.loss_count += 1

        result.trades.append(BacktestTradeRecord(
            market_id=market.condition_id,
            market_name=market.question[:200],
            strategy=strategy,
            direction=direction,
            entry_price=round(entry_price, 4),
            close_price=1.0 if won else 0.0,
            size_usdc=size_usdc,
            pnl_usdc=round(pnl_usdc, 4),
            outcome=outcome,
        ))

    def save_to_db(self, result: BacktestResult) -> int:
        """
        将回测结果写入 paper_ledger.db 的 backtest_runs / backtest_trades 表。
        返回 run_id。
        """
        from contextlib import contextmanager
        import sqlite3

        db_path = self.cfg.simulation.ledger_path
        now_iso = datetime.now(timezone.utc).isoformat()

        with sqlite3.connect(db_path) as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.execute(
                """INSERT INTO backtest_runs
                   (run_time, strategy, market_count, trade_count, win_count,
                    win_rate, total_pnl_usdc, initial_capital, final_capital, notes)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (
                    now_iso,
                    result.strategy_filter,
                    result.market_count,
                    result.trade_count,
                    result.win_count,
                    result.win_rate,
                    round(result.total_pnl, 4),
                    result.initial_capital,
                    round(result.final_capital, 4),
                    f"回测策略={result.strategy_filter}，样本={result.market_count}",
                ),
            )
            run_id = cursor.lastrowid

            conn.executemany(
                """INSERT INTO backtest_trades
                   (run_id, market_id, market_name, strategy, direction,
                    entry_price, close_price, size_usdc, pnl_usdc, outcome)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""",
                [
                    (
                        run_id, t.market_id, t.market_name, t.strategy, t.direction,
                        t.entry_price, t.close_price, t.size_usdc, t.pnl_usdc, t.outcome,
                    )
                    for t in result.trades
                ],
            )
            conn.commit()

        logger.info(f"回测结果已保存至数据库，run_id={run_id}")
        return run_id

    def print_report(self, result: BacktestResult) -> None:
        """打印回测结果摘要"""
        wr = result.win_rate
        wr_str = f"{wr:.1%}" if wr is not None else "N/A"

        print("\n" + "=" * 64)
        print(f"  [回测报告]  策略={result.strategy_filter}")
        print("=" * 64)
        print(f"  历史市场数 : {result.market_count}")
        print(f"  模拟交易数 : {result.trade_count}")
        print(f"  胜 / 负   : {result.win_count} / {result.loss_count}")
        print(f"  胜率       : {wr_str}")
        print(f"  初始资金   : ${result.initial_capital:,.2f} USDC")
        print(f"  最终资金   : ${result.final_capital:,.2f} USDC")
        print(f"  总 P&L     : ${result.total_pnl:+,.2f} USDC  ({result.total_return_pct:+.2f}%)")

        # 按策略分组统计
        by_strategy: dict[str, dict] = {}
        for t in result.trades:
            s = t.strategy
            if s not in by_strategy:
                by_strategy[s] = {"count": 0, "wins": 0, "pnl": 0.0}
            by_strategy[s]["count"] += 1
            by_strategy[s]["pnl"] += t.pnl_usdc
            if t.outcome == "WON":
                by_strategy[s]["wins"] += 1

        if by_strategy:
            print("\n  分策略统计：")
            for s, d in by_strategy.items():
                swr = d["wins"] / d["count"] if d["count"] > 0 else 0
                print(
                    f"    {s:<15} {d['count']:>4}笔  "
                    f"胜率={swr:.1%}  P&L={d['pnl']:>+8.2f} USDC"
                )

        print("=" * 64)
        print(
            "  注：入场价格为统计估算值，存在历史偏差。"
            "此报告用于验证策略方向性，不适合精确 P&L 计算。"
        )
        print("=" * 64)


# ─────────────────────────────────────────────
# CLI 入口
# ─────────────────────────────────────────────

def _setup_logging() -> None:
    os.makedirs("logs", exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=[
            logging.StreamHandler(sys.stdout),
            logging.FileHandler("logs/backtest.log", encoding="utf-8"),
        ],
    )


if __name__ == "__main__":
    _setup_logging()

    parser = argparse.ArgumentParser(description="Polymarket 策略回测")
    parser.add_argument("--strategy", choices=["TAIL", "BONDING", "SPREAD"],
                        default=None, help="只回测指定策略（默认全部）")
    parser.add_argument("--limit", type=int, default=300,
                        help="拉取历史市场数量上限（默认 300）")
    parser.add_argument("--capital", type=float, default=10_000.0,
                        help="初始虚拟资金 USDC（默认 10000）")
    parser.add_argument("--position-size", type=float, default=50.0,
                        help="每笔仓位大小 USDC（默认 50）")
    parser.add_argument("--save", action="store_true",
                        help="将结果保存到数据库")
    args = parser.parse_args()

    engine = BacktestEngine(cfg=CONFIG)
    result = engine.run(
        strategy_filter=args.strategy,
        limit=args.limit,
        initial_capital=args.capital,
        position_size_usdc=args.position_size,
    )
    engine.print_report(result)

    if args.save:
        run_id = engine.save_to_db(result)
        print(f"\n[完成] 回测结果已保存至数据库，run_id={run_id}")
