# PolyAlpha Node — 依赖说明

## 快速安装

```bash
pip install -r requirements.txt
```

## Python 版本要求

- **Python 3.9+**（已在 3.9.6 / 3.11 / 3.12 上测试）

## 依赖清单

| 包名 | 版本要求 | 用途 |
|------|----------|------|
| `py-clob-client` | ≥0.17.0 | Polymarket CLOB 交易所接口（链上执行） |
| `requests` | ≥2.31.0 | HTTP 客户端（Gamma API / 云端同步） |
| `cloudscraper` | ≥1.2.71 | 绕过 Gamma API 反爬虫限制 |
| `openai` | ≥1.30.0 | LLM 语义分析（支持任意 OpenAI 兼容接口） |
| `python-dotenv` | ≥1.0.0 | 从 `.env` 文件读取环境变量 |
| `flask` | ≥3.0.0 | 本地 Dashboard（`ENABLE_LOCAL_UI=true` 时启用） |

## 可选依赖

以下依赖默认不安装，按需开启（取消 requirements.txt 中对应行注释）：

| 包名 | 用途 |
|------|------|
| `chromadb` | 向量知识库后端（`kb_type="chromadb"`） |
| `sentence-transformers` | 本地 BGE Embedding 模型 |

## 环境准备

1. **克隆仓库**
   ```bash
   git clone https://github.com/polyalpha/polymarket-arb.git
   cd polymarket-arb
   ```

2. **创建虚拟环境（推荐）**
   ```bash
   python3 -m venv venv
   source venv/bin/activate   # macOS/Linux
   # venv\Scripts\activate    # Windows
   ```

3. **安装依赖**
   ```bash
   pip install -r requirements.txt
   ```

4. **配置环境变量**
   ```bash
   cp .env.example .env
   # 用文本编辑器打开 .env，填入你的 NODE_API_KEY 和 LLM_API_KEY
   ```

5. **启动节点**
   ```bash
   python main.py
   ```

## 常见问题

**Q: 不想真实交易，只想试试看？**
> 在 `.env` 中设置 `SIMULATION_MODE=true`，无需链上资金即可运行模拟盘。

**Q: 没有 Polymarket API Key 怎么办？**
> 模拟模式下 `POLY_*` 字段可以留空。真实交易需要先在 [polymarket.com](https://polymarket.com) 完成链上身份认证。

**Q: LLM 用哪个模型合适？**
> 推荐从低成本的 `gpt-4o-mini` 或国产 `DeepSeek-V3` 开始测试。将 `LLM_BASE_URL` 改为对应接口地址即可。
