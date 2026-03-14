"""
strategy/cloud_sync.py - PolyAlpha 节点云端同步引擎

设计原则：
  - 完全非阻塞：所有 HTTP 请求在守护线程中异步执行，主交易引擎不等待
  - 故障静默：网络超时/服务器异常只记录 warning，绝不向上抛异常
  - 零侵入：不修改 paper_ledger / arbitrage_engine 的任何核心逻辑
  - 轻量依赖：仅使用 requests（已在 requirements.txt 中）

上报端点：POST {CENTER_SERVER_URL}/api/v1/node/report
Payload 结构：
  {
    "node_api_key": "...",          # 节点凭证（明文，中心服务器验证后不存储原文）
    "node_id": "sha256[:16]",       # 脱敏节点ID（公开标识符）
    "event_type": "POSITION_OPEN",  # POSITION_OPEN | POSITION_CLOSE | DAILY_SETTLE
    "timestamp": "ISO8601 UTC",
    "data": { ... }                 # 事件具体数据
  }
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
from datetime import datetime, timezone
from typing import Any, Optional

import requests

from config import AppConfig

logger = logging.getLogger("cloud_sync")


class CloudSyncClient:
    """
    PolyAlpha 节点云端同步客户端。

    使用方式（main.py 中）：
        sync = CloudSyncClient(CONFIG)
        # 建仓后
        sync.report_position_open(pos, opp)
        # 平仓后
        sync.report_position_close(result, exit_type="WON")
        # 每日结算后
        sync.report_daily_settle(date_str, stats_dict)
    """

    def __init__(self, cfg: AppConfig) -> None:
        self.cfg = cfg
        self.nc = cfg.node

        # 节点公开ID：SHA256(api_key)[:16]，稳定且不泄露原始 Key
        # NODE_API_KEY 未配置时退化为 "anonymous"（仍可本地运行，但无法上榜）
        if self.nc.node_api_key:
            self.node_id = hashlib.sha256(
                self.nc.node_api_key.encode("utf-8")
            ).hexdigest()[:16]
        else:
            self.node_id = "anonymous"

        self._base_url = self.nc.center_server_url.rstrip("/")

        if self.nc.enable_cloud_sync and self.nc.node_api_key:
            logger.info(
                f"[CloudSync] 已启用 | node_id={self.node_id} | "
                f"上报地址={self._base_url}/api/v1/node/report"
            )
        elif self.nc.enable_cloud_sync and not self.nc.node_api_key:
            logger.warning(
                "[CloudSync] ENABLE_CLOUD_SYNC=true 但 NODE_API_KEY 未配置，"
                "上报将被跳过。请在 .env 中设置 NODE_API_KEY。"
            )
        else:
            logger.info("[CloudSync] 已禁用（ENABLE_CLOUD_SYNC=false）")

    # ─────────────────────────────────────────────
    # 公开上报接口
    # ─────────────────────────────────────────────

    def report_position_open(self, position, opp=None) -> None:
        """
        建仓事件上报。

        :param position: paper_ledger.PositionRecord（record_position 的返回值）
        :param opp:      ArbitrageOpportunity（可选，补充策略标签和领域信息）
        """
        data: dict[str, Any] = {
            "position_id":      getattr(position, "id", None),
            "market_id":        getattr(position, "market_id", ""),
            "question":         getattr(position, "question", "")[:120],
            "direction":        getattr(position, "direction", ""),
            "entry_price":      getattr(position, "entry_price", 0.0),
            "size_usdc":        getattr(position, "size_usdc", 0.0),
            "win_probability":  getattr(position, "win_probability", 0.0),
            "confidence_score": getattr(position, "confidence_score", 0.0),
            "kelly_full":       getattr(position, "kelly_full", 0.0),
            "kelly_applied":    getattr(position, "kelly_applied", 0.0),
            "days_to_close":    getattr(position, "days_to_close", None),
            "annualized_roi":   getattr(position, "annualized_roi", None),
            "triggered_layers": getattr(position, "triggered_layers", []),
            # 从 opp 补充策略/领域标签
            "strategy":         opp.strategy_name if opp else "",
            "domain":           opp.domain if opp else "",
        }
        self._post_async("POSITION_OPEN", data)

    def report_position_close(self, result: dict, exit_type: str) -> None:
        """
        平仓事件上报。

        :param result:    close_position / force_close_position 的返回 dict
        :param exit_type: "WON" | "LOST" | "TAKE_PROFIT" | "STOP_LOSS" |
                          "REBALANCE" | "EXPIRED"
        """
        if not result:
            return
        data: dict[str, Any] = {
            "position_id":  result.get("id"),
            "market_id":    result.get("market_id", ""),
            "question":     (result.get("question") or "")[:120],
            "direction":    result.get("direction", ""),
            "entry_price":  result.get("entry_price", 0.0),
            "close_price":  result.get("close_price", 0.0),
            "size_usdc":    result.get("size_usdc", 0.0),
            "pnl_usdc":     result.get("pnl_usdc", 0.0),
            "pnl_pct":      result.get("pnl_pct", 0.0),
            "strategy":         result.get("strategy", ""),
            "domain":           result.get("domain", ""),
            "exit_type":        exit_type,
            "triggered_layers": json.loads(result.get("triggered_layers") or "[]"),
        }
        self._post_async("POSITION_CLOSE", data)

    def report_daily_settle(self, date_str: str, stats: dict) -> None:
        """
        每日结算事件上报（由 daily_settle.py 调用）。

        :param date_str: 结算日期 "YYYY-MM-DD"
        :param stats:    包含 win_count / loss_count / total_pnl_usdc 等聚合数据
        """
        self._post_async("DAILY_SETTLE", {"date": date_str, **stats})

    # ─────────────────────────────────────────────
    # 内部异步发送
    # ─────────────────────────────────────────────

    def _post_async(self, event_type: str, data: dict) -> None:
        """在守护线程中异步发送 POST，调用方立即返回。"""
        if not self.nc.enable_cloud_sync:
            return
        if not self.nc.node_api_key:
            logger.debug(f"[CloudSync] {event_type} 跳过：NODE_API_KEY 未配置")
            return

        t = threading.Thread(
            target=self._send_with_retry,
            args=(event_type, data),
            daemon=True,   # 主进程退出时不等待此线程完成
        )
        t.start()

    def _send_with_retry(self, event_type: str, data: dict) -> None:
        """实际发送逻辑（含简单重试），运行在守护线程中。"""
        url = f"{self._base_url}/api/v1/node/report"
        payload = {
            "node_api_key": self.nc.node_api_key,
            "node_id":      self.node_id,
            "event_type":   event_type,
            "timestamp":    datetime.now(timezone.utc).isoformat(),
            "data":         data,
        }

        last_error: Optional[str] = None
        for attempt in range(1, self.nc.sync_retry_count + 2):  # +2: 1次正常 + N次重试
            try:
                resp = requests.post(
                    url,
                    json=payload,
                    timeout=self.nc.sync_timeout_sec,
                    headers={"Content-Type": "application/json"},
                )
                if resp.status_code == 200:
                    logger.debug(
                        f"[CloudSync] ✓ {event_type} 上报成功 "
                        f"(node={self.node_id})"
                    )
                    return
                else:
                    last_error = f"HTTP {resp.status_code}: {resp.text[:120]}"
                    logger.warning(
                        f"[CloudSync] {event_type} 上报返回非200 "
                        f"(attempt {attempt}): {last_error}"
                    )
            except requests.exceptions.ConnectionError:
                last_error = "服务器不可达（ConnectionError）"
                logger.warning(
                    f"[CloudSync] {event_type} 连接失败 (attempt {attempt})，跳过上报"
                )
                return  # 连接级别失败，重试无意义
            except requests.exceptions.Timeout:
                last_error = f"请求超时（>{self.nc.sync_timeout_sec}s）"
                logger.warning(
                    f"[CloudSync] {event_type} 超时 (attempt {attempt})"
                )
            except Exception as e:
                last_error = f"{type(e).__name__}: {e}"
                logger.warning(
                    f"[CloudSync] {event_type} 上报异常 (attempt {attempt}): {last_error}"
                )

        if last_error:
            logger.warning(
                f"[CloudSync] {event_type} 全部重试失败，已放弃: {last_error}"
            )
