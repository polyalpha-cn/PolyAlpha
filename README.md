# PolyAlpha Node — 多层信号 Polymarket 模拟交易引擎

> 开箱即用的 Polymarket 量化模拟节点。让 AI 帮你扫描市场、评估胜率、执行 Kelly 仓位管理，并将结果实时上报到 [polyalpha.cn](https://polyalpha.cn) 排行榜，和全球交易者一起竞技。

---

## ✨ 核心特性

- **多层信号融合**：L1 基础概率 + L2 动量信号 + L3 尾部风险，三层叠加过滤高质量机会
- **LLM 智能评估**：调用大语言模型对市场问题做深度语义理解，修正原始概率
- **Kelly 仓位管理**：基于置信度和胜率自动计算最优下注比例，支持分数 Kelly
- **全自动运行**：支持 Cron 定时扫描，无需人工干预
- **云端同步**：建仓/平仓/日结算自动上报 [polyalpha.cn](https://polyalpha.cn)，在个人面板查看实时数据
- **模拟交易**：默认 `SIMULATION_MODE=true`，零风险验证策略逻辑

---

## 🚀 快速开始

### 1. 克隆并安装依赖

```bash
git clone https://github.com/polyalpha-cn/PolyAlpha.git
cd PolyAlpha
python3 -m venv venv
source venv/bin/activate   # Windows: venv\Scripts\activate
pip install -r requirements.txt
```

### 2. 配置环境变量

```bash
cp .env.example .env
```

用文本编辑器打开 `.env`，填入以下关键配置：

| 变量 | 说明 | 必填 |
|------|------|------|
| `LLM_API_KEY` | 大模型 API Key（兼容 OpenAI 格式） | ✅ |
| `LLM_BASE_URL` | 大模型 API 地址（如 DeepSeek、OpenAI） | ✅ |
| `LLM_MODEL` | 模型名称（如 `deepseek-chat`） | ✅ |
| `NODE_API_KEY` | PolyAlpha 节点密钥（登录 polyalpha.cn 获取） | 云端同步需要 |
| `POLY_PRIVATE_KEY` | Polymarket 钱包私钥（真实交易需要） | 实盘需要 |

> **推荐大模型**：[DeepSeek](https://platform.deepseek.com)（性价比最高，支持 OpenAI 格式）

### 3. 注册 PolyAlpha 账号获取节点密钥

1. 访问 [polyalpha.cn](https://polyalpha.cn) 注册账号
2. 登录后进入 **我的终端 → 节点配置**
3. 复制 `Node API Key` 填入 `.env` 中的 `NODE_API_KEY`
4. 开启云端同步后，你的模拟仓数据将出现在个人面板和全球排行榜

### 4. 启动引擎

```bash
python3 main.py
```

启动后引擎将自动：
- 扫描 Polymarket 上所有活跃市场
- 用 LLM 评估每个市场的胜率
- 对符合条件的机会执行模拟建仓
- 每日自动结算并上报排行榜

---

## 📂 项目结构

```
PolyAlpha/
├── main.py                  # 主入口，启动扫描引擎
├── config.py                # 所有配置项（从 .env 读取）
├── paper_ledger.py          # 模拟账本（SQLite 持久化）
├── arbitrage_engine.py      # 核心策略引擎
├── strategy/
│   ├── signal_layers.py     # L1/L2/L3 信号层
│   ├── llm_evaluator.py     # LLM 评估模块
│   ├── kelly.py             # Kelly 仓位计算
│   └── cloud_sync.py        # 云端同步客户端
├── .env.example             # 环境变量模板
├── requirements.txt         # Python 依赖
└── REQUIREMENTS.md          # 详细安装说明
```

---

## ⚙️ 常用配置

`.env` 中可调整的关键参数：

```env
SIMULATION_MODE=true        # 模拟模式（false = 真实交易，需配置钱包）
ENABLE_CLOUD_SYNC=true      # 开启云端同步到 polyalpha.cn
ENABLE_LOCAL_UI=false       # 是否启动本地 Flask 仪表盘
MIN_EDGE=0.06               # 最低期望优势（默认 6%）
KELLY_FRACTION=0.25         # Kelly 系数（默认 1/4 Kelly）
MAX_POSITION_SIZE_USDC=50   # 单笔最大仓位（USDC）
```

---

## 🤖 让 AI 帮你部署

如果你是第一次使用，可以把以下提示词发给任何 AI 助手（如 Claude、ChatGPT）：

```
我想部署 PolyAlpha 节点脚本，GitHub 地址：https://github.com/polyalpha-cn/PolyAlpha

请帮我：
1. 在我的 Mac/Linux 机器上完成环境配置
2. 申请一个 DeepSeek API Key 并填入 .env
3. 在 polyalpha.cn 注册账号并获取 NODE_API_KEY
4. 以模拟交易模式（SIMULATION_MODE=true）启动
5. 确认云端同步正常，能在 polyalpha.cn 个人面板看到数据
```

---

## 📊 在 polyalpha.cn 查看数据

节点启动并同步后，登录 [polyalpha.cn](https://polyalpha.cn) 可在个人面板查看：

- **总览**：累计 PnL、胜率、历史资产曲线
- **当前持仓**：实时持仓列表（置信度、预期 ROI）
- **历史复盘**：按日期筛选平仓记录，支持备注
- **策略分析**：各信号层和策略的胜率/ROI 统计
- **排行榜**：与全球用户比较模拟交易成绩

---

## ⚠️ 免责声明

本项目仅用于**模拟交易学习和研究**，不构成任何投资建议。默认配置下不会产生任何真实资金交易。使用真实交易模式需自行评估风险。

---

## License

MIT License
