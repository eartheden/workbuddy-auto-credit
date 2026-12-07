#!/usr/bin/env bash
# 卸载 macOS launchd 定时任务。
set -euo pipefail

LABEL="com.wbauto.daily"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"

launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
if [ -f "$PLIST" ]; then
  rm -f "$PLIST"
  echo "✓ 已卸载并删除 $PLIST"
else
  echo "未找到 $PLIST，无需卸载"
fi
echo "  运行日志保留在 ~/.workbuddy/wbauto/（可手动删除）"
