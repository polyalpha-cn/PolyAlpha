"""
strategy/auto_tuner.py - 策略阈值自动迭代器（基于胜率）

功能：
  根据各策略近期实际胜率，自动调整入场阈值，实现闭环自适应：
  - 胜率 < target - tolerance → 收紧阈值（减少误触发）
  - 胜率 > target + tolerance → 放宽阈值（捕捉更多机会）
  - 处于容忍带内 → 不调整

支持策略标签：
  TAIL     → tail.min_price（提高 → 减少入场；降低 → 增加入场）
  BONDING  → bonding.min_price_drop（提高 → 减少入场）
  SPREAD   → spread.overpriced_threshold（提高 → 减少入场）
  L1       → scan.settlement_min_price（提高 → 收紧）
  L2       → scan.llm_confidence_threshold（提高 → 收紧）
  L3       → scan.layer3_min_kb_relevance（提高 → 收紧）

调用方式：
  from strategy.auto_tuner import StrategyAutoTuner
  tuner = StrategyAutoTuner(ledger)
  changes = tuner.tune(min_sample=10)
  tuner.apply(changes)          # 写入 config_overrides.json
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from typing import Optional

from config import AppConfig, CONFIG
from simulation.paper_ledger import PaperLedger

logger = logging.getLogger(__name__)

OVERRIDES_PATH = "config_overrides.json"


# ─────────────────────────────────────────────
# 调整规则定义
# ─────────────────────────────────────────────

@dataclass
class TuneRule:
    """单条调整规则：胜率偏低 → 如何调整参数"""
    strategy: str           # 对应的策略标签（可用 + 连接多标签）
    param: str              # config 参数路径，如 "tail.min_price"
    current_getter: object  # callable(cfg) → 当前值
    target_win_rate: float  # 目标胜率（默认 0.60）
    tolerance: float        # 死区宽度（默认 ±0.10）
    step_tighten: float     # 胜率偏低时的调整步长（通常为正，使阈值更严格）
    step_relax: float       # 胜率偏高时的调整步长（通常为负，使阈值更宽松）
    min_value: float        # 参数下限（防止过度放宽）
    max_value: float        # 参数上限（防止过度收紧）
    description: str        # 可读说明


_DEFAULT_RULES: list[TuneRule] = [
    TuneRule(
        strategy="SPREAD",
        param="spread.overpriced_threshold",
        current_getter=lambda cfg: cfg.spread.overpriced_threshold,
        target_win_rate=0.65,
        tolerance=0.10,
        step_tighten=+0.02,
        step_relax=-0.02,
        min_value=0.03,
        max_value=0.20,
        description="SPREAD 单边高估触发阈值",
    ),
    TuneRule(
        strategy="L1",
        param="scan.settlement_min_price",
        current_getter=lambda cfg: cfg.scan.settlement_min_price,
        target_win_rate=0.70,
        tolerance=0.10,
        step_tighten=+0.02,
        step_relax=-0.02,
        min_value=0.80,
        max_value=0.97,
        description="Layer1 结算前价格下限",
    ),
    TuneRule(
        strategy="L2",
        param="scan.llm_confidence_threshold",
        current_getter=lambda cfg: cfg.scan.llm_confidence_threshold,
        target_win_rate=0.65,
        tolerance=0.10,
        step_tighten=+0.03,
        step_relax=-0.03,
        min_value=0.65,
        max_value=0.95,
        description="Layer2 LLM 置信度门槛",
    ),
]


# ─────────────────────────────────────────────
# 自动调整器主类
# ─────────────────────────────────────────────

@dataclass
class TuneChange:
    """一条调整建议"""
    param: str
    strategy: str
    old_value: float
    new_value: float
    win_rate: float
    sample_count: int
    direction: str    # "TIGHTEN" | "RELAX" | "HOLD"
    reason: str


class StrategyAutoTuner:
    """
    基于胜率的策略阈值自动调整器。

    使用方式：
        ledger = PaperLedger(CONFIG)
        tuner = StrategyAutoTuner(ledger, cfg=CONFIG)
        changes = tuner.tune(min_sample=10, days=30)
        if changes:
            tuner.apply(changes)    # 写入 config_overrides.json
    """

    def __init__(
        self,
        ledger: PaperLedger,
        cfg: AppConfig = CONFIG,
        rules: Optional[list[TuneRule]] = None,
    ):
        self.ledger = ledger
        self.cfg = cfg
        self.rules = rules or _DEFAULT_RULES

    def tune(
        self,
        min_sample: int = 10,
        days: int = 30,
    ) -> list[TuneChange]:
        """
        对每条规则评估胜率并计算调整建议。

        :param min_sample: 最少样本数（低于此值不调整，避免过拟合）
        :param days:       统计窗口（天）
        :return:           建议调整列表（HOLD 方向的建议会被过滤掉）
        """
        strategy_stats = self.ledger.get_strategy_stats(days=days)
        changes: list[TuneChange] = []

        for rule in self.rules:
            # 匹配策略标签（支持前缀匹配，如 "L1" 匹配 "L1+L2"）
            matched_stats = self._match_strategy_stats(rule.strategy, strategy_stats)
            if not matched_stats:
                logger.debug(f"[AutoTuner] {rule.strategy} 无历史数据，跳过 {rule.param}")
                continue

            # 聚合多个匹配标签的统计
            total_wins = sum(s["wins"] for s in matched_stats.values())
            total_count = sum(s["count"] for s in matched_stats.values())
            if total_count < min_sample:
                logger.debug(
                    f"[AutoTuner] {rule.strategy} 样本不足 "
                    f"({total_count}<{min_sample})，跳过 {rule.param}"
                )
                continue

            win_rate = total_wins / total_count if total_count > 0 else None
            if win_rate is None:
                continue

            current_value = rule.current_getter(self.cfg)

            # 判断调整方向
            if win_rate < rule.target_win_rate - rule.tolerance:
                direction = "TIGHTEN"
                raw_new = current_value + rule.step_tighten
                new_value = min(max(raw_new, rule.min_value), rule.max_value)
                reason = (
                    f"胜率 {win_rate:.1%} < 目标 {rule.target_win_rate:.1%} - "
                    f"容忍带 {rule.tolerance:.1%}，收紧阈值以减少误触发"
                )
            elif win_rate > rule.target_win_rate + rule.tolerance:
                direction = "RELAX"
                raw_new = current_value + rule.step_relax
                new_value = min(max(raw_new, rule.min_value), rule.max_value)
                reason = (
                    f"胜率 {win_rate:.1%} > 目标 {rule.target_win_rate:.1%} + "
                    f"容忍带 {rule.tolerance:.1%}，放宽阈值以捕捉更多机会"
                )
            else:
                logger.debug(
                    f"[AutoTuner] {rule.param} 胜率 {win_rate:.1%} 在目标容忍带内，保持不变"
                )
                continue

            # 如果调整后值不变（已在边界）则跳过
            if abs(new_value - current_value) < 1e-6:
                logger.debug(f"[AutoTuner] {rule.param} 已在边界，无法进一步{direction}")
                continue

            changes.append(TuneChange(
                param=rule.param,
                strategy=rule.strategy,
                old_value=round(current_value, 4),
                new_value=round(new_value, 4),
                win_rate=round(win_rate, 4),
                sample_count=total_count,
                direction=direction,
                reason=reason,
            ))
            logger.info(
                f"[AutoTuner] {rule.param}: {current_value} → {new_value}  "
                f"({direction})  胜率={win_rate:.1%}  样本={total_count}"
            )

        return changes

    def apply(self, changes: list[TuneChange], dry_run: bool = False) -> dict:
        """
        将调整建议写入 config_overrides.json。
        下次 main.py / ArbitrageEngine 启动时自动加载生效。

        :param changes: tune() 返回的调整建议列表
        :param dry_run: True 时只打印不写文件
        :return:        最终写入的 overrides dict
        """
        if not changes:
            logger.info("[AutoTuner] 无需调整，所有策略在目标范围内")
            return {}

        # 读取现有 overrides
        overrides: dict = {}
        if os.path.exists(OVERRIDES_PATH):
            try:
                with open(OVERRIDES_PATH, encoding="utf-8") as f:
                    overrides = json.load(f)
            except Exception:
                overrides = {}

        applied = []
        for c in changes:
            overrides[c.param] = c.new_value
            applied.append(
                f"  {c.param}: {c.old_value} → {c.new_value}"
                f"  [{c.direction}]  (胜率={c.win_rate:.1%}, n={c.sample_count})"
            )

        if dry_run:
            logger.info("[AutoTuner] DRY-RUN 模式，不写文件。将应用以下调整：")
            for line in applied:
                logger.info(line)
            return overrides

        with open(OVERRIDES_PATH, "w", encoding="utf-8") as f:
            json.dump(overrides, f, indent=2, ensure_ascii=False)

        logger.info(
            f"[AutoTuner] 已将 {len(changes)} 项调整写入 {OVERRIDES_PATH}："
        )
        for line in applied:
            logger.info(line)

        return overrides

    def print_report(self, changes: list[TuneChange], strategy_stats: dict) -> None:
        """打印策略绩效 + 调整建议摘要"""
        print("\n" + "=" * 64)
        print("  [策略自动迭代报告]")
        print("=" * 64)
        print("  各策略近期胜率：")
        for strat, s in strategy_stats.items():
            wr = s["win_rate"]
            wr_str = f"{wr:.1%}" if wr is not None else "N/A"
            print(
                f"    {strat:<15} {s['count']:>4}笔  胜率={wr_str:>6}  "
                f"P&L={s['pnl_usdc']:>+8.2f} USDC"
            )

        print()
        if changes:
            print("  参数调整建议：")
            for c in changes:
                print(
                    f"    [{c.direction:<7}] {c.param}: "
                    f"{c.old_value} → {c.new_value}  "
                    f"({c.reason[:60]})"
                )
        else:
            print("  所有策略在目标范围内，无需调整。")
        print("=" * 64)

    # ─────────────────────────────────────
    # 内部工具
    # ─────────────────────────────────────

    @staticmethod
    def _match_strategy_stats(
        target: str, stats: dict[str, dict]
    ) -> dict[str, dict]:
        """
        从 strategy_stats 中找出所有与 target 相关的标签。
        支持前缀匹配（"L1" 匹配 "L1"、"L1+L2"、"TAIL+L1" 等）。
        """
        return {
            k: v for k, v in stats.items()
            if target in k.split("+")
        }
