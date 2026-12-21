"""去重：规范化 URL 精确去重 + 标题字符三元组近似去重。"""
from __future__ import annotations

import re
import urllib.parse

from .models import Item

_TRACKING = re.compile(r"^(utm_|ref$|ref_|fbclid$|gclid$|spm$)")


def canonical_url(url: str) -> str:
    p = urllib.parse.urlsplit(url.strip())
    q = [(k, v) for k, v in urllib.parse.parse_qsl(p.query) if not _TRACKING.match(k)]
    host = p.netloc.lower().removeprefix("www.")
    path = p.path.rstrip("/")
    # arXiv: abs/2501.01234v2 与 v1 视为同一篇
    if "arxiv.org" in host:
        path = re.sub(r"v\d+$", "", path).replace("/pdf/", "/abs/")
    return urllib.parse.urlunsplit(("https", host, path, urllib.parse.urlencode(q), ""))


def norm_title(t: str) -> str:
    return re.sub(r"[\W_]+", "", t.lower())


def trigrams(s: str) -> set[str]:
    s = norm_title(s)
    return {s[i:i + 3] for i in range(max(1, len(s) - 2))}


def jaccard(a: set[str], b: set[str]) -> float:
    return len(a & b) / len(a | b) if a and b else 0.0


def dedup(items: list[Item], seen_urls: set[str], seen_titles: list[str],
          threshold: float = 0.85) -> list[Item]:
    """seen_* 来自历史库：跨天去重，已出现过的条目不再进入简报。"""
    out: list[Item] = []
    urls = set(seen_urls)
    grams = [trigrams(t) for t in seen_titles]
    for it in items:
        cu = canonical_url(it.url)
        if cu in urls:
            continue
        g = trigrams(it.title)
        if any(jaccard(g, h) >= threshold for h in grams):
            continue
        it.key = cu
        urls.add(cu)
        grams.append(g)
        out.append(it)
    return out
