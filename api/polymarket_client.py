"""
api/polymarket_client.py - Polymarket 双 API 封装层

包含两个客户端：
  - GammaClient : 通过 Gamma REST API 遍历/筛选市场（只读）
  - ClobClient  : 通过 py_clob_client 构建并（在用户确认后）发送订单

【安全设计原则】
  ClobClient.place_order() 本身只构建订单参数并打印预览；
  真正的链上签名和发送被封装在 _execute_signed_order() 中，
  且该方法只能在 ExecutionGuard.confirm_and_execute() 通过人工确认后才会被调用。
"""

from __future__ import annotations

import time
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Optional

import cloudscraper

from config import AppConfig, CONFIG

logger = logging.getLogger(__name__)


# ─────────────────────────────────────────────
# 数据模型
# ─────────────────────────────────────────────

@dataclass
class Market:
    """单个 Polymarket 市场的关键字段"""
    condition_id: str           # 市场唯一 ID（on-chain）
    question: str               # 问题描述
    description: str            # 完整条款（用于 LLM 分析）
    category: str               # 市场类别
    yes_price: float            # YES token 当前最优卖价（Ask，买方支付）
    no_price: float             # NO  token 当前最优卖价（Ask，买方支付）
    liquidity_usd: float        # 总流动性（美元）
    volume_24h_usd: float       # 24h 交易量（美元）
    close_time: Optional[datetime]  # 结算截止时间
    active: bool                # 市场是否仍在交易
    raw: dict                   # 原始 API 响应（调试用）
    # 多选项市场的全部 token 列表 [(outcome_name, price), ...]
    multi_tokens: list = None   # type: ignore

    def __post_init__(self):
        if self.multi_tokens is None:
            self.multi_tokens = []

    @property
    def days_to_close(self) -> Optional[float]:
        if self.close_time is None:
            return None
        now = datetime.now(timezone.utc)
        return max((self.close_time - now).total_seconds() / 86400, 0)

    @property
    def spread(self) -> float:
        """
        隐含价差（Orderbook Depth 代理指标）= yes_price + no_price - 1.0

        在有效二元市场中，两价之和 ≈ 1.0（零价差）。
        价差越高说明市场越不活跃，买入后价格冲击越大。
        注意：此处使用 API Ask price 作为代理；精确深度需查询 CLOB Orderbook。
        """
        return self.yes_price + self.no_price - 1.0

    @property
    def is_multi_outcome(self) -> bool:
        """是否为多选项市场（超过 YES/NO 两个选项）"""
        return len(self.multi_tokens) > 2

    @property
    def all_outcomes_sum(self) -> float:
        """所有选项 YES 价格之和（多选项市场用于检测负风险）"""
        if self.multi_tokens:
            return sum(p for _, p in self.multi_tokens)
        return self.yes_price + self.no_price

    def bid_price(self, side: str) -> float:
        """
        计算指定方向的买一价（Bid）——退出持仓时能卖出的实际价格。

        二元市场恒等式：YES Bid = 1 - NO Ask，NO Bid = 1 - YES Ask
        即：做市商为了维持无套利均衡，对手方的 Ask 即是本方的 Bid。

        :param side: "YES" 或 "NO"
        :returns:    Bid 价格（>0.001 以防数值下溢）
        """
        if side == "YES":
            return max(0.001, 1.0 - self.no_price)
        else:
            return max(0.001, 1.0 - self.yes_price)

    def calc_effective_price(self, side: str, size_usdc: float) -> tuple:
        """
        计算考虑订单簿深度和滑点后的真实成交价（Walk-the-Book 模拟）。

        逻辑：从 Ask1 开始吃单，流动性越浅、订单越大，成交价越差。
        由于 Gamma API 不返回完整 Level2 数据，使用代理公式估算：

          depth_proxy = liquidity_usd × (1 - max(0, spread × 10))
            → 价差越宽，可用深度越浅
          price_impact = size_usdc / depth_proxy × 0.5
            → 平方根模型：$100/$10k 流动性 = 0.5% 冲击
          effective_price = ask_price × (1 + price_impact)

        :param side:       "YES" 或 "NO"
        :param size_usdc:  希望投入的金额
        :returns:          (effective_price, slippage_pct)
        """
        ask_price = self.yes_price if side == "YES" else self.no_price

        # 深度代理：流动性越浅（价差越宽），实际可用深度越低
        spread_penalty = max(0.0, self.spread * 10)          # 价差每 1% 扣减 10% 深度
        depth_proxy = self.liquidity_usd * max(0.1, 1.0 - spread_penalty)

        if depth_proxy <= 0 or ask_price <= 0:
            slippage_pct = 0.05  # 最坏情况：5%
        else:
            # 平方根价格冲击模型（标准期权市场 microstructure）
            slippage_pct = min((size_usdc / depth_proxy) * 0.5, 0.05)

        effective_price = min(ask_price * (1.0 + slippage_pct), 0.999)
        return effective_price, slippage_pct


@dataclass
class OrderPreview:
    """
    订单预览（执行层只构建此对象，不自动签名）
    ExecutionGuard 在用户确认后才将其提交给链
    """
    market: Market
    side: str                   # "YES" or "NO"
    size_usdc: float            # 投入金额（USDC）
    price: float                # 委托价格
    expected_payout: float      # 若结算为胜方的预期收益（gross）
    expected_profit: float      # 扣除成本后的净利润
    rationale: str              # 套利逻辑说明（来自 ArbitrageEngine）


# ─────────────────────────────────────────────
# Gamma API 客户端（只读，扫描市场）
# ─────────────────────────────────────────────

class GammaClient:
    """
    封装 Polymarket Gamma REST API。
    文档：https://docs.polymarket.com/#gamma-markets-endpoint
    """

    BASE_URL = "https://gamma-api.polymarket.com"
    DEFAULT_PAGE_SIZE = 100     # Gamma API 单页上限

    def __init__(self, cfg: AppConfig = CONFIG):
        self.cfg = cfg
        # cloudscraper 模拟真实 Chrome TLS 指纹，绕过 Cloudflare 反爬
        self.session = cloudscraper.create_scraper(
            browser={"browser": "chrome", "platform": "darwin", "desktop": True}
        )

    def _get(self, path: str, params: dict) -> dict:
        """带重试的 GET 请求（使用 cloudscraper 绕过 Cloudflare TLS 检测）"""
        url = f"{self.BASE_URL}{path}"
        for attempt in range(3):
            try:
                resp = self.session.get(url, params=params, timeout=20)
                resp.raise_for_status()
                return resp.json()
            except Exception as e:
                logger.warning(f"Gamma API 请求失败 (尝试 {attempt+1}/3): {e}")
                if attempt < 2:
                    time.sleep(2 ** attempt)
        raise RuntimeError(f"Gamma API 连续失败，路径：{path}")

    def fetch_active_markets(
        self,
        limit: int | None = None,
        extra_params: dict | None = None,
    ) -> list[Market]:
        """
        分页遍历所有活跃市场，返回 Market 列表。

        :param limit: 最多返回多少个市场（None = 不限）
        :param extra_params: 额外过滤参数，透传给 Gamma API
                             例如 {"category": "AI", "liquidity_num_min": 100}
        """
        markets: list[Market] = []
        offset = 0
        page_size = self.DEFAULT_PAGE_SIZE
        max_count = limit or self.cfg.scan.max_markets_per_scan

        params: dict[str, Any] = {
            "active": "true",
            "closed": "false",
            "limit": page_size,
            "offset": offset,
        }
        if extra_params:
            params.update(extra_params)

        logger.info(f"开始扫描 Gamma 活跃市场（上限 {max_count} 个）…")

        while len(markets) < max_count:
            params["offset"] = offset
            data = self._get("/markets", params)

            # Gamma API 返回格式为列表
            raw_list: list[dict] = data if isinstance(data, list) else data.get("markets", [])
            if not raw_list:
                break

            for raw in raw_list:
                market = self._parse_market(raw)
                if market:
                    markets.append(market)
                if len(markets) >= max_count:
                    break

            if len(raw_list) < page_size:
                break  # 已是最后一页

            offset += page_size
            time.sleep(0.3)  # 礼貌性限速

        logger.info(f"共扫描到 {len(markets)} 个活跃市场")
        return markets

    def fetch_market_by_id(self, condition_id: str) -> Optional[Market]:
        """按 condition_id 获取单个市场"""
        try:
            raw = self._get(f"/markets/{condition_id}", {})
            return self._parse_market(raw)
        except Exception as e:
            logger.error(f"获取市场 {condition_id} 失败: {e}")
            return None

    @staticmethod
    def _parse_market(raw: dict) -> Optional[Market]:
        """将 Gamma API 原始字典解析为 Market 对象"""
        try:
            # ── 价格提取：Ask 价格（买入方支付）优先级：
            #   token.price > token.bestAsk > token.last_trade_price > market-level > fallback
            tokens: list[dict] = raw.get("tokens", [])
            yes_price = no_price = None
            multi_tokens: list = []

            def _extract_price(tok: dict) -> Optional[float]:
                """从 token 提取 Ask 价格（买方支付价）"""
                # 1. token.price（Gamma API 标准 Ask 字段）
                for field in ("price", "bestAsk", "best_ask"):
                    v = tok.get(field)
                    if v is not None:
                        try:
                            f = float(v)
                            if 0.001 < f < 1.0:   # 排除 0 或 1 的无效价格
                                return f
                        except (TypeError, ValueError):
                            pass
                # 2. last_trade_price（次选）
                v = tok.get("last_trade_price") or tok.get("lastTradePrice")
                if v is not None:
                    try:
                        f = float(v)
                        if 0.001 < f < 1.0:
                            return f
                    except (TypeError, ValueError):
                        pass
                # 3. orderbook asks（最佳 ask）
                asks = tok.get("asks", [])
                if asks:
                    first = asks[0]
                    ask_price = (first.get("price") or first) if isinstance(first, dict) else first
                    try:
                        f = float(ask_price)
                        if 0.001 < f < 1.0:
                            return f
                    except (TypeError, ValueError):
                        pass
                return None

            for tok in tokens:
                outcome = tok.get("outcome", "").lower()
                price = _extract_price(tok)
                if price is not None:
                    multi_tokens.append((tok.get("outcome", outcome), price))
                    if outcome == "yes":
                        yes_price = price
                    elif outcome == "no":
                        no_price = price

            # ── 市场级别价格字段（部分 Gamma API 版本直接在 market 对象上返回）
            if yes_price is None:
                for field in ("outcomePrices", "yes_price", "bestAsk"):
                    v = raw.get(field)
                    if v is not None:
                        if isinstance(v, (list, tuple)) and len(v) >= 1:
                            try:
                                f = float(v[0])
                                if 0.001 < f < 1.0:
                                    yes_price = f
                                    if len(v) >= 2 and no_price is None:
                                        f2 = float(v[1])
                                        if 0.001 < f2 < 1.0:
                                            no_price = f2
                                    break
                            except (TypeError, ValueError):
                                pass
                        elif isinstance(v, (int, float, str)):
                            try:
                                f = float(v)
                                if 0.001 < f < 1.0:
                                    yes_price = f
                                    break
                            except (TypeError, ValueError):
                                pass

            # ── 兜底：通过 spread 推算（避免两个都是 0.5 的误报）
            if yes_price is None and no_price is not None:
                yes_price = round(1.0 - no_price, 4)
            elif no_price is None and yes_price is not None:
                no_price = round(1.0 - yes_price, 4)
            elif yes_price is None and no_price is None:
                # 真正无价格信息，记录警告并使用 0.5（极端兜底）
                logger.debug(
                    f"无法从 API 提取价格，使用 0.5 兜底: {raw.get('question','')[:60]}"
                )
                yes_price = 0.5
                no_price = 0.5

            # 确保多选 token 列表包含标准 YES/NO
            if not multi_tokens:
                multi_tokens = [("Yes", yes_price), ("No", no_price)]

            # 结算时间
            close_str = raw.get("endDate") or raw.get("closeTime") or raw.get("end_date_iso")
            close_time: Optional[datetime] = None
            if close_str:
                try:
                    close_time = datetime.fromisoformat(
                        close_str.replace("Z", "+00:00")
                    )
                except ValueError:
                    pass

            return Market(
                condition_id=raw.get("conditionId", raw.get("id", "")),
                question=raw.get("question", ""),
                description=raw.get("description", raw.get("question", "")),
                category=raw.get("category", ""),
                yes_price=yes_price,
                no_price=no_price,
                liquidity_usd=float(raw.get("liquidity", 0) or 0),
                volume_24h_usd=float(raw.get("volume24hr", 0) or 0),
                close_time=close_time,
                active=bool(raw.get("active", True)),
                raw=raw,
                multi_tokens=multi_tokens,
            )
        except Exception as e:
            logger.debug(f"解析市场失败（已跳过）: {e} | raw keys: {list(raw.keys())}")
            return None


# ─────────────────────────────────────────────
# CLOB 客户端（订单构建 + 执行守卫）
# ─────────────────────────────────────────────

class ExecutionGuard:
    """
    【核心安全拦截层】

    所有链上交易必须经过此类。
    流程：
      1. 打印完整的套利摘要（问题、逻辑、价格、预期收益）
      2. 要求用户在终端输入 "CONFIRM" 才继续
      3. 任何其他输入或异常均视为取消

    绝对不允许绕过此层自动下单。
    """

    CONFIRM_KEYWORD = "CONFIRM"

    @classmethod
    def request_approval(cls, preview: OrderPreview) -> bool:
        """
        向用户展示订单详情并等待确认。
        返回 True 表示用户确认；False 表示取消。
        """
        days = preview.market.days_to_close
        days_str = f"{days:.1f} 天" if days is not None else "未知"

        print("\n" + "=" * 70)
        print("【套利机会预览 - 待人工确认】")
        print("=" * 70)
        print(f"  市场问题  : {preview.market.question}")
        print(f"  套利逻辑  : {preview.rationale}")
        print(f"  交易方向  : 买入 {preview.side}")
        print(f"  当前价格  : YES={preview.market.yes_price:.4f}  NO={preview.market.no_price:.4f}")
        print(f"  委托价格  : {preview.price:.4f}")
        print(f"  投入金额  : ${preview.size_usdc:.2f} USDC")
        print(f"  预期毛收益: ${preview.expected_payout:.2f} USDC")
        print(f"  预期净利润: ${preview.expected_profit:.2f} USDC")
        print(f"  距结算    : {days_str}")
        print(f"  流动性    : ${preview.market.liquidity_usd:,.0f}")
        print(f"  市场 ID   : {preview.market.condition_id}")
        print("-" * 70)
        print(f"  ⚠️  警告：此操作将在 Polygon 链上签名并广播真实交易，无法撤销。")
        print(f"  输入 \"{cls.CONFIRM_KEYWORD}\" 并回车以执行，输入其他任意内容取消：")
        print("=" * 70)

        try:
            user_input = input(">>> ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\n[已取消] 检测到中断信号")
            return False

        if user_input == cls.CONFIRM_KEYWORD:
            print("[已确认] 准备签名并广播交易…")
            return True
        else:
            print(f"[已取消] 输入 \"{user_input}\" 不匹配，交易已中止")
            return False


class ClobClient:
    """
    封装 py_clob_client，负责订单构建与（人工确认后的）执行。

    注意：此类依赖 py_clob_client 库。
    安装：pip install py-clob-client
    """

    def __init__(self, cfg: AppConfig = CONFIG):
        self.cfg = cfg
        self._client = None         # 延迟初始化，避免缺少私钥时崩溃

    def _get_client(self):
        """懒加载 py_clob_client 实例"""
        if self._client is not None:
            return self._client

        try:
            from py_clob_client.client import ClobClient as _ClobClient
            from py_clob_client.clob_types import ApiCreds
        except ImportError:
            raise ImportError(
                "未找到 py_clob_client，请执行：pip install py-clob-client"
            )

        creds = ApiCreds(
            api_key=self.cfg.polymarket.api_key,
            api_secret=self.cfg.polymarket.api_secret,
            api_passphrase=self.cfg.polymarket.api_passphrase,
        )
        self._client = _ClobClient(
            host=self.cfg.polymarket.clob_host,
            key=self.cfg.polymarket.private_key,
            chain_id=self.cfg.polymarket.chain_id,
            creds=creds,
        )
        logger.info("ClobClient 已初始化（Polygon 主网）")
        return self._client

    def build_order_preview(
        self,
        market: Market,
        side: str,
        size_usdc: float,
        rationale: str,
    ) -> OrderPreview:
        """
        根据市场信息构建 OrderPreview（纯计算，不涉及链上操作）。

        使用 Walk-the-Book 滑点模型计算真实成交价（而非永远取中间价）：
          - 从 Ask1 开始吃单，吃到填满 size_usdc 为止
          - 基于流动性深度代理公式估算滑点

        :param market:     目标市场
        :param side:       "YES" 或 "NO"
        :param size_usdc:  投入金额（USDC）
        :param rationale:  本次套利的逻辑说明
        """
        # 使用考虑滑点的有效成交价（Walk-the-Book 模拟）
        effective_price, slippage_pct = market.calc_effective_price(side, size_usdc)

        # 若结算为胜方，每 1 USDC 投入可获得 1/effective_price USDC 收益
        tokens_bought = size_usdc / effective_price
        expected_payout = tokens_bought * 1.0          # 胜方 token 结算 = $1
        expected_profit = expected_payout - size_usdc

        return OrderPreview(
            market=market,
            side=side,
            size_usdc=size_usdc,
            price=effective_price,
            expected_payout=expected_payout,
            expected_profit=expected_profit,
            rationale=(
                rationale
                + f"\n[滑点] 原始 Ask={market.yes_price if side=='YES' else market.no_price:.4f}"
                + f"  有效成交价={effective_price:.4f}  滑点={slippage_pct:.2%}"
            ),
        )

    def place_order(self, preview: OrderPreview) -> None:
        """
        执行入口：先经过 ExecutionGuard 人工确认，确认后才签名发送。

        【此函数绝对不会在未经用户确认的情况下自动下单】
        """
        approved = ExecutionGuard.request_approval(preview)
        if not approved:
            logger.info("用户取消订单，流程终止")
            return

        # ---- 用户已确认，开始链上操作 ----
        self._execute_signed_order(preview)

    def _execute_signed_order(self, preview: OrderPreview) -> None:
        """
        【仅在 ExecutionGuard 确认后调用】
        使用 py_clob_client 构建签名订单并广播到 CLOB。
        """
        try:
            from py_clob_client.clob_types import MarketOrderArgs, OrderType
        except ImportError:
            raise ImportError("请先安装 py-clob-client")

        client = self._get_client()

        # 构建市价单参数（可根据需要改为限价单 LimitOrderArgs）
        order_args = MarketOrderArgs(
            token_id=self._resolve_token_id(preview),
            amount=preview.size_usdc,
        )

        logger.info(f"正在签名订单：{preview.market.condition_id} | {preview.side} | ${preview.size_usdc}")

        # 创建签名订单对象
        signed_order = client.create_market_order(order_args)

        # 广播
        resp = client.post_order(signed_order, OrderType.FOK)
        logger.info(f"订单已广播，响应：{resp}")
        print(f"\n[成功] 订单已提交链上。响应：{resp}")

    def _resolve_token_id(self, preview: OrderPreview) -> str:
        """
        从市场原始数据中提取对应方向的 token_id（CLOB 下单必须）。
        """
        tokens: list[dict] = preview.market.raw.get("tokens", [])
        target_outcome = preview.side.lower()  # "yes" or "no"
        for tok in tokens:
            if tok.get("outcome", "").lower() == target_outcome:
                return tok.get("token_id", "")
        raise ValueError(
            f"无法在市场 {preview.market.condition_id} 中找到 {preview.side} token_id"
        )
