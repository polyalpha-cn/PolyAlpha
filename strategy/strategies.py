"""
strategy/strategies.py - TAIL / BONDING / SPREAD 策略模块

三大新策略，与原有 Layer1/2/3 叠加使用：

  TAIL    - 趋势跟踪：量价齐升时顺势买入（>60% 概率 + 换手率放量）
  BONDING - 逆势抄底：市场过度反应后买入被低估的一方
  SPREAD  - 价差套利：YES+NO 定价严重偏离 1.0 时的结构性机会

每个策略返回 StrategySignal（成功触发）或 None（不触发）。
ArbitrageEngine 在主扫描后附加调用这三个策略，并将结果合并入
ArbitrageOpportunity.strategy_signals。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Optional

from api.polymarket_client import Market
from config import AppConfig

logger = logging.getLogger(__name__)


# ─────────────────────────────────────────────
# 策略信号数据模型
# ─────────────────────────────────────────────

@dataclass
class StrategySignal:
    """单个策略的触发信号"""
    strategy: str           # "TAIL" | "BONDING" | "SPREAD"
    direction: str          # "YES" | "NO" | "BOTH"（SPREAD 正向套利时买双边）
    confidence: float       # 置信度 0-1
    rationale: str          # 触发原因说明
    entry_price: float      # 建议入场价格
    expected_win_prob: float  # 预期胜率估计


# ─────────────────────────────────────────────
# TAIL 策略：趋势跟踪
# ─────────────────────────────────────────────

class TailStrategy:
    """
    TAIL - 趋势跟踪策略

    逻辑：当市场已有明显倾向（YES 或 NO 价格 >= min_price）且
    近期成交量活跃（换手率 >= min_volume_ratio）时，顺势买入领先方。

    换手率 = volume_24h_usd / liquidity_usd，代理"近期资金是否在积极
    推动价格"。换手率高 + 价格高 = 市场在形成共识，胜算较高。

    参数（来自 AppConfig.tail）：
      min_price         : 价格下限（0.60）
      min_volume_ratio  : 换手率下限（0.10 = 10%）
      confidence_scale  : 最大置信度天花板（0.85）
    """

    def __init__(self, cfg: AppConfig):
        self.cfg = cfg

    def evaluate(self, market: Market) -> Optional[StrategySignal]:
        tc = self.cfg.tail
        if not tc.enabled:
            return None

        # 流动性/价差过滤
        if market.spread > self.cfg.scan.max_spread_pct:
            return None

        # 价格趋势检查
        yes_ok = market.yes_price >= tc.min_price
        no_ok = market.no_price >= tc.min_price
        if not (yes_ok or no_ok):
            return None

        # 换手率检查（代理量价信号）
        volume_ratio = (
            market.volume_24h_usd / market.liquidity_usd
            if market.liquidity_usd > 0
            else 0.0
        )
        if volume_ratio < tc.min_volume_ratio:
            return None

        # 选择概率更高的方向
        if yes_ok and (not no_ok or market.yes_price >= market.no_price):
            direction, price = "YES", market.yes_price
        else:
            direction, price = "NO", market.no_price

        # 置信度：价格偏离 min_price 越多 + 换手率越高 → 置信度越高
        price_score = min((price - tc.min_price) / (1.0 - tc.min_price), 1.0)
        vol_score = min(volume_ratio / (tc.min_volume_ratio * 4), 1.0)
        raw_confidence = 0.55 * price_score + 0.45 * vol_score
        confidence = min(raw_confidence * tc.confidence_scale, tc.confidence_scale)

        # 胜率估计：市场价格 + 量价信号微调
        expected_win_prob = min(price + 0.03 * vol_score, 0.99)

        logger.debug(
            f"[TAIL] 触发 {direction}={price:.4f}  "
            f"换手率={volume_ratio:.1%}  置信度={confidence:.2f} | "
            f"{market.question[:50]}"
        )

        return StrategySignal(
            strategy="TAIL",
            direction=direction,
            confidence=confidence,
            rationale=(
                f"[TAIL-趋势跟踪] {direction} 价格={price:.4f}（趋势线≥{tc.min_price:.0%}），"
                f"24h换手率={volume_ratio:.1%}（动能阈值≥{tc.min_volume_ratio:.0%}），"
                f"量价双确认信号"
            ),
            entry_price=price,
            expected_win_prob=expected_win_prob,
        )


# ─────────────────────────────────────────────
# BONDING 策略：逆势抄底
# ─────────────────────────────────────────────

class BondingStrategy:
    """
    BONDING - 逆势策略（过度反应后抄底）

    逻辑：当市场在短期内价格骤降（相比最近几次扫描），说明可能出现
    过度反应（panic selling）。如果该方向价格还落在"逆势区间"
    （0.20 ~ 0.45），则认为有均值回归机会，买入被低估方。

    触发条件：
    1. 价格落在 contrarian_zone（0.20-0.45）：非极端低价，说明市场还
       没完全放弃，只是过度悲观
    2. 近期价格下跌 >= min_price_drop（相比 market_history 记录）
    3. 24h 成交量 >= min_volume_usd：有足够的市场参与度

    注意：若 market_history 无历史数据，则仅使用价格区间和成交量
    做宽松触发（置信度降低 30%）。

    参数（来自 AppConfig.bonding）：
      min_price_drop          : 骤降幅度下限（0.10 = 10%）
      contrarian_zone_low/high: 逆势区间（0.20-0.45）
      min_volume_usd          : 最低 24h 成交量
      confidence_scale        : 最大置信度天花板（0.70）
      history_lookback_scans  : 查历史多少次扫描
    """

    def __init__(self, cfg: AppConfig):
        self.cfg = cfg

    def evaluate(
        self,
        market: Market,
        price_history: Optional[list[dict]] = None,
        has_negative_news: bool = False,
    ) -> Optional[StrategySignal]:
        """
        :param price_history: 从 market_history 表查出的历史记录列表
                              格式：[{"yes_price": ..., "no_price": ..., "scan_time": ...}, ...]
                              按时间倒序排列，最新在前。
                              为 None 或空 → 仅做区间+成交量判断（无历史信号）
        :param has_negative_news: LLM或外部检测到负面基本面新闻时设为True
                                  触发新闻熔断，禁止执行逆势抄底
                                  核心逻辑：事件驱动市场的急跌通常是基本面恶化（接飞刀），
                                  而非传统市场的情绪性抛售（可均值回归），两者必须区分
        """
        bc = self.cfg.bonding
        if not bc.enabled:
            return None

        # 新闻熔断：检测到负面基本面消息时立即终止抄底逻辑
        # Polymarket急跌≥10%通常意味着有决定性的负面新闻出现，此时抄底等同接飞刀
        # 只有无基本面利空的流动性砸盘（买家暂时撤离）才值得逆势买入
        if has_negative_news and bc.news_circuit_breaker:
            logger.info(
                f"[BONDING-熔断] 检测到负面基本面新闻，禁止逆势抄底: {market.question[:60]}"
            )
            return None

        # 流动性/价差过滤
        if market.spread > self.cfg.scan.max_spread_pct:
            return None

        # 最低成交量过滤
        if market.volume_24h_usd < bc.min_volume_usd:
            return None

        # 检查哪侧落在逆势区间
        yes_contrarian = bc.contrarian_zone_low <= market.yes_price <= bc.contrarian_zone_high
        no_contrarian = bc.contrarian_zone_low <= market.no_price <= bc.contrarian_zone_high
        if not (yes_contrarian or no_contrarian):
            return None

        direction = "YES" if yes_contrarian else "NO"
        current_price = market.yes_price if direction == "YES" else market.no_price

        # 历史价格骤降检测
        has_drop_signal = False
        drop_magnitude = 0.0
        has_history = False

        if price_history:
            lookback = price_history[: bc.history_lookback_scans]
            if lookback:
                has_history = True
                # 取历史区间内该方向价格的最高值作为参考
                hist_prices = [
                    h["yes_price"] if direction == "YES" else h["no_price"]
                    for h in lookback
                ]
                hist_max = max(hist_prices)
                if hist_max > 0:
                    drop_magnitude = (hist_max - current_price) / hist_max
                    has_drop_signal = drop_magnitude >= bc.min_price_drop

        # 无历史：宽松触发（置信度打折，但仍有机会值得追踪）
        if not has_history:
            # 没有历史数据时：仅靠区间 + 成交量做宽松判断
            # 使用"价格中轴偏离度"作为代理（越靠近 contrarian_zone 中心越可信）
            zone_mid = (bc.contrarian_zone_low + bc.contrarian_zone_high) / 2
            dist_from_mid = abs(current_price - zone_mid) / (
                (bc.contrarian_zone_high - bc.contrarian_zone_low) / 2
            )
            confidence = (1.0 - dist_from_mid) * bc.confidence_scale * 0.60  # 30% 折扣
            rationale_suffix = "（无历史数据，仅区间+成交量触发）"
        elif not has_drop_signal:
            return None  # 有历史但没有骤降 → 不触发
        else:
            # 有历史且检测到骤降：置信度与跌幅正相关
            drop_score = min(drop_magnitude / (bc.min_price_drop * 3), 1.0)
            vol_score = min(
                market.volume_24h_usd / (bc.min_volume_usd * 5), 1.0
            )
            raw_confidence = 0.6 * drop_score + 0.4 * vol_score
            confidence = min(raw_confidence * bc.confidence_scale, bc.confidence_scale)
            rationale_suffix = f"（近{bc.history_lookback_scans}次扫描骤降 {drop_magnitude:.1%}）"

        # 胜率估计：逆势策略偏保守，目标是均值回归至 0.50
        expected_win_prob = min(current_price + 0.15, 0.65)

        logger.debug(
            f"[BONDING] 触发 {direction}={current_price:.4f}  "
            f"骤降={drop_magnitude:.1%}  置信度={confidence:.2f} | "
            f"{market.question[:50]}"
        )

        return StrategySignal(
            strategy="BONDING",
            direction=direction,
            confidence=confidence,
            rationale=(
                f"[BONDING-逆势抄底] {direction} 价格={current_price:.4f}"
                f"（逆势区间 {bc.contrarian_zone_low:.0%}-{bc.contrarian_zone_high:.0%}），"
                f"24h成交量=${market.volume_24h_usd:,.0f} {rationale_suffix}"
            ),
            entry_price=current_price,
            expected_win_prob=expected_win_prob,
        )


# ─────────────────────────────────────────────
# SPREAD 策略：价差套利
# ─────────────────────────────────────────────

class SpreadStrategy:
    """
    SPREAD - 价差套利策略

    在完美的二元预测市场中，YES 价格 + NO 价格应等于 1.0（不含手续费）。
    当两者之和显著偏离 1.0 时，存在结构性套利机会：

    场景 A - 正向套利（sum < 1 - arb_threshold）：
      同时买入 YES 和 NO，无论结果如何均可获利。
      示例：YES=0.45, NO=0.48, sum=0.93 → 买双边，最终获得 $1 / $0.93 ≈ 7.5% 无风险收益

    场景 B - 单边高估（sum > 1 + overpriced_threshold）：
      其中一侧被高估，买入较低价格的那侧（相对更便宜）。
      示例：YES=0.70, NO=0.45, sum=1.15 → NO 被低估，买 NO（期待回归）

    参数（来自 AppConfig.spread）：
      arb_threshold        : 正向套利触发阈值（0.05）
      overpriced_threshold : 单边高估触发阈值（0.08）
      min_liquidity_usd    : 最低流动性（确保可以实际成交）
    """

    def __init__(self, cfg: AppConfig):
        self.cfg = cfg

    def evaluate(self, market: Market) -> Optional[StrategySignal]:
        sc_spread = self.cfg.spread
        if not sc_spread.enabled:
            return None

        # 最低流动性过滤
        if market.liquidity_usd < sc_spread.min_liquidity_usd:
            return None

        yes, no = market.yes_price, market.no_price
        total = yes + no

        # ── 场景 A：正向套利（双边同时买入）──
        if total < 1.0 - sc_spread.arb_threshold:
            gross_return = (1.0 / total) - 1.0
            # 模拟双边滑点成本：冷门市场订单簿稀疏，每侧实际成交价劣于报价
            # 双边都有滑点损耗，净收益必须覆盖全部摩擦才算真实无风险套利
            total_slippage = 2.0 * sc_spread.simulated_slippage_per_side
            net_guaranteed_return = gross_return - total_slippage

            # 若净收益≤0，说明"无风险套利"在实盘中被滑点吃平，直接跳过
            if net_guaranteed_return <= 0:
                logger.debug(
                    f"[SPREAD-A] 滑点吃平跳过：gross={gross_return:.2%} "
                    f"slippage={total_slippage:.2%} net={net_guaranteed_return:.2%} | "
                    f"{market.question[:50]}"
                )
                return None

            confidence = min(
                (sc_spread.arb_threshold - (1.0 - total)) / sc_spread.arb_threshold * 0.8
                + (1.0 - total) / 0.20,
                0.95,
            )
            logger.debug(
                f"[SPREAD-A] YES+NO={total:.4f}<{1 - sc_spread.arb_threshold:.2f}  "
                f"毛收益={gross_return:.1%} 滑点={total_slippage:.1%} 净收益={net_guaranteed_return:.1%} | "
                f"{market.question[:50]}"
            )
            return StrategySignal(
                strategy="SPREAD",
                direction="BOTH",
                confidence=confidence,
                rationale=(
                    f"[SPREAD-正向套利] YES={yes:.4f} + NO={no:.4f} = {total:.4f} < "
                    f"{1 - sc_spread.arb_threshold:.2f}，"
                    f"毛收益={gross_return:.1%}，含滑点({total_slippage:.1%})后"
                    f"净锁定收益={net_guaranteed_return:.1%}"
                ),
                entry_price=total / 2,      # 双边平均成本
                expected_win_prob=0.99,     # 几乎确定盈利
            )

        # ── 场景 B：单边高估（买入低估方）──
        if total > 1.0 + sc_spread.overpriced_threshold:
            overpricing = total - 1.0
            # 买入价格较低（更便宜）的一侧
            if yes <= no:
                direction, entry_price, other_price = "YES", yes, no
            else:
                direction, entry_price, other_price = "NO", no, yes

            confidence = min(
                overpricing / (sc_spread.overpriced_threshold * 3) * 0.75,
                0.75,
            )
            logger.debug(
                f"[SPREAD-B] YES+NO={total:.4f}>{1 + sc_spread.overpriced_threshold:.2f}  "
                f"买{direction}={entry_price:.4f} | {market.question[:50]}"
            )
            return StrategySignal(
                strategy="SPREAD",
                direction=direction,
                confidence=confidence,
                rationale=(
                    f"[SPREAD-单边高估] YES={yes:.4f} + NO={no:.4f} = {total:.4f}，"
                    f"超出正常水平 {overpricing:.1%}；"
                    f"买入相对低估方 {direction}={entry_price:.4f}（对侧 {other_price:.4f} 明显高估）"
                ),
                entry_price=entry_price,
                expected_win_prob=min(entry_price + 0.10, 0.85),
            )

        return None
