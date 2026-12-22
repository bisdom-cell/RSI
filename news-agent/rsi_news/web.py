"""本机网页：浏览简报、打分、审批或回退提示词提案。

属于固定内核：自我改进只能写 data/prompts/ 下的候选文件，不能改这里；候选必须由人在这里
（或用命令行 approve）批准才生效。

只监听 127.0.0.1，不提供改监听地址的选项。另一台电脑经 SSH 隧道访问。防护：
- 校验 Host，挡住 DNS 重绑定；
- 写操作校验 Origin 和页面里的一次性令牌，挡住别的网站替你点按钮；
- 简报标题、摘要来自外部网站和模型，一律转义，链接只放行 http/https；CSP 禁止脚本和外部资源。
"""
from __future__ import annotations

import difflib
import hmac
import json
import logging
import re
import secrets
import socket
import socketserver
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlsplit

from . import improve
from .config import Config
from .evaluate import Evaluator
from .store import Store

log = logging.getLogger("rsi_news")

HOSTS = {"127.0.0.1", "localhost"}
MAX_BODY = 16 * 1024
MAX_COMMENT = 1000

CSS = """
:root{color-scheme:light dark;--bg:#fbfaf8;--fg:#22211f;--mute:#6d6a64;--line:#dedad2;--card:#fff;--acc:#1f5f8b;
--add:#e3f3e4;--del:#fae4e1;--warn:#fff4d6}
@media(prefers-color-scheme:dark){:root{--bg:#191918;--fg:#e8e6e1;--mute:#a19d95;--line:#3a3936;--card:#222220;
--acc:#86bfe6;--add:#1f3a24;--del:#46231f;--warn:#3d3315}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);font:16px/1.7 -apple-system,"PingFang SC","Microsoft YaHei",system-ui,sans-serif}
header{border-bottom:1px solid var(--line);background:var(--card)}
header>div,main,footer{max-width:820px;margin:0 auto;padding:12px 20px}
header>div{display:flex;gap:20px;align-items:baseline;flex-wrap:wrap}
a{color:var(--acc)}header a{text-decoration:none}header a[aria-current]{font-weight:600;color:var(--fg)}
h1{font-size:1.5rem;line-height:1.35;margin:.6em 0 .2em}h2{font-size:1.15rem;margin:1.8em 0 .5em}
h3{font-size:1.02rem;line-height:1.5;margin:0}p{margin:.4em 0}
.mute,em{color:var(--mute);font-size:.88rem;font-style:normal}
.item{border-top:1px solid var(--line);padding:16px 0;overflow-wrap:anywhere;scroll-margin-top:12px}
.rate{display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin-top:10px;border:0;padding:0}
.rate label{position:relative}
.rate input[type=radio]{position:absolute;opacity:0;inset:0;width:100%;height:100%;margin:0;cursor:pointer}
.rate span{display:block;min-width:36px;text-align:center;border:1px solid var(--line);border-radius:6px;padding:3px 8px}
.rate input:checked+span{background:var(--acc);color:var(--bg);border-color:var(--acc)}
.rate input:focus-visible+span,button:focus-visible{outline:2px solid var(--acc);outline-offset:2px}
.rate input[type=text]{flex:1 1 200px;min-width:0}
input[type=text],button{font:inherit;color:inherit;background:var(--card);border:1px solid var(--line);border-radius:6px;padding:3px 12px}
button{cursor:pointer}button.main{background:var(--acc);color:var(--bg);border-color:var(--acc)}
.note{background:var(--warn);border-radius:6px;padding:8px 14px;margin:14px 0}
table{border-collapse:collapse;width:100%}th,td{text-align:left;border-bottom:1px solid var(--line);padding:6px 10px 6px 0}
pre{white-space:pre-wrap;overflow-wrap:anywhere;background:var(--card);border:1px solid var(--line);border-radius:6px;padding:12px;font-size:.88rem;line-height:1.6}
.diff{padding:8px 0}.diff div{padding:1px 12px;min-height:1.6em}.add{background:var(--add)}.del{background:var(--del)}
.pager{display:flex;justify-content:space-between;gap:12px;margin:20px 0}
.act{margin:16px 0;display:flex;gap:14px;align-items:center;flex-wrap:wrap}
"""


class Reject(Exception):
    def __init__(self, code: int, msg: str):
        super().__init__(msg)
        self.code, self.msg = code, msg


# ---- 简报 Markdown → HTML（只支持 render() 用到的语法，其余按纯文本转义） ----
def safe_link(url: str, text_html: str) -> str:
    if urlsplit(url).scheme not in ("http", "https"):
        return text_html
    return f'<a href="{escape(url)}" target="_blank" rel="noopener noreferrer">{text_html}</a>'


def inline(s: str) -> str:
    s = escape(s, quote=False)
    s = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", s)
    return re.sub(r"`([^`]+)`", r"<code>\1</code>", s)


_ITEM = re.compile(r"### (\d+)\. (.*)")
_LINK = re.compile(r"\[(.*)\]\((\S+)\)$")


def brief_html(text: str, after_item) -> str:
    """after_item(序号) 返回放在该条末尾的 HTML（打分表单）。"""
    out: list[str] = []
    cur: int | None = None
    in_list = False

    def end_list():
        nonlocal in_list
        if in_list:
            out.append("</ul>")
            in_list = False

    def end_item():
        nonlocal cur
        end_list()
        if cur is not None:
            out.append(after_item(cur) + "</section>")
            cur = None

    for line in text.split("\n---\n反馈：")[0].splitlines():
        s = line.strip()
        m = _ITEM.match(s)
        bullet = re.match(r"[-*]\s+(.*)", s)
        if m:
            end_item()
            cur = int(m.group(1))
            lk = _LINK.match(m.group(2))
            title = safe_link(lk.group(2), escape(lk.group(1))) if lk else escape(m.group(2))
            out.append(f'<section class="item" id="i{cur}"><h3>{cur}. {title}</h3>')
        elif s.startswith("## "):
            end_item()
            out.append(f"<h2>{inline(s[3:])}</h2>")
        elif re.match(r"#{3,6} ", s):
            end_list()
            out.append(f"<h3>{inline(s.lstrip('# '))}</h3>")
        elif s.startswith("# "):
            out.append(f"<h1>{inline(s[2:])}</h1>")
        elif bullet:
            if not in_list:
                out.append("<ul>")
                in_list = True
            out.append(f"<li>{inline(bullet.group(1))}</li>")
        elif s:
            end_list()
            em = re.fullmatch(r"\*([^*].*[^*])\*", s)
            out.append(f"<p><em>{escape(em.group(1))}</em></p>" if em else f"<p>{inline(s)}</p>")
    end_item()
    return "\n".join(out)


def diff_html(old: str, new: str) -> str:
    rows = []
    for ln in difflib.ndiff(old.splitlines(), new.splitlines()):
        if ln[0] == "?":
            continue
        cls = {"+": "add", "-": "del"}.get(ln[0], "")
        rows.append(f'<div class="{cls}">{escape(ln)}</div>')
    return f'<pre class="diff">{"".join(rows)}</pre>'


def local_time(iso: str) -> str:
    return datetime.fromisoformat(iso).astimezone().strftime("%Y-%m-%d %H:%M")


class App:
    """页面逻辑，与 HTTP 细节分开，便于测试。"""

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.token = secrets.token_urlsafe(32)
        self.flash = ""                # 审批结果，跳转回审批页后显示一次
        self.lock = threading.Lock()   # 审批、回退逐个执行

    # ---- 公用 ----
    @contextmanager
    def open(self):
        if not self.cfg.db_path.exists():   # 不替用户建空库：多半是配置文件指错了目录
            raise Reject(404, f"还没有简报数据：{self.cfg.db_path} 不存在。先运行一次 run，或用 -c 指定正在使用的 config.toml。")
        store = Store(self.cfg.db_path)
        try:
            yield store
        finally:
            store.db.close()

    def candidate(self) -> dict | None:
        f = improve.prompt_dir(self.cfg.db_path) / "candidate.json"
        return json.loads(f.read_text(encoding="utf-8")) if f.exists() else None

    def hidden(self, **kw) -> str:
        kw["token"] = self.token
        return "".join(f'<input type="hidden" name="{k}" value="{escape(str(v))}">' for k, v in kw.items())

    def page(self, title: str, body: str, nav: str = "") -> str:
        links = "".join(
            f'<a href="{u}"{" aria-current=page" if nav == u else ""}>{t}</a>'
            for u, t in (("/", "最新简报"), ("/briefs", "全部简报"), ("/prompts", "提示词审批")))
        return (f'<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
                f'<meta name="viewport" content="width=device-width,initial-scale=1">'
                f"<title>{escape(title)} · RSI</title><style>{CSS}</style></head><body>"
                f"<header><div><strong>RSI</strong>{links}</div></header><main>{body}</main>"
                f'<footer class="mute">数据目录：{escape(str(self.cfg.db_path.parent))}</footer></body></html>')

    # ---- 简报 ----
    def rate_form(self, bid: int, rank: int | None, old: dict | None) -> str:
        radios = "".join(
            f'<label><input type="radio" name="rating" value="{n}" required aria-label="{n} 分"'
            f'{" checked" if old and old["rating"] == n else ""}><span>{n}</span></label>' for n in range(1, 6))
        return (f'<form method="post" action="/feedback" class="rate">'
                f'{self.hidden(brief=bid, item="" if rank is None else rank)}{radios}'
                f'<input type="text" name="comment" maxlength="{MAX_COMMENT}" aria-label="评语" placeholder="评语（可不填）"'
                f' value="{escape(old["comment"] or "") if old else ""}">'
                f'<button>{"改分" if old else "保存"}</button>{"<em>已评</em>" if old else ""}</form>')

    def brief(self, bid: int | None) -> str:
        with self.open() as store:
            if bid is None:
                bid = store.db.execute("SELECT max(id) FROM briefs").fetchone()[0]
                if bid is None:
                    raise Reject(404, "库里还没有简报，先运行一次 run。")
            b = store.db.execute("SELECT * FROM briefs WHERE id=?", (bid,)).fetchone()
            if not b:
                raise Reject(404, f"没有编号为 {bid} 的简报。")
            fb = {r["rank"]: dict(r) for r in store.db.execute(   # 按 id 升序，后面的覆盖前面的，即最近一次打分
                """SELECT bi.rank, f.rating, f.comment FROM feedback f
                   LEFT JOIN brief_items bi ON bi.brief_id=f.brief_id AND bi.item_id=f.item_id
                   WHERE f.brief_id=? ORDER BY f.id""", (bid,))}
            ranks = {r[0] for r in store.db.execute("SELECT rank FROM brief_items WHERE brief_id=?", (bid,))}
            prev = store.db.execute("SELECT max(id) FROM briefs WHERE id<?", (bid,)).fetchone()[0]
            nxt = store.db.execute("SELECT min(id) FROM briefs WHERE id>?", (bid,)).fetchone()[0]
        # 只取文件名：库里存的是绝对路径，目录搬过家也能找到，且不会读到简报目录以外
        f = self.cfg.brief_dir / Path(b["path"]).name
        if not f.is_file():
            raise Reject(404, f"简报文件不在了：{f}")
        body = brief_html(f.read_text(encoding="utf-8"),
                          lambda n: self.rate_form(bid, n, fb.get(n)) if n in ranks else "")
        cand = self.candidate()
        note = ('<p class="note">有一份提示词改进提案等你审批：<a href="/prompts">去看看</a></p>' if cand else "")
        pager = "".join([
            '<nav class="pager"><span>', f'<a href="/brief/{prev}">← 前一份</a>' if prev else "", "</span><span>",
            f'<a href="/brief/{nxt}">后一份 →</a>' if nxt else "", "</span></nav>"])
        return self.page(f.stem, (
            f'{note}{body}<section class="item" id="whole"><h3>给整份简报打分</h3>'
            f"{self.rate_form(bid, None, fb.get(None))}"
            f'<p class="mute">1 最差，5 最好。3 分及以下并写了评语的，会作为下次改进提示词的依据。</p></section>{pager}'
            f'<p class="mute">第 {bid} 份 · 生成于 {local_time(b["created_at"])} · 模型 {escape(b["model"] or "")}'
            f' · 提示词 {escape(b["prompt_version"] or "")}</p>'), "" if nxt else "/")

    def briefs(self) -> str:
        with self.open() as store:
            rows = store.db.execute(
                """SELECT b.*, (SELECT count(*) FROM brief_items WHERE brief_id=b.id) n,
                          (SELECT rating FROM feedback WHERE brief_id=b.id AND item_id IS NULL ORDER BY id DESC LIMIT 1) r,
                          (SELECT count(DISTINCT item_id) FROM feedback WHERE brief_id=b.id) k
                   FROM briefs b ORDER BY b.id DESC""").fetchall()
        trs = "".join(
            f'<tr><td><a href="/brief/{r["id"]}">{escape(Path(r["path"]).stem)}</a></td><td>{r["n"]}</td>'
            f'<td>{r["r"] or "—"}</td><td>{r["k"] or "—"}</td><td>{escape(r["prompt_version"] or "")}</td></tr>' for r in rows)
        return self.page("全部简报", "<h1>全部简报</h1><table><tr><th>日期</th><th>条数</th><th>整份评分</th>"
                         f"<th>已评条目</th><th>提示词</th></tr>{trs}</table>", "/briefs")

    # ---- 提示词审批 ----
    def prompts(self) -> str:
        msg, self.flash = self.flash, ""
        ver, cur = improve.load_active(self.cfg.db_path)
        out = ["<h1>提示词审批</h1>"]
        if msg:
            out.append(f'<p class="note" role="status">{escape(msg)}</p>')
        out.append("<h2>待批准的提案</h2>")
        c = self.candidate()
        if c:
            base, new = c["eval"]["baseline"], c["eval"]["candidate"]
            better = new["faithful"] > base["faithful"]
            out.append(f'<p><strong>{escape(c["version"])}</strong>，基于 {escape(c["parent"])}。'
                       f'{"评估里候选更好，建议批准。" if better else "评估里候选没有更好，建议不批准。"}</p>')
            if c["parent"] != ver:
                out.append(f'<p class="note">这份提案是和 {escape(c["parent"])} 比的，而现在用的是 {escape(ver)}，'
                           "评分对比不能直接采信，建议重新运行 improve。</p>")
            out.append(
                "<table><tr><th></th><th>忠实度均分（1–5）</th><th>JSON 成功</th></tr>"
                + "".join(f"<tr><td>{n} {escape(v)}</td><td>{escape(str(e['faithful']))}</td><td>{escape(str(e['json_ok']))}</td></tr>"
                          for n, v, e in (("对比基线", c["parent"], base), ("候选", c["version"], new)))
                + f'</table><p class="mute">样本 {escape(str(c["eval"]["n"]))} 条，评审和被评的是同一个本地模型，仅供参考。</p>')
            out.append(f'<h2>改动说明</h2><p>{escape(str(c.get("rationale") or "无"))}</p>')
            out.append(f"<h2>与当前版本的差别</h2>{diff_html(cur, c['item_system'])}")
            for t, xs in (("依据的问题信号", c.get("signals") or []), ("候选的低分样例", new.get("issues") or [])):
                out.append(f"<details><summary>{t}（{len(xs)}）</summary><ul>"
                           + "".join(f"<li>{escape(str(x))}</li>" for x in xs) + "</ul></details>")
            out.append(f'<form method="post" action="/approve" class="act">{self.hidden(version=c["version"])}'
                       '<label><input type="checkbox" required> 我看过上面的差别</label>'
                       '<button class="main">批准，下一份简报起生效</button></form>'
                       '<p class="mute">不想批准就不用操作，当前版本继续使用。</p>')
        else:
            out.append("<p>没有。在 Mac 上运行 <code>python3 -m rsi_news improve</code> 可以生成一份，约两分钟。</p>")

        out.append(f"<h2>当前版本</h2><p><strong>{escape(ver)}</strong></p>"
                   f"<details><summary>查看全文</summary><pre>{escape(cur)}</pre></details>")
        target = improve.rollback_target(self.cfg)
        if target:
            out.append(f'<form method="post" action="/rollback" class="act">{self.hidden(version=ver)}'
                       f'<label><input type="checkbox" required> 确认回退</label><button>回退到 {escape(target)}</button></form>')
        if self.cfg.db_path.exists():
            with self.open() as store:
                rows = store.db.execute("""SELECT b.prompt_version v, count(DISTINCT b.id) n, count(f.id) k, round(avg(f.rating),2) r
                                     FROM briefs b LEFT JOIN feedback f ON f.brief_id=b.id AND f.item_id IS NULL
                                     GROUP BY v ORDER BY max(b.id) DESC""").fetchall()
            out.append("<h2>各版本的整份评分</h2><table><tr><th>版本</th><th>简报数</th><th>评分次数</th><th>平均分</th></tr>"
                       + "".join(f'<tr><td>{escape(r["v"] or "")}</td><td>{r["n"]}</td><td>{r["k"]}</td><td>{r["r"] or "—"}</td></tr>'
                                 for r in rows) + "</table>")
        reps = self.reports()
        if reps:
            out.append("<h2>历次提案报告</h2><ul>" + "".join(
                f'<li><a href="/proposal/{quote(v)}">{escape(v)}</a></li>' for v in reps) + "</ul>")
        return self.page("提示词审批", "".join(out), "/prompts")

    def reports(self) -> dict[str, Path]:
        fs = sorted(improve.prompt_dir(self.cfg.db_path).glob("proposal-*.md"),
                    key=lambda p: p.stat().st_mtime, reverse=True)
        return {f.stem[len("proposal-"):]: f for f in fs}

    def report(self, ver: str) -> str:
        f = self.reports().get(ver)
        if not f:
            raise Reject(404, "没有这份提案。")
        return self.page(f"提案 {ver}", f'<p><a href="/prompts">← 提示词审批</a></p><pre>{escape(f.read_text(encoding="utf-8"))}</pre>')

    # ---- 路由 ----
    def get(self, path: str) -> str:
        path = unquote(path)
        if path == "/":
            return self.brief(None)
        if path == "/briefs":
            return self.briefs()
        if path == "/prompts":
            return self.prompts()
        m = re.fullmatch(r"/brief/([0-9]{1,9})", path)
        if m:
            return self.brief(int(m.group(1)))
        if path.startswith("/proposal/"):
            return self.report(path[len("/proposal/"):])
        raise Reject(404, "没有这个页面。")

    def post(self, path: str, form: dict[str, str]) -> str:
        """执行操作，返回随后跳转到的地址。"""
        if path == "/feedback":
            try:
                bid, rating = int(form["brief"]), int(form["rating"])
                rank = int(form["item"]) if form.get("item") else None
            except (KeyError, ValueError):
                raise Reject(400, "打分内容不完整。")
            if not 1 <= rating <= 5:
                raise Reject(400, "评分只能是 1 到 5。")
            with self.lock, self.open() as store:
                if not store.db.execute("SELECT 1 FROM briefs WHERE id=?", (bid,)).fetchone():
                    raise Reject(404, f"没有编号为 {bid} 的简报。")
                try:
                    Evaluator(store).set_feedback(rating, bid, rank, form.get("comment", "").strip()[:MAX_COMMENT])
                except ValueError as e:
                    raise Reject(404, str(e))
            return f"/brief/{bid}#" + (f"i{rank}" if rank is not None else "whole")
        if path in ("/approve", "/rollback"):
            ver = form.get("version")
            if not ver:
                raise Reject(400, "缺少版本号。")
            with self.lock:
                try:
                    if path == "/approve":
                        msg = f"已批准，当前版本：{improve.approve(self.cfg, expect=ver)}。下一份简报起生效。"
                    else:
                        msg = f"已回退，当前版本：{improve.rollback(self.cfg, expect=ver)}。"
                except ValueError as e:
                    raise Reject(409, str(e))
            log.info("网页审批：%s", msg)
            self.flash = msg
            return "/prompts"
        raise Reject(404, "没有这个操作。")


class Handler(BaseHTTPRequestHandler):
    app: App
    timeout = 30
    server_version, sys_version = "RSI", ""

    def log_message(self, fmt, *args):   # 不逐条记访问日志，免得日志一直涨
        pass

    def _send(self, code: int, body: str = "", location: str | None = None) -> None:
        data = body.encode("utf-8")
        self.send_response(code)
        for k, v in (("Content-Type", "text/html; charset=utf-8"), ("Content-Length", str(len(data))),
                     ("Cache-Control", "no-store"), ("X-Content-Type-Options", "nosniff"),
                     # 不能用 no-referrer：那样浏览器提交表单时 Origin 会变成 null
                     ("Referrer-Policy", "same-origin"),
                     ("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; "
                                                 "base-uri 'none'; frame-ancestors 'none'")):
            self.send_header(k, v)
        if location:
            self.send_header("Location", location)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def _handle(self, fn) -> None:
        try:
            try:
                host = urlsplit("//" + self.headers.get("Host", "")).hostname
            except ValueError:
                host = None
            if host not in HOSTS:
                raise Reject(403, "只接受通过 localhost 或 127.0.0.1 访问。")
            fn()
        except Reject as e:
            self._send(e.code, self.app.page("提示", f"<h1>提示</h1><p>{escape(e.msg)}</p>"))
        except sqlite3.OperationalError as e:
            log.warning("数据库暂不可用：%s", e)
            self._send(503, self.app.page("稍后再试", "<h1>稍后再试</h1><p>数据库正忙，多半是正在生成简报。"
                                          "过一两分钟，返回上一页重新提交。</p>"))
        except (BrokenPipeError, ConnectionResetError, socket.timeout):
            pass
        except Exception:
            log.exception("处理 %s %s 出错", self.command, self.path)
            self._send(500, self.app.page("出错了", "<h1>出错了</h1><p>详情见日志。</p>"))

    def do_GET(self):
        self._handle(lambda: self._send(200, self.app.get(urlsplit(self.path).path)))

    do_HEAD = do_GET

    def do_POST(self):
        self._handle(self._post)

    def _post(self) -> None:
        origin = self.headers.get("Origin")
        if origin is not None and origin != "http://" + self.headers["Host"]:
            raise Reject(403, "拒绝来自其他网站的提交。")
        try:
            n = int(self.headers.get("Content-Length", ""))
        except ValueError:
            n = -1
        if not 0 <= n <= MAX_BODY:
            raise Reject(413, "提交内容过大或长度无效。")
        raw = parse_qs(self.rfile.read(n).decode("utf-8", "replace"), keep_blank_values=True)
        form = {k: v[-1] for k, v in raw.items()}
        if not hmac.compare_digest(form.get("token", "").encode(), self.app.token.encode()):
            raise Reject(403, "页面已过期（服务重启过）。请回到页面刷新后再提交。")
        self._send(303, location=self.app.post(urlsplit(self.path).path, form))


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def server_bind(self):   # 跳过父类的反向域名查询，断网时它会卡住启动
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


def make_server(cfg: Config, port: int) -> Server:
    return Server(("127.0.0.1", port), type("BoundHandler", (Handler,), {"app": App(cfg)}))


def serve(cfg: Config, port: int) -> int:
    try:
        srv = make_server(cfg, port)
    except OSError as e:
        print(f"[错误] 端口 {port} 打不开：{e}。换一个：--port 8788")
        return 2
    print(f"网页入口：http://localhost:{port}（只限本机）\n数据：{cfg.db_path}\n按 Ctrl+C 停止", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print()
    finally:
        srv.server_close()
    return 0
