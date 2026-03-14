#!/usr/bin/env bash
# stop_dashboard.sh — 停止 PolyEdge Dashboard 所有后台进程
cd "$(dirname "$0")"
for pf in /tmp/poly_flask.pid /tmp/poly_tunnel.pid; do
  if [[ -f "$pf" ]]; then
    pid=$(cat "$pf")
    kill "$pid" 2>/dev/null && echo "已停止 PID $pid" || echo "PID $pid 已不存在"
    rm -f "$pf"
  fi
done
# 兜底：按进程名清理
pkill -f "dashboard.py"   2>/dev/null && echo "已清理 dashboard.py"  || true
pkill -f "cloudflared tunnel" 2>/dev/null && echo "已清理 cloudflared" || true
echo "停止完成"
