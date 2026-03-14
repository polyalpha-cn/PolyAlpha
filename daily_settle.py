"""
daily_settle.py - 每日清算与复盘器

运行时机：每天扫描前（建议 08:00，通过 cron 调用）
功能：
  1. 读取 paper_ledger.db 中所有 OPEN 状态的虚拟仓位
  2. 调用 Gamma API 获取每个市场的最新状态
  3. 已结算市场 → 自动平仓，记录盈亏（WON / LOST / EXPIRED）
  4. 未结算市场 → mark-to-market 更新浮动盈亏
  5. 生成每日简报，写入 logs/daily_review_YYYY-MM-DD.log

运行方式：
  python daily_settle.py
  或通过 cron 自动执行（见 cron_setup.sh）
"""

from __future__ import annotations

import json
import logging
import os
import sys
from datetime import date, datetime, timezone

# 确保可以从项目根目录导入模块
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from config import CONFIG
from api.polymarket_client import GammaClient
from simulation.paper_ledger import PaperLedger
from alerts.notifier import send_alert, alert_on_error

# ─────────────────────────────────────────────
# 日志配置：同时输出到终端和滚动日志文件
# ─────────────────────────────────────────────

os.makedirs("logs", exist_ok=True)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler("logs/daily_settle.log", encoding="utf-8"),
    ],
)
logger = logging.getLogger("daily_settle")


# ─────────────────────────────────────────────
# 工具函数
# ─────────────────────────────────────────────

def fetch_market_status(gamma: GammaClient, market_id: str) -> dict | None:
    """
    获取市场最新状态。
    返回包含 active/resolved/prices 等字段的 dict，失败返回 None。
    """
    try:
        market = gamma.fetch_market_by_id(market_id)
        if not market:
            return None
        raw = market.raw
        return {
            "market": market,
            "active": market.active,
            "yes_price": market.yes_price,
            "no_price": market.no_price,
            # Gamma API 结算字段（不同版本字段名可能不同，全部尝试）
            "resolved": (
                raw.get("resolved")
                or raw.get("isResolved")
                or (not market.active and bool(raw.get("resolutionPrice") is not None))
            ),
            "resolution_price": raw.get("resolutionPrice") or raw.get("resolutionValue"),
            "winner": (raw.get("winner") or raw.get("outcome") or "").upper(),
        }
    except Exception as e:
        logger.error(f"获取市场 {market_id} 失败: {e}")
        return None


def determine_outcome(
    status: dict, direction: str
) -> tuple[str, float] | None:
    """
    从市场状态推断结算结果。

    :return: (status_str, close_price) 或 None（市场仍在交易）

    close_price 说明：
      WON  → 1.0（持有方结算为 $1）
      LOST → 0.0（持有方归零）
      EXPIRED → 最后市场价（按 MTM 估算）
    """
    # ① 已明确结算（resolution_price 为数值型）
    res_price = status.get("resolution_price")
    if status.get("resolved") and res_price is not None:
        res_price = float(res_price)
        # resolutionPrice: YES token = 1.0 → YES wins
        if direction == "YES":
            won = res_price >= 0.99
        else:
            won = res_price <= 0.01
        return ("WON" if won else "LOST"), (1.0 if won else 0.0)

    # ② winner 字段（部分 API 版本）
    winner = status.get("winner", "")
    if status.get("resolved") and winner in ("YES", "NO"):
        won = winner == direction
        return ("WON" if won else "LOST"), (1.0 if won else 0.0)

    # ③ 市场已关闭但无明确结算信息
    # Polymarket 官方结算可能比新闻滞后 1-2 天；宽限期内不强制 EXPIRED，
    # 继续等待官方结算数据，避免误以亏损价平仓
    if not status.get("active") and not status.get("resolved"):
        market_obj = status.get("market")
        if market_obj and market_obj.close_time:
            days_since_close = (
                datetime.now(timezone.utc) - market_obj.close_time
            ).total_seconds() / 86400
            grace = CONFIG.scan.settlement_grace_days
            if days_since_close < grace:
                # 尚在宽限期，跳过本次，等待官方结算
                return None
        # 超出宽限期仍无结算信息 → 按过期处理
        mtm = status["yes_price"] if direction == "YES" else status["no_price"]
        return "EXPIRED", float(mtm)

    return None  # 仍在正常交易中


# ─────────────────────────────────────────────
# 主流程
# ─────────────────────────────────────────────

@alert_on_error("daily_settle.py")
def run_daily_settle() -> None:
    today = date.today().isoformat()
    logger.info(f"========== 每日清算开始 [{today}] ==========")

    ledger = PaperLedger(CONFIG)
    gamma = GammaClient(CONFIG)

    open_positions = ledger.get_open_positions()
    if not open_positions:
        logger.info("无未平仓仓位，跳过结算流程")
    else:
        logger.info(f"未平仓仓位：{len(open_positions)} 笔，开始逐一检查…")

    settled_count = 0
    won_count = 0
    lost_count = 0
    expired_count = 0
    total_settled_pnl = 0.0

    for pos in open_positions:
        market_id = pos["market_id"]
        direction = pos["direction"]
        logger.info(f"检查 #{pos['id']} {direction} ${pos['size_usdc']:.2f}: "
                    f"{pos['question'][:55]}…")

        status = fetch_market_status(gamma, market_id)
        if not status:
            logger.warning("  → 无法获取市场数据，跳过")
            continue

        outcome = determine_outcome(status, direction)

        if outcome is None and not status.get("active") and not status.get("resolved"):
            # 市场已关闭、无结算数据、且在宽限期内
            grace = CONFIG.scan.settlement_grace_days
            logger.info(f"  → 等待官方结算（宽限期 {grace} 天内，暂不强制 EXPIRED）")

        if outcome:
            outcome_str, close_price = outcome
            results = ledger.close_position_by_market(market_id, close_price, outcome_str)
            for r in results:
                settled_count += 1
                pnl = r.get("pnl_usdc") or 0.0
                total_settled_pnl += pnl
                if outcome_str == "WON":
                    won_count += 1
                elif outcome_str == "LOST":
                    lost_count += 1
                else:
                    expired_count += 1
                logger.info(
                    f"  → [{outcome_str}] 结算价={close_price:.4f}  "
                    f"P&L: {'+'if pnl >= 0 else ''}{pnl:.2f} USDC"
                )
        else:
            # 更新 mark-to-market
            mtm_price = status["yes_price"] if direction == "YES" else status["no_price"]
            ledger.mark_to_market(pos["id"], mtm_price)
            ep = pos["entry_price"]
            fp = (mtm_price / ep - 1) * 100 if ep > 0 else 0.0
            days_held = ""
            try:
                entry_dt = datetime.fromisoformat(pos["entry_time"])
                held = (datetime.now(timezone.utc) - entry_dt).days
                days_held = f"，已持仓 {held} 天"
            except Exception:
                pass
            logger.info(
                f"  → 持仓中  当前价={mtm_price:.4f}（入场={ep:.4f}，浮动{fp:+.1f}%{days_held}）"
            )

    # ─────────────────────────────────────────
    # 生成每日简报
    # ─────────────────────────────────────────
    weekly = ledger.get_weekly_stats()
    pv = ledger.get_portfolio_value()
    initial = CONFIG.simulation.initial_capital_usdc
    total_return = (pv - initial) / initial * 100

    open_after = ledger.get_open_positions()
    open_summary = []
    for p in open_after:
        mtm = p.get("last_price") or p["entry_price"]
        fp = (mtm / p["entry_price"] - 1) * 100
        open_summary.append(
            f"    #{p['id']} {p['direction']} ${p['size_usdc']:.2f} @ {p['entry_price']:.4f} "
            f"→ {mtm:.4f} ({fp:+.1f}%)  {p['question'][:35]}…"
        )

    layer_lines = []
    for lk, ld in weekly["layer_stats"].items():
        wr = ld["wins"] / ld["count"] * 100 if ld["count"] > 0 else 0
        layer_lines.append(
            f"    {lk}: {ld['count']}笔  胜率{wr:.0f}%  P&L {ld['pnl_usdc']:+.2f} USDC"
        )

    report = "\n".join([
        "",
        "=" * 62,
        f"  每日清算简报  {today}",
        "=" * 62,
        f"  本次结算: {settled_count} 笔 "
        f"（{won_count}胜 / {lost_count}负 / {expired_count}过期）"
        f"  P&L: {total_settled_pnl:+.2f} USDC",
        "",
        f"  组合状态:",
        f"    总权益:   ${pv:,.2f} USDC  (总收益率 {total_return:+.2f}%)",
        f"    可用现金: ${ledger.get_cash():,.2f} USDC",
        f"    在仓数量: {len(open_after)} 笔",
        "",
        f"  7日统计:",
        f"    交易总数: {weekly['total_positions']}  已平仓: {weekly['closed_count']}  在仓: {weekly['open_count']}",
        (f"    胜率:     {weekly['win_rate']*100:.1f}%  "
         f"({weekly['win_count']}胜 / {weekly['loss_count']}负)"
         if weekly["win_rate"] is not None else "    胜率:     暂无数据"),
        f"    7日P&L:   {weekly['total_pnl_usdc']:+.2f} USDC",
        "",
        "  各层表现（7天）:",
        *layer_lines,
        "",
        "  当前在仓明细:",
        *(open_summary if open_summary else ["    （无在仓仓位）"]),
        "=" * 62,
    ])

    logger.info(report)

    # 写入带日期的独立简报文件（供 weekly_optimize.py 读取）
    report_path = f"logs/daily_review_{today}.log"
    with open(report_path, "w", encoding="utf-8") as f:
        f.write(report)
    logger.info(f"简报已写入 {report_path}")
    logger.info(f"========== 每日清算结束 ==========")


if __name__ == "__main__":
    run_daily_settle()
