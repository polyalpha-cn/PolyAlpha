"""
feishu_bot.py - 飞书消息触发器（轻量 HTTP 服务端）

架构：
  飞书消息 → 飞书事件推送 → 本服务 /feishu/callback → 触发扫描 → 回复飞书

触发词（发给机器人即触发）：
  「polymarket模拟仓调整」  → 日清算 + 市场扫描 + 模拟建仓
  「polymarket状态」         → 只读取当前组合状态
  「polymarket帮助」         → 打印帮助信息

飞书机器人配置步骤（一次性）：
  1. 飞书开放平台 https://open.feishu.cn → 创建企业自建应用
  2. 添加机器人能力，权限：im:message:receive_v1 + im:message:send_v1
  3. 事件订阅 → 订阅 "接收消息" → 填写本服务的回调地址（需公网可达）
  4. 将 App ID / App Secret / Verification Token 设为环境变量

环境变量：
  FEISHU_APP_ID             飞书 App ID
  FEISHU_APP_SECRET         飞书 App Secret
  FEISHU_VERIFICATION_TOKEN 事件验证 Token（在事件订阅页面获取）
  FEISHU_BOT_PORT           服务监听端口（默认 8088）
  FEISHU_ALERT_WEBHOOK      可选：告警推送的 Incoming Webhook URL

启动方式：
  python3 feishu_bot.py
  # 或后台运行：
  nohup python3 feishu_bot.py > logs/feishu_bot.log 2>&1 &
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

os.makedirs("logs", exist_ok=True)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler("logs/feishu_bot.log", encoding="utf-8"),
    ],
)
logger = logging.getLogger("feishu_bot")

# ─────────────────────────────────────────────
# 配置（从环境变量读取）
# ─────────────────────────────────────────────

FEISHU_APP_ID             = os.environ.get("FEISHU_APP_ID", "")
FEISHU_APP_SECRET         = os.environ.get("FEISHU_APP_SECRET", "")
FEISHU_VERIFICATION_TOKEN = os.environ.get("FEISHU_VERIFICATION_TOKEN", "")
BOT_PORT                  = int(os.environ.get("FEISHU_BOT_PORT", "8088"))

# 触发词映射
COMMANDS = {
    "polymarket模拟仓调整": "scan_full",
    "polymarket扫描":       "scan_full",
    "polymarket状态":       "status_only",
    "polymarket帮助":       "help",
}

# 防重放：记录已处理的 event_id（简单内存缓存，重启后清空）
_processed_events: set[str] = set()
_event_lock = threading.Lock()

# ─────────────────────────────────────────────
# 飞书 API 工具
# ─────────────────────────────────────────────

def _get_tenant_access_token() -> str:
    """获取飞书租户 access token（有效期 2 小时，每次调用均重新获取）"""
    if not FEISHU_APP_ID or not FEISHU_APP_SECRET:
        raise ValueError("FEISHU_APP_ID 或 FEISHU_APP_SECRET 未配置")
    url = "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal"
    payload = json.dumps({"app_id": FEISHU_APP_ID, "app_secret": FEISHU_APP_SECRET}).encode()
    req = urllib.request.Request(
        url, data=payload, headers={"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        data = json.loads(resp.read())
    if data.get("code") != 0:
        raise RuntimeError(f"获取 token 失败: {data}")
    return data["tenant_access_token"]


def send_feishu_message(chat_id: str, text: str) -> None:
    """
    向指定 chat_id 发送文本消息。
    text 长度过长时自动分段发送（飞书单条消息上限约 4000 字符）。
    """
    try:
        token = _get_tenant_access_token()
        url = "https://open.feishu.cn/open-apis/im/v1/messages?receive_id_type=chat_id"
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        }
        # 分段（每段 3500 字符）
        chunks = [text[i:i+3500] for i in range(0, len(text), 3500)]
        for chunk in chunks:
            payload = json.dumps({
                "receive_id": chat_id,
                "msg_type": "text",
                "content": json.dumps({"text": chunk}),
            }).encode("utf-8")
            req = urllib.request.Request(url, data=payload, headers=headers)
            with urllib.request.urlopen(req, timeout=15) as resp:
                result = json.loads(resp.read())
            if result.get("code") != 0:
                logger.warning(f"飞书消息发送失败: {result}")
            else:
                logger.info(f"飞书消息已发送（{len(chunk)} 字符）")
            if len(chunks) > 1:
                time.sleep(0.5)  # 避免频率限制
    except Exception as e:
        logger.error(f"send_feishu_message 失败: {e}")


# ─────────────────────────────────────────────
# 命令处理
# ─────────────────────────────────────────────

def _handle_command(command: str, chat_id: str) -> None:
    """在独立线程中处理命令，完成后推送结果到飞书"""
    logger.info(f"处理命令: {command}  chat_id={chat_id}")

    if command == "help":
        help_text = (
            "🤖 Polymarket 套利助手\n\n"
            "可用命令（直接发送给机器人）：\n"
            "  polymarket模拟仓调整  — 执行日清算 + 扫描 + 模拟建仓\n"
            "  polymarket状态        — 查看当前组合状态\n"
            "  polymarket帮助        — 显示此帮助\n\n"
            "说明：所有操作均为模拟盘（不涉及真实资金）"
        )
        send_feishu_message(chat_id, help_text)
        return

    if command == "status_only":
        try:
            from config import CONFIG
            from simulation.paper_ledger import PaperLedger
            ledger = PaperLedger(CONFIG)
            pv = ledger.get_portfolio_value()
            cash = ledger.get_cash()
            initial = CONFIG.simulation.initial_capital_usdc
            ret = (pv - initial) / initial * 100
            open_pos = ledger.get_open_positions()
            weekly = ledger.get_weekly_stats()
            wr_str = (f"{weekly['win_rate']*100:.1f}%" if weekly["win_rate"] is not None
                      else "暂无数据")
            result = (
                f"📊 Polymarket 模拟仓状态\n"
                f"─────────────────────────\n"
                f"总权益:   ${pv:,.2f}  ({ret:+.2f}%)\n"
                f"可用现金: ${cash:,.2f}\n"
                f"在仓数量: {len(open_pos)} 笔\n"
                f"7日胜率:  {wr_str}  P&L {weekly['total_pnl_usdc']:+.2f} USDC"
            )
        except Exception as e:
            result = f"❌ 状态读取失败: {e}"
        send_feishu_message(chat_id, result)
        return

    if command == "scan_full":
        send_feishu_message(chat_id, "⏳ 正在执行模拟仓扫描，请稍候（通常需要 1-3 分钟）…")
        try:
            from feishu_scan import run_scan_and_report
            result = run_scan_and_report(run_settle=True)
        except Exception as e:
            import traceback
            result = f"❌ 扫描失败\n{type(e).__name__}: {e}\n{traceback.format_exc()[-300:]}"
            from alerts.notifier import send_alert
            send_alert("飞书触发扫描失败", str(e), level="ERROR")
        send_feishu_message(chat_id, result)


# ─────────────────────────────────────────────
# HTTP 请求处理器
# ─────────────────────────────────────────────

class FeishuHandler(BaseHTTPRequestHandler):

    def log_message(self, format, *args):
        logger.debug(f"HTTP {format % args}")

    def _send_json(self, data: dict, status: int = 200) -> None:
        body = json.dumps(data).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        if self.path != "/feishu/callback":
            self._send_json({"error": "not found"}, 404)
            return

        try:
            length = int(self.headers.get("Content-Length", 0))
            raw_body = self.rfile.read(length)
            data: dict = json.loads(raw_body)
        except Exception as e:
            logger.error(f"请求解析失败: {e}")
            self._send_json({"code": 1, "msg": "bad request"}, 400)
            return

        # ── URL 验证 Challenge（飞书首次注册回调时发送）──
        if data.get("type") == "url_verification":
            challenge = data.get("challenge", "")
            logger.info(f"飞书 URL 验证 challenge: {challenge}")
            self._send_json({"challenge": challenge})
            return

        # ── 事件验证 Token ──
        token = (
            data.get("token")
            or data.get("header", {}).get("token")
            or ""
        )
        if FEISHU_VERIFICATION_TOKEN and token != FEISHU_VERIFICATION_TOKEN:
            logger.warning("Verification Token 不匹配，拒绝请求")
            self._send_json({"code": 1, "msg": "invalid token"}, 403)
            return

        # ── 防重放：检查 event_id ──
        event_id = (
            data.get("header", {}).get("event_id")
            or data.get("event_id", "")
        )
        if event_id:
            with _event_lock:
                if event_id in _processed_events:
                    logger.debug(f"重复事件，忽略: {event_id}")
                    self._send_json({"code": 0})
                    return
                _processed_events.add(event_id)
                # 内存缓存最多保留 1000 条
                if len(_processed_events) > 1000:
                    _processed_events.clear()

        # 立即响应 200（飞书要求 3 秒内响应，否则重试）
        self._send_json({"code": 0})

        # ── 解析消息内容 ──
        event = data.get("event", {})
        msg = event.get("message", {})
        msg_type = msg.get("msg_type", "")
        if msg_type != "text":
            return  # 只处理文字消息

        try:
            content = json.loads(msg.get("content", "{}"))
            text = content.get("text", "").strip()
        except Exception:
            return

        chat_id = msg.get("chat_id", "")
        if not chat_id:
            return

        # ── 匹配触发词 ──
        matched_command = None
        for trigger, cmd in COMMANDS.items():
            if trigger in text:
                matched_command = cmd
                break

        if matched_command:
            logger.info(f"触发命令: {matched_command}  来自: {chat_id}  消息: {text}")
            threading.Thread(
                target=_handle_command,
                args=(matched_command, chat_id),
                daemon=True,
            ).start()
        else:
            logger.debug(f"未匹配触发词，忽略: {text[:50]}")


# ─────────────────────────────────────────────
# 主入口
# ─────────────────────────────────────────────

def main() -> None:
    if not FEISHU_APP_ID:
        logger.warning(
            "FEISHU_APP_ID 未设置。\n"
            "请先在飞书开放平台创建应用并设置以下环境变量：\n"
            "  export FEISHU_APP_ID=cli_xxx\n"
            "  export FEISHU_APP_SECRET=xxx\n"
            "  export FEISHU_VERIFICATION_TOKEN=xxx\n"
            "服务仍将启动，但飞书回复功能不可用。"
        )

    server = HTTPServer(("0.0.0.0", BOT_PORT), FeishuHandler)
    logger.info(f"飞书触发器已启动，监听 0.0.0.0:{BOT_PORT}/feishu/callback")
    logger.info(f"触发词: {list(COMMANDS.keys())}")
    logger.info("提示：在飞书开放平台将回调地址设为 http://<你的IP>:{BOT_PORT}/feishu/callback")

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        logger.info("收到 Ctrl+C，服务已停止")


if __name__ == "__main__":
    main()
