#!/bin/bash
# 把每日简报从旧目录搬到本目录：复制配置、数据库、提示词、往期简报，再把定时任务指过来。
# 用法：bash scripts/migrate_daily.sh [旧目录]。不填旧目录时，从现有定时任务里读。
# 旧目录只读不改。退回：在旧目录里运行 bash scripts/install_daily.sh，再回本目录运行 bash scripts/install_web.sh
set -euo pipefail
NEW="$(cd "$(dirname "$0")/.." && pwd -P)"
PLIST="$HOME/Library/LaunchAgents/local.rsi.news.plist"

plist_get() { /usr/libexec/PlistBuddy -c "Print :$1" "$PLIST" 2>/dev/null || true; }

# 网页入口若已安装，让它也读本目录，否则看不到新简报，打分和批准还会写进旧库
move_web() {
  local WEB="$HOME/Library/LaunchAgents/local.rsi.web.plist" PORT
  [[ -f "${WEB}" ]] || return 0
  PORT="$(/usr/libexec/PlistBuddy -c "Print :ProgramArguments:7" "${WEB}" 2>/dev/null || true)"
  echo "网页入口改读本目录："
  if ! bash "${NEW}/scripts/install_web.sh" "${NEW}/config.toml" "${PORT:-8787}"; then
    echo "简报已搬好，但网页入口没有切换成功。请再运行一次：bash scripts/migrate_daily.sh"; exit 1
  fi
}

OLD="${1:-$(plist_get WorkingDirectory)}"
if [[ -z "${OLD}" || ! -d "${OLD}" ]]; then echo "找不到旧目录，请写明：bash scripts/migrate_daily.sh 旧目录"; exit 1; fi
OLD="$(cd "${OLD}" && pwd -P)"
HOUR="$(plist_get StartCalendarInterval:Hour)"
MIN="$(plist_get StartCalendarInterval:Minute)"
echo "现在从这里运行：${OLD}"
if [[ "${OLD}" == "${NEW}" ]]; then echo "定时任务已经指向本目录，不用搬"; move_web; exit 0; fi

# 先检查再动手，任何一项不满足都不留下半成品
[[ -f "${OLD}/data/rsi_news.db" ]] || { echo "旧目录里没有 data/rsi_news.db，停止"; exit 1; }
for F in data/rsi_news.db data/prompts; do
  if [[ -e "${NEW}/${F}" ]]; then echo "本目录已有 ${F}，不覆盖，停止"; exit 1; fi
done
if [[ -f "${NEW}/config.toml" && -f "${OLD}/config.toml" ]] && ! cmp -s "${OLD}/config.toml" "${NEW}/config.toml"; then
  echo "两边的 config.toml 不同，不覆盖，停止"; exit 1
fi

mkdir -p "${NEW}/data" "${NEW}/briefs"
rm -rf "${NEW}/data/prompts.tmp" "${NEW}/data/rsi_news.db.tmp"
[[ ! -f "${OLD}/config.toml" ]] || cp -p "${OLD}/config.toml" "${NEW}/config.toml"
[[ -f "${NEW}/config.toml" ]] || cp "${NEW}/config.example.toml" "${NEW}/config.toml"
[[ ! -d "${OLD}/data/prompts" ]] || cp -Rp "${OLD}/data/prompts" "${NEW}/data/prompts.tmp"
[[ ! -d "${OLD}/briefs" ]] || cp -Rpn "${OLD}/briefs/." "${NEW}/briefs/" || true

# 数据库最后复制：用 SQLite 自己的备份接口，并把简报路径改成新目录
python3 - "${OLD}" "${NEW}" <<'PY'
import os, sqlite3, sys
old, new = sys.argv[1:]
tmp = new + "/data/rsi_news.db.tmp"
src = sqlite3.connect("file:%s/data/rsi_news.db?mode=ro" % old, uri=True)
dst = sqlite3.connect(tmp)
src.backup(dst)
for i, p in dst.execute("SELECT id, path FROM briefs").fetchall():
    q = os.path.join(new, "briefs", os.path.basename(p))
    if os.path.exists(q):
        dst.execute("UPDATE briefs SET path=? WHERE id=?", (q, i))
dst.commit()
n = [dst.execute("SELECT count(*) FROM " + t).fetchone()[0] for t in ("items", "briefs", "feedback")]
dst.close()
print("已复制：条目 %d，简报 %d，反馈 %d" % tuple(n))
PY
# 全部复制成功才一起就位；中途失败可以直接重跑
[[ ! -d "${NEW}/data/prompts.tmp" ]] || mv "${NEW}/data/prompts.tmp" "${NEW}/data/prompts"
mv "${NEW}/data/rsi_news.db.tmp" "${NEW}/data/rsi_news.db"

cd "${NEW}"
python3 - <<'PY'
from rsi_news.config import load_config
from rsi_news.improve import load_active
print("摘要提示词版本：" + load_active(load_config("config.toml").db_path)[0])
PY
bash scripts/install_daily.sh "${HOUR:-7}" "${MIN:-0}"
move_web
echo "搬迁完成：${OLD} 原样保留"
