#!/usr/bin/env bash
# cron_setup.sh - Polymarket 套利系统调度配置
#
# 使用方式：
#   1. 修改下面的 PROJECT_DIR 和 PYTHON_BIN 为你的实际路径
#   2. 运行: bash cron_setup.sh
#   3. 验证: crontab -l
#
# 调度策略（防止死循环）：
#   08:00  daily_settle.py  - 清算昨日未平仓仓位，生成简报
#   08:30  main.py          - 扫描新机会并模拟建仓（SINGLE_RUN=true 运行一次退出）
#   09:00  weekly_optimize  - 仅周日：读取7天数据，LLM 策略反思

set -e

# ════════════════════════════════════════
# ⚠ 修改为你的实际路径
PROJECT_DIR="$HOME/polymarket_arb"
PYTHON_BIN="python3"          # 或 /usr/bin/python3, ~/.venv/bin/python 等
# ════════════════════════════════════════

LOGDIR="$PROJECT_DIR/logs"

CRON_JOBS=$(cat <<EOF
# ── Polymarket 套利系统 ──────────────────────────────────────────
# 每天 08:00：日清算（结算昨日仓位，生成每日简报）
0 8 * * * cd $PROJECT_DIR && $PYTHON_BIN daily_settle.py >> $LOGDIR/cron.log 2>&1

# 每天 08:30：扫描 + 模拟建仓（SINGLE_RUN=true 确保只跑一次）
30 8 * * * cd $PROJECT_DIR && SINGLE_RUN=true $PYTHON_BIN main.py >> $LOGDIR/cron.log 2>&1

# 每周日 09:00：策略迭代（--auto-apply 自动应用建议，去掉则需手动确认）
0 9 * * 0 cd $PROJECT_DIR && $PYTHON_BIN weekly_optimize.py --auto-apply >> $LOGDIR/cron.log 2>&1
# ────────────────────────────────────────────────────────────────
EOF
)

echo "即将安装以下 cron 任务："
echo "─────────────────────────────────────────────────────────────"
echo "$CRON_JOBS"
echo "─────────────────────────────────────────────────────────────"
read -p "确认安装？(yes/no): " confirm

if [ "$confirm" != "yes" ]; then
    echo "已取消"
    exit 0
fi

mkdir -p "$LOGDIR"

# 追加到现有 crontab（不覆盖）
( crontab -l 2>/dev/null; echo "$CRON_JOBS" ) | crontab -

echo ""
echo "✓ Cron 任务已安装。使用 'crontab -l' 查看，'crontab -e' 编辑。"
echo ""
echo "手动测试命令："
echo "  cd $PROJECT_DIR && $PYTHON_BIN daily_settle.py"
echo "  cd $PROJECT_DIR && SINGLE_RUN=true $PYTHON_BIN main.py"
echo "  cd $PROJECT_DIR && $PYTHON_BIN weekly_optimize.py"
