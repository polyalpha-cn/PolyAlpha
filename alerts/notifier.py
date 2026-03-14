"""
alerts/notifier.py - 多渠道告警模块

触发场景：
  - API Key 失效 / LLM 余额不足
  - 扫描脚本异常崩溃
  - 网络连接中断超过阈值

渠道优先级（依次尝试）：
  1. macOS 系统通知弹窗（osascript）
  2. Linux 桌面通知（notify-send）
  3. 写入 logs/alerts.log（兜底，任何平台均可）
  4. 飞书消息（可选，如配置了 FEISHU_WEBHOOK_URL）

使用方式：
    from alerts.notifier import send_alert
    send_alert("LLM 调用失败", "余额不足，请检查 API Key")

装饰器方式（自动捕获异常并告警）：
    @alert_on_error("daily_settle.py")
    def run_daily_settle(): ...
"""

from __future__ import annotations

import logging
import os
import platform
import subprocess
import traceback
from datetime import datetime, timezone
from functools import wraps
from typing import Callable

logger = logging.getLogger(__name__)

# 告警日志文件（所有告警都会写入此文件，即使弹窗失败）
_ALERT_LOG = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "logs",
    "alerts.log",
)


# ─────────────────────────────────────────────
# 核心发送函数
# ─────────────────────────────────────────────

def send_alert(
    title: str,
    message: str,
    level: str = "ERROR",
    feishu_webhook: str | None = None,
) -> None:
    """
    发送多渠道告警。

    :param title:           告警标题（例如 "LLM 调用失败"）
    :param message:         详细信息
    :param level:           "ERROR" | "WARNING" | "INFO"
    :param feishu_webhook:  飞书 Incoming Webhook URL（可选，覆盖环境变量）
    """
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    full_msg = f"[{level}] {title}: {message}"

    # ① 写入告警日志（最可靠，最先执行）
    _write_alert_log(now, level, title, message)

    # ② 系统桌面通知
    sys_ok = _system_notification(title, f"{message[:200]}", level)
    if sys_ok:
        logger.info(f"告警已推送（系统通知）: {title}")

    # ③ 飞书 Incoming Webhook（如有配置）
    webhook = feishu_webhook or os.environ.get("FEISHU_ALERT_WEBHOOK", "")
    if webhook:
        _feishu_webhook(webhook, title, message, level, now)


def _write_alert_log(timestamp: str, level: str, title: str, message: str) -> None:
    """写入 logs/alerts.log（始终执行）"""
    try:
        os.makedirs(os.path.dirname(_ALERT_LOG), exist_ok=True)
        with open(_ALERT_LOG, "a", encoding="utf-8") as f:
            f.write(f"[{timestamp}] [{level}] {title}\n  {message}\n\n")
    except Exception as e:
        logger.warning(f"写入 alerts.log 失败: {e}")


def _system_notification(title: str, message: str, level: str) -> bool:
    """
    弹出系统通知。
    macOS → osascript；Linux → notify-send；其他平台 → 仅记录日志。
    """
    icon_map = {"ERROR": "❌", "WARNING": "⚠️", "INFO": "ℹ️"}
    icon = icon_map.get(level, "🔔")
    display_title = f"{icon} Polymarket 套利系统"
    display_msg = f"[{level}] {title}\n{message}"

    system = platform.system()
    try:
        if system == "Darwin":  # macOS
            # osascript 弹窗（不需要额外依赖）
            script = (
                f'display notification "{message[:200]}" '
                f'with title "{display_title}" '
                f'subtitle "{title}"'
            )
            subprocess.run(
                ["osascript", "-e", script],
                check=True, capture_output=True, timeout=5,
            )
            return True

        elif system == "Linux":
            subprocess.run(
                ["notify-send", "-u", "critical" if level == "ERROR" else "normal",
                 display_title, display_msg],
                check=True, capture_output=True, timeout=5,
            )
            return True

        else:
            # Windows 或其他平台：仅打印到 stderr
            print(f"\n{'='*50}\n{display_msg}\n{'='*50}", flush=True)
            return False

    except Exception as e:
        logger.debug(f"系统通知失败（不影响运行）: {e}")
        return False


def _feishu_webhook(
    webhook_url: str,
    title: str,
    message: str,
    level: str,
    timestamp: str,
) -> None:
    """
    通过飞书 Incoming Webhook 发送告警卡片。
    在飞书群或个人助手中配置 Incoming Webhook 即可使用：
    https://open.feishu.cn/document/ukTMukTMukTM/ucTM5YjL3ETO24yNxkjN
    """
    try:
        import json
        import urllib.request

        color = {"ERROR": "red", "WARNING": "orange", "INFO": "blue"}.get(level, "red")
        payload = {
            "msg_type": "interactive",
            "card": {
                "header": {
                    "title": {"tag": "plain_text", "content": f"Polymarket 套利系统告警"},
                    "template": color,
                },
                "elements": [
                    {
                        "tag": "div",
                        "text": {
                            "tag": "lark_md",
                            "content": (
                                f"**[{level}] {title}**\n\n"
                                f"{message[:500]}\n\n"
                                f"时间: {timestamp}"
                            ),
                        },
                    }
                ],
            },
        }
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            webhook_url,
            data=data,
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            result = json.loads(resp.read())
            if result.get("code") != 0 and result.get("StatusCode") != 0:
                logger.warning(f"飞书 Webhook 返回错误: {result}")
            else:
                logger.info("告警已推送（飞书 Webhook）")
    except Exception as e:
        logger.warning(f"飞书 Webhook 推送失败（不影响主流程）: {e}")


# ─────────────────────────────────────────────
# 装饰器：自动捕获异常并告警
# ─────────────────────────────────────────────

def alert_on_error(script_name: str = "polymarket_arb"):
    """
    装饰器：捕获被装饰函数的所有未处理异常，自动发送告警后重新抛出。

    用法：
        @alert_on_error("daily_settle.py")
        def run_daily_settle():
            ...
    """
    def decorator(func: Callable) -> Callable:
        @wraps(func)
        def wrapper(*args, **kwargs):
            try:
                return func(*args, **kwargs)
            except SystemExit:
                raise  # 不拦截主动退出
            except KeyboardInterrupt:
                raise
            except Exception as exc:
                tb = traceback.format_exc()
                send_alert(
                    title=f"{script_name} 运行异常",
                    message=f"{type(exc).__name__}: {exc}\n\n{tb[-500:]}",
                    level="ERROR",
                )
                raise  # 仍然抛出，让上层处理
        return wrapper
    return decorator
