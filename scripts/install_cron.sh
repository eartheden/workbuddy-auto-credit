#!/usr/bin/env bash
# Linux / 通用 crontab 安装（无 systemd 时用）。
# 用法：bash scripts/install_cron.sh [项目绝对路径]
set -euo pipefail

PROJECT_DIR="${1:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
PYTHON="$(command -v python3)"
TAG="# wbauto"
# 兜底时间点，脚本幂等
SCHEDULE="7 9,12,15,18,21 * * *"
LINE="$SCHEDULE cd $PROJECT_DIR && $PYTHON -m wbauto >> \$HOME/.workbuddy/wbauto/cron.log 2>&1 $TAG"

mkdir -p "$HOME/.workbuddy/wbauto"
TMP="$(mktemp)"
crontab -l 2>/dev/null | grep -v "$TAG" > "$TMP" || true
echo "$LINE" >> "$TMP"
crontab "$TMP"
rm -f "$TMP"

echo "✓ 已写入 crontab：$SCHEDULE"
echo "  查看：crontab -l | grep wbauto"
echo "  卸载：crontab -l | grep -v '$TAG' | crontab -"
