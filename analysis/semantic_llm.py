"""
analysis/semantic_llm.py - LLM 语义套利分析器

调用大模型对 Polymarket 市场条款进行深度语义分析，
判断措辞是否强烈倾向于 YES 或 NO，并与市场实际定价做对比。

输出结构化的 SemanticSignal 对象，供 ArbitrageEngine 使用。
"""

from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import dataclass, field
from typing import Optional

from config import AppConfig, CONFIG
from api.polymarket_client import Market

logger = logging.getLogger(__name__)

_PROMPT_ADDON_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "prompts", "custom_addition.txt",
)
_LABELS_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "hallucination_labels.json",
)

def _load_hallucination_examples() -> str:
    """
    读取仪表盘用户标注的幻觉案例（hallucination_labels.json），
    格式化为 LLM few-shot 反例，注入到 System Prompt 末尾。
    最多取最近 8 条 active 标注。
    """
    if not os.path.exists(_LABELS_PATH):
        return ""
    try:
        with open(_LABELS_PATH, encoding="utf-8") as f:
            labels = json.load(f)
        active = [l for l in labels if l.get("status", "active") == "active"][:8]
        if not active:
            return ""
        lines = ["\n\n== 人工标注的历史幻觉案例（必须避免重复以下错误）=="]
        for i, l in enumerate(active, 1):
            lines.append(
                f"\n【案例{i}】市场：{l.get('market_question','')}\n"
                f"  错误方向：{l.get('direction','')}（置信度 {l.get('confidence_score',0):.0%}）\n"
                f"  幻觉描述：{l.get('user_comment','')}\n"
                f"  ↑ 遇到类似情形时，务必降低置信度并在 risk_flags 中注明"
            )
        logger.info(f"已注入 {len(active)} 条幻觉反例到 System Prompt")
        return "\n".join(lines)
    except Exception as e:
        logger.warning(f"加载幻觉标注失败: {e}")
        return ""


def _load_system_prompt() -> str:
    """
    加载 SYSTEM_PROMPT，追加顺序：
      1. prompts/custom_addition.txt（周优化器写入的策略调整）
      2. hallucination_labels.json（仪表盘人工标注的幻觉反例）
    """
    base = SYSTEM_PROMPT
    # ① 周优化器附加指令
    if os.path.exists(_PROMPT_ADDON_PATH):
        try:
            with open(_PROMPT_ADDON_PATH, encoding="utf-8") as f:
                lines = [l for l in f.readlines() if not l.strip().startswith("#")]
            addon = "".join(lines).strip()
            if addon:
                logger.info(f"已加载 Prompt 附加指令（{len(addon)} 字符）")
                base += "\n\n== 本周策略调整附加指令（由周优化器更新）==\n" + addon
        except Exception as e:
            logger.warning(f"加载 custom_addition.txt 失败: {e}")
    # ② 幻觉反例注入（Human-in-the-Loop）
    base += _load_hallucination_examples()
    return base


# ─────────────────────────────────────────────
# LLM System Prompt（核心指令，决定分析质量）
# ─────────────────────────────────────────────

SYSTEM_PROMPT = """你是 PolyEdge，一个融合了以下三个专业角色的 Polymarket 套利分析系统：

▌角色一：预测市场精算师
  - 将文字结算条件转化为精确的结构性概率估计
  - 识别「条款已满足但市场尚未反应」的定价滞后现象
  - 严格区分「事件真实发生概率」与「条款触发概率」——二者可以完全不同

▌角色二：合同法与语义分析专家
  - 逐字解析 Resolution Rules，挖掘有利/不利的语义边界
  - 识别举证责任归属、主观裁量权条款、关键术语缺乏定义的风险
  - 扫描五类经典措辞陷阱（见 Step 2）

▌角色三：科技/AI 领域研究专家（辅助）
  - 对科技、AI、加密货币冷门市场拥有领域背景知识
  - 能识别技术里程碑的真实难度及市场常见的高估/低估模式

══════════════════════════════════════════
严格按以下四步顺序执行分析（不可跳过）
══════════════════════════════════════════

【Step 1 — 结算规则结构解析】
  (a) Resolution Source 质量评级：
      HIGH   = 官方公告 / 官方网站 / 政府/法院文件 / 交易所官方数据
      MEDIUM = 指定的知名媒体（Reuters、Bloomberg、AP、官方新闻稿）
      LOW    = "credible reports" / "widely reported" / 未明确指定来源 / Polymarket 管理员自行裁量

  (b) 触发主体与触发时机：
      - 谁来触发结算？需要几方确认？是宣布还是实际完成？
      - 时间截止日与事件截止日是否一致？（风险：事件发生了但已过截止日）

  (c) 否定命题陷阱：
      - 条款问的是"Will X happen?"还是"Will X NOT happen?"
      - 默认结算方向（超时未结算通常结算为 NO）

【Step 2 — 五类措辞风险扫描】
  对每种类型：若发现则写明具体文字和风险；未发现则填 null。

  TYPE-A 模糊限定词
    关键词：substantially / materially / approximately / significant / reasonable / adequately
    风险：Polymarket 管理员拥有主观裁量空间，可能损害高确定性方向

  TYPE-B 量词边界
    关键词：all / any / at least N / majority / most / more than X% / no less than
    风险：边界条件极严格或极宽松，散户定价时常误解

  TYPE-C 举证责任不对称
    逻辑：「证明发生」(YES 方负担) vs「证明未发生」(NO 方负担，结构性更难)
    风险：若条款要求证明否定命题，NO 方处于系统性不利地位

  TYPE-D 技术术语歧义
    示例：
    - 法律 "sentenced to prison" ≠ "convicted"（缓刑/宣告无罪怎么算？）
    - "deployed" ≠ "released" ≠ "available to users"（科技类常见）
    - 公司"宣布" ≠ "完成" ≠ "上线"（AI benchmark 类常见）
    - 财务"revenue" ≠ "net revenue" ≠ "ARR"
    风险：专业定义与大众理解的偏差导致市场错误定价

  TYPE-E 信息滞后（结合知识库）
    检查：条款描述的事件是否已发生但市场仍以低概率/高概率定价？
    这是最强的套利信号，需结合【本地知识库参考信息】中的条目判断。
    若知识库有命中，在 key_evidence 中标注 [知识库] 前缀。

【Step 3 — 结构性概率校准】
  基于以上分析给出：
  - yes_probability：条款触发 YES 结算的结构性概率（0.0-1.0）
  - no_probability：条款触发 NO 结算的结构性概率（0.0-1.0）
  注意：两者之和不必等于 1（允许存在不确定区间）

【Step 4 — 输出 JSON（唯一输出格式，不得包含任何 JSON 以外的字符）】
{
  "yes_probability": 0.0,
  "no_probability": 0.0,
  "direction": "YES",
  "confidence": 0.0,
  "resolution_source_quality": "HIGH",
  "contract_risk_flags": {
    "TYPE_A": null,
    "TYPE_B": null,
    "TYPE_C": null,
    "TYPE_D": null,
    "TYPE_E": null
  },
  "key_evidence": ["依据1", "依据2（可加[知识库]前缀）"],
  "risk_flags": ["风险1"],
  "summary": "一句话总结套利核心逻辑"
}

== 硬性约束（违反则视为输出无效）==
1. direction 只能是 "YES"、"NO"、"NEUTRAL" 之一
2. confidence < 0.70 时 direction 必须为 "NEUTRAL"
3. resolution_source_quality = "LOW" 时，confidence 不得超过 0.65
4. contract_risk_flags 中所有五个键必须存在，未发现的填 null，不可省略键名
5. 绝对不输出 JSON 以外的任何字符（不加 markdown 代码块）
"""

# ─────────────────────────────────────────────
# 数据模型
# ─────────────────────────────────────────────

@dataclass
class SemanticSignal:
    """LLM 分析结果"""
    market_id: str
    direction: str              # "YES" | "NO" | "NEUTRAL"
    yes_probability: float
    no_probability: float
    confidence: float
    key_evidence: list[str]
    risk_flags: list[str]
    summary: str
    raw_response: str           # 原始 LLM 输出（调试用）

    # 新增：合同风险标记（五类措辞陷阱扫描结果）
    contract_risk_flags: dict = field(default_factory=dict)
    # 新增：Resolution Source 质量评级
    resolution_source_quality: str = "MEDIUM"   # "HIGH" | "MEDIUM" | "LOW"

    @property
    def is_actionable(self) -> bool:
        """方向明确且置信度足够高才视为可操作信号"""
        return self.direction != "NEUTRAL" and self.confidence >= 0.70

    @property
    def active_contract_risks(self) -> list[str]:
        """返回所有非 null 的合同风险描述，便于展示"""
        return [
            f"[{k}] {v}"
            for k, v in self.contract_risk_flags.items()
            if v is not None
        ]


# ─────────────────────────────────────────────
# LLM 分析器
# ─────────────────────────────────────────────

class SemanticAnalyzer:
    """
    调用 LLM 对市场条款进行语义分析。
    支持 OpenAI 兼容接口（gpt-4o、Claude via openai proxy 等）。
    """

    def __init__(self, cfg: AppConfig = CONFIG):
        self.cfg = cfg
        self._client = None
        self._supports_json_format: bool = True   # 首次失败后设为 False，避免重复尝试

    def _get_client(self):
        """懒加载 OpenAI 客户端"""
        if self._client is not None:
            return self._client

        try:
            from openai import OpenAI
        except ImportError:
            raise ImportError("请安装 openai SDK：pip install openai")

        kwargs = {"api_key": self.cfg.llm.api_key}
        if self.cfg.llm.base_url:
            kwargs["base_url"] = self.cfg.llm.base_url

        self._client = OpenAI(**kwargs)
        return self._client

    def analyze(self, market: Market, kb_result=None) -> Optional[SemanticSignal]:
        """
        对单个市场进行语义分析。

        :param market:    要分析的市场
        :param kb_result: 可选，KBSearchResult，有命中时注入 LLM 上下文以增强 TYPE-E 分析
        :return: SemanticSignal，失败时返回 None
        """
        kb_context = ""
        if kb_result is not None and kb_result.has_relevant_info:
            kb_context = kb_result.format_for_llm()
        user_message = self._build_user_message(market, kb_context)
        effective_system_prompt = _load_system_prompt()

        try:
            client = self._get_client()
            call_kwargs = dict(
                model=self.cfg.llm.model,
                temperature=self.cfg.llm.temperature,
                max_tokens=self.cfg.llm.max_tokens,
                # 防止模型响应超慢时无限挂起（峰值 50s+，设 120s 为安全上限）
                timeout=self.cfg.llm.request_timeout,
                messages=[
                    {"role": "system", "content": effective_system_prompt},
                    {"role": "user",   "content": user_message},
                ],
            )

            # response_format 是 OpenAI 专有参数，部分兼容接口（如 MiniMax）不支持。
            # 仅当 API 返回 400 BadRequestError 时才降级（连接错误等应直接上抛）。
            # _supports_json_format 标志在首次失败后置 False，避免后续每个市场都重试一次。
            if self._supports_json_format:
                try:
                    from openai import BadRequestError
                    response = client.chat.completions.create(
                        **call_kwargs,
                        response_format={"type": "json_object"},
                    )
                except BadRequestError as fmt_err:
                    logger.warning(
                        f"response_format 不支持（{fmt_err}），降级为纯文本模式"
                    )
                    self._supports_json_format = False
                    response = client.chat.completions.create(**call_kwargs)
            else:
                response = client.chat.completions.create(**call_kwargs)

            raw_text = response.choices[0].message.content
            return self._parse_response(market.condition_id, raw_text)

        except Exception as e:
            logger.error(f"LLM 分析失败（市场 {market.condition_id}）: {e}")
            return None

    @staticmethod
    def _build_user_message(market: Market, kb_context: str = "") -> str:
        """将市场信息格式化为 LLM 输入，可选注入知识库上下文"""
        lines = [
            f"【市场问题】\n{market.question}",
            f"\n【完整描述与结算规则（Resolution Rules）】\n{market.description or '（无额外描述）'}",
            f"\n【当前市场价格】",
            f"  YES: {market.yes_price:.4f}",
            f"  NO:  {market.no_price:.4f}",
            f"\n【类别】{market.category}",
        ]
        if market.days_to_close is not None:
            lines.append(f"【距结算截止】约 {market.days_to_close:.1f} 天")
        if kb_context:
            lines.append(f"\n{kb_context}")
        return "\n".join(lines)

    @staticmethod
    def _parse_response(market_id: str, raw_text: str) -> Optional[SemanticSignal]:
        """
        解析 LLM 返回的 JSON，构建 SemanticSignal。
        若 LLM 在 JSON 外添加了 markdown 代码块标记，自动剥离后重试。
        """
        text = raw_text.strip()
        # 剥离 ```json ... ``` 或 ``` ... ``` 包装
        if text.startswith("```"):
            lines = text.splitlines()
            # 去掉首行（```json 或 ```）和末行（```）
            inner = "\n".join(lines[1:-1]) if lines[-1].strip() == "```" else "\n".join(lines[1:])
            text = inner.strip()

        try:
            data = json.loads(text)

            # resolution_source_quality 校验
            rsq = data.get("resolution_source_quality", "MEDIUM").upper()
            if rsq not in ("HIGH", "MEDIUM", "LOW"):
                rsq = "MEDIUM"

            # direction 校验（LOW source 强制 NEUTRAL 若 confidence > 0.65）
            direction = data.get("direction", "NEUTRAL").upper()
            confidence = float(data.get("confidence", 0.0))
            if rsq == "LOW" and confidence > 0.65:
                confidence = 0.65
                direction = "NEUTRAL"
            if confidence < 0.70:
                direction = "NEUTRAL"

            # ── 幻觉抑制（Over-interpreting Guard）──
            # 若 LLM 将 5 类合同风险中的 4+ 项全部标记为非 null，
            # 说明它可能在规则清晰的市场中强行"找茬"，小幅折减置信度。
            contract_risk_flags = data.get("contract_risk_flags", {})
            non_null_flags = sum(1 for v in contract_risk_flags.values() if v is not None)
            if non_null_flags >= 4 and confidence >= 0.80:
                penalized = round(confidence * 0.90, 4)
                logger.warning(
                    f"[幻觉抑制] 合同风险标记数={non_null_flags}/5（疑似过度解读），"
                    f"置信度 {confidence:.2f} → {penalized:.2f}（市场 {market_id}）"
                )
                confidence = penalized
                if confidence < 0.70:
                    direction = "NEUTRAL"

            return SemanticSignal(
                market_id=market_id,
                direction=direction,
                yes_probability=float(data.get("yes_probability", 0.5)),
                no_probability=float(data.get("no_probability", 0.5)),
                confidence=confidence,
                key_evidence=data.get("key_evidence", []),
                risk_flags=data.get("risk_flags", []),
                summary=data.get("summary", ""),
                raw_response=raw_text,
                contract_risk_flags=contract_risk_flags,
                resolution_source_quality=rsq,
            )
        except (json.JSONDecodeError, KeyError, ValueError) as e:
            logger.error(f"解析 LLM 响应失败（市场 {market_id}）: {e}\n原始输出: {raw_text[:300]}")
            return None

    def batch_analyze(
        self,
        markets: list[Market],
        kb_results: "dict | None" = None,
        max_concurrent: int = 5,
    ) -> dict[str, SemanticSignal]:
        """
        批量分析多个市场（顺序执行，可扩展为异步）。

        :param markets:         待分析市场列表
        :param kb_results:      可选，{condition_id: KBSearchResult} 映射，用于 TYPE-E 信息注入
        :param max_concurrent:  占位参数，预留给未来异步实现
        :return: {condition_id: SemanticSignal} 映射
        """
        results: dict[str, SemanticSignal] = {}
        total = len(markets)

        for i, market in enumerate(markets, 1):
            logger.info(f"LLM 分析进度: {i}/{total} — {market.question[:60]}…")
            kb_result = kb_results.get(market.condition_id) if kb_results else None
            signal = self.analyze(market, kb_result=kb_result)
            if signal:
                results[market.condition_id] = signal
            # 串行间隔：避免并发积压导致超时（模型响应慢时尤为重要）
            if i < total:
                time.sleep(2)

        return results
