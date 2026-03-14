"""
dashboard.py - Polymarket 套利可视化仪表盘

运行:
  python3 dashboard.py           # http://localhost:8050
  PORT=9000 python3 dashboard.py # 自定义端口

远程访问:
  bash start_dashboard.sh        # 同时启动 Flask + Cloudflare Tunnel
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import sys
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from glob import glob
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from config import CONFIG

from flask import Flask, jsonify, render_template, request

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("dashboard")

app = Flask(__name__)

# CORS：支持线上域名和本地开发
ALLOWED_ORIGINS = {
    "https://polymarketarbitrage.xyz",
    "http://polymarketarbitrage.xyz",
    "http://localhost",
    "http://localhost:8050",
    "http://127.0.0.1:8050",
}

@app.after_request
def add_cors(response):
    origin = request.headers.get("Origin", "")
    if origin in ALLOWED_ORIGINS or not origin:
        response.headers["Access-Control-Allow-Origin"] = origin or "*"
        response.headers["Access-Control-Allow-Methods"] = "GET, POST, DELETE, PATCH, OPTIONS"
        response.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization"
        response.headers["Access-Control-Allow-Credentials"] = "true"
    return response

@app.route("/api/<path:path>", methods=["OPTIONS"])
def options_preflight(path):
    return "", 204

DB_PATH      = CONFIG.simulation.ledger_path
NOTES_PATH   = os.path.join(os.path.dirname(__file__), "strategy_notes.md")
LABELS_PATH  = os.path.join(os.path.dirname(__file__), "hallucination_labels.json")
LOGS_DIR     = CONFIG.simulation.logs_dir
INITIAL_CAP  = CONFIG.simulation.initial_capital_usdc

# ─────────────────────────────────────────────
# 数据库工具
# ─────────────────────────────────────────────

@contextmanager
def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
    finally:
        conn.close()


def db_query(sql: str, params=()) -> list[dict]:
    if not os.path.exists(DB_PATH):
        return []
    with get_db() as conn:
        rows = conn.execute(sql, params).fetchall()
    return [dict(r) for r in rows]


# ─────────────────────────────────────────────
# 持久化文件工具
# ─────────────────────────────────────────────

def load_labels() -> list[dict]:
    if not os.path.exists(LABELS_PATH):
        return []
    with open(LABELS_PATH, encoding="utf-8") as f:
        return json.load(f)


def save_labels(labels: list[dict]) -> None:
    with open(LABELS_PATH, "w", encoding="utf-8") as f:
        json.dump(labels, f, ensure_ascii=False, indent=2)


def load_notes() -> str:
    if not os.path.exists(NOTES_PATH):
        return "# 策略优化建议\n\n在此记录观察与改进想法…\n"
    with open(NOTES_PATH, encoding="utf-8") as f:
        return f.read()


# ─────────────────────────────────────────────
# API — 总览
# ─────────────────────────────────────────────

@app.route("/api/overview")
def api_overview():
    rows = db_query(
        "SELECT COALESCE(SUM(CASE WHEN status='OPEN' THEN size_usdc END),0) AS invested,"
        "       COALESCE(SUM(CASE WHEN status IN('WON','LOST','EXPIRED') THEN pnl_usdc END),0) AS realized,"
        "       COUNT(CASE WHEN status='OPEN' THEN 1 END) AS open_count,"
        "       COUNT(CASE WHEN status='WON'  THEN 1 END) AS wins,"
        "       COUNT(CASE WHEN status='LOST' THEN 1 END) AS losses,"
        "       COUNT(CASE WHEN is_stale=1 THEN 1 END) AS stale_count,"
        "       COALESCE(SUM(CASE WHEN status IN('WON','LOST','EXPIRED') THEN gas_fee_usdc END),0) AS total_gas,"
        "       COALESCE(SUM(CASE WHEN status IN('WON','LOST','EXPIRED') THEN size_usdc*slippage_pct END),0) AS total_slippage_cost,"
        # v3：主动退出统计
        "       COUNT(CASE WHEN exit_reason='TAKE_PROFIT' THEN 1 END) AS take_profit_count,"
        "       COUNT(CASE WHEN exit_reason='STOP_LOSS'   THEN 1 END) AS stop_loss_count,"
        "       COUNT(CASE WHEN exit_reason='REBALANCE'   THEN 1 END) AS rebalance_count,"
        "       COALESCE(SUM(CASE WHEN exit_reason='TAKE_PROFIT' THEN pnl_usdc END),0) AS take_profit_pnl,"
        "       COALESCE(SUM(CASE WHEN exit_reason='STOP_LOSS'   THEN pnl_usdc END),0) AS stop_loss_pnl"
        " FROM positions"
    )
    r = rows[0] if rows else {}
    invested  = float(r.get("invested", 0))
    realized  = float(r.get("realized", 0))
    equity    = INITIAL_CAP + realized
    cash      = equity - invested
    roi_pct   = (realized / INITIAL_CAP * 100) if INITIAL_CAP else 0
    util_pct  = (invested / equity * 100) if equity else 0
    cash_pct  = (cash / equity * 100) if equity else 100
    closed    = int(r.get("wins", 0)) + int(r.get("losses", 0))
    win_rate  = (r.get("wins", 0) / closed * 100) if closed else None

    # 干粉状态
    from config import CONFIG as _cfg
    pf = _cfg.portfolio
    if cash_pct / 100 >= 0.40:
        dry_powder_status = "充裕"
        conf_threshold = pf.confidence_threshold_normal
    elif cash_pct / 100 >= pf.dry_powder_min_pct:
        dry_powder_status = "适中"
        t = (0.40 - cash_pct / 100) / (0.40 - pf.dry_powder_min_pct)
        conf_threshold = pf.confidence_threshold_normal + t * (
            pf.confidence_threshold_tight - pf.confidence_threshold_normal
        )
    else:
        dry_powder_status = "紧张"
        conf_threshold = pf.confidence_threshold_tight

    return jsonify({
        "equity": round(equity, 2),
        "cash": round(cash, 2),
        "invested": round(invested, 2),
        "roi_pct": round(roi_pct, 2),
        "util_pct": round(util_pct, 1),
        "cash_pct": round(cash_pct, 1),
        "open_count": r.get("open_count", 0),
        "win_rate": round(win_rate, 1) if win_rate is not None else None,
        "initial_capital": INITIAL_CAP,
        "stale_count": int(r.get("stale_count", 0)),
        "total_gas_usdc": round(float(r.get("total_gas", 0)), 2),
        "total_slippage_cost_usdc": round(float(r.get("total_slippage_cost", 0)), 2),
        # v3：主动退出统计
        "take_profit_count": int(r.get("take_profit_count", 0)),
        "stop_loss_count": int(r.get("stop_loss_count", 0)),
        "rebalance_count": int(r.get("rebalance_count", 0)),
        "take_profit_pnl": round(float(r.get("take_profit_pnl", 0)), 2),
        "stop_loss_pnl": round(float(r.get("stop_loss_pnl", 0)), 2),
        # v3：干粉 & 置信度门槛状态
        "dry_powder_status": dry_powder_status,
        "confidence_threshold_current": round(conf_threshold * 100, 1),
        "hurdle_rate_annual": round(pf.hurdle_rate_annual * 100, 0),
        "long_duration_days": pf.long_duration_days,
    })


@app.route("/api/equity_curve")
def api_equity_curve():
    rows = db_query(
        "SELECT snapshot_time, total_equity, cash_usdc, invested_usdc, win_rate"
        " FROM snapshots ORDER BY snapshot_time ASC"
    )
    return jsonify([{
        "t": r["snapshot_time"][:19].replace("T", " "),
        "equity": round(r["total_equity"], 2),
        "cash": round(r["cash_usdc"], 2),
        "invested": round(r["invested_usdc"], 2),
    } for r in rows])


@app.route("/api/daily_pnl")
def api_daily_pnl():
    rows = db_query(
        "SELECT date(close_time) AS day,"
        "       SUM(CASE WHEN status='WON'  THEN pnl_usdc ELSE 0 END) AS won_pnl,"
        "       SUM(CASE WHEN status='LOST' THEN pnl_usdc ELSE 0 END) AS lost_pnl,"
        "       SUM(pnl_usdc) AS total_pnl,"
        "       COUNT(*) AS trades"
        " FROM positions WHERE status IN('WON','LOST','EXPIRED')"
        " AND close_time >= datetime('now','-60 days')"
        " GROUP BY day ORDER BY day ASC"
    )
    return jsonify([{
        "day": r["day"],
        "total_pnl": round(r["total_pnl"] or 0, 2),
        "won_pnl": round(r["won_pnl"] or 0, 2),
        "lost_pnl": round(r["lost_pnl"] or 0, 2),
        "trades": r["trades"],
    } for r in rows])


# ─────────────────────────────────────────────
# API — 持仓
# ─────────────────────────────────────────────

@app.route("/api/positions/open")
def api_positions_open():
    rows = db_query(
        "SELECT id, market_id, question, direction, entry_price, size_usdc,"
        "       win_probability, confidence_score, triggered_layers, rationale,"
        "       reasoning, domain, strategy, is_hallucination,"
        "       days_to_close, annualized_roi, entry_time, expected_close_time,"
        "       last_price, last_price_updated,"
        "       effective_entry_price, slippage_pct, gas_fee_usdc, is_stale"
        " FROM positions WHERE status='OPEN' ORDER BY entry_time DESC"
    )
    result = []
    now = datetime.now(timezone.utc)
    for r in rows:
        ep = r["entry_price"] or 0
        lp = r["last_price"]
        mtm_pct = round((lp / ep - 1) * 100, 1) if (lp and ep) else None
        try:
            layers = json.loads(r["triggered_layers"] or "[]")
        except Exception:
            layers = []
        # 计算距结算剩余小时数
        hours_left = None
        exp_close = r.get("expected_close_time")
        if exp_close:
            try:
                ct = datetime.fromisoformat(exp_close.replace("Z", "+00:00"))
                hours_left = round((ct - now).total_seconds() / 3600, 1)
            except Exception:
                pass
        eff_ep = r.get("effective_entry_price") or r.get("entry_price") or 0
        slip = r.get("slippage_pct") or 0
        gas = r.get("gas_fee_usdc") or 0
        result.append({
            **{k: r[k] for k in r.keys() if k not in ("triggered_layers",)},
            "triggered_layers": layers,
            "mtm_pct": mtm_pct,
            "rationale": r["rationale"] or "",
            "reasoning": r["reasoning"] or r["rationale"] or "",
            "domain": r["domain"] or "Tech",
            "strategy": r["strategy"] or "UNKNOWN",
            "is_hallucination": bool(r["is_hallucination"]),
            "hours_left": hours_left,
            "effective_entry_price": round(eff_ep, 4) if eff_ep else None,
            "slippage_pct": round(slip * 100, 2) if slip else 0,
            "gas_fee_usdc": round(gas, 3),
            "is_stale": bool(r.get("is_stale", 0)),
        })
    return jsonify(result)


# ─────────────────────────────────────────────
# API — 历史
# ─────────────────────────────────────────────

@app.route("/api/positions/history")
def api_positions_history():
    date_str = request.args.get("date", "")  # YYYY-MM-DD
    if date_str:
        rows = db_query(
            "SELECT * FROM positions WHERE date(entry_time)=? ORDER BY entry_time DESC",
            (date_str,)
        )
    else:
        rows = db_query(
            "SELECT * FROM positions ORDER BY entry_time DESC LIMIT 200"
        )
    result = []
    for r in rows:
        try:
            layers = json.loads(r.get("triggered_layers") or "[]")
        except Exception:
            layers = []
        result.append({**r, "triggered_layers": layers})
    return jsonify(result)


@app.route("/api/history_dates")
def api_history_dates():
    rows = db_query(
        "SELECT DISTINCT date(entry_time) AS d FROM positions ORDER BY d DESC LIMIT 90"
    )
    return jsonify([r["d"] for r in rows if r["d"]])


# ─────────────────────────────────────────────
# API — 每日复盘
# ─────────────────────────────────────────────

@app.route("/api/daily_review")
def api_daily_review():
    date_str = request.args.get("date", datetime.now().strftime("%Y-%m-%d"))
    path = os.path.join(LOGS_DIR, f"daily_review_{date_str}.log")
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            content = f.read()
    else:
        # 如果没有日志文件，查询当天的建仓记录
        try:
            with get_db() as conn:
                rows = conn.execute(
                    """SELECT id, question, direction, entry_price, size_usdc, 
                              confidence_score, domain, entry_time
                       FROM positions 
                       WHERE date(entry_time) = ? 
                       ORDER BY entry_time DESC""",
                    (date_str,)
                ).fetchall()
            if rows:
                positions = [dict(r) for r in rows]
                total = len(positions)
                # 按领域统计
                domains = {}
                conf_sum = 0
                conf_count = 0
                for p in positions:
                    d = p.get('domain') or '未知'
                    domains[d] = domains.get(d, 0) + 1
                    if p.get('confidence_score'):
                        conf_sum += p['confidence_score']
                        conf_count += 1
                avg_conf = (conf_sum / conf_count * 100) if conf_count else 0
                top_domain = max(domains.items(), key=lambda x: x[1])[0] if domains else '未知'
                
                content = f"📊 今日新建仓 {total} 笔\n"
                content += f"🏷️ 主要领域: {top_domain}\n"
                content += f"🎯 AI 平均置信度: {avg_conf:.1f}%\n\n"
                content += "📋 建仓明细:\n"
                for p in positions:
                    content += f"  • #{p['id']} {p['direction']} ${p['size_usdc']:.2f} @ {p['entry_price']:.4f} | {p.get('domain', '未知')}\n"
            else:
                content = f"（{date_str} 暂无复盘记录）"
        except Exception as e:
            logger.warning(f"查询每日复盘失败: {e}")
            content = f"（{date_str} 暂无复盘记录）"
    return jsonify({"date": date_str, "content": content})


@app.route("/api/review_dates")
def api_review_dates():
    files = sorted(glob(os.path.join(LOGS_DIR, "daily_review_*.log")), reverse=True)
    dates = []
    for f in files:
        name = os.path.basename(f)
        d = name.replace("daily_review_", "").replace(".log", "")
        dates.append(d)
    # 额外添加有持仓记录的日期
    try:
        with get_db() as conn:
            rows = conn.execute(
                "SELECT DISTINCT date(entry_time) AS d FROM positions ORDER BY d DESC LIMIT 60"
            ).fetchall()
        for r in rows:
            d = r["d"]
            if d and d not in dates:
                dates.append(d)
    except Exception as e:
        logger.warning(f"查询持仓日期失败: {e}")
    # 去重并返回
    dates = list(dict.fromkeys(dates))
    return jsonify(dates[:60])


# ─────────────────────────────────────────────
# API — 运行状态与日志（实时监控）
# ─────────────────────────────────────────────

RUN_DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "polymarket.db")

@app.route("/api/status")
def api_status():
    """查询当前运行状态"""
    if not os.path.exists(RUN_DB_PATH):
        return jsonify({"status": "idle", "start_time": None, "end_time": None, "scan_count": 0})
    try:
        conn = sqlite3.connect(RUN_DB_PATH)
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        try:
            cursor.execute(
                "SELECT id, start_time, end_time, status, scan_count FROM run_metadata ORDER BY id DESC LIMIT 1"
            )
            row = cursor.fetchone()
            if row:
                result = {
                    "status": row["status"],
                    "start_time": row["start_time"],
                    "end_time": row["end_time"],
                    "scan_count": row["scan_count"] or 0,
                }
            else:
                result = {"status": "idle", "start_time": None, "end_time": None, "scan_count": 0}
        finally:
            cursor.close()
            conn.close()
        return jsonify(result)
    except Exception as e:
        logger.warning(f"查询运行状态失败: {e}")
        return jsonify({"status": "error", "error": str(e)})

@app.route("/api/logs")
def api_logs():
    """查询最近 50 条日志"""
    if not os.path.exists(RUN_DB_PATH):
        return jsonify([])
    try:
        conn = sqlite3.connect(RUN_DB_PATH)
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        try:
            cursor.execute(
                "SELECT id, run_id, log_time, level, message FROM run_logs ORDER BY id DESC LIMIT 50"
            )
            rows = cursor.fetchall()
            logs = [dict(r) for r in rows]
            logs.reverse()
        finally:
            cursor.close()
            conn.close()
        return jsonify(logs)
    except Exception as e:
        logger.warning(f"查询日志失败: {e}")
        return jsonify([])


@app.route("/api/latest_review")
def api_latest_review():
    """查询最新一条每日复盘"""
    if not os.path.exists(DB_PATH):
        return jsonify({"review_text": "", "strategy_analysis": "", "date": ""})
    try:
        conn = sqlite3.connect(DB_PATH)
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        try:
            cursor.execute(
                "SELECT id, date, review_text, strategy_analysis, created_at "
                "FROM daily_reviews ORDER BY id DESC LIMIT 1"
            )
            row = cursor.fetchone()
            if row:
                result = {
                    "id": row["id"],
                    "date": row["date"],
                    "review_text": row["review_text"] or "",
                    "strategy_analysis": row["strategy_analysis"] or "",
                    "created_at": row["created_at"],
                }
            else:
                result = {"review_text": "", "strategy_analysis": "", "date": ""}
        finally:
            cursor.close()
            conn.close()
        return jsonify(result)
    except Exception as e:
        logger.warning(f"查询复盘失败: {e}")
        return jsonify({"review_text": "", "strategy_analysis": "", "date": "", "error": str(e)})


# ─────────────────────────────────────────────
# API — 三层分析统计
# ─────────────────────────────────────────────

@app.route("/api/layer_stats")
def api_layer_stats():
    rows = db_query(
        "SELECT triggered_layers, status, pnl_usdc, confidence_score, size_usdc"
        " FROM positions WHERE status IN('WON','LOST','EXPIRED')"
    )
    stats: dict[str, dict] = {}
    for r in rows:
        try:
            layers = json.loads(r.get("triggered_layers") or "[]")
            key = "+".join(f"L{l}" for l in sorted(layers)) if layers else "未知"
        except Exception:
            key = "未知"
        if key not in stats:
            stats[key] = {"key": key, "count": 0, "wins": 0, "losses": 0,
                          "total_pnl": 0.0, "total_invested": 0.0,
                          "confidence_sum": 0.0}
        s = stats[key]
        s["count"] += 1
        s["total_pnl"] += r["pnl_usdc"] or 0
        s["total_invested"] += r["size_usdc"] or 0
        s["confidence_sum"] += r["confidence_score"] or 0
        if r["status"] == "WON":
            s["wins"] += 1
        else:
            s["losses"] += 1

    result = []
    for key, s in stats.items():
        win_rate = s["wins"] / s["count"] if s["count"] else 0
        avg_conf = s["confidence_sum"] / s["count"] if s["count"] else 0
        roi_pct = (s["total_pnl"] / s["total_invested"] * 100) if s["total_invested"] else 0
        # 综合评分 = 胜率×40 + 平均置信度×30 + ROI贡献×30（归一化到100分）
        score = min(100, round(win_rate * 40 + avg_conf * 30 + min(roi_pct / 50, 1) * 30, 1))
        result.append({
            "key": key,
            "count": s["count"],
            "wins": s["wins"],
            "losses": s["losses"],
            "win_rate": round(win_rate * 100, 1),
            "total_pnl": round(s["total_pnl"], 2),
            "roi_pct": round(roi_pct, 1),
            "avg_confidence": round(avg_conf * 100, 1),
            "score": score,
        })

    result.sort(key=lambda x: x["score"], reverse=True)
    return jsonify(result)


# ─────────────────────────────────────────────
# API — 策略笔记
# ─────────────────────────────────────────────

@app.route("/api/strategy_notes", methods=["GET", "POST"])
def api_strategy_notes():
    if request.method == "POST":
        data = request.get_json(force=True)
        content = data.get("content", "")
        with open(NOTES_PATH, "w", encoding="utf-8") as f:
            f.write(content)
        return jsonify({"ok": True})
    return jsonify({"content": load_notes()})


# ─────────────────────────────────────────────
# API — 幻觉标注（Human-in-the-Loop）
# ─────────────────────────────────────────────

@app.route("/api/positions/<int:pos_id>/hallucination", methods=["POST", "DELETE"])
def api_toggle_hallucination(pos_id: int):
    """POST: 标记为幻觉  DELETE: 取消标记"""
    is_hall = 1 if request.method == "POST" else 0
    if not os.path.exists(DB_PATH):
        return jsonify({"ok": False, "error": "DB not found"}), 404
    with get_db() as conn:
        conn.execute(
            "UPDATE positions SET is_hallucination=? WHERE id=?",
            (is_hall, pos_id),
        )
        conn.commit()
    logger.info(f"[幻觉标注] position #{pos_id} is_hallucination={is_hall}")
    return jsonify({"ok": True, "position_id": pos_id, "is_hallucination": bool(is_hall)})


@app.route("/api/strategy_stats")
def api_strategy_stats():
    rows = db_query(
        "SELECT domain, strategy,"
        "       COUNT(*) AS cnt,"
        "       SUM(CASE WHEN status='WON' THEN 1 ELSE 0 END) AS wins,"
        "       SUM(CASE WHEN status='LOST' THEN 1 ELSE 0 END) AS losses,"
        "       COALESCE(SUM(pnl_usdc),0) AS total_pnl"
        " FROM positions WHERE status IN ('WON','LOST','EXPIRED')"
        " GROUP BY domain, strategy ORDER BY domain"
    )
    return jsonify([dict(r) for r in rows])


@app.route("/api/flags", methods=["GET"])
def api_flags_list():
    return jsonify(load_labels())


@app.route("/api/flags", methods=["POST"])
def api_flags_create():
    data = request.get_json(force=True)
    labels = load_labels()
    label = {
        "id": str(uuid.uuid4())[:8],
        "position_id": data.get("position_id"),
        "market_question": data.get("market_question", ""),
        "direction": data.get("direction", ""),
        "confidence_score": data.get("confidence_score"),
        "rationale_excerpt": data.get("rationale_excerpt", "")[:500],
        "user_comment": data.get("user_comment", ""),
        "flagged_at": datetime.now(timezone.utc).isoformat(),
        "status": "active",
    }
    labels.insert(0, label)
    save_labels(labels)
    logger.info(f"幻觉标注已保存: #{label['id']} — {label['market_question'][:50]}")
    return jsonify({"ok": True, "id": label["id"]})


@app.route("/api/flags/<label_id>", methods=["DELETE"])
def api_flags_delete(label_id: str):
    labels = load_labels()
    labels = [l for l in labels if l["id"] != label_id]
    save_labels(labels)
    return jsonify({"ok": True})


# ─────────────────────────────────────────────
# API — 负风险 & 尾部定价错误（高级套利机会）
# ─────────────────────────────────────────────

@app.route("/api/portfolio_actions")
def api_portfolio_actions():
    """
    v3 新增：返回所有主动退出记录（止盈/止损/换仓）。
    供仪表盘展示组合管理活动历史，评估退出策略质量。
    """
    rows = db_query(
        "SELECT id, market_id, question, direction,"
        "       entry_price, effective_entry_price, close_price, size_usdc,"
        "       pnl_usdc, pnl_pct, confidence_score, strategy, domain,"
        "       exit_reason, entry_time, close_time, status,"
        "       win_probability, days_to_close, annualized_roi"
        " FROM positions"
        " WHERE exit_reason IN ('TAKE_PROFIT','STOP_LOSS','REBALANCE')"
        " ORDER BY close_time DESC LIMIT 200"
    )
    result = []
    for r in rows:
        entry = r.get("effective_entry_price") or r.get("entry_price") or 0
        close = r.get("close_price") or 0
        price_change_pct = round((close / entry - 1) * 100, 2) if entry > 0 else None
        result.append({
            **r,
            "price_change_pct": price_change_pct,
            "pnl_pct": round((r.get("pnl_pct") or 0) * 100, 2),
        })
    return jsonify(result)


@app.route("/api/portfolio/metrics")
def api_portfolio_metrics():
    """
    v3 新增：实时组合管理健康指标。
    前端可据此展示当前干粉状态、置信度门槛、Hurdle Rate 等运营参数。
    """
    from config import CONFIG as _cfg

    rows = db_query(
        "SELECT COALESCE(SUM(CASE WHEN status='OPEN' THEN size_usdc END),0) AS invested,"
        "       COALESCE(SUM(CASE WHEN status IN('WON','LOST','EXPIRED') THEN pnl_usdc END),0) AS realized"
        " FROM positions"
    )
    r = rows[0] if rows else {}
    invested = float(r.get("invested", 0))
    realized = float(r.get("realized", 0))
    equity = INITIAL_CAP + realized
    cash = equity - invested
    cash_pct = cash / equity if equity > 0 else 1.0

    pf = _cfg.portfolio
    if cash_pct >= 0.40:
        dry_powder_status, tier_num = "充裕", 1
        conf_threshold = pf.confidence_threshold_normal
    elif cash_pct >= pf.dry_powder_min_pct:
        dry_powder_status, tier_num = "适中", 2
        t = (0.40 - cash_pct) / (0.40 - pf.dry_powder_min_pct)
        conf_threshold = pf.confidence_threshold_normal + t * (
            pf.confidence_threshold_tight - pf.confidence_threshold_normal
        )
    else:
        dry_powder_status, tier_num = "紧张", 3
        conf_threshold = pf.confidence_threshold_tight

    # 近 7 天退出统计
    exit_stats = db_query(
        "SELECT exit_reason,"
        "       COUNT(*) AS cnt,"
        "       COALESCE(SUM(pnl_usdc),0) AS total_pnl,"
        "       COALESCE(AVG(pnl_pct),0)  AS avg_pnl_pct"
        " FROM positions"
        " WHERE exit_reason IS NOT NULL"
        "   AND close_time >= datetime('now','-7 days')"
        " GROUP BY exit_reason"
    )
    exit_breakdown = {
        r["exit_reason"]: {
            "count": int(r["cnt"]),
            "total_pnl": round(float(r["total_pnl"]), 2),
            "avg_pnl_pct": round(float(r["avg_pnl_pct"]) * 100, 2),
        }
        for r in exit_stats
    }

    return jsonify({
        "equity": round(equity, 2),
        "cash": round(cash, 2),
        "cash_pct": round(cash_pct * 100, 1),
        "invested": round(invested, 2),
        "dry_powder_status": dry_powder_status,
        "dry_powder_tier": tier_num,
        "confidence_threshold_current": round(conf_threshold * 100, 1),
        "confidence_threshold_normal": round(pf.confidence_threshold_normal * 100, 1),
        "confidence_threshold_tight": round(pf.confidence_threshold_tight * 100, 1),
        "hurdle_rate_annual_pct": round(pf.hurdle_rate_annual * 100, 0),
        "long_duration_days": pf.long_duration_days,
        "long_duration_required_roi_pct": round(
            pf.hurdle_rate_annual * pf.long_duration_roi_multiplier * 100, 0
        ),
        "take_profit_edge_pct": round(pf.take_profit_edge_pct * 100, 0),
        "stop_loss_price_drop_pct": round(pf.stop_loss_price_drop_pct * 100, 0),
        "stop_loss_edge_reversal_pct": round(pf.stop_loss_edge_reversal_pct * 100, 0),
        "rebalance_safety_margin_pct": round(pf.rebalance_safety_margin_pct * 100, 1),
        "exit_breakdown_7d": exit_breakdown,
    })


@app.route("/api/negative_risk")
def api_negative_risk():
    """返回负风险（NEG_RISK）和尾部定价错误（TAIL_MISPRICE）仓位记录"""
    rows = db_query(
        "SELECT id, market_id, question, direction, entry_price, effective_entry_price,"
        "       size_usdc, confidence_score, slippage_pct, gas_fee_usdc, is_stale,"
        "       strategy, domain, rationale, entry_time, status, pnl_usdc"
        " FROM positions"
        " WHERE strategy IN ('NEG_RISK', 'TAIL_MISPRICE')"
        " ORDER BY entry_time DESC LIMIT 100"
    )
    return jsonify([{
        **r,
        "is_stale": bool(r.get("is_stale", 0)),
        "slippage_pct": round((r.get("slippage_pct") or 0) * 100, 2),
    } for r in rows])


@app.route("/api/stale_signals")
def api_stale_signals():
    """返回被标记为失效信号的仓位（超过 500ms 延迟，不应计入盈利）"""
    rows = db_query(
        "SELECT id, market_id, question, direction, entry_price, size_usdc,"
        "       confidence_score, strategy, domain, entry_time, status, pnl_usdc,"
        "       slippage_pct, gas_fee_usdc"
        " FROM positions WHERE is_stale=1"
        " ORDER BY entry_time DESC LIMIT 100"
    )
    return jsonify([{
        **r,
        "slippage_pct": round((r.get("slippage_pct") or 0) * 100, 2),
    } for r in rows])


# ─────────────────────────────────────────────
# 主页
# ─────────────────────────────────────────────

@app.route("/")
def index():
    return render_template("dashboard.html")


# ─────────────────────────────────────────────
# 主入口
# ─────────────────────────────────────────────

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8050))
    # 确保日志目录存在
    os.makedirs(LOGS_DIR, exist_ok=True)
    logger.info(f"仪表盘启动 → http://0.0.0.0:{port}")
    app.run(host="0.0.0.0", port=port, debug=False)
