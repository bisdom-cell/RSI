#!/bin/bash
# 安装网页入口为常驻服务（macOS launchd）：登录后自动启动，退出后自动拉起。只监听 127.0.0.1。
# 用法：bash scripts/install_web.sh [config.toml 的路径] [端口]
# 不写路径时，自动用每日简报任务（install_daily.sh 装的那个）所在目录的 config.toml，
# 保证网页看到的就是每天在生成的那份数据；没装过每日任务则用本目录的。
# 卸载：bash scripts/install_web.sh --uninstall
set -euo pipefail
LABEL="local.rsi.web"
AGENTS="$HOME/Library/LaunchAgents"
PLIST="$AGENTS/$LABEL.plist"

if [[ "${1:-}" == "--uninstall" ]]; then
  launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
  rm -f "$PLIST"; echo "已卸载"; exit 0
fi

DIR="$(cd "$(dirname "$0")/.." && pwd)"
CONFIG="${1:-}"
PORT="${2:-8787}"
if [[ -z "$CONFIG" ]]; then
  DAILY="$(/usr/libexec/PlistBuddy -c 'Print :WorkingDirectory' "$AGENTS/local.rsi.news.plist" 2>/dev/null || true)"
  CONFIG="${DAILY:-$DIR}/config.toml"
fi
if [[ ! -f "$CONFIG" ]]; then
  echo "找不到配置文件：${CONFIG}"; exit 1
fi
CONFIG="$(cd "$(dirname "$CONFIG")" && pwd)/$(basename "$CONFIG")"
PY="$(command -v python3)"
mkdir -p "$DIR/data" "$AGENTS"

cat > "$PLIST" <<PL
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>$LABEL</string>
  <key>WorkingDirectory</key><string>$DIR</string>
  <key>ProgramArguments</key><array>
    <string>$PY</string><string>-m</string><string>rsi_news</string>
    <string>-c</string><string>$CONFIG</string>
    <string>web</string><string>--port</string><string>$PORT</string>
  </array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>30</integer>
  <key>EnvironmentVariables</key><dict>
    <key>PATH</key><string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin</string>
    <key>PYTHONIOENCODING</key><string>utf-8</string>
  </dict>
  <key>StandardOutPath</key><string>$DIR/data/web.log</string>
  <key>StandardErrorPath</key><string>$DIR/data/web.log</string>
</dict></plist>
PL

launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
# 重装时旧服务要过一会儿才真正退出，这期间 bootstrap 会报错，所以重试几次
for N in 1 2 3 4 5 6; do
  if launchctl bootstrap "gui/$(id -u)" "$PLIST"; then break; fi
  if [[ "$N" == 6 ]]; then echo "launchd 注册失败"; exit 1; fi
  sleep 2
done

for _ in 1 2 3 4 5 6 7 8 9 10; do
  sleep 1
  CODE="$(curl -s -o /dev/null -w '%{http_code}' --noproxy '*' "http://127.0.0.1:${PORT}/prompts" || true)"
  if [[ "$CODE" == "200" ]]; then
    printf '已启动：http://localhost:%s\n数据来自：%s\n日志：%s/data/web.log\n' "$PORT" "$CONFIG" "$DIR"
    exit 0
  fi
done
echo "没有启动成功，最近的日志："
tail -n 20 "$DIR/data/web.log" || true
exit 1
