"""
feishu_scan.py - 飞书触发的无交互式扫描入口

职责：
  - 被 feishu_bot.py 调用（消息触发，非后台循环）
  - 执行完整的 日清算 → 三层扫描 → 模拟建仓 流程
  - 将所有输出汇总为一段文字，返回给飞书

也可直接命令行调用：
  python3 feishu_scan.py
"""

from __future__ import annotations

import io
import logging
import os
import sys
import traceback
from contextlib import redirect_stdout
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))


def run_scan_and_report(run_settle: bool = True) -> str:
    """
    执行完整流程并返回格式化的文字报告（供飞书推送）。

    :param run_settle: 是否在扫描前先执行当日清算（推荐 True）
    :return: 多行字符串，适合发送到飞书
    """
    from config import CONFIG
    from api.polymarket_client import GammaClient, ClobClient
    from strategy.arbitrage_engine import ArbitrageEngine
    from simulation.paper_ledger import PaperLedger

    lines: list[str] = []

    def log(msg: str = "") -> None:
        lines.append(msg)

    log(f"📊 Polymarket 模拟仓报告  {date.today().isoformat()}")
    log("─" * 48)

    # ── Step 1: 日清算 ──
    if run_settle:
        log("⏳ 正在执行日清算…")
        try:
            from daily_settle import run_daily_settle
            # 捕获 run_daily_settle 的 logger 输出放入 buffer
            settle_buf = _capture_run(run_daily_settle)
            # 提取关键摘要行
            for line in settle_buf.splitlines():
                if any(k in line for k in ["本次结算", "组合状态", "7日"]):
                    log(f"  {line.strip()}")
            log("✅ 日清算完成")
        except Exception as e:
            log(f"⚠️ 日清算跳过（{type(e).__name__}: {e}）")

    # ── Step 2: 市场扫描 ──
    log("")
    log("🔍 正在扫描市场机会…")
    try:
        gamma = GammaClient(CONFIG)
        clob = ClobClient(CONFIG)
        engine = ArbitrageEngine(cfg=CONFIG, clob=clob)
        ledger = PaperLedger(CONFIG)

        markets = gamma.fetch_active_markets(limit=CONFIG.scan.max_markets_per_scan)
        log(f"   抓取市场数: {len(markets)}")

        opportunities = engine.scan(markets)
        log(f"   发现机会数: {len(opportunities)}")

    except Exception as e:
        log(f"❌ 扫描失败: {type(e).__name__}: {e}")
        log(traceback.format_exc()[-300:])
        return "\n".join(lines)

    # ── Step 3: 模拟建仓 ──
    log("")
    if not opportunities:
        log("📭 本次扫描未发现套利机会")
    else:
        log(f"🎯 共发现 {len(opportunities)} 个套利机会，开始模拟建仓：")
        new_positions = []
        skipped = 0
        for opp in opportunities:
            pos = ledger.record_position(opp)
            if pos:
                roi_str = f"  年化{pos.annualized_roi:.0%}" if pos.annualized_roi else ""
                new_positions.append(
                    f"  #{pos.id} {opp.recommended_side} ${pos.size_usdc:.2f}"
                    f" @ {pos.entry_price:.4f}"
                    f" [L{''.join(str(l) for l in opp.triggered_layers)}]"
                    f" 置信{opp.confidence_score:.0%}{roi_str}"
                    f"\n    {opp.market.question[:55]}…"
                )
            else:
                skipped += 1

        for p in new_positions:
            log(p)
        if skipped:
            log(f"  （跳过 {skipped} 个无正向边际的机会）")

    # ── Step 4: 组合概览 ──
    log("")
    log("💰 当前组合状态：")
    try:
        pv = ledger.get_portfolio_value()
        cash = ledger.get_cash()
        initial = CONFIG.simulation.initial_capital_usdc
        ret = (pv - initial) / initial * 100
        open_pos = ledger.get_open_positions()
        invested = sum(p["size_usdc"] for p in open_pos)
        weekly = ledger.get_weekly_stats()

        log(f"  总权益:  ${pv:,.2f} USDC  ({ret:+.2f}%)")
        log(f"  可用现金: ${cash:,.2f} USDC")
        log(f"  在仓资金: ${invested:,.2f} USDC  ({len(open_pos)} 笔)")
        if weekly["win_rate"] is not None:
            log(f"  7日胜率: {weekly['win_rate']*100:.1f}%  "
                f"({weekly['win_count']}胜/{weekly['loss_count']}负)  "
                f"P&L {weekly['total_pnl_usdc']:+.2f} USDC")
    except Exception as e:
        log(f"  （组合统计读取失败: {e}）")

    log("")
    log("─" * 48)
    log("✨ 任务完成。回复「polymarket帮助」查看所有命令。")

    return "\n".join(lines)


def _capture_run(func) -> str:
    """捕获函数执行期间的 logging 输出（最近 50 行）"""
    buf = io.StringIO()
    handler = logging.StreamHandler(buf)
    handler.setLevel(logging.INFO)
    root = logging.getLogger()
    root.addHandler(handler)
    try:
        func()
    finally:
        root.removeHandler(handler)
    return buf.getvalue()


# ─────────────────────────────────────────────
# 命令行直接调用入口
# ─────────────────────────────────────────────

if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="飞书触发扫描（无交互）")
    parser.add_argument("--no-settle", action="store_true", help="跳过日清算，直接扫描")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    result = run_scan_and_report(run_settle=not args.no_settle)
    print(result)
