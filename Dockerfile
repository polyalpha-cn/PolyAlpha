# ============================================================
# PolyAlpha Node — Dockerfile
# 构建：docker build -t polyalpha-node .
# 运行：docker compose up -d
# ============================================================

FROM python:3.11-slim

# 元信息
LABEL maintainer="PolyAlpha"
LABEL description="PolyAlpha Node — Polymarket AI Arbitrage Node"

# 减少 Python 输出缓冲（让 docker logs 实时可见）
ENV PYTHONUNBUFFERED=1
ENV PYTHONDONTWRITEBYTECODE=1

WORKDIR /app

# 先单独复制依赖文件，利用 Docker layer 缓存
# 只有 requirements.txt 变化时才重新 pip install
COPY requirements.txt .

RUN pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir -r requirements.txt

# 复制全部项目文件
COPY . .

# 数据目录（SQLite DB / 日志 / 提示词等需要持久化的目录）
# 在 docker-compose.yml 中挂载为 volume，容器重建后数据不丢失
RUN mkdir -p /data/logs /data/knowledge_base /data/prompts

# 将数据目录软链接到 /app 内（脚本直接使用相对路径）
# 实际由 docker-compose volumes 覆盖，此处只确保目录存在
RUN ln -sfn /data/logs          /app/logs      2>/dev/null || true
RUN ln -sfn /data/knowledge_base /app/knowledge_base 2>/dev/null || true
RUN ln -sfn /data/prompts       /app/prompts   2>/dev/null || true

# 默认运行主扫描引擎（Headless 模式）
# 如需启动 Dashboard，在 docker-compose.yml 中另起一个 service
CMD ["python3", "main.py"]
