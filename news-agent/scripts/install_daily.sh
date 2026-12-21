#!/bin/bash
# 安装每日定时任务（macOS launchd）。用法：bash scripts/install_daily.sh [小时] [分钟]
# 默认每天 07:00 运行。Mac 在那个时间点睡眠的话，唤醒后会补跑一次。
# 卸载：bash scripts/install_daily.sh --uninstall
set -euo pipefail
LABEL="local.rsi.news"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"

if [[ "${1:-}" == "--uninstall" ]]; then
  launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
  rm -f "$PLIST"; echo "已卸载"; exit 0
fi

HOUR="${1:-7}"; MIN="${2:-0}"
DIR="$(cd "$(dirname "$0")/.." && pwd)"
PY="$(command -v python3)"
mkdir -p "$DIR/data" "$HOME/Library/LaunchAgents"

cat > "$PLIST" <<PL
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>$LABEL</string>
  <key>WorkingDirectory</key><string>$DIR</string>
  <key>ProgramArguments</key><array>
    <string>$PY</string><string>-m</string><string>rsi_news</string><string>run</string>
  </array>
  <key>StartCalendarInterval</key><dict>
    <key>Hour</key><integer>$HOUR</integer><key>Minute</key><integer>$MIN</integer>
  </dict>
  <key>EnvironmentVariables</key><dict>
    <key>PATH</key><string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin</string>
  </dict>
  <key>StandardOutPath</key><string>$DIR/data/daily.log</string>
  <key>StandardErrorPath</key><string>$DIR/data/daily.log</string>
</dict></plist>
PL

launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$PLIST"
printf '已安装：每天 %02d:%02d 运行，Python=%s\n日志：%s/data/daily.log\n立即试跑：launchctl kickstart gui/%s/%s\n' \
  "$HOUR" "$MIN" "$PY" "$DIR" "$(id -u)" "$LABEL"
