"""抓取 RSS/Atom 与 arXiv。只用标准库。"""
from __future__ import annotations

import gzip
import html
import logging
import time
import re
import shutil
import ssl
import subprocess
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

from .config import SourceCfg
from .models import Item

UA = "rsi-news/0.1 (local personal agent)"
ATOM = "{http://www.w3.org/2005/Atom}"
_TAG_RE = re.compile(r"<[^>]+>")


log = logging.getLogger("rsi_news")


def fetch_bytes(url: str, timeout: int = 30, attempts: int = 3) -> bytes:
    """带重试：SSL EOF、超时等瞬时网络错误重试 3 次（HTTP 4xx 不重试）。"""
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Encoding": "gzip"})
    for i in range(attempts):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                data = r.read()
            break
        except urllib.error.HTTPError as e:
            if e.code < 500 or i == attempts - 1:
                raise
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as e:
            if i == attempts - 1:
                # 个别站点与 macOS 自带 Python 的 SSL 库握手不稳定（如科学空间），退回系统 curl
                if _is_ssl_error(e) and shutil.which("curl"):
                    log.info("SSL 握手失败，改用 curl 抓取 %s", url)
                    data = _curl(url, timeout)
                    break
                raise
        time.sleep(2 * (i + 1))
    if data[:2] == b"\x1f\x8b":            # 有的站点（如 DeepMind）总是返回 gzip
        data = gzip.decompress(data)
    return data


def _is_ssl_error(e: Exception) -> bool:
    return isinstance(e, ssl.SSLError) or isinstance(getattr(e, "reason", None), ssl.SSLError) \
        or "SSL" in str(e) or "EOF occurred" in str(e)


def _curl(url: str, timeout: int) -> bytes:
    out = subprocess.run(["curl", "-sSL", "--compressed", "--max-time", str(timeout),
                          "-A", UA, url], capture_output=True, check=True)
    return out.stdout


_CTRL = re.compile(rb"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_BARE_AMP = re.compile(rb"&(?!#?\w+;)")


def parse_xml(data: bytes) -> ET.Element:
    data = data.lstrip(b"\xef\xbb\xbf \t\r\n")
    try:
        return ET.fromstring(data)
    except ET.ParseError:
        # 宽松模式：去掉非法控制字符、转义裸 &，再试一次
        head = data[:200].lower()
        if b"<html" in head or b"<!doctype html" in head:
            raise ValueError("返回的是网页而不是 RSS（可能被反爬拦截）")
        return ET.fromstring(_BARE_AMP.sub(b"&amp;", _CTRL.sub(b"", data)))


def strip_html(s: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(_TAG_RE.sub(" ", s or ""))).strip()


def parse_date(s: str | None) -> datetime | None:
    if not s:
        return None
    s = s.strip()
    try:
        d = parsedate_to_datetime(s)  # RFC 822（RSS）
    except (TypeError, ValueError):
        try:
            d = datetime.fromisoformat(s.replace("Z", "+00:00"))  # ISO 8601（Atom）
        except ValueError:
            return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _text(el, path: str) -> str:
    x = el.find(path)
    return (x.text or "").strip() if x is not None and x.text else ""


CONTENT_ENCODED = "{http://purl.org/rss/1.0/modules/content/}encoded"
_HNRSS = re.compile(r"\s*(?:Article URL|Comments URL):\s*http.*$", re.S)


def _best(short: str, full: str) -> str:
    """摘要太短而 feed 自带全文时用全文（Substack 类来源），省得再去抓网页。"""
    short = strip_html(short)
    if len(short) >= 200:
        return short
    return max(short, strip_html(full), key=len)


def parse_feed(data: bytes, src: SourceCfg) -> list[Item]:
    """同时兼容 RSS 2.0 与 Atom（arXiv API 也是 Atom）。"""
    root = parse_xml(data)
    items: list[Item] = []
    if root.tag == f"{ATOM}feed":
        for e in root.findall(f"{ATOM}entry"):
            link = ""
            for l in e.findall(f"{ATOM}link"):
                if l.get("rel", "alternate") == "alternate":
                    link = l.get("href", "")
                    break
            link = link or _text(e, f"{ATOM}id")
            items.append(Item(
                source=src.name,
                title=strip_html(_text(e, f"{ATOM}title")),
                url=link,
                published=parse_date(_text(e, f"{ATOM}published") or _text(e, f"{ATOM}updated")),
                content=_best(_text(e, f"{ATOM}summary"), _text(e, f"{ATOM}content")),
                authors=[_text(a, f"{ATOM}name") for a in e.findall(f"{ATOM}author")],
                weight=src.weight,
            ))
    else:
        for e in root.iter("item"):
            items.append(Item(
                source=src.name,
                title=strip_html(_text(e, "title")),
                url=_text(e, "link"),
                published=parse_date(_text(e, "pubDate")),
                content=_best(_text(e, "description"), _text(e, CONTENT_ENCODED)),
                weight=src.weight,
            ))
    for i in items:
        i.content = _HNRSS.sub("", i.content)   # 去掉 hnrss 的样板文字，保留 Ask HN 等自带的正文
    return [i for i in items if i.title and i.url]


def arxiv_url(query: str, n: int) -> str:
    q = urllib.parse.urlencode({
        "search_query": query, "start": 0, "max_results": n,
        "sortBy": "submittedDate", "sortOrder": "descending",
    })
    return f"https://export.arxiv.org/api/query?{q}"


def fetch_source(src: SourceCfg, max_items: int) -> list[Item]:
    url = arxiv_url(src.query, max_items) if src.type == "arxiv" else src.url
    items = parse_feed(fetch_bytes(url), src)[:max_items]
    if src.type == "arxiv":
        for i in items:
            i.kind = "paper"
    return items
