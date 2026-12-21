#!/bin/bash
# 安装影子对比评测的定时任务（macOS launchd）：每 30 分钟只读快照一次 openclaw 缓存，再让本地模型补跑最多 20 条。
# openclaw 的 arxiv 一天两轮、hn 一天三轮，缓存每轮会被覆盖，所以要比它们跑得勤。
# 用法：bash scripts/install_shadow.sh        卸载：bash scripts/install_shadow.sh --uninstall
set -euo pipefail
LABEL="local.rsi.shadow"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"

if [[ "${1:-}" == "--uninstall" ]]; then
  launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
  rm -f "$PLIST"; echo "已卸载"; exit 0
fi

DIR="$(cd "$(dirname "$0")/.." && pwd)"
PY="$(command -v python3)"
mkdir -p "$DIR/data/shadow" "$HOME/Library/LaunchAgents"

cat > "$PLIST" <<PL
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>$LABEL</string>
  <key>WorkingDirectory</key><string>$DIR</string>
  <key>ProgramArguments</key><array>
    <string>/bin/sh</string><string>-c</string>
    <string>"$PY" -m rsi_news.shadow snapshot; "$PY" -m rsi_news.shadow replay --limit 20</string>
  </array>
  <key>StartInterval</key><integer>1800</integer>
  <key>EnvironmentVariables</key><dict>
    <key>PATH</key><string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin</string>
  </dict>
  <key>StandardOutPath</key><string>$DIR/data/shadow/shadow.log</string>
  <key>StandardErrorPath</key><string>$DIR/data/shadow/shadow.log</string>
</dict></plist>
PL

launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$PLIST"
printf '已安装：每 30 分钟运行一次，Python=%s\n日志：%s/data/shadow/shadow.log\n' "$PY" "$DIR"
