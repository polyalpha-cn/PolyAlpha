"""
config.py - 全局配置中心
所有敏感信息通过环境变量读取，严禁硬编码私钥或 API Key。
"""

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

# 自动加载 .env 文件
from dotenv import load_dotenv
env_path = Path(__file__).parent / ".env"
load_dotenv(env_path)


# ============================================================
# 运行时配置（通过环境变量注入）
# 启动前请执行：
#   export POLY_PRIVATE_KEY="0x..."
#   export POLY_API_KEY="..."
#   export POLY_API_SECRET="..."
#   export POLY_API_PASSPHRASE="..."
#
#   # LLM 配置（支持任意 OpenAI 兼容接口，如 MiniMax、DeepSeek 等）
#   export LLM_API_KEY="你的key"
#   export LLM_BASE_URL="https://api.minimax.chat/v1"   # MiniMax 示例
#   export LLM_MODEL="MiniMax-Text-01"                  # 对应模型名
# ============================================================

@dataclass
class PolymarketConfig:
    """Polymarket 链上与 API 配置"""

    # CLOB 执行层（py_clob_client 使用）
    private_key: str = field(
        default_factory=lambda: os.environ.get("POLY_PRIVATE_KEY", "")
    )
    api_key: str = field(
        default_factory=lambda: os.environ.get("POLY_API_KEY", "")
    )
    api_secret: str = field(
        default_factory=lambda: os.environ.get("POLY_API_SECRET", "")
    )
    api_passphrase: str = field(
        default_factory=lambda: os.environ.get("POLY_API_PASSPHRASE", "")
    )

    # Polymarket 链：Polygon PoS
    chain_id: int = 137

    # REST 端点
    clob_host: str = "https://clob.polymarket.com"
    gamma_host: str = "https://gamma-api.polymarket.com"


@dataclass
class LLMConfig:
    """大模型（语义分析）配置"""

    # 支持任意 OpenAI 兼容接口（MiniMax、DeepSeek、Claude proxy 等）
    # 优先读取 LLM_API_KEY，兼容旧版 OPENAI_API_KEY
    api_key: str = field(
        default_factory=lambda: (
            os.environ.get("LLM_API_KEY") or os.environ.get("OPENAI_API_KEY", "")
        )
    )
    # 自定义接口地址，None 则使用 OpenAI 官方；MiniMax 填 https://api.minimax.chat/v1
    base_url: Optional[str] = field(
        default_factory=lambda: os.environ.get("LLM_BASE_URL") or None
    )
    # 模型名称，MiniMax 示例：MiniMax-Text-01 / abab6.5s-chat
    model: str = field(
        default_factory=lambda: os.environ.get("LLM_MODEL", "gpt-4o")
    )
    temperature: float = 0.0                          # 分析任务用 0，保证确定性
    max_tokens: int = 1024
    # 单次 LLM 请求超时（秒）；模型响应慢时（峰值 50s+）避免无限挂起
    request_timeout: int = 120


@dataclass
class ScanConfig:
    """扫描策略参数"""

    # ---- 第一层：结算前捡漏（时间维度）----
    settlement_min_price: float = 0.90               # 价格下限
    settlement_max_price: float = 0.99               # 价格上限
    # 距结算截止日不超过 N 天（None 表示不限）
    days_to_close_max: Optional[int] = 7

    # ---- 第二层：语义套利（逻辑维度）----
    llm_confidence_threshold: float = 0.80           # LLM 判定单边概率超过此值才触发
    price_divergence_min: float = 0.15               # 市场价与 LLM 判定相差超过此值才触发

    # ---- 第三层：冷门科技/AI 市场（领域维度）----
    niche_category_keywords: list = field(
        default_factory=lambda: [
            "AI", "artificial intelligence", "machine learning",
            "quantum", "biotech", "crypto", "blockchain",
        ]
    )
    niche_max_liquidity_usd: float = 50_000          # 低流动性门槛（美元）

    # ---- Layer1 专项 ----
    # 年化收益率下限（0.5 = 50%）：结算天数越多，价格需越低才值得买入
    min_annualized_roi: float = 0.50

    # 绝对收益下限（3%）：防止0.98/0.99等高价合约以"高年化"掩盖极小绝对边际
    # 公式：abs_edge = 1/price - 1；0.97价格→abs_edge=3.09%；0.99→1.01%（被拒绝）
    # 核心逻辑：高年化是时间杠杆幻觉，绝对边际才是真实的风险回报比保障
    min_absolute_edge: float = 0.03

    # L1独立触发上限：高于此价格时，L1信号必须同时有L2（LLM）确认才能全权重计分
    # 0.95以上的合约只有2%内的绝对空间，任何一次爆冷都可能归零，必须LLM加持
    l1_standalone_max_price: float = 0.95

    # ---- Layer3 专项 ----
    # 知识库命中条目的最低相关度（低于此值视为噪声）
    layer3_min_kb_relevance: float = 0.45

    # ---- 流动性过滤 ----
    # 隐含价差上限：yes_price + no_price - 1.0 超过此值说明 Orderbook 深度不足，
    # 买入后市场冲击大（适用于 Layer1 和 Layer3）
    max_spread_pct: float = 0.06                     # 6% 是冷门市场的合理上限

    # ---- 结算宽限期 ----
    # Polymarket 官方结算可能比新闻滞后 1-2 天；
    # 市场关闭后在此宽限期内不强制 EXPIRED，等待官方结算数据
    settlement_grace_days: int = 2

    # ---- 通用 ----
    scan_interval_seconds: int = 300                 # 主循环扫描间隔（秒）
    max_markets_per_scan: int = 500                  # 每次最多扫描市场数

    # ---- 信号时效性检测 ----
    # 从发现机会到记录仓位超过此延迟（毫秒）时，标记为"失效/过期"信号，不计入盈利排行
    stale_signal_ms: int = 500


@dataclass
class KnowledgeBaseConfig:
    """本地知识库配置"""

    # 知识库类型：支持 "openclaw" | "chromadb" | "json"
    # "openclaw" = 直连 ~/.openclaw/workspace/knowledge_bases/（推荐）
    kb_type: str = "openclaw"

    # ── OpenClaw 知识库配置（默认后端）──
    # 知识库根目录（支持 ~ 展开）
    openclaw_kb_root: str = "~/.openclaw/workspace/knowledge_bases"
    # 指定搜索哪些子库（空列表 = 自动发现并搜索所有子库）
    openclaw_kb_names: list = field(default_factory=list)
    # embedding 模型：与 kb_engine.py 保持一致
    openclaw_model_name: str = "BAAI/bge-small-zh-v1.5"
    # 相关度下限（cosine similarity，低于此值的片段丢弃）
    openclaw_score_threshold: float = 0.30

    # ── JSON 模式（轻量级后备）──
    kb_path: str = "./knowledge_base/kb_entries.json"

    # ── ChromaDB 自定义模式（使用独立知识库时）──
    chroma_persist_dir: str = "./knowledge_base/chroma_store"
    chroma_collection_name: str = "polymarket_kb"
    chroma_distance_metric: str = "cosine"
    chroma_min_relevance: float = 0.40

    # 检索时返回的最大条目数（各后端通用）
    top_k: int = 5


@dataclass
class SpreadConfig:
    """SPREAD 价差套利策略参数"""

    enabled: bool = True
    # 正向套利：YES+NO < 1 - arb_threshold 时可同时买入两侧锁定利润
    # 从0.05提高到0.07：必须覆盖双边滑点（每侧约1.5%），净利润才真实存在
    arb_threshold: float = 0.07        # YES+NO < 0.93 触发（含滑点安全边际）
    # 单边高估：YES+NO > 1 + overpriced_threshold 时低估方有套利空间
    overpriced_threshold: float = 0.08  # YES+NO > 1.08 触发
    # 最低流动性（太低则实际成交价偏差过大）
    min_liquidity_usd: float = 1_000.0
    # 模拟每侧滑点（1.5%）：冷门市场订单簿稀疏，挂单成交价往往劣于报价
    # 计算净收益时从毛利中扣除：net_return = gross_return - 2 × simulated_slippage_per_side
    simulated_slippage_per_side: float = 0.015


@dataclass
class TailConfig:
    """TAIL 趋势跟踪策略参数"""
    enabled: bool = True
    min_price: float = 0.60              # 价格下限（>60% 才视为有明确倾向）
    min_volume_ratio: float = 0.10       # 最低换手率（24h成交量/流动性）
    confidence_scale: float = 0.85       # 最大置信度天花板


@dataclass
class BondingConfig:
    """BONDING 逆势抄底策略参数"""
    enabled: bool = True
    min_price_drop: float = 0.10         # 骤降幅度下限（10%）
    contrarian_zone_low: float = 0.20    # 逆势区间下限
    contrarian_zone_high: float = 0.45   # 逆势区间上限
    min_volume_usd: float = 5_000.0      # 最低 24h 成交量（美元）
    confidence_scale: float = 0.70       # 最大置信度天花板
    history_lookback_scans: int = 5      # 查历史多少次扫描记录
    # 新闻熔断：检测到负面基本面消息时禁止抄底
    # 核心逻辑：事件驱动市场的急跌通常是基本面恶化，而非情绪化抛售
    # 只有确认是"流动性砸盘而非信息冲击"时才执行逆势买入
    news_circuit_breaker: bool = True


@dataclass
class DomainFilterConfig:
    """领域过滤配置：只允许科技/AI/Crypto类市场进入分析池"""

    # 允许的 Polymarket 官方 Category（大小写不敏感匹配）
    allowed_categories: list = field(default_factory=lambda: [
        "technology", "ai", "science", "crypto", "artificial intelligence",
        "tech", "blockchain", "space", "health", "medicine",
    ])

    # 标题关键词白名单（双重保险，满足任意一个即通过）
    title_keywords: list = field(default_factory=lambda: [
        "AI", "LLM", "OpenAI", "Google", "Claude", "Model", "Chip",
        "Semiconductor", "Nvidia", "Quantum", "Tech", "Crypto",
        "Bitcoin", "Ethereum", "FDA", "Science", "SpaceX", "NASA",
        "Microsoft", "Apple", "Meta", "DeepSeek", "Gemini", "GPT",
        "AGI", "Robot", "Biotech", "Drug", "Genome", "Fusion",
    ])

    # 时间窗口过滤：优先选距结算 <= N 小时的市场（0 = 不限）
    # 设置为 48 小时，临期市场语义逻辑最强
    max_hours_to_close: float = 48.0

    # 若市场满足关键词但不满足时间窗口，是否仍允许进入分析（宽松模式）
    allow_beyond_time_window: bool = True


@dataclass
class SimulationConfig:
    """模拟盘（Paper Trading）配置"""

    # 模拟盘开关：True = 自动建仓到本地账本，不发送真实链上订单
    # 可通过环境变量 SIMULATION_MODE=false 关闭
    simulation_mode: bool = field(
        default_factory=lambda: os.environ.get("SIMULATION_MODE", "true").lower() != "false"
    )

    # 虚拟初始资金（USDC）
    initial_capital_usdc: float = 10_000.0

    # Kelly 乘数：0.25 = 四分之一凯利（应对参数不确定性，比半凯利更保守）
    # 核心原因：LLM置信度本身含有系统性偏差（倾向高估），代入Kelly会放大误差
    # 四分之一Kelly在连续决策环境下能显著降低破产路径概率
    kelly_fraction: float = 0.25

    # 单笔仓位硬性上下限（USDC）
    min_position_usdc: float = 20.0
    max_position_usdc: float = 200.0

    # 单笔仓位占总资金上限（0.05 = 最多 5%，防止单笔重仓）
    # 原因：二元期权单次全损风险高，连续几次错误会导致严重回撤
    # 5%上限保证连续5次全损后仍剩余约77%本金（0.95^5≈0.774）
    max_position_pct: float = 0.05

    # LLM置信度折扣系数：LLM输出的胜率在代入Kelly之前先打折
    # LLM天然倾向高估置信度（幻觉 + 确认偏误），直接使用会高估真实边际
    # 0.70 = 70%折扣（LLM给出80%→实际代入56%，更接近现实）
    llm_confidence_penalty: float = 0.70

    # 时间价值折扣：目标持仓天数；超过此值线性缩减仓位
    # 核心逻辑：7天内到期的市场获全仓，14天到期的市场只下半仓
    # 鼓励优先选"胜率高且结算快"的标的，提升资金周转率
    target_days_to_close: float = 7.0

    # 账本 SQLite 文件路径
    ledger_path: str = "paper_ledger.db"

    # 每日简报和优化报告的存放目录
    logs_dir: str = "logs"

    # 每笔模拟交易扣除的虚拟 Polygon Gas 费用（USDC）
    # 真实 Polygon 交易 gas 约 $0.01-$0.05，取中值 $0.02
    virtual_gas_fee_usdc: float = 0.02


@dataclass
class NegativeRiskConfig:
    """
    负风险 & 尾部定价错误扫描配置

    负风险（Negative Risk）：多选项市场中所有 YES 价格之和 < $1.00，
    理论上同时买入所有选项可锁定无风险收益。

    Mispriced Tail：某冷门选项流动性极差，瞬时价差远超正常水平，
    是 PolyEdge 用户最应捕捉的信号。
    """
    enabled: bool = True

    # 负风险触发：所有选项 YES 价格之和低于此值（1.0 = 恰好保本，越低越好）
    max_yes_sum: float = 0.97

    # Mispriced Tail：YES 价格低于此值才视为"尾部"选项
    mispriced_tail_max_price: float = 0.08

    # Mispriced Tail：价差/价格比率须超过此值（例如 2.0 = 价差是价格的 2 倍）
    mispriced_tail_min_spread_ratio: float = 2.0

    # Mispriced Tail：流动性上限（超过此值的市场通常已被机器人套利）
    mispriced_tail_max_liquidity_usd: float = 10_000.0


@dataclass
class PortfolioConfig:
    """
    资产组合管理参数（持仓监控、退出机制、资金动态管理）

    这是 v3.0 新增的核心配置模块，驱动四大机制：
      1. 止盈/止损 (Take Profit / Stop Loss)
      2. Duration Hurdle Rate（资金时间成本门槛）
      3. Dry Powder（干粉保留 + 动态置信度门槛）
      4. Portfolio Rebalancing（劣后资产替换）
    """

    # ── 止盈参数 (Take Profit) ──────────────────────────────────────────
    # 已实现套利空间百分比 >= 此值时触发止盈（释放流动性，部署到更优机会）
    # 例：原始 edge=0.10，take_profit_edge_pct=0.80 → 当前价到 entry+0.08 时止盈
    take_profit_edge_pct: float = 0.80

    # ── 止损参数 (Stop Loss) ────────────────────────────────────────────
    # 价格从入场价下跌超过此比例时强制止损（绝对价格止损）
    stop_loss_price_drop_pct: float = 0.12       # 12% 价格下跌

    # 套利空间反向超过原始边际的此比例时止损（比价格止损更敏感，适合大边际仓位）
    # 例：edge=0.10, reversal=0.50 → 价格跌至 entry-0.05 以下止损
    stop_loss_edge_reversal_pct: float = 0.50    # 50% 边际反向

    # ── Duration Hurdle Rate（资金时间成本门槛）────────────────────────
    # 基础年化门槛：所有机会必须满足（低于此值的机会是"时间死钱"）
    hurdle_rate_annual: float = 0.50             # 50% 年化

    # 长周期定义（天数）：超过此值视为资金占用过长
    long_duration_days: int = 30

    # 长周期倍率：long_duration_days+ 的机会需要 hurdle_rate × multiplier
    long_duration_roi_multiplier: float = 2.0    # 即 ≥100% 年化

    # ── Dry Powder（干粉储备 + 动态置信度）────────────────────────────
    # 最低现金储备比例：低于此值进入紧急模式，只允许极高置信度机会建仓
    dry_powder_min_pct: float = 0.20             # 保留 20% 现金

    # 置信度门槛分级（按现金比例区间）
    confidence_threshold_normal: float = 0.70   # 现金 >40%：正常建仓
    confidence_threshold_medium: float = 0.80   # 现金 20-40%：收紧
    confidence_threshold_tight: float = 0.90    # 现金 <20%：只接受极优机会

    # ── 换仓参数 (Portfolio Rebalancing) ──────────────────────────────
    # 净改善金额下限（USDC）：新机会比旧持仓的利润改善需超过此值
    rebalance_min_improvement_usdc: float = 5.0

    # 净改善比例下限：净改善额需超过新机会仓位规模的此比例（安全边际）
    rebalance_safety_margin_pct: float = 0.03   # 3%

    # 卖出旧仓的摩擦成本比例（滑点 + Gas 估算）
    rebalance_exit_friction_pct: float = 0.01   # 1%

    # ── 速率限制（Rate Limiting）──────────────────────────────────────────
    # 单次扫描中最多允许单独拉取多少次市场价格（超出则跳过该持仓）
    max_individual_price_fetches: int = 10

    # 每次单独拉取之间的等待时间（秒），防止触发 429
    individual_fetch_delay_sec: float = 0.5

    # ── 防抖（Debounce）──────────────────────────────────────────────────
    # 止损信号必须连续出现此轮数才真正执行（防插针误触）
    stop_loss_debounce_scans: int = 2


@dataclass
class NodeConfig:
    """
    PolyAlpha 节点云端通信配置

    每个节点向中心服务器汇报时使用 NODE_API_KEY 作为身份凭证，
    中心服务器用它来关联节点、复核数据、生成排行榜。
    """

    # 节点专属凭证（由中心服务器颁发，用户填入 .env）
    node_api_key: str = field(
        default_factory=lambda: os.environ.get("NODE_API_KEY", "")
    )

    # 中心服务器地址（未来正式部署后替换为官方域名）
    center_server_url: str = field(
        default_factory=lambda: os.environ.get(
            "CENTER_SERVER_URL", "https://api.polyalpha.cn"
        )
    )

    # 本地 UI 开关（False = Headless 纯引擎模式，不启动 Dashboard；
    # True = 同时在后台启动 Flask Dashboard，供本地浏览器查看）
    enable_local_ui: bool = field(
        default_factory=lambda: os.environ.get("ENABLE_LOCAL_UI", "false").lower() == "true"
    )

    # 云端同步开关（True = 每次建仓/平仓/日结算后异步上报中心服务器）
    enable_cloud_sync: bool = field(
        default_factory=lambda: os.environ.get("ENABLE_CLOUD_SYNC", "true").lower() == "true"
    )

    # HTTP 超时（秒）：超时只记录 warning，不阻塞主交易引擎
    sync_timeout_sec: int = 8

    # 上报失败最多重试次数（守护线程中执行，不影响主循环）
    sync_retry_count: int = 1


@dataclass
class AppConfig:
    """顶层应用配置，统一入口"""

    polymarket: PolymarketConfig = field(default_factory=PolymarketConfig)
    llm: LLMConfig = field(default_factory=LLMConfig)
    scan: ScanConfig = field(default_factory=ScanConfig)
    kb: KnowledgeBaseConfig = field(default_factory=KnowledgeBaseConfig)
    simulation: SimulationConfig = field(default_factory=SimulationConfig)
    spread: SpreadConfig = field(default_factory=SpreadConfig)
    tail: TailConfig = field(default_factory=TailConfig)
    bonding: BondingConfig = field(default_factory=BondingConfig)
    domain_filter: DomainFilterConfig = field(default_factory=DomainFilterConfig)
    negative_risk: NegativeRiskConfig = field(default_factory=NegativeRiskConfig)
    portfolio: PortfolioConfig = field(default_factory=PortfolioConfig)
    node: NodeConfig = field(default_factory=NodeConfig)

    def __post_init__(self) -> None:
        """启动时加载 config_overrides.json（由 weekly_optimize.py 写入）"""
        self._apply_overrides()

    def _apply_overrides(self) -> None:
        """
        读取 config_overrides.json 并动态更新对应字段。
        文件格式：{"scan.llm_confidence_threshold": 0.85, "simulation.kelly_fraction": 0.4}
        weekly_optimize.py 会写入此文件；下次启动时自动生效。
        """
        override_path = "config_overrides.json"
        if not os.path.exists(override_path):
            return
        try:
            with open(override_path, encoding="utf-8") as f:
                overrides: dict = json.load(f)
            for key, value in overrides.items():
                if "." not in key:
                    continue
                section, attr = key.split(".", 1)
                sub = getattr(self, section, None)
                if sub is not None and hasattr(sub, attr):
                    setattr(sub, attr, value)
                    import logging
                    logging.getLogger("config").info(
                        f"[config_override] {key} = {value}"
                    )
        except Exception as e:
            import logging
            logging.getLogger("config").warning(f"加载 config_overrides.json 失败: {e}")

    def validate(self) -> None:
        """启动前校验必要字段，缺失则抛出明确错误"""
        errors = []
        # 模拟盘模式下不需要链上私钥
        if not self.simulation.simulation_mode:
            if not self.polymarket.private_key:
                errors.append("环境变量 POLY_PRIVATE_KEY 未设置（链上签名必须）")
            if not self.polymarket.api_key:
                errors.append("环境变量 POLY_API_KEY 未设置（CLOB 鉴权必须）")
        if not self.llm.api_key:
            errors.append("环境变量 LLM_API_KEY 未设置（LLM 分析必须，MiniMax/OpenAI 均可）")
        if errors:
            raise EnvironmentError(
                "配置校验失败，请设置以下环境变量：\n" + "\n".join(f"  - {e}" for e in errors)
            )


# 模块级单例，供其他模块直接 import 使用
CONFIG = AppConfig()
