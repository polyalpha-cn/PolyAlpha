"""
strategy/arbitrage_engine.py - 三层套利过滤引擎

将三个维度的信号叠加，输出高置信度的套利机会列表：
  Layer 1 - 时间维度：结算前捡漏（价格 $0.90-$0.99，即将结算）
  Layer 2 - 逻辑维度：LLM 语义分析（措辞强烈倾向 vs 市场定价背离）
  Layer 3 - 领域维度：冷门科技/AI 市场 + 本地知识库信息优势

每个 ArbitrageOpportunity 包含完整的决策依据，
最终由 ClobClient.place_order() 在用户确认后执行。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional

from config import AppConfig, CONFIG
from api.polymarket_client import Market, OrderPreview, ClobClient
from analysis.semantic_llm import SemanticAnalyzer, SemanticSignal
from analysis.local_kb import LocalKnowledgeBase, KBSearchResult
from strategy.strategies import SpreadStrategy, StrategySignal

logger = logging.getLogger(__name__)


# ─────────────────────────────────────────────
# 数据模型
# ─────────────────────────────────────────────

@dataclass
class ArbitrageOpportunity:
    """完整的套利机会，包含所有层的分析结果"""
    market: Market

    # 触发的层（原有 Layer 1/2/3）
    layer1_triggered: bool = False
    layer2_triggered: bool = False
    layer3_triggered: bool = False

    # 各层分析结果
    llm_signal: Optional[SemanticSignal] = None
    kb_result: Optional[KBSearchResult] = None

    # 策略信号（SPREAD）
    spread_signal: Optional[StrategySignal] = None

    # 综合推荐
    recommended_side: str = ""          # "YES" | "NO" | "BOTH"
    recommended_size_usdc: float = 50.0 # 建议仓位大小（USDC）
    confidence_score: float = 0.0       # 综合置信度（0-1）
    rationale: str = ""                 # 完整套利逻辑说明
    domain: str = ""          # 科技细分领域：AI / Crypto / Science / Tech
    reasoning: str = ""       # LLM 生成的结构化套利推理（供 DB 存储和前端展示）

    # ── 时效性追踪（信号失效检测）──
    # 从扫描发现机会到记录仓位之间若超过 stale_signal_ms，标记为失效
    detected_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    is_stale: bool = False              # 信号是否已超时失效

    # ── 滑点 & Gas 成本（真实成本模型）──
    slippage_pct: float = 0.0           # 订单簿滑点百分比（Walk-the-Book 估算）
    effective_entry_price: float = 0.0  # 含滑点的真实成交价
    gas_fee_usdc: float = 0.02          # 虚拟 Polygon Gas 费用（USDC）

    @property
    def triggered_layers(self) -> list[int]:
        layers = []
        if self.layer1_triggered: layers.append(1)
        if self.layer2_triggered: layers.append(2)
        if self.layer3_triggered: layers.append(3)
        return layers

    @property
    def is_multi_layer(self) -> bool:
        """多层叠加信号，置信度更高"""
        return len(self.triggered_layers) >= 2

    @property
    def strategy_name(self) -> str:
        """
        返回该机会的策略标签，供数据库记录和统计使用。
        """
        # 特殊策略标签优先
        if getattr(self, "_strategy_override", ""):
            return self._strategy_override
        parts = []
        if self.spread_signal:
            parts.append("SPREAD")
        if self.triggered_layers:
            parts.append("+".join(f"L{l}" for l in self.triggered_layers))
        return "+".join(parts) if parts else "UNKNOWN"


# ─────────────────────────────────────────────
# 三层过滤引擎
# ─────────────────────────────────────────────

class ArbitrageEngine:
    """
    三层套利过滤引擎。

    使用方式：
        engine = ArbitrageEngine()
        opportunities = engine.scan(markets)
        for opp in opportunities:
            preview = engine.build_order_preview(opp)
            clob_client.place_order(preview)  # 需用户确认
    """

    def __init__(
        self,
        cfg: AppConfig = CONFIG,
        llm_analyzer=None,
        kb=None,
        clob=None,
    ):
        self.cfg = cfg
        self.llm = llm_analyzer or SemanticAnalyzer(cfg)
        self.kb = kb or LocalKnowledgeBase(cfg)
        self.clob = clob or ClobClient(cfg)
        self.spread = SpreadStrategy(cfg)

    # ─────────────────────────────────────────
    # 领域 + 时间预过滤（Hybrid 架构核心入口）
    # ─────────────────────────────────────────

    @staticmethod
    def _extract_domain(market) -> str:
        """从市场类别和标题推断科技细分领域标签"""
        cat = (market.category or "").lower()
        text = f"{market.question} {market.description}".upper()

        ai_kws = {"AI", "LLM", "OPENAI", "CLAUDE", "CHATGPT", "GPT", "DEEPSEEK",
                  "GEMINI", "AGI", "LLAMA", "MISTRAL", "ARTIFICIAL INTELLIGENCE"}
        crypto_kws = {"BITCOIN", "BTC", "ETHEREUM", "ETH", "CRYPTO", "BLOCKCHAIN",
                      "DEFI", "NFT", "SOLANA", "COINBASE"}
        science_kws = {"FDA", "NASA", "SPACEX", "QUANTUM", "GENOME", "BIOTECH",
                       "DRUG", "FUSION", "CERN", "CANCER", "VACCINE"}
        tech_kws = {"NVIDIA", "CHIP", "SEMICONDUCTOR", "GOOGLE", "MICROSOFT",
                    "APPLE", "META", "ROBOT", "TECH", "SPACE", "SATELLITE"}

        if any(kw in text for kw in ai_kws) or "ai" in cat:
            return "AI"
        if any(kw in text for kw in crypto_kws) or "crypto" in cat or "blockchain" in cat:
            return "Crypto"
        if any(kw in text for kw in science_kws) or "science" in cat or "health" in cat:
            return "Science"
        if any(kw in text for kw in tech_kws) or "tech" in cat:
            return "Tech"
        return "Tech"  # 已通过关键词过滤，默认归为Tech

    def _domain_time_filter(self, markets: list) -> tuple:
        """
        双重预过滤：领域过滤 + 时间窗口优先级排序

        返回 (all_qualified, priority_first_sorted)
        - all_qualified: 通过领域过滤的全部市场
        - 按时间排序：临期市场优先，同时保留非临期市场（宽松模式）
        """
        df = self.cfg.domain_filter
        cat_set = {c.lower() for c in df.allowed_categories}
        kw_upper = [k.upper() for k in df.title_keywords]

        qualified = []
        for m in markets:
            cat_ok = m.category.lower() in cat_set
            text_upper = f"{m.question} {m.description}".upper()
            kw_ok = any(kw in text_upper for kw in kw_upper)
            if not (cat_ok or kw_ok):
                continue
            qualified.append(m)

        if not qualified:
            return [], []

        # 时间窗口排序
        max_h = df.max_hours_to_close
        priority, rest = [], []
        for m in qualified:
            days = m.days_to_close
            if days is not None and days * 24 <= max_h:
                priority.append(m)
            else:
                rest.append(m)

        # 临期优先，其余按流动性降序
        priority.sort(key=lambda m: m.days_to_close or 9999)
        rest.sort(key=lambda m: -(m.liquidity_usd or 0))

        sorted_markets = priority + (rest if df.allow_beyond_time_window else [])

        logger.info(
            f"领域+时间过滤: {len(markets)} → {len(sorted_markets)} 个市场"
            f"（临期{len(priority)}个 + 非临期{len(rest)}个）"
        )
        return sorted_markets, priority

    # ─────────────────────────────────────────
    # 主扫描入口
    # ─────────────────────────────────────────

    def scan(self, markets: list) -> list:
        """
        Hybrid 混合扫描：
          1. 领域+时间预过滤（只处理 AI/科技/Crypto 市场）
          2. Layer 1/2/3 语义套利扫描（大脑，主导决策）
          3. SPREAD 价差套利扫描（手脚，自动安全网）
        """
        # ── 预过滤：只处理相关领域的市场 ──
        filtered, priority = self._domain_time_filter(markets)
        if not filtered:
            logger.info("领域过滤后无候选市场，本轮跳过")
            return []

        logger.info(f"开始 Hybrid 扫描，过滤后 {len(filtered)} 个市场…")
        opportunities = []

        # ── 第一步：Layer 1 快速预筛 ──
        layer1_candidates = [m for m in filtered if self._layer1_filter(m)]
        layer3_candidates = [m for m in filtered if self._layer3_quick_filter(m)]
        candidate_ids = {m.condition_id for m in layer1_candidates + layer3_candidates}
        candidates = [m for m in filtered if m.condition_id in candidate_ids]

        logger.info(
            f"预筛结果：Layer1候选 {len(layer1_candidates)} 个，"
            f"Layer3候选 {len(layer3_candidates)} 个，"
            f"合并候选 {len(candidates)} 个"
        )

        if candidates:
            # ── 第二步：知识库批量检索 ──
            kb_result_map = {}
            for m in candidates:
                kb_result_map[m.condition_id] = self.kb.search(
                    f"{m.question} {m.category}"
                )

            # ── 第三步：LLM 语义分析（核心大脑）──
            logger.info(f"启动 LLM 语义分析（{len(candidates)} 个候选市场）…")
            llm_signals = self.llm.batch_analyze(candidates, kb_results=kb_result_map)

            # ── 第四步：逐市场综合评估 ──
            for market in candidates:
                opp = ArbitrageOpportunity(market=market)
                opp.domain = self._extract_domain(market)

                if self._layer1_filter(market):
                    opp.layer1_triggered = True

                signal = llm_signals.get(market.condition_id)
                if signal and self._layer2_filter(market, signal):
                    opp.layer2_triggered = True
                    opp.llm_signal = signal

                kb_result = kb_result_map.get(market.condition_id)
                if kb_result and self._layer3_full_filter(market, kb_result):
                    opp.layer3_triggered = True
                    opp.kb_result = kb_result

                if not opp.triggered_layers:
                    continue

                self._compute_recommendation(opp)
                # 将 LLM 推理结构化写入 reasoning 字段
                opp.reasoning = self._build_reasoning(opp)
                opportunities.append(opp)
                logger.info(
                    f"[Layer {opp.triggered_layers}] [{opp.domain}] "
                    f"置信度={opp.confidence_score:.2f} | {market.question[:60]}…"
                )

        # ── 第五步：SPREAD 价差套利（数学安全网，对全部过滤后市场扫描）──
        already_found = {o.market.condition_id for o in opportunities}
        spread_opps = self._scan_spread(filtered, already_found)
        opportunities.extend(spread_opps)

        # ── 第六步：负风险扫描（多选项市场 YES 价格之和 < $1.00）──
        already_found = {o.market.condition_id for o in opportunities}
        neg_risk_opps = self._scan_negative_risk(markets, already_found)
        opportunities.extend(neg_risk_opps)

        # ── 第七步：Mispriced Tail 扫描（尾部选项人为价差）──
        already_found = {o.market.condition_id for o in opportunities}
        tail_opps = self._scan_mispriced_tails(markets, already_found)
        opportunities.extend(tail_opps)

        opportunities.sort(key=lambda o: o.confidence_score, reverse=True)
        logger.info(f"Hybrid 扫描完成，共 {len(opportunities)} 个套利机会")
        return opportunities

    def _build_reasoning(self, opp) -> str:
        """
        将 LLM 信号结构化为简洁推理摘要，存入 DB 供前端展示。
        格式：[域][信号来源] 核心逻辑 + 关键证据
        """
        parts = []
        if opp.llm_signal:
            sig = opp.llm_signal
            parts.append(f"LLM判定: {sig.direction} (置信度 {sig.confidence:.0%})")
            if sig.summary:
                parts.append(f"摘要: {sig.summary}")
            if sig.key_evidence:
                parts.append("关键证据: " + "; ".join(sig.key_evidence[:3]))
            if sig.active_contract_risks:
                parts.append("合同风险: " + "; ".join(sig.active_contract_risks))
        if opp.kb_result and opp.kb_result.has_relevant_info:
            top = opp.kb_result.entries[0]
            parts.append(f"知识库: {top.source} (相关度 {top.relevance_score:.2f})")
            if top.kb_verdict:
                parts.append(f"判断: {top.kb_verdict}")
        if opp.layer1_triggered:
            days = opp.market.days_to_close
            price = opp.market.yes_price if opp.recommended_side == "YES" else opp.market.no_price
            parts.append(f"L1临期: 价格={price:.4f}, 剩余{days:.1f}天" if days else f"L1临期: 价格={price:.4f}")
        return "\n".join(parts) if parts else opp.rationale[:500]

    def _scan_spread(self, markets: list, already_found: set) -> list:
        """运行 SPREAD 策略，仅返回新发现的机会"""
        new_opps = []
        for market in markets:
            if market.condition_id in already_found:
                continue
            sig = self.spread.evaluate(market)
            if not sig:
                continue
            opp = ArbitrageOpportunity(market=market)
            opp.spread_signal = sig
            opp.recommended_side = sig.direction
            opp.confidence_score = sig.confidence
            opp.domain = self._extract_domain(market)
            opp.rationale = sig.rationale
            opp.reasoning = sig.rationale
            new_opps.append(opp)
            logger.info(
                f"[SPREAD] [{opp.domain}] 置信度={sig.confidence:.2f} | "
                f"{market.question[:60]}…"
            )
        return new_opps

    # ─────────────────────────────────────────
    # Layer 1：结算前捡漏
    # ─────────────────────────────────────────

    @staticmethod
    def _layer1_annualized_roi(price: float, days: float) -> float:
        """
        计算买入该价格 token 的年化收益率。
        公式：(1/price - 1) × (365/days)
        示例：YES=0.95，3天到期 → (1/0.95-1)×(365/3) ≈ 6.44 = 644% 年化
        """
        if days <= 0 or price <= 0:
            return float("inf")
        return ((1.0 / price) - 1.0) * (365.0 / days)

    def _spread_ok(self, market: Market) -> bool:
        """
        检查隐含价差是否在可接受范围内。
        价差过高（yes+no-1 > max_spread_pct）说明 Orderbook 深度不足，
        买入后实际成交价会显著高于 API 报价，套利空间被侵蚀。
        """
        return market.spread <= self.cfg.scan.max_spread_pct

    def _layer1_filter(self, market: Market) -> bool:
        """
        筛选条件：
        1. YES 或 NO 价格在 [settlement_min_price, settlement_max_price] 区间
        2. 距结算时间在 days_to_close_max 以内
        3. 年化收益率 >= min_annualized_roi（过滤即将到期但价格虚高的市场）
        4. 绝对边际 >= min_absolute_edge（防止高年化幻觉掩盖真实风险）
        5. 隐含价差 <= max_spread_pct（防止流动性陷阱）
        """
        sc = self.cfg.scan
        yes_in = sc.settlement_min_price <= market.yes_price <= sc.settlement_max_price
        no_in = sc.settlement_min_price <= market.no_price <= sc.settlement_max_price
        if not (yes_in or no_in):
            return False

        days = market.days_to_close
        if sc.days_to_close_max is not None:
            if days is None or days > sc.days_to_close_max:
                return False

        price = market.yes_price if yes_in else market.no_price

        # 年化收益率校验：确保在时间成本意义上仍有吸引力
        if days is not None and days > 0:
            roi = self._layer1_annualized_roi(price, days)
            if roi < sc.min_annualized_roi:
                return False

        # 绝对边际校验：防止"在压路机前捡硬币"
        # 年化ROI被天数杠杆放大，极具欺骗性（0.99价格1天到期→年化700%+，但绝对利润仅1%）
        # 连续19次赢才能弥补1次归零；必须要求足够的绝对上行空间
        abs_edge = (1.0 / price) - 1.0
        if abs_edge < sc.min_absolute_edge:
            logger.debug(
                f"[L1] 绝对边际不足跳过（price={price:.4f}，abs_edge={abs_edge:.2%} < "
                f"min={sc.min_absolute_edge:.2%}）: {market.question[:50]}"
            )
            return False

        # 价差校验：过滤 Orderbook 深度不足的市场
        if not self._spread_ok(market):
            logger.debug(
                f"[L1] 价差过高跳过（spread={market.spread:.3f}）: {market.question[:50]}"
            )
            return False

        return True

    # ─────────────────────────────────────────
    # Layer 2：LLM 语义套利
    # ─────────────────────────────────────────

    def _layer2_filter(self, market: Market, signal: SemanticSignal) -> bool:
        """
        筛选条件：
        1. LLM 方向明确（非 NEUTRAL），置信度 >= 阈值
           （LOW 质量来源因 SYSTEM_PROMPT 约束 confidence<=0.65，is_actionable 自动过滤）
        2. LLM 判定概率与市场定价存在足够大的背离（price_divergence_min）
        3. 存在至少一个 TYPE-E 信息滞后信号时，允许略低的背离门槛（×0.7）
        """
        sc = self.cfg.scan

        if not signal.is_actionable:
            return False

        if signal.direction == "YES":
            llm_prob = signal.yes_probability
            market_price = market.yes_price
        else:
            llm_prob = signal.no_probability
            market_price = market.no_price

        divergence = llm_prob - market_price

        # TYPE-E（信息滞后）命中时，套利逻辑更强，放宽背离门槛
        has_type_e = bool(signal.contract_risk_flags.get("TYPE_E"))
        threshold = sc.price_divergence_min * (0.7 if has_type_e else 1.0)

        return divergence >= threshold

    # ─────────────────────────────────────────
    # Layer 3：冷门科技/AI 市场
    # ─────────────────────────────────────────

    def _layer3_quick_filter(self, market: Market) -> bool:
        """
        快速预筛：类别关键词匹配 + 低流动性 + 价差可接受。
        低流动性市场尤其容易出现价差陷阱，此处提前过滤。
        """
        sc = self.cfg.scan
        text = f"{market.question} {market.category} {market.description}".lower()
        keyword_match = any(kw.lower() in text for kw in sc.niche_category_keywords)
        low_liquidity = market.liquidity_usd <= sc.niche_max_liquidity_usd
        if not (keyword_match and low_liquidity):
            return False
        # 冷门市场价差检查：低流动性 + 价差过大 = 无法以报价成交
        if not self._spread_ok(market):
            logger.debug(
                f"[L3] 价差过高跳过（spread={market.spread:.3f}）: {market.question[:50]}"
            )
            return False
        return True

    def _layer3_full_filter(self, market: Market, kb_result: KBSearchResult) -> bool:
        """
        完整第三层判断：冷门科技/AI 市场 + 知识库信息优势。

        触发逻辑（优先级从高到低）：
          A. 知识库命中 + 相关度 >= layer3_min_kb_relevance → 直接触发（最强信号）
          B. 知识库命中但相关度不足 + 价格偏离 >= 0.20 → 条件触发
          C. 知识库无命中 + 价格偏离 >= 0.20 → 宽松触发（仅依赖关键词判断）
        """
        if not self._layer3_quick_filter(market):
            return False

        sc = self.cfg.scan
        price_deviation = max(
            abs(market.yes_price - 0.5),
            abs(market.no_price - 0.5),
        )

        if kb_result.has_relevant_info:
            top_score = kb_result.entries[0].relevance_score
            # 知识库强命中：直接触发
            if top_score >= sc.layer3_min_kb_relevance:
                return True
            # 知识库弱命中：需要价格偏离辅助确认
            return price_deviation >= 0.20

        # 知识库无命中：退化为纯关键词 + 价格偏离
        return price_deviation >= 0.20

    # ─────────────────────────────────────────
    # 综合置信度与推荐计算
    # ─────────────────────────────────────────

    def _compute_recommendation(self, opp: ArbitrageOpportunity) -> None:
        """
        根据触发层叠加计算推荐方向、置信度和逻辑说明。
        结果写入 opp 对象（就地修改）。
        """
        market = opp.market
        rationale_parts: list[str] = []
        score = 0.0

        # ---- Layer 1 贡献 ----
        if opp.layer1_triggered:
            sc = self.cfg.scan
            yes_in = sc.settlement_min_price <= market.yes_price <= sc.settlement_max_price
            side = "YES" if yes_in else "NO"
            price = market.yes_price if yes_in else market.no_price
            opp.recommended_side = side
            days = market.days_to_close
            days_str = f"{days:.1f}" if days else "?"
            abs_edge = (1.0 / price) - 1.0

            # 年化 ROI 动态权重：ROI 越高贡献越大（上限 0.45）
            base_l1 = 0.35
            if days and days > 0:
                roi = self._layer1_annualized_roi(price, days)
                # ROI 超过门槛部分按比例加分，每额外 100% 年化加 0.02，上限 0.10
                roi_bonus = min((roi - sc.min_annualized_roi) / sc.min_annualized_roi * 0.05, 0.10)
                score += base_l1 + max(roi_bonus, 0)
                rationale_parts.append(
                    f"[L1-时间维度] {side} 价格={price:.4f}，"
                    f"距结算 {days_str} 天，年化收益率 {roi:.0%}，绝对边际={abs_edge:.2%}"
                )
            else:
                score += base_l1
                rationale_parts.append(
                    f"[L1-时间维度] {side} 价格={price:.4f}，距结算 {days_str} 天，绝对边际={abs_edge:.2%}"
                )

            # 高价区L1独立触发惩罚：价格>l1_standalone_max_price 且无L2确认时
            # 绝对边际极小（<5%），一次黑天鹅即可归零，必须LLM加持才能全权重
            if not opp.layer2_triggered and price > sc.l1_standalone_max_price:
                score *= 0.40
                rationale_parts.append(
                    f"[L1-高价惩罚] 价格={price:.4f} > {sc.l1_standalone_max_price:.2f}，"
                    f"无LLM确认，置信度降权至40%（防止在压路机前捡硬币）"
                )

        # ---- Layer 2 贡献 ----
        if opp.layer2_triggered and opp.llm_signal:
            sig = opp.llm_signal
            score += 0.35 * sig.confidence
            opp.recommended_side = sig.direction  # LLM 信号覆盖或确认方向
            market_price = market.yes_price if sig.direction == "YES" else market.no_price
            llm_prob = sig.yes_probability if sig.direction == "YES" else sig.no_probability
            divergence = llm_prob - market_price

            src_label = f"来源质量={sig.resolution_source_quality}"
            rationale_parts.append(
                f"[L2-语义维度] LLM→{sig.direction} 概率={llm_prob:.0%}，"
                f"市场价={market_price:.4f}，背离=+{divergence:.0%}，"
                f"置信度={sig.confidence:.0%}，{src_label}"
            )
            rationale_parts.append(f"  摘要：{sig.summary}")
            if sig.key_evidence:
                rationale_parts.append(
                    "  关键依据：" + "；".join(sig.key_evidence[:3])
                )
            # 展示合同风险标记（帮助用户理解风险来源）
            if sig.active_contract_risks:
                rationale_parts.append(
                    "  合同风险：" + "；".join(sig.active_contract_risks)
                )

        # ---- Layer 3 贡献 ----
        if opp.layer3_triggered:
            base_l3 = 0.20
            score += base_l3
            if opp.kb_result and opp.kb_result.has_relevant_info:
                top_entry = opp.kb_result.entries[0]
                # KB 命中按相关度加分（上限额外 +0.15）
                kb_bonus = top_entry.relevance_score * 0.15
                score += kb_bonus
                verdict_str = f"  我的判断：{top_entry.kb_verdict}" if top_entry.kb_verdict else ""
                rationale_parts.append(
                    f"[L3-领域维度] 知识库命中（来源={top_entry.source}，"
                    f"相关度={top_entry.relevance_score:.2f}）{verdict_str}"
                )
            else:
                rationale_parts.append(
                    "[L3-领域维度] 低流动性科技/AI 市场（知识库无命中，依赖关键词判断）"
                )

        # 多层叠加奖励
        if len(opp.triggered_layers) >= 2:
            score = min(score * 1.2, 1.0)
            rationale_parts.append(
                f"[多层叠加] 触发 {len(opp.triggered_layers)} 层信号，置信度提升"
            )

        opp.confidence_score = min(score, 1.0)
        opp.rationale = "\n".join(rationale_parts)

        # 若方向仍未确定，从价格中推断
        if not opp.recommended_side:
            opp.recommended_side = (
                "YES" if market.yes_price >= market.no_price else "NO"
            )

        # ── 计算 Walk-the-Book 有效成交价 & 滑点 ──
        if opp.recommended_side != "BOTH":
            eff_price, slippage = market.calc_effective_price(
                opp.recommended_side, opp.recommended_size_usdc
            )
            opp.effective_entry_price = eff_price
            opp.slippage_pct = slippage
            if slippage > 0.001:
                opp.rationale += (
                    f"\n[滑点成本] Ask={market.yes_price if opp.recommended_side=='YES' else market.no_price:.4f}"
                    f" → 有效成交价={eff_price:.4f}（+{slippage:.2%} 滑点）"
                )
        else:
            # BOTH 方向：取双边平均
            eff_yes, slip_yes = market.calc_effective_price("YES", opp.recommended_size_usdc / 2)
            eff_no, slip_no = market.calc_effective_price("NO", opp.recommended_size_usdc / 2)
            opp.effective_entry_price = (eff_yes + eff_no) / 2
            opp.slippage_pct = (slip_yes + slip_no) / 2

        # Gas 费用（固定虚拟成本）
        opp.gas_fee_usdc = self.cfg.simulation.virtual_gas_fee_usdc

    # ─────────────────────────────────────────
    # 负风险扫描（Negative Risk）
    # ─────────────────────────────────────────

    def _scan_negative_risk(self, markets: list, already_found: set) -> list:
        """
        负风险扫描：多选项市场中所有选项 YES 价格之和 < $1.00 时，
        理论上同时买入所有选项可锁定无风险收益。

        更高级的策略是寻找 "Mispriced Tails"（见 _scan_mispriced_tails）。
        此函数专注于检测真正的 negative risk（总价和 < 1.00）。
        """
        nrc = self.cfg.negative_risk
        if not nrc.enabled:
            return []

        found = []
        for market in markets:
            if market.condition_id in already_found:
                continue

            # 只处理多选项市场（3个或以上 token）
            if not market.is_multi_outcome:
                continue

            total = market.all_outcomes_sum
            if total >= nrc.max_yes_sum:
                continue

            margin = 1.0 - total
            confidence = min(margin / 0.05, 1.0) * 0.90

            opp = ArbitrageOpportunity(market=market)
            opp._strategy_override = "NEG_RISK"
            opp.recommended_side = "BOTH"
            opp.confidence_score = confidence
            opp.domain = self._extract_domain(market)

            outcomes_str = ", ".join(
                f"{name}={price:.4f}" for name, price in market.multi_tokens[:5]
            )
            opp.rationale = (
                f"[NEG-RISK-负风险] 所有选项 YES 价格之和={total:.4f} < 1.00，"
                f"无风险套利空间={margin:.2%}；"
                f"选项：{outcomes_str}；"
                f"建议同时买入所有选项，无论哪个结果触发均可获利"
            )
            opp.reasoning = opp.rationale
            opp.gas_fee_usdc = self.cfg.simulation.virtual_gas_fee_usdc * len(market.multi_tokens)

            found.append(opp)
            logger.info(
                f"[NEG-RISK] 负风险机会 sum={total:.4f} margin={margin:.2%} | "
                f"{market.question[:60]}…"
            )

        return found

    # ─────────────────────────────────────────
    # Mispriced Tail 扫描
    # ─────────────────────────────────────────

    def _scan_mispriced_tails(self, markets: list, already_found: set) -> list:
        """
        寻找定价错误的"尾部"选项（Mispriced Tails）。

        当某个冷门选项流动性极差时，往往出现瞬时人为价差——
        这是专业套利者最应捕捉的信号，通常在几秒内被机器人修正。

        触发条件（同时满足）：
          1. YES 价格 < mispriced_tail_max_price（例如 8%）
          2. 价差/价格比率 > mispriced_tail_min_spread_ratio（例如 2x）
             即 (yes+no-1) > yes_price * 2，说明 bid-ask 极宽
          3. 流动性 < mispriced_tail_max_liquidity_usd（冷门市场）
        """
        nrc = self.cfg.negative_risk
        if not nrc.enabled:
            return []

        found = []
        for market in markets:
            if market.condition_id in already_found:
                continue

            # 检查 YES 侧是否为 tail
            for side, price, other_price in [
                ("YES", market.yes_price, market.no_price),
                ("NO", market.no_price, market.yes_price),
            ]:
                if price > nrc.mispriced_tail_max_price:
                    continue
                if price <= 0:
                    continue

                # 流动性检查：极低流动性才是真正的尾部定价错误信号
                if market.liquidity_usd > nrc.mispriced_tail_max_liquidity_usd:
                    continue

                # 计算对侧隐含价格，判断尾部是否被低估
                # 例：YES=0.04, NO=0.85 → implied_YES = 1 - 0.85 = 0.15
                # YES 以 0.04 交易但对侧暗示它值 0.15 → 极度低估
                implied_price = max(0.001, 1.0 - other_price)
                discrepancy_ratio = implied_price / price  # > 1 = 尾部被低估

                if discrepancy_ratio < nrc.mispriced_tail_min_spread_ratio:
                    continue  # 价差不够显著，跳过

                confidence = min(0.40 + (discrepancy_ratio - 2) * 0.05, 0.70)
                spread_ratio = discrepancy_ratio  # 用于说明

                opp = ArbitrageOpportunity(market=market)
                opp._strategy_override = "TAIL_MISPRICE"
                opp.recommended_side = side
                opp.confidence_score = confidence
                opp.domain = self._extract_domain(market)
                opp.effective_entry_price, opp.slippage_pct = market.calc_effective_price(
                    side, 50.0
                )
                opp.gas_fee_usdc = self.cfg.simulation.virtual_gas_fee_usdc
                opp.rationale = (
                    f"[TAIL-MISPRICE-尾部定价错误] {side} 价格={price:.4f}（冷门尾部），"
                    f"对侧隐含价格={implied_price:.4f}，低估比={spread_ratio:.1f}x，"
                    f"流动性=${market.liquidity_usd:,.0f}（极低），"
                    f"存在瞬时人为价差套利机会（通常几秒内被机器人修正）"
                )
                opp.reasoning = opp.rationale

                found.append(opp)
                logger.info(
                    f"[TAIL-MISPRICE] {side}={price:.4f} spread_ratio={spread_ratio:.1f}x "
                    f"liq=${market.liquidity_usd:,.0f} | {market.question[:60]}…"
                )
                break  # 每个市场只记录一侧（避免重复）

        return found

    # ─────────────────────────────────────────
    # 构建订单预览（供主循环使用）
    # ─────────────────────────────────────────

    # ─────────────────────────────────────────
    # v3：组合管理分析方法
    # ─────────────────────────────────────────

    def compute_opportunity_annualized_roi(self, opp: ArbitrageOpportunity) -> Optional[float]:
        """
        计算套利机会的预期年化 ROI（用于 Hurdle Rate 过滤和换仓评估）。

        公式：(edge / entry_price) × (365 / days_to_close)
        其中 edge = win_probability - entry_price

        优先使用 LLM 估计的胜率（更准确）；Layer 1 市场无 LLM 信号时
        使用市场价 + 2% 作为保守估计。
        """
        direction = opp.recommended_side
        days = opp.market.days_to_close

        if days is None or days <= 0:
            return None  # 无截止时间，无法计算时间加权 ROI

        if direction == "YES":
            entry_price = opp.market.yes_price
            win_prob = (
                opp.llm_signal.yes_probability
                if opp.llm_signal
                else min(entry_price + 0.02, 0.99)
            )
        elif direction == "NO":
            entry_price = opp.market.no_price
            win_prob = (
                opp.llm_signal.no_probability
                if opp.llm_signal
                else min(entry_price + 0.02, 0.99)
            )
        else:
            # BOTH 方向（套利锁定）：使用隐含无风险收益率
            entry_price = (opp.market.yes_price + opp.market.no_price) / 2
            win_prob = 0.92  # 负风险套利的保守预期

        if entry_price <= 0:
            return None

        edge = win_prob - entry_price
        if edge <= 0:
            return None

        return (edge / entry_price) * (365.0 / days)

    def passes_duration_hurdle(self, opp: ArbitrageOpportunity) -> bool:
        """
        资金时间成本门槛过滤（Duration Hurdle Rate）。

        规则：
          - 所有机会：年化预期 ROI ≥ hurdle_rate_annual（默认 50%）
          - days_to_close > long_duration_days（默认 30 天）：
              年化 ROI ≥ hurdle_rate_annual × long_duration_roi_multiplier
              即默认要求 ≥ 100%（长周期资金占用成本加倍）

        BOTH 方向（套利锁定型）豁免：已锁定无风险收益，无需额外筛选。
        无截止时间市场豁免：持续有效市场，不适用时间成本模型。
        """
        if opp.recommended_side == "BOTH":
            return True  # 套利锁定，豁免

        days = opp.market.days_to_close
        if days is None or days <= 0:
            return True  # 无截止时间，豁免

        cfg_p = self.cfg.portfolio
        roi = self.compute_opportunity_annualized_roi(opp)
        if roi is None:
            return False  # 无法计算，保守拒绝

        required = (
            cfg_p.hurdle_rate_annual * cfg_p.long_duration_roi_multiplier
            if days > cfg_p.long_duration_days
            else cfg_p.hurdle_rate_annual
        )

        if roi < required:
            logger.debug(
                f"[Hurdle] 拒绝（{days:.1f}天, ROI≈{roi:.0%} < 要求{required:.0%}）: "
                f"{opp.market.question[:50]}"
            )
            return False
        return True

    def evaluate_position_exit(
        self, position: dict, current_market: Market
    ) -> dict:
        """
        评估是否应主动退出某个持仓（止盈或止损）。

        止盈触发（Take Profit）：
          已实现套利空间 ≥ take_profit_edge_pct（默认 80%）

        止损触发（Stop Loss），满足任一即触发：
          A. 价格从入场价下跌 ≥ stop_loss_price_drop_pct（默认 12%）
          B. 套利空间反向 ≥ stop_loss_edge_reversal_pct（默认原始边际的 50%）

        BOTH 方向（套利锁定型）不触发：无法在二级市场单边退出。

        返回：
          {
            "should_exit": bool,
            "exit_type": "TAKE_PROFIT" | "STOP_LOSS" | None,
            "reason": str,
            "exit_price": float,
          }
        """
        cfg_p = self.cfg.portfolio
        direction = position.get("direction", "YES")

        # BOTH 方向持有至结算，不参与主动退出
        if direction == "BOTH":
            return {"should_exit": False, "exit_type": None, "reason": "", "exit_price": 0.0}

        # 使用 Bid 价格（退出时实际可卖出的价格），而非 Ask（否则高估退出价值）
        current_price = current_market.bid_price(direction)

        result = {
            "should_exit": False,
            "exit_type": None,
            "reason": "",
            "exit_price": current_price,
        }

        # 价格异常保护（结算边界由 manage_open_positions 中的 ≥0.99/≤0.01 检测处理）
        if current_price <= 0.01 or current_price >= 0.99:
            return result

        entry_price = (
            position.get("effective_entry_price") or position.get("entry_price") or current_price
        )
        win_prob = position.get("win_probability") or 0.0
        original_edge = win_prob - entry_price

        # ── 1. 止盈检测 ─────────────────────────────────────────────────
        if original_edge > 0.005:
            edge_captured = current_price - entry_price
            edge_pct = edge_captured / original_edge

            if edge_pct >= cfg_p.take_profit_edge_pct:
                result.update({
                    "should_exit": True,
                    "exit_type": "TAKE_PROFIT",
                    "reason": (
                        f"已实现 {edge_pct:.0%} 套利空间 ≥ 目标 {cfg_p.take_profit_edge_pct:.0%}"
                        f"（入场={entry_price:.4f}，当前={current_price:.4f}，"
                        f"胜率={win_prob:.0%}）"
                    ),
                    "exit_price": current_price,
                })
                return result

        # ── 2. 止损检测 ─────────────────────────────────────────────────
        if entry_price > 0:
            # 2A. 绝对价格跌幅止损
            price_drop_pct = (entry_price - current_price) / entry_price
            if price_drop_pct >= cfg_p.stop_loss_price_drop_pct:
                result.update({
                    "should_exit": True,
                    "exit_type": "STOP_LOSS",
                    "reason": (
                        f"价格从 {entry_price:.4f} 跌至 {current_price:.4f}，"
                        f"下跌 {price_drop_pct:.1%} ≥ 止损线 {cfg_p.stop_loss_price_drop_pct:.0%}"
                    ),
                    "exit_price": current_price,
                })
                return result

            # 2B. 套利空间反向止损（对大边际仓位更敏感）
            if original_edge > 0.005:
                # edge_reversal_pct > 0 表示价格向不利方向移动（反向损失）
                edge_reversal_pct = -(current_price - entry_price) / original_edge

                if edge_reversal_pct >= cfg_p.stop_loss_edge_reversal_pct:
                    result.update({
                        "should_exit": True,
                        "exit_type": "STOP_LOSS",
                        "reason": (
                            f"套利空间反向 {edge_reversal_pct:.0%} ≥ 阈值 "
                            f"{cfg_p.stop_loss_edge_reversal_pct:.0%}"
                            f"（入场={entry_price:.4f}，当前={current_price:.4f}）"
                        ),
                        "exit_price": current_price,
                    })
                    return result

        return result

    def build_order_preview(
        self,
        opp: ArbitrageOpportunity,
        size_usdc: Optional[float] = None,
    ) -> OrderPreview:
        """
        根据套利机会构建 OrderPreview，供 ClobClient.place_order() 使用。

        :param opp:       套利机会
        :param size_usdc: 覆盖默认仓位大小（None 则使用 opp.recommended_size_usdc）
        """
        actual_size = size_usdc or opp.recommended_size_usdc
        return self.clob.build_order_preview(
            market=opp.market,
            side=opp.recommended_side,
            size_usdc=actual_size,
            rationale=opp.rationale,
        )
