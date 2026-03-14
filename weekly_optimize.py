"""
weekly_optimize.py - 每周策略迭代器（AI 自反思闭环）

运行时机：每周日（通过 cron 调用，建议 09:00）
功能：
  1. 读取 paper_ledger.db 过去 7 天的交易记录
  2. 读取过去 7 份每日简报（logs/daily_review_*.log）
  3. 打包为结构化 Prompt，调用 LLM 进行策略反思
  4. LLM 回答：哪类市场总是判错？哪些参数需要调整？
  5. 解析 JSON 建议，写入 config_overrides.json
     （下次 main.py 启动时自动加载生效）

运行方式：
  python weekly_optimize.py              # 建议前询问确认
  python weekly_optimize.py --auto-apply  # 直接应用 LLM 建议（无需确认）
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from datetime import date, timedelta

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from config import CONFIG
from simulation.paper_ledger import PaperLedger

os.makedirs("logs", exist_ok=True)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler("logs/weekly_optimize.log", encoding="utf-8"),
    ],
)
logger = logging.getLogger("weekly_optimize")


# ─────────────────────────────────────────────
# 安全白名单：只允许 LLM 自动修改这些参数
# 其余参数（私钥、API地址等）绝不允许 LLM 修改
# ─────────────────────────────────────────────

SAFE_PARAMS = {
    "scan.llm_confidence_threshold",
    "scan.price_divergence_min",
    "scan.settlement_min_price",
    "scan.settlement_max_price",
    "scan.days_to_close_max",
    "scan.min_annualized_roi",
    "scan.layer3_min_kb_relevance",
    "scan.niche_max_liquidity_usd",
    "simulation.kelly_fraction",
    "simulation.target_days_to_close",
    "simulation.max_position_pct",
    "spread.overpriced_threshold",
    "spread.arb_threshold",
}

# ─────────────────────────────────────────────
# LLM Prompt 模板
# ─────────────────────────────────────────────

_REVISION_PROMPT = """你是一个量化交易策略优化专家。以下是你刚才生成的策略分析报告，以及交易员对这份报告的修改意见。
请根据交易员的意见，对报告进行修订，输出修订后的完整 JSON 报告。

原始报告：
{original_analysis}

交易员的修改意见（自然语言描述）：
{human_feedback}

当前策略参数（供参考）：
{current_config}

请输出修订后的完整 JSON，格式与原始报告相同。如果交易员明确指出某个分析有误，以交易员意见为准。
仅输出 JSON，不要有任何额外文字。
"""

_OPTIMIZE_PROMPT = """你是一个量化交易策略优化专家，专门分析 Polymarket 预测市场套利策略的历史表现并给出改进建议。

=== 过去 7 天的模拟盘交易数据 ===
{performance_data}

=== 当前策略参数 ===
{current_config}

=== 历史每日简报（节选，最新在前）===
{daily_reports}

=== 任务要求 ===
请基于以上数据，分析策略的优缺点并给出具体的改进建议。
严格按以下 JSON 格式回答（不输出任何 JSON 以外的字符）：

{{
  "performance_assessment": "对过去7天整体表现的简洁评估（2-3句话）",
  "data_quality_note": "数据量是否足够分析？（少于5笔交易时说明数据不足）",
  "weak_patterns": [
    "描述哪类市场我们系统性判错，例如：大选类市场高估YES概率"
  ],
  "root_cause_analysis": "失败的根本原因（Prompt问题？阈值太低？市场类型错误？）",
  "config_recommendations": [
    {{
      "parameter": "scan.llm_confidence_threshold",
      "current_value": 0.80,
      "suggested_value": 0.85,
      "rationale": "过去7天置信度80-85%区间胜率仅50%，建议提高门槛",
      "expected_impact": "减少约30%交易量，预计胜率提升5-10%"
    }}
  ],
  "prompt_improvement_suggestions": "如需修改 LLM 分析 Prompt，具体建议哪些方面（可为空字符串）",
  "priority": "HIGH"
}}

注意事项：
- config_recommendations 中的 parameter 必须来自以下合法列表：
  {safe_params}
- suggested_value 必须是合理数值（不要建议极端值或字符串）
- 如果数据不足以判断（closed_count < 5），config_recommendations 返回空数组 []
- 不要猜测或编造交易记录中没有的信息
"""


# ─────────────────────────────────────────────
# 工具函数
# ─────────────────────────────────────────────

def load_daily_reports(days: int = 7) -> str:
    """读取最近 N 天的每日简报，拼接为字符串"""
    reports = []
    for i in range(days):
        d = (date.today() - timedelta(days=i)).isoformat()
        path = f"logs/daily_review_{d}.log"
        if os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                reports.append(f.read())
    return "\n\n---\n\n".join(reports) if reports else "（暂无每日简报，可能是首次运行）"


def build_current_config_summary() -> dict:
    """提取当前配置的关键参数（供 LLM 参考）"""
    sc = CONFIG.scan
    sim = CONFIG.simulation
    spread = CONFIG.spread
    return {
        "scan.llm_confidence_threshold": sc.llm_confidence_threshold,
        "scan.price_divergence_min": sc.price_divergence_min,
        "scan.settlement_min_price": sc.settlement_min_price,
        "scan.settlement_max_price": sc.settlement_max_price,
        "scan.days_to_close_max": sc.days_to_close_max,
        "scan.min_annualized_roi": sc.min_annualized_roi,
        "scan.layer3_min_kb_relevance": sc.layer3_min_kb_relevance,
        "scan.niche_max_liquidity_usd": sc.niche_max_liquidity_usd,
        "simulation.kelly_fraction": sim.kelly_fraction,
        "simulation.target_days_to_close": sim.target_days_to_close,
        "simulation.max_position_pct": sim.max_position_pct,
        "spread.overpriced_threshold": spread.overpriced_threshold,
        "spread.arb_threshold": spread.arb_threshold,
    }


def call_llm(prompt: str) -> str | None:
    """调用 LLM（兼容 OpenAI / MiniMax / DeepSeek 等）"""
    try:
        from openai import OpenAI, BadRequestError
    except ImportError:
        logger.error("请先安装 openai SDK: pip install openai")
        return None

    try:
        client = OpenAI(
            api_key=CONFIG.llm.api_key,
            base_url=CONFIG.llm.base_url or None,
        )
        kwargs = dict(
            model=CONFIG.llm.model,
            temperature=0.2,    # 策略分析：低温，减少随机性
            max_tokens=2048,
            messages=[{"role": "user", "content": prompt}],
        )
        try:
            resp = client.chat.completions.create(
                **kwargs,
                response_format={"type": "json_object"},
            )
        except BadRequestError:
            resp = client.chat.completions.create(**kwargs)
        return resp.choices[0].message.content
    except Exception as e:
        logger.error(f"LLM 调用失败: {e}")
        return None


def load_existing_overrides() -> dict:
    """读取现有的 config_overrides.json"""
    path = "config_overrides.json"
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    return {}


def _parse_llm_json(raw: str) -> dict | None:
    """从 LLM 输出中提取 JSON（自动剥离 markdown 代码块）"""
    text = raw.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        end = next((i for i, l in enumerate(lines[1:], 1) if l.strip() == "```"), len(lines))
        text = "\n".join(lines[1:end]).strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError as e:
        logger.error(f"JSON 解析失败: {e}")
        return None


def _human_review_loop(
    analysis: dict,
    current_config_json: str,
    auto_apply: bool,
) -> dict | None:
    """
    人工干预审批闭环：
      1. 展示 LLM 生成的报告
      2. 询问：接受 / 提出修改意见 / 拒绝
      3. 若"修改"：接收自然语言反馈 → 二次调用 LLM 修订
      4. 再次展示修订后报告 → 最终确认
    返回最终认可的 analysis dict，或 None（拒绝）
    """
    if auto_apply:
        # --auto-apply 模式（cron 无人值守）：直接跳过人工干预
        logger.info("[auto-apply 模式] 跳过人工审批，直接应用 LLM 建议")
        return analysis

    max_rounds = 3
    current = analysis

    for round_num in range(1, max_rounds + 1):
        # ── 展示报告 ──
        print("\n" + "=" * 64)
        print(f"  [周报第 {round_num} 版] LLM 策略分析报告")
        print("=" * 64)
        print(f"  总体评估: {current.get('performance_assessment', 'N/A')}")
        print(f"  根本原因: {current.get('root_cause_analysis', 'N/A')}")
        weak = current.get("weak_patterns", [])
        if weak:
            print("  弱点模式:")
            for p in weak:
                print(f"    • {p}")
        recs = current.get("config_recommendations", [])
        if recs:
            print("  参数修改建议:")
            for r in recs:
                print(f"    {r.get('parameter')}: "
                      f"{r.get('current_value')} → {r.get('suggested_value')}")
                print(f"      理由: {r.get('rationale', 'N/A')}")
        ps = current.get("prompt_improvement_suggestions", "")
        if ps:
            print(f"  Prompt 改进建议: {ps}")
        print("=" * 64)

        # ── 询问人工决策 ──
        print("\n  请选择操作：")
        print("    y      接受此报告并应用建议")
        print("    edit   提出修改意见（LLM 将根据你的意见修订报告）")
        print("    n      拒绝此报告，不做任何修改")
        try:
            choice = input("  >> 你的选择 (y/edit/n): ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            logger.info("输入中断，拒绝本次报告")
            return None

        if choice == "y":
            logger.info(f"人工接受了第 {round_num} 版报告")
            return current

        elif choice == "n":
            logger.info("人工拒绝了报告，本周不做任何调整")
            return None

        elif choice == "edit":
            if round_num >= max_rounds:
                print(f"  [提示] 已达最大修订轮次（{max_rounds}），请选择接受或拒绝")
                continue

            print("\n  请输入你的修改意见（自然语言，直接描述你认为需要调整的地方）：")
            print("  例如：'大选类市场的胜率数据有误，应排除在外' 或 '置信度阈值建议提到90%更合适'")
            try:
                feedback = input("  >> ").strip()
            except (EOFError, KeyboardInterrupt):
                print("  输入中断，视为拒绝")
                return None

            if not feedback:
                print("  未输入修改意见，跳过修订")
                continue

            logger.info(f"收到人工修改意见，调用 LLM 修订（第 {round_num} 轮）…")
            revision_prompt = _REVISION_PROMPT.format(
                original_analysis=json.dumps(current, ensure_ascii=False, indent=2),
                human_feedback=feedback,
                current_config=current_config_json,
            )
            raw_revision = call_llm(revision_prompt)
            if not raw_revision:
                print("  LLM 修订调用失败，保持原报告")
                continue

            revised = _parse_llm_json(raw_revision)
            if revised:
                current = revised
                logger.info("报告已根据人工意见修订")
            else:
                print("  修订后 JSON 解析失败，保持原报告")
        else:
            print("  无效输入，请重新选择")

    # 超出最大轮次：询问是否强制接受
    try:
        force = input(f"\n  已进行 {max_rounds} 轮修订，是否强制接受当前报告？(y/n): ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        return None
    return current if force == "y" else None


def _write_prompt_addon(suggestions: str) -> None:
    """
    将 LLM 批准的 Prompt 改进建议写入 prompts/custom_addition.txt。
    semantic_llm.py 会在每次分析时加载此文件追加到 SYSTEM_PROMPT 末尾。
    """
    if not suggestions or not suggestions.strip():
        return
    addon_path = os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "prompts", "custom_addition.txt"
    )
    os.makedirs(os.path.dirname(addon_path), exist_ok=True)
    with open(addon_path, "w", encoding="utf-8") as f:
        f.write(f"# 由 weekly_optimize.py 于 {date.today()} 更新\n")
        f.write(f"# 人工审批通过的 Prompt 改进建议\n\n")
        f.write(suggestions)
    logger.info(f"Prompt 改进建议已写入 prompts/custom_addition.txt")
    print(f"  [完成] Prompt 已更新，下次扫描的 LLM 分析将自动采用新指令")


def apply_recommendations(recs: list[dict], auto_apply: bool) -> None:
    """
    将 LLM 建议的参数修改写入 config_overrides.json。

    :param recs: LLM 返回的 config_recommendations 列表
    :param auto_apply: True=直接写入；False=先展示，等待用户确认
    """
    if not recs:
        logger.info("LLM 未给出参数修改建议")
        return

    # 过滤出白名单内的安全参数
    safe_recs = [r for r in recs if r.get("parameter") in SAFE_PARAMS]
    blocked = [r["parameter"] for r in recs if r.get("parameter") not in SAFE_PARAMS]
    if blocked:
        logger.warning(f"以下参数不在安全白名单，已忽略: {blocked}")
    if not safe_recs:
        logger.info("无安全参数建议可应用")
        return

    print("\n" + "=" * 62)
    print("  [策略迭代] LLM 建议的参数修改：")
    print("=" * 62)
    for r in safe_recs:
        print(f"  {r['parameter']}")
        print(f"    当前值:   {r.get('current_value')}")
        print(f"    建议值:   {r.get('suggested_value')}")
        print(f"    理由:     {r.get('rationale', 'N/A')}")
        print(f"    预期效果: {r.get('expected_impact', 'N/A')}")
        print()
    print("=" * 62)

    if not auto_apply:
        try:
            confirm = input("  是否应用上述参数修改？输入 yes 确认，其他任意键取消: ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            logger.info("输入中断，取消参数修改")
            return
        if confirm != "yes":
            logger.info("用户取消参数修改")
            return

    # 合并到现有覆盖文件
    overrides = load_existing_overrides()
    changed = []
    for r in safe_recs:
        key = r["parameter"]
        old_val = overrides.get(key, r.get("current_value"))
        overrides[key] = r["suggested_value"]
        changed.append(f"{key}: {old_val} → {r['suggested_value']}")

    with open("config_overrides.json", "w", encoding="utf-8") as f:
        json.dump(overrides, f, indent=2, ensure_ascii=False)

    logger.info(f"参数修改已写入 config_overrides.json:")
    for c in changed:
        logger.info(f"  {c}")
    print("\n  [完成] 参数已更新，下次 main.py 启动时自动生效")


# ─────────────────────────────────────────────
# 主流程
# ─────────────────────────────────────────────

def run_auto_tuner(ledger, auto_apply: bool = False, min_sample: int = 10) -> None:
    """
    运行基于胜率的自动阈值调整器（独立于 LLM 分析，低成本高频率）。
    每周优化时先于 LLM 分析运行，快速响应近期策略表现。
    """
    from strategy.auto_tuner import StrategyAutoTuner
    logger.info("=== 策略自动调整器（基于胜率）开始 ===")

    tuner = StrategyAutoTuner(ledger=ledger, cfg=CONFIG)
    strategy_stats = ledger.get_strategy_stats(days=30)
    changes = tuner.tune(min_sample=min_sample, days=30)
    tuner.print_report(changes, strategy_stats)

    # 保存策略绩效快照
    ledger.save_strategy_performance(days=7)

    if not changes:
        logger.info("自动调整器：所有策略在目标胜率范围内，无需调整")
        return

    if auto_apply:
        tuner.apply(changes)
        logger.info(f"[auto-apply 模式] 自动应用了 {len(changes)} 项阈值调整")
    else:
        print(f"\n  自动调整器提出 {len(changes)} 项阈值调整：")
        for c in changes:
            print(
                f"    {c.param}: {c.old_value} → {c.new_value}"
                f"  [{c.direction}]  胜率={c.win_rate:.1%}  样本={c.sample_count}"
            )
        try:
            confirm = input(
                "\n  是否应用自动调整器的阈值建议？(y/n，LLM 分析也可能有额外建议): "
            ).strip().lower()
        except (EOFError, KeyboardInterrupt):
            confirm = "n"
        if confirm == "y":
            tuner.apply(changes)
            logger.info(f"用户确认，已应用 {len(changes)} 项自动阈值调整")
        else:
            logger.info("用户跳过自动调整器建议")

    logger.info("=== 策略自动调整器结束 ===")


def run_weekly_optimize(auto_apply: bool = False) -> None:
    today = date.today().isoformat()
    logger.info(f"========== 每周策略迭代开始 [{today}] ==========")

    if not CONFIG.llm.api_key:
        logger.error("LLM_API_KEY 未设置，无法进行策略分析，退出")
        return

    ledger = PaperLedger(CONFIG)

    # ── 第一步：基于胜率的自动阈值调整（无 LLM，成本低）──
    run_auto_tuner(ledger, auto_apply=auto_apply, min_sample=10)

    weekly_stats = ledger.get_weekly_stats()

    wr = weekly_stats["win_rate"]
    wr_str = "N/A" if wr is None else f"{wr*100:.1f}%"
    strat_stats = weekly_stats.get("strategy_stats", {})
    logger.info(
        f"过去7天统计: {weekly_stats['total_positions']}笔交易  "
        f"已平仓{weekly_stats['closed_count']}笔  "
        f"胜率{wr_str}  "
        f"策略分布:{list(strat_stats.keys())}"
    )

    # 构建 Prompt
    perf_json = json.dumps(weekly_stats, ensure_ascii=False, indent=2)
    config_json = json.dumps(build_current_config_summary(), ensure_ascii=False, indent=2)
    daily_reports_text = load_daily_reports(days=7)
    # 截断防止超过 token 限制
    daily_reports_text = daily_reports_text[:4000]

    prompt = _OPTIMIZE_PROMPT.format(
        performance_data=perf_json,
        current_config=config_json,
        daily_reports=daily_reports_text,
        safe_params=json.dumps(sorted(SAFE_PARAMS), ensure_ascii=False),
    )

    logger.info("正在调用 LLM 进行策略反思…")
    raw_response = call_llm(prompt)

    if not raw_response:
        logger.error("LLM 未返回有效响应，本周迭代跳过")
        return

    # 解析初始 LLM 分析
    analysis = _parse_llm_json(raw_response)
    if not analysis:
        logger.error("LLM 返回的不是合法 JSON，本周迭代跳过")
        return

    # ── 人工审批闭环 ──
    # auto_apply=True（cron模式）时跳过，直接接受；
    # 交互模式下展示报告、允许修改意见、二次LLM修订、最终确认
    approved_analysis = _human_review_loop(
        analysis=analysis,
        current_config_json=config_json,
        auto_apply=auto_apply,
    )

    if approved_analysis is None:
        logger.info("本周报告被人工拒绝，不做任何调整")
        # 仍然保存原始分析供查阅
        report_path = f"logs/weekly_optimize_{today}_rejected.json"
        with open(report_path, "w", encoding="utf-8") as f:
            json.dump(analysis, f, ensure_ascii=False, indent=2)
        logger.info(f"被拒绝的报告已保存至 {report_path}（供日后参考）")
        return

    # 保存最终批准的报告
    report_path = f"logs/weekly_optimize_{today}.json"
    with open(report_path, "w", encoding="utf-8") as f:
        json.dump(approved_analysis, f, ensure_ascii=False, indent=2)
    logger.info(f"策略分析报告（已人工批准）已保存: {report_path}")

    # ── 应用参数建议 ──
    recs = approved_analysis.get("config_recommendations", [])
    apply_recommendations(recs, auto_apply=auto_apply)

    # ── 应用 Prompt 改进建议 ──
    prompt_suggestions = approved_analysis.get("prompt_improvement_suggestions", "")
    if prompt_suggestions and prompt_suggestions.strip():
        if auto_apply:
            _write_prompt_addon(prompt_suggestions)
        else:
            print(f"\n  [Prompt 建议] {prompt_suggestions}")
            try:
                write_prompt = input("  是否将此建议写入 Prompt？(y/n): ").strip().lower()
            except (EOFError, KeyboardInterrupt):
                write_prompt = "n"
            if write_prompt == "y":
                _write_prompt_addon(prompt_suggestions)

    logger.info("========== 每周策略迭代结束 ==========")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="每周策略迭代器")
    parser.add_argument(
        "--auto-apply",
        action="store_true",
        help="自动应用 LLM 建议的参数修改，无需人工确认（适合 cron 无人值守运行）",
    )
    args = parser.parse_args()
    run_weekly_optimize(auto_apply=args.auto_apply)
