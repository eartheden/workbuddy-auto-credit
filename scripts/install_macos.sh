#!/usr/bin/env bash
# 安装 macOS launchd 定时任务（多时间点兜底，脚本幂等）。
# 用法：bash scripts/install_macos.sh [项目绝对路径]
set -euo pipefail

PROJECT_DIR="${1:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
LABEL="com.wbauto.daily"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
PYTHON="$(command -v python3)"

# 兜底时间点：早中晚各一次，脚本幂等，重复执行无副作用
HOURS=(0 5 9)

if [ ! -f "$PROJECT_DIR/wbauto/cli.py" ]; then
  echo "✗ 未找到 $PROJECT_DIR/wbauto/cli.py，请传入正确的项目路径" >&2
  exit 1
fi

mkdir -p "$HOME/Library/LaunchAgents" "$HOME/.workbuddy/wbauto"

{
  cat <<PLIST_HEAD
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>$LABEL</string>
  <key>ProgramArguments</key>
  <array>
    <string>$PYTHON</string>
    <string>-m</string>
    <string>wbauto</string>
  </array>
  <key>WorkingDirectory</key>
  <string>$PROJECT_DIR</string>
  <key>RunAtLoad</key>
  <false/>
  <key>StandardOutPath</key>
  <string>$HOME/.workbuddy/wbauto/launchd.out.log</string>
  <key>StandardErrorPath</key>
  <string>$HOME/.workbuddy/wbauto/launchd.err.log</string>
  <key>StartCalendarInterval</key>
  <array>
PLIST_HEAD
  for h in "${HOURS[@]}"; do
    cat <<PLIST_ITEM
    <dict>
      <key>Hour</key><integer>$h</integer>
      <key>Minute</key><integer>$([ "$h" = "0" ] && echo 10 || echo 30)</integer>
    </dict>
PLIST_ITEM
  done
  cat <<'PLIST_TAIL'
  </array>
</dict>
</plist>
PLIST_TAIL
} > "$PLIST"

# 已加载则先卸载，避免 launchctl 报重复
launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$PLIST"

echo "✓ 已安装：$PLIST"
echo "  执行时间：每天 00:10 / 05:30 / 09:30（确定性动作点，不轮询）"
echo "  立即测试：launchctl kickstart -p gui/$(id -u)/$LABEL"
echo "  卸载：bash scripts/uninstall_macos.sh"
