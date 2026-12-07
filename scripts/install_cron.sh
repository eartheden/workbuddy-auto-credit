#!/usr/bin/env bash
# Linux / 通用 crontab 安装。
# 用法：bash scripts/install_cron.sh [项目绝对路径]
#
# 三个确定动作点（不轮询）：
#   00:10  签到 + 派出 + 阻塞到 arrive_at 领取（--wait 一次闭环）
#   05:30  兜底补签 / 补领（00:10 派出的最晚 04:10 到达）
#   09:30  末次兜底
set -euo pipefail

PROJECT_DIR="${1:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
PYTHON="$(command -v python3)"
TAG="# wbauto"
CMD="cd $PROJECT_DIR && $PYTHON -m wbauto >> \$HOME/.workbuddy/wbauto/cron.log 2>&1"

mkdir -p "$HOME/.workbuddy/wbauto"
TMP="$(mktemp)"
crontab -l 2>/dev/null | grep -v "$TAG" > "$TMP" || true
{
  echo "10 0 * * * $CMD --wait $TAG"
  echo "30 5 * * * $CMD $TAG"
  echo "30 9 * * * $CMD $TAG"
} >> "$TMP"
crontab "$TMP"
rm -f "$TMP"

echo "✓ 已写入 crontab：00:10（--wait）/ 05:30 / 09:30"
echo "  查看：crontab -l | grep wbauto"
echo "  卸载：crontab -l | grep -v '$TAG' | crontab -"
