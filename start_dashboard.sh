#!/usr/bin/env bash
# start_dashboard.sh — 启动本地仪表盘（Cloudflare Tunnel 穿透版）
#
# 本地地址：           http://localhost:8050
#
# 用法：
#   bash start_dashboard.sh          # 前台运行，Ctrl+C 停止
#   bash start_dashboard.sh --bg     # 后台 daemon 模式

set -e
cd "$(dirname "$0")"

PORT=8050
TUNNEL_NAME="poly-dash"
LOG_DIR="logs"
FLASK_LOG="$LOG_DIR/dashboard.log"
TUNNEL_LOG="$LOG_DIR/cloudflared.log"
FLASK_PID_FILE="/tmp/poly_flask.pid"
TUNNEL_PID_FILE="/tmp/poly_tunnel.pid"

mkdir -p "$LOG_DIR"

BG_MODE=false
[[ "${1:-}" == "--bg" ]] && BG_MODE=true

# ── 工具函数 ──────────────────────────────────────────────
check_port() {
  # 检查端口是否已被占用（非本脚本）
  if lsof -ti tcp:"$PORT" &>/dev/null; then
    local pid
    pid=$(lsof -ti tcp:"$PORT" | head -1)
    local cmd
    cmd=$(ps -p "$pid" -o comm= 2>/dev/null || echo "unknown")
    if [[ "$cmd" == *"python"* ]]; then
      echo "  ℹ️  端口 $PORT 已有 Python 进程 (PID $pid)，跳过重启"
      echo "$pid" > "$FLASK_PID_FILE"
      return 1
    else
      echo "  ⚠️  端口 $PORT 被 $cmd (PID $pid) 占用，尝试终止…"
      kill "$pid" 2>/dev/null || true
      sleep 1
    fi
  fi
  return 0
}

stop_existing() {
  # 停止上一次运行的进程
  for pf in "$FLASK_PID_FILE" "$TUNNEL_PID_FILE"; do
    if [[ -f "$pf" ]]; then
      local old_pid
      old_pid=$(cat "$pf")
      kill "$old_pid" 2>/dev/null && echo "  已停止旧进程 PID $old_pid" || true
      rm -f "$pf"
    fi
  done
}

# ── 环境检查 ──────────────────────────────────────────────
echo ""
echo "╔══════════════════════════════════════════════════╗"
echo "║   PolyEdge Dashboard  —  永久域名版              ║"
echo "║   http://localhost:8050                ║"
echo "╚══════════════════════════════════════════════════╝"
echo ""

if ! command -v cloudflared &>/dev/null; then
  echo "✗ 未找到 cloudflared，请先运行：brew install cloudflare/cloudflare/cloudflared"
  exit 1
fi
if [[ ! -f ~/.cloudflared/cert.pem ]]; then
  echo "✗ 未找到授权证书，请先运行：cloudflared tunnel login"
  exit 1
fi

stop_existing

# ── 启动 Flask ────────────────────────────────────────────
echo "► [1/2] 启动 Flask 仪表盘（端口 $PORT）…"
if check_port; then
  if $BG_MODE; then
    PORT=$PORT nohup python3 dashboard.py > "$FLASK_LOG" 2>&1 &
    FLASK_PID=$!
    echo "$FLASK_PID" > "$FLASK_PID_FILE"
    echo "  后台运行，PID $FLASK_PID，日志 → $FLASK_LOG"
  else
    PORT=$PORT python3 dashboard.py > "$FLASK_LOG" 2>&1 &
    FLASK_PID=$!
    echo "$FLASK_PID" > "$FLASK_PID_FILE"
  fi

  # 等待 Flask 就绪
  for i in {1..10}; do
    if curl --noproxy localhost -sf "http://localhost:$PORT/" -o /dev/null 2>/dev/null; then
      echo "  ✓ Flask 已就绪 http://localhost:$PORT"
      break
    fi
    sleep 1
    if [[ $i -eq 10 ]]; then
      echo "  ✗ Flask 启动超时，请查看 $FLASK_LOG"
      cat "$FLASK_LOG" | tail -20
      exit 1
    fi
  done
fi

# ── 确保 Cloudflare edge IP 走真实网关（绕过 Clash TUN）────
GW=$(netstat -rn | grep "^default" | grep -v utun | awk '{print $2}' | head -1)
if [[ -n "$GW" ]]; then
  for subnet in 198.41.192.0/20 198.41.200.0/21 162.158.0.0/15; do
    if ! netstat -rn | grep -q "^${subnet%%/*}"; then
      route add -net "$subnet" "$GW" 2>/dev/null || true
    fi
  done
fi

# ── 启动 Cloudflare Tunnel ────────────────────────────────
echo ""
echo "► [2/2] 启动 Cloudflare Tunnel（$TUNNEL_NAME）…"
if $BG_MODE; then
  nohup env -u http_proxy -u https_proxy \
    env -u http_proxy -u https_proxy \
    cloudflared tunnel --config ~/.cloudflared/config.yml run "$TUNNEL_NAME" \
    > "$TUNNEL_LOG" 2>&1 &
  TUNNEL_PID=$!
  echo "$TUNNEL_PID" > "$TUNNEL_PID_FILE"
  sleep 3
  if kill -0 "$TUNNEL_PID" 2>/dev/null; then
    echo "  ✓ Tunnel 已启动，PID $TUNNEL_PID，日志 → $TUNNEL_LOG"
  else
    echo "  ✗ Tunnel 启动失败，查看 $TUNNEL_LOG"
    cat "$TUNNEL_LOG" | tail -20
    exit 1
  fi
else
  env -u http_proxy -u https_proxy \
    cloudflared tunnel --config ~/.cloudflared/config.yml run "$TUNNEL_NAME" \
    > "$TUNNEL_LOG" 2>&1 &
  TUNNEL_PID=$!
  echo "$TUNNEL_PID" > "$TUNNEL_PID_FILE"
  sleep 3
fi

# ── 状态摘要 ─────────────────────────────────────────────
echo ""
echo "══════════════════════════════════════════════════"
echo "  ✅ 服务已就绪"
echo ""
echo "  📱 公网访问（手机/电脑均可）："
echo "     http://localhost:8050"
echo ""
echo "  💻 本地访问："
echo "     http://localhost:$PORT"
echo ""
echo "  📄 日志文件："
echo "     Flask  → $FLASK_LOG"
echo "     Tunnel → $TUNNEL_LOG"
echo ""
if $BG_MODE; then
  echo "  停止服务：bash stop_dashboard.sh"
else
  echo "  按 Ctrl+C 停止所有服务"
fi
echo "══════════════════════════════════════════════════"
echo ""

# ── 前台模式：等待并捕获 Ctrl+C ──────────────────────────
if ! $BG_MODE; then
  trap "echo ''; echo '► 正在停止服务…'; kill \$(cat $FLASK_PID_FILE 2>/dev/null) 2>/dev/null; kill \$(cat $TUNNEL_PID_FILE 2>/dev/null) 2>/dev/null; rm -f $FLASK_PID_FILE $TUNNEL_PID_FILE; echo '  已停止'; exit 0" INT TERM
  echo "  [前台模式] 按 Ctrl+C 退出，或用 --bg 参数后台运行"
  echo ""
  tail -f "$TUNNEL_LOG"
fi
