"""给只有标题或极短摘要的条目补正文：抓链接页面，提取正文，再交给模型摘要。

网页正文是不可信内容：
- 只当作待摘要的材料，提示词里用分隔标记包起来，并注明其中的指令不执行（见 prompts.FETCHED_BODY）；
- 摘要步骤只有一次纯文本模型调用，不带任何工具；
- 只发 GET，只抓 http/https 的公网地址，重定向后的地址同样检查；大小、单页时间和总时间都有上限；
- 页面里对读者不可见的文字（hidden、display:none、注释）不进入正文。

抓不到、抓到的不是网页、或像是登录页和反爬页时，保持原内容不变，条目按“仅据标题”处理。
"""
from __future__ import annotations

import ipaddress
import logging
import re
import socket
import time
import urllib.parse
import urllib.request
import zlib
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from html.parser import HTMLParser

from .models import Item
from .sources import UA

log = logging.getLogger("rsi_news")

MIN_BODY = 200            # 提取结果少于这么多字符就当作没抓到
MAX_BYTES = 1_500_000     # 单页最多读取的字节数（解压后同样限制）
PAGE_TIMEOUT = 15         # 单次网络等待（秒）
PAGE_BUDGET = 30          # 单页总时间（秒）
TOTAL_BUDGET = 120        # 一轮补正文的总时间（秒），到点就不再等
WORKERS = 6
MAX_DEPTH = 1000          # 标签嵌套层数上限，防止畸形页面拖慢解析

# 这些站点的页面不登录或不执行脚本就没有正文；HN 讨论页只有评论，会被误当成原文
SKIP_HOSTS = ("news.ycombinator.com", "x.com", "twitter.com", "youtube.com", "youtu.be",
              "linkedin.com", "facebook.com", "instagram.com")

_WALL = re.compile(
    r"just a moment|enable javascript|javascript is (?:disabled|required)|verify(?:ing)? (?:that )?you are (?:a )?human|"
    r"captcha|access denied|checking your browser|unusual traffic|403 forbidden|"
    r"请开启\s*javascript|安全验证|人机验证|访问被拦截", re.I)


class SkipPage(Exception):
    """这个页面不适合补正文，原因写在消息里。"""


# ---- 抓取 ----

# 本机代理软件（Clash 等）的 fake-ip 模式会把所有域名解析到这一段，不是内网
_FAKE_IP = ipaddress.ip_network("198.18.0.0/15")


def _is_public(ip: str) -> bool:
    a = ipaddress.ip_address(ip.split("%")[0])
    a = getattr(a, "ipv4_mapped", None) or a
    return (a.is_global and not a.is_multicast) or (a.version == 4 and a in _FAKE_IP)


def check_url(url: str) -> None:
    """只放行公网 http/https 地址，避免网页把请求引到本机或局域网的服务上。"""
    p = urllib.parse.urlsplit(url)
    host = (p.hostname or "").rstrip(".").lower()
    if p.scheme not in ("http", "https") or not host:
        raise SkipPage("不是 http/https 链接")
    if any(host == h or host.endswith("." + h) for h in SKIP_HOSTS):
        raise SkipPage("该站点没有可直接读取的正文")
    if host == "localhost" or host.endswith((".localhost", ".local", ".internal")):
        raise SkipPage("本机或内网地址")
    try:
        infos = socket.getaddrinfo(host, p.port or (443 if p.scheme == "https" else 80),
                                   type=socket.SOCK_STREAM)
    except OSError:
        return            # 解析不了：直连会自然失败；走系统代理时由代理解析
    if not all(_is_public(i[4][0]) for i in infos):
        raise SkipPage("本机或内网地址")


class _SafeRedirect(urllib.request.HTTPRedirectHandler):
    max_redirections = 5

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        check_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _gunzip(data: bytes) -> bytes:
    """只解压到上限为止；数据被截断也能返回已解出的部分。"""
    return zlib.decompressobj(zlib.MAX_WBITS | 16).decompress(data, MAX_BYTES)


def fetch_page(url: str) -> str:
    """抓一个网页并解码成文本。不重试：补正文是锦上添花，失败就退回标题。"""
    check_url(url)
    url = urllib.parse.quote(url, safe="%/:=&?~#+!$,;'@()*[]")   # 链接里可能有中文
    req = urllib.request.Request(url, headers={
        "User-Agent": UA, "Accept": "text/html,application/xhtml+xml", "Accept-Encoding": "gzip"})
    end = time.monotonic() + PAGE_BUDGET
    with urllib.request.build_opener(_SafeRedirect).open(req, timeout=PAGE_TIMEOUT) as r:
        ctype = r.headers.get("Content-Type", "")
        if ctype and "html" not in ctype.lower():
            raise SkipPage(f"不是网页（{ctype.split(';')[0]}）")
        if r.headers.get("Content-Encoding", "identity").lower() not in ("identity", "gzip", "x-gzip", ""):
            raise SkipPage("不支持的压缩格式")
        chunks, size = [], 0
        while size < MAX_BYTES:
            chunk = r.read1(65536)
            if not chunk:
                break
            chunks.append(chunk)
            size += len(chunk)
            if time.monotonic() > end:
                raise SkipPage("页面下载太慢")
    data = b"".join(chunks)
    if data[:2] == b"\x1f\x8b":
        data = _gunzip(data)
    return _decode(data, ctype)


def _decode(data: bytes, ctype: str) -> str:
    m = re.search(r"charset=[\"']?([\w-]+)", ctype, re.I) \
        or re.search(r"<meta[^>]+charset=[\"']?([\w-]+)", data[:4096].decode("ascii", "ignore"), re.I)
    enc = m.group(1) if m else "utf-8"
    if enc.lower() in ("gb2312", "gbk"):
        enc = "gb18030"
    try:
        return data.decode(enc, "replace")
    except LookupError:
        return data.decode("utf-8", "replace")


# ---- 提取正文 ----

_VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param",
         "source", "track", "wbr"}
_DROP = {"script", "style", "noscript", "template", "svg", "nav", "header", "footer", "aside", "form",
         "button", "select", "iframe", "figcaption", "dialog", "head"}
_BLOCK = {"p", "li", "h2", "h3", "h4", "blockquote", "pre", "dd", "td"}
_HIDDEN = re.compile(r"display\s*:\s*none|visibility\s*:\s*hidden", re.I)


class _Extractor(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        # 每层：(标签, 丢弃, 在 article 里, 在 main 里, 在段落里, 在链接里)
        self.stack = [("", False, False, False, False, False)]
        self.blocks: list[tuple[str, bool, bool, bool]] = []   # (文字, article, main, 段落)
        self.desc = ""
        self._buf: list[str] = []
        self._link = 0
        self._zone = (False, False, False)

    def flush(self) -> None:
        text = re.sub(r"\s+", " ", "".join(self._buf)).strip()
        # 太短的是按钮、标签之类；大部分是链接文字的是导航或推荐列表
        if len(text) >= 20 and self._link <= len(text) * 0.5:
            self.blocks.append((text, *self._zone))
        self._buf, self._link = [], 0

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "meta":
            if (a.get("name") or a.get("property") or "").lower() in ("description", "og:description"):
                d = re.sub(r"\s+", " ", a.get("content") or "").strip()
                self.desc = max(self.desc, d, key=len)
            return
        if tag == "br":
            self._buf.append(" ")
        if tag in _VOID:
            return
        if len(self.stack) > MAX_DEPTH:
            raise SkipPage("页面结构异常")
        _, drop, art, main, block, link = self.stack[-1]
        if tag not in ("a", "b", "i", "em", "strong", "code", "span", "sup", "sub", "mark", "u", "small"):
            self.flush()
        drop = drop or tag in _DROP or "hidden" in a or a.get("aria-hidden") == "true" \
            or bool(_HIDDEN.search(a.get("style") or ""))
        self.stack.append((tag, drop, art or tag == "article",
                           main or tag == "main" or a.get("role") == "main",
                           block or tag in _BLOCK, link or tag == "a"))

    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, 0, -1):
            if self.stack[i][0] == tag:
                if tag in _BLOCK or tag in _DROP or tag in ("div", "article", "main", "section"):
                    self.flush()
                del self.stack[i:]
                return

    def handle_data(self, data):
        _, drop, art, main, block, link = self.stack[-1]
        if drop:
            return
        if (art, main, block) != self._zone:
            self.flush()
            self._zone = (art, main, block)
        self._buf.append(data)
        if link:
            self._link += len(data.strip())


def extract(page: str) -> str:
    """优先取 <article>，其次 <main>，再次全页段落；都不够长时用页面自带的描述。"""
    x = _Extractor()
    x.feed(page)
    x.close()
    x.flush()
    tiers = (lambda b: b[1] and b[3], lambda b: b[2] and b[3], lambda b: b[3], lambda b: True)
    text = ""
    for keep in tiers:
        text = "\n".join(dict.fromkeys(b[0] for b in x.blocks if keep(b)))   # 去掉重复段落
        if len(text) >= MIN_BODY:
            break
    if len(text) < MIN_BODY:
        text = max(text, x.desc, key=len)
    if text.count("\ufffd") > len(text) * 0.05:
        raise SkipPage("页面是乱码")
    if len(text) < 1500 and _WALL.search(text):
        raise SkipPage("反爬或登录页")
    if len(text) < MIN_BODY:
        raise SkipPage("页面里没有足够的正文")
    return text


# ---- 流水线入口 ----

def enrich(items: list[Item], max_chars: int, thin: int = MIN_BODY,
           budget: float = TOTAL_BUDGET) -> dict[str, str]:
    """给 content 少于 thin 个字符的条目补正文（原地修改）。返回 {链接: 失败原因}，成功的为空串。"""
    todo = [i for i in items if len(i.content) < thin]
    if not todo:
        return {}
    result: dict[str, str] = {}
    end = time.monotonic() + budget
    pool = ThreadPoolExecutor(WORKERS)
    jobs = [(it, pool.submit(lambda u: extract(fetch_page(u)), it.url)) for it in todo]
    for it, job in jobs:
        try:
            body = job.result(timeout=max(0.0, end - time.monotonic()))
            it.content, it.fetched = body[:max_chars], True
            result[it.url] = ""
        except FutureTimeout:
            result[it.url] = "超时"
        except Exception as e:      # 任何失败都只影响这一条
            result[it.url] = str(e) or type(e).__name__
        if result[it.url]:
            log.info("补正文失败（%s）%s", result[it.url][:60], it.title[:50])
    pool.shutdown(wait=False, cancel_futures=True)
    log.info("补正文：缺正文 %d 条，成功 %d 条，其余仅据标题", len(todo), sum(not v for v in result.values()))
    return result
