#!/bin/bash
# 安装四个采集任务的定时运行（macOS launchd，影子模式）。时间比 openclaw 的同名任务晚 10 分钟，
# 避免同一时刻请求同一来源，也便于当天对照。
# 用法：bash scripts/install_collect.sh        卸载：bash scripts/install_collect.sh --uninstall
set -euo pipefail
DIR="$(cd "$(dirname "$0")/.." && pwd)"
AGENTS="$HOME/Library/LaunchAgents"
PY="$(command -v python3)"
[[ "${1:-}" == "--uninstall" ]] || mkdir -p "$DIR/data/collect" "$AGENTS"

# 任务  时:分 ...
while read -r JOB TIMES; do
  LABEL="local.rsi.collect.$JOB"
  PLIST="$AGENTS/$LABEL.plist"
  launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
  if [[ "${1:-}" == "--uninstall" ]]; then rm -f "$PLIST"; echo "已卸载 $JOB"; continue; fi
  CAL=""
  for T in $TIMES; do
    CAL="$CAL<dict><key>Hour</key><integer>${T%%:*}</integer><key>Minute</key><integer>${T##*:}</integer></dict>"
  done
  cat > "$PLIST" <<PL
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>$LABEL</string>
  <key>WorkingDirectory</key><string>$DIR</string>
  <key>ProgramArguments</key><array>
    <string>$PY</string><string>-m</string><string>rsi_news.collect</string><string>run</string><string>$JOB</string>
  </array>
  <key>StartCalendarInterval</key><array>$CAL</array>
  <key>EnvironmentVariables</key><dict>
    <key>PATH</key><string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin</string>
  </dict>
  <key>StandardOutPath</key><string>$DIR/data/collect/collect.log</string>
  <key>StandardErrorPath</key><string>$DIR/data/collect/collect.log</string>
</dict></plist>
PL
  launchctl bootstrap "gui/$(id -u)" "$PLIST"
  echo "已安装 ${JOB}：${TIMES}"
done <<'JOBS'
arxiv_monitor 8:10 20:10
run_hn_fixed 8:55 14:55 20:55
ai_leaders_blogs 13:40
rss_blogs 18:10
JOBS
echo "日志：$DIR/data/collect/collect.log"
