"""接替 openclaw 第一批四个采集任务：arxiv_monitor、rss_blogs、ai_leaders_blogs、run_hn_fixed。

抓取规则、提示词、六字段输出、知识库文件格式与 openclaw-model-bridge main 0510ad6 一致，
模型换成本机 Ollama。目前是影子模式：只写本仓库的 data/collect/（不入库），不推送，
对 ~/.kb 和 ~/.openclaw 只读，写入目标落在这些目录里会直接报错。

用法（在 news-agent 目录下）：
  python3 -m rsi_news.collect sample            各任务试跑 2 条，写到 data/collect-sample/，不影响去重记录
  python3 -m rsi_news.collect run arxiv_monitor 正式跑一轮（任务名可写多个，或 all）
  python3 -m rsi_news.collect compare           与 openclaw 当天写进 ~/.kb/sources/ 的内容对照
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import shutil
import sys
import time
import urllib.error
import urllib.parse
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from . import alignment, collect_prompts as prompts
from .shadow import ollama_check, ollama_generate
from .sources import fetch_bytes, parse_xml

HKT = timezone(timedelta(hours=8))          # openclaw 的日期一律按香港时间
LLM_ATTEMPTS = 2
SEEN_KEEP = 2000
LOCK_WAIT_S = 3600
ARXIV_MAX_PAPERS = 10
ARXIV_MAX_AGE_DAYS = 14
FEED_SCAN, FEED_MAX_NEW = 20, 5
HN_SCAN, HN_MAX_NEW = 50, 5

ARXIV_TERMS = [
    "LLM", "Large Language Model", "AI Agent", "LLM Agent", "Agentic", "Tool Use", "Tool Learning",
    "Function Calling", "LLM-as-a-Judge", "Hallucination", "Guardrail", "Model Context Protocol",
    "Agent Memory", "Prompt Injection", "Test-Time Scaling", "Test-Time Compute", "RAG", "RLHF",
    "Multimodal", "DeepSeek", "Gemini", "GPT-5", "Claude", "Llama", "Mistral", "Qwen", "Kimi",
    "World Model", "World Models", "JEPA", "Embodied", "Humanoid", "Vision-Language-Action", "VLA",
    "Robot Learning", "Robot Manipulation", "Sim-to-Real", "Robot Foundation Model", "Ontology",
    "Knowledge Graph", "Neuro-Symbolic", "Knowledge Representation", "Symbolic AI",
]
# 含空格的词，以及 openclaw 原本就加了引号的连字符词，按短语检索
_ARXIV_QUOTED = {"LLM-as-a-Judge", "Vision-Language-Action", "Sim-to-Real", "Neuro-Symbolic"}

RSS_BLOGS = [
    ("科学空间", "https://spaces.ac.cn/feed", "苏剑林(NLP/深度学习)"),
    ("Lil'Log", "https://lilianweng.github.io/index.xml", "Lilian Weng/OpenAI(LLM/Agent综述)"),
    ("Simon Willison", "https://simonwillison.net/atom/everything/", "Simon Willison(LLM工具/实践)"),
    ("Latent Space", "https://www.latent.space/feed", "Swyx&Alessio(AI工程/Agent架构)"),
    ("MCP Blog", "https://blog.modelcontextprotocol.io/index.xml",
     "Model Context Protocol 官方博客(规范/路线图/生态)"),
    ("Hamel Husain", "https://hamel.dev/index.xml", "Hamel Husain(LLM evals 实践/评估方法论)"),
    ("Chip Huyen", "https://huyenchip.com/feed.xml", "Chip Huyen(AI 工程/系统设计/agent 评估)"),
    ("DeepMind Blog", "https://deepmind.google/blog/rss.xml",
     "Google DeepMind 官方博客(Genie 世界模型/Gemini Robotics 具身)"),
    ("IEEE Spectrum Robotics", "https://spectrum.ieee.org/feeds/topic/robotics.rss",
     "IEEE Spectrum 机器人频道(人形/具身/产业权威报道)"),
]
AI_LEADERS = [
    ("Marcus on AI", "https://garymarcus.substack.com/feed", "Gary Marcus(神经符号怀疑派,反LLM-AGI)"),
    ("AI Snake Oil", "https://www.aisnakeoil.com/feed", "Narayanan&Kapoor(批判性AI/炒作祛魅)"),
    ("Import AI", "https://importai.substack.com/feed", "Jack Clark/Anthropic(政策+研究综述)"),
    ("Ahead of AI", "https://magazine.sebastianraschka.com/feed", "Sebastian Raschka(ML研究深读)"),
    ("Interconnects", "https://www.interconnects.ai/feed", "Nathan Lambert(RLHF/开源模型/post-training)"),
    ("Eugene Yan", "https://eugeneyan.com/rss/", "Eugene Yan(应用ML/LLM系统设计)"),
    ("Andrej Karpathy", "https://karpathy.bearblog.dev/feed/", "Andrej Karpathy(前OpenAI/Tesla,AI教育)"),
    ("The Gradient", "https://thegradient.pub/rss/", "The Gradient(AI研究论述/访谈)"),
    ("One Useful Thing", "https://www.oneusefulthing.org/feed",
     "Ethan Mollick/Wharton(实用 AI/Co-Intelligence,乐观派)"),
    ("Don't Worry About the Vase", "https://thezvi.substack.com/feed", "Zvi Mowshowitz(详尽 AI 分析/理性怀疑)"),
    ("Hugging Face Blog", "https://huggingface.co/blog/feed.xml", "Hugging Face(开源生态/模型发布)"),
]
HN_FEED = "https://hnrss.org/frontpage"
HN_KEYWORDS = [
    "ai", "llm", "gpt", "claude", "gemini", "llama", "mistral", "qwen", "deepseek",
    "neural", "machine learning", "deep learning", "transformer", "diffusion",
    "inference", "fine-tun", "rag", "agent", "model",
    "programming", "software", "developer", "engineering", "compiler",
    "algorithm", "data structure", "system design", "architecture",
    "rust", "golang", "python", "typescript", "wasm", "llvm",
    "database", "postgres", "sqlite", "redis", "kafka", "performance",
    "linux", "kernel", "container", "kubernetes", "docker", "cloud",
    "security", "vulnerability", "exploit", "cryptography", "privacy", "cve",
    "open source", "github", "framework", "library", "api", "cli", "terminal",
    "cpu", "gpu", "hardware", "chip", "memory", "benchmark",
    "startup", "ycombinator", "robotics", "autonomous", "automation",
]

NS = {"atom": "http://www.w3.org/2005/Atom",
      "content": "http://purl.org/rss/1.0/modules/content/",
      "dc": "http://purl.org/dc/elements/1.1/"}
_TAG = re.compile(r"<[^>]+>")


class CollectError(RuntimeError):
    """本轮无法继续；status 写进 last_run.json，取值沿用 openclaw 的状态名。"""

    def __init__(self, status: str, msg: str):
        super().__init__(msg)
        self.status = status


def log(msg: str) -> None:
    print(f"[{datetime.now(HKT):%Y-%m-%d %H:%M:%S}] {msg}", file=sys.stderr, flush=True)


# ───────────────────────────── 抓取与解析 ─────────────────────────────

def arxiv_url() -> str:
    def term(t: str) -> str:
        quoted = " " in t or t in _ARXIV_QUOTED
        return "ti:" + (f"%22{t.replace(' ', '+')}%22" if quoted else t)
    return ("https://export.arxiv.org/api/query?search_query=" + "+OR+".join(term(t) for t in ARXIV_TERMS)
            + "&sortBy=submittedDate&sortOrder=descending&max_results=100")


def fetch(url: str, sleep: Callable = time.sleep) -> bytes:
    """fetch_bytes 不重试 4xx；arXiv 限流返回 429，这里退避 30、90 秒再试。"""
    for wait in (30, 90, None):
        try:
            return fetch_bytes(url)
        except urllib.error.HTTPError as e:
            if e.code != 429 or wait is None:
                raise
            log(f"HTTP 429，{wait} 秒后重试 {url[:60]}")
            sleep(wait)
    raise AssertionError("unreachable")


def _parse_root(data: bytes):
    root = parse_xml(data)
    tag = root.tag.split("}")[-1].lower()
    if tag not in ("rss", "feed", "rdf", "channel"):
        raise ValueError(f"根元素 <{tag}> 不是 RSS/Atom，可能被反爬拦截")
    return root


def _txt(el) -> str:
    return (el.text or "").strip() if el is not None else ""


def parse_arxiv(data: bytes, seen: set, now: Optional[datetime] = None) -> List[dict]:
    cutoff = (now or datetime.now(timezone.utc)) - timedelta(days=ARXIV_MAX_AGE_DAYS)
    out = []
    for e in _parse_root(data).findall("atom:entry", NS):
        published = e.findtext("atom:published", "", NS)
        try:
            if datetime.fromisoformat(published.replace("Z", "+00:00")) < cutoff:
                continue
        except ValueError:
            continue
        title = " ".join((e.findtext("atom:title", "", NS) or "").split())
        entry_id = e.findtext("atom:id", "", NS)
        arxiv_id = re.sub(r"v\d+$", "", entry_id.split("/abs/")[-1]) if "/abs/" in entry_id else ""
        if not title or not arxiv_id or arxiv_id in seen:
            continue
        author = e.find("atom:author", NS)
        out.append({
            "key": arxiv_id, "title": title, "link": f"https://arxiv.org/abs/{arxiv_id}",
            "date": published[:10],
            "author": author.findtext("atom:name", "", NS) if author is not None else "Unknown",
            "abstract": " ".join((e.findtext("atom:summary", "", NS) or "").split())[:300],
        })
        if len(out) >= ARXIV_MAX_PAPERS:
            break
    return out


def parse_blog(data: bytes, label: str, seen: set) -> List[dict]:
    """与 openclaw 一样，Atom 条目只有标题、没有摘要：评测回放的提示词就是这样，切换前不改输入。"""
    root = _parse_root(data)
    entries = root.findall(".//item") or root.findall(".//atom:entry", NS)
    out = []
    for e in entries[:FEED_SCAN]:
        title = _txt(e.find("title")) or _txt(e.find("atom:title", NS))
        link = _txt(e.find("link"))
        if not link:
            links = e.findall("atom:link", NS)
            alt = [l for l in links if l.get("rel", "alternate") == "alternate"] or links
            link = alt[0].get("href", "").strip() if alt else ""
        if not title or not link or link in seen:
            continue
        body = _txt(e.find("content:encoded", NS)) or _txt(e.find("description"))
        date = (_txt(e.find("pubDate")) or _txt(e.find("atom:published", NS))
                or _txt(e.find("atom:updated", NS)))
        out.append({"key": link, "title": title, "link": link, "date": date[:25],
                    "abstract": _TAG.sub("", body)[:500], "feed_label": label})
        if len(out) >= FEED_MAX_NEW:
            break
    return out


def parse_hn(data: bytes, seen: set) -> List[dict]:
    out, batch = [], set()
    for e in _parse_root(data).findall(".//item")[:HN_SCAN]:
        title, link = _txt(e.find("title")), _txt(e.find("link"))
        if not title or not link or not any(k in title.lower() for k in HN_KEYWORDS):
            continue
        comments = _txt(e.find("comments"))
        url = comments if comments.startswith("http") else link
        if url in seen or url in batch:
            continue
        batch.add(url)
        desc = _TAG.sub(" ", _txt(e.find("description")))
        desc = re.sub(r"Hacker News\s*[•·]\s*\S+", "", desc)
        desc = re.sub(r"\b\d+\s*(?:points?|comments?)\b", "", desc, flags=re.I)
        desc = re.sub(r"\s{2,}", " ", desc).strip()[:400]
        out.append({"key": url, "title": title, "link": url, "source_url": link,
                    "date": _txt(e.find("pubDate")), "abstract": desc})
        if len(out) >= HN_MAX_NEW:
            break
    return out


# ───────────────────────────── 任务定义 ─────────────────────────────

def _prompt_arxiv(it: dict) -> str:
    p = prompts.ARXIV + f"论文标题: {it['title']}\n"
    if it["date"]:
        p += f"发表日期: {it['date']}\n"
    if it["abstract"]:
        p += f"论文摘要:\n{it['abstract']}\n"
    return p


def _prompt_blog(template: str) -> Callable[[dict], str]:
    def build(it: dict) -> str:
        p = template + f"博文标题: {it['title']}\n"
        return p + (f"原文摘要:\n{it['abstract']}\n" if it["abstract"] else "")
    return build


def _prompt_hn(it: dict) -> str:
    desc = _TAG.sub("", it["abstract"]).strip()
    return prompts.HN + f"原文标题: {it['title']}\n" + (f"摘要: {desc}\n" if desc else "")


@dataclass(frozen=True)
class Job:
    kb_file: str                 # ~/.kb/sources/ 下的文件名
    kb_header: str               # 文件首行，空串表示没有
    heading: str                 # 消息标题，{day} 为日期
    noun: str                    # 末尾统计行：论文 / 博文 / 帖子
    unit: str
    labels: Tuple[str, str]      # 🔑 与 💡 两段的小标题
    build_prompt: Callable[[dict], str]
    openclaw_seen: str           # openclaw 的去重记录，首次运行时只读导入
    feeds: Tuple = ()


JOBS: Dict[str, Job] = {
    "arxiv_monitor": Job(
        "arxiv_daily.md", "# ArXiv AI论文监控", "📚 今日arXiv精选 ({day})", "论文", "篇",
        ("核心贡献", "关键方法"), _prompt_arxiv, ".openclaw/jobs/arxiv_monitor/cache/seen_ids.txt"),
    "rss_blogs": Job(
        "rss_blogs.md", "# RSS 博客订阅", "📖 博客精选 ({day})", "博文", "篇",
        ("核心要点", "关键洞察"), _prompt_blog(prompts.BLOG),
        ".openclaw/jobs/rss_blogs/cache/seen_urls.txt", tuple(RSS_BLOGS)),
    "ai_leaders_blogs": Job(
        "ai_leaders_blogs.md", "# AI 大神长文观点 (博客/Substack)", "🧠 AI 大神观点 ({day})", "博文", "篇",
        ("核心要点", "关键洞察"), _prompt_blog(prompts.LEADERS),
        ".openclaw/jobs/ai_leaders_blogs/cache/seen_urls.txt", tuple(AI_LEADERS)),
    "run_hn_fixed": Job(
        "hn_daily.md", "", "💻 HN 头版精选 ({day})", "帖子", "条",
        ("核心要点", "技术深度解读"), _prompt_hn, ".kb/inbox.md"),
}


def build_prompt(job: str, item: dict) -> str:
    return JOBS[job].build_prompt(item) + "\n\n" + prompts.GUARD + "\n"


def collect_items(job: str, seen: set, fetcher: Callable[[str], bytes]) -> Tuple[List[dict], List[str]]:
    """返回 (新条目, 失败的来源)。所有来源都失败才算整轮失败。"""
    if not JOBS[job].feeds:
        url = arxiv_url() if job == "arxiv_monitor" else HN_FEED
        try:
            data = fetcher(url)
        except Exception as e:
            raise CollectError("fetch_failed", f"抓取失败：{e}") from e
        try:
            return (parse_arxiv if job == "arxiv_monitor" else parse_hn)(data, seen), []
        except Exception as e:
            raise CollectError("parse_failed", f"解析失败：{e}") from e
    items, failed = [], []
    for name, url, label in JOBS[job].feeds:
        try:
            got = parse_blog(fetcher(url), label, seen)
        except Exception as e:
            log(f"{job}: {name} 失败，跳过：{e}")
            failed.append(name)
            continue
        log(f"{job}: {name} {len(got)} 篇新文章")
        items += got
    if len(failed) == len(JOBS[job].feeds):
        raise CollectError("fetch_failed", f"全部 {len(failed)} 个来源失败")
    return items, failed


# ───────────────────────────── 模型输出 ─────────────────────────────

_FIELD_EMOJI = {"📌": "cn_title", "🔑": "highlights", "💡": "insight", "🎯": "practice", "🎚": "alignment"}
_INLINE = {"cn_title": re.compile(r"^📌\s*(?:中文)?标题\s*[:：]?\s*(.*)"),
           "alignment": re.compile(r"^🎚\ufe0f?\s*(?:项目)?对齐度?\s*[:：]?\s*(.*)")}
_RATING = re.compile(r"^[⭐★]\ufe0f?\s*(?:评级|评分)\s*[:：]?\s*(.*)")


def parse_output(text: str) -> Dict[str, str]:
    """切六字段。规则同 openclaw 的 parse_6field_output，另外容忍 9B 常见的加粗和标题符号。"""
    fields = dict.fromkeys(("cn_title", "highlights", "insight", "practice", "rating", "alignment"), "")
    cur, buf = None, []

    def flush():
        if cur and buf:
            fields[cur] = "\n".join(buf).strip()

    for raw in text.split("\n"):
        line = raw.rstrip()
        if re.match(r"^[-=*_]{3,}$", line.strip()):
            continue
        head = re.sub(r"^(?:[#>*\-\s]|\*\*)+", "", line).replace("**", "")
        name = _FIELD_EMOJI.get(head[:1])
        rating = _RATING.match(head)
        if name:
            flush()
            cur, buf = name, []
            m = _INLINE[name].match(head) if name in _INLINE else None
            if m and m.group(1).strip():
                buf.append(m.group(1).strip())
        elif rating:
            flush()
            cur, buf = "rating", [f"⭐ 评级: {rating.group(1)}".rstrip()]
        elif cur == "practice" and re.match(r"^[⭐★\ufe0f]+(\s*/.*)?$", head):   # 漏写“评级”二字的星级行
            flush()
            cur, buf = "rating", [f"⭐ 评级: {head}"]
        elif cur == "insight" and not buf and re.match(r"^[⭐★\ufe0f]+$", head):
            continue                           # 9B 常在 💡 段开头先写一行星级，是在复述长度规则
        elif cur:
            buf.append(line)
    flush()
    return fields


def stars(text: str) -> int:
    runs = re.findall(r"[⭐★]+", text.replace("\ufe0f", "").replace("⭐ 评级", ""))
    return min(5, max(map(len, runs))) if runs else 0


def analyze(job: str, item: dict, generate: Callable[[str], dict]) -> dict:
    """调模型；缺标题正文、评级或对齐度就再试一次，两次里取字段更全的。"""
    best, best_n, reason, elapsed = "", 0, "", 0.0
    prompt = build_prompt(job, item)
    for _ in range(LLM_ATTEMPTS):
        try:
            res = generate(prompt)
        except urllib.error.URLError as e:
            if isinstance(getattr(e, "reason", None), ConnectionRefusedError):
                raise CollectError("llm_failed", f"连不上本地模型：{e}") from e
            reason = str(e)[:200]
            continue
        except Exception as e:                 # 超时、坏 JSON：再试一次
            reason = f"{type(e).__name__}: {e}"[:200]
            continue
        elapsed += res.get("elapsed_s") or 0
        f = parse_output(res["content"])
        if not (f["cn_title"] or f["highlights"] or f["insight"]):
            reason = "输出里没有可识别的字段"
            continue
        n = sum(map(bool, f.values()))
        if n > best_n:
            best, best_n = res["content"], n
        if stars(f["rating"]) and stars(f["alignment"]):
            break
    return {"content": best, "failed": not best, "fail_reason": "" if best else reason,
            "elapsed_s": round(elapsed, 1)}


# ───────────────────────────── 输出格式 ─────────────────────────────

def _entry_head(job: str, i: int, it: dict, cn_title: str) -> List[str]:
    if JOBS[job].feeds:
        return [f"*博文{i + 1}: {it['title']}*", f"来源: {it['feed_label']} | {it['date'][:16]}",
                f"链接: {it['link']}", ""]
    lines = [f"*{cn_title or it['title']}*"]
    if job == "arxiv_monitor":
        lines.append(f"作者: {it['author']} 等" + (f" | 日期: {it['date']}" if it["date"] else ""))
    return lines + [f"链接: {it['link']}", ""]


def render_message(job: str, items: List[dict], results: List[dict], day: str) -> str:
    """与 openclaw 推送并写入 sources 的消息逐行同格式。"""
    j = JOBS[job]
    lines, high = [j.heading.format(day=day), ""], 0
    for i, (it, res) in enumerate(zip(items, results)):
        f = parse_output(res["content"])
        lines += _entry_head(job, i, it, f["cn_title"])
        if res["failed"]:
            src, empty = {"arxiv_monitor": ("论文摘要", "(arxiv 无摘要数据, 请直接点链接阅读)"),
                          "run_hn_fixed": ("原文摘要", "(HN 无摘要数据, 请直接点链接阅读)")}.get(
                              job, ("原文摘要", "(原文无摘要数据, 请直接点链接阅读)"))
            lines += [f"⚠️ [LLM_DEGRADED] 深度分析失败, {src}供参考:", it["abstract"][:300] or empty, ""]
        else:
            if j.feeds and f["cn_title"]:
                lines += [f"📌 中文标题: {f['cn_title']}", ""]
            for emoji, label, key in (("🔑", j.labels[0], "highlights"), ("💡", j.labels[1], "insight"),
                                      ("🎯", "实践启发", "practice")):
                if f[key]:
                    lines += [f"{emoji} {label}:", f[key], ""]
            if f["rating"]:
                lines += [f["rating"], ""]
            if f["alignment"]:
                lines.append(f"🎚️ 项目对齐度: {f['alignment']}")
                n = stars(f["alignment"])
                if n:
                    mark = alignment.marker(it["title"] + " " + it["abstract"], n)
                    lines += [mark] if mark else []
                    high += n >= 4
                lines.append("")
        lines += ["---", ""]
    lines += [f"━━━ 本轮高对齐{j.noun} (项目对齐度 ⭐≥4): {high}/{len(items)} {j.unit} ━━━", ""]
    return "\n".join(lines)


def hn_lines(items: List[dict], results: List[dict], day: str) -> str:
    """hn_daily.md 不分段，每条成功的帖子一行，日期写在行内。"""
    out = []
    for it, res in zip(items, results):
        if not res["failed"]:
            rating = parse_output(res["content"])["rating"][:30].replace("\n", " ") or "—"
            out.append(f"- **[{it['title']}]({it['link']})** | {day} | {rating}\n")
    return "".join(out)


# ───────────────────────────── 落盘 ─────────────────────────────

def guard_path(path: Path, home: Path) -> Path:
    """影子模式的硬约束：写入目标（解析软链后）不得落在 openclaw 的目录里。"""
    real = path.resolve()
    for d in (".kb", ".openclaw", "openclaw-model-bridge"):
        root = (home / d).resolve()
        if real == root or root in real.parents:
            raise CollectError("refused", f"影子模式不写 openclaw 的目录：{real}")
    return path


def _write(path: Path, text: str, home: Path) -> None:
    guard_path(path, home).parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def append_source(path: Path, job: str, message: str, lines: str, now: datetime, home: Path) -> str:
    """按 openclaw 的格式只追加，返回本轮的段标记（HN 没有段，返回空串）。"""
    guard_path(path, home).parent.mkdir(parents=True, exist_ok=True)
    old = path.read_text(encoding="utf-8") if path.exists() else ""
    header = JOBS[job].kb_header
    out = header + "\n" if header and not path.exists() else ""
    marker = ""
    if job == "run_hn_fixed":
        out += lines
    else:
        marker = f"## {now:%Y-%m-%d}"
        # arxiv 一天两班，标记带时间。博客一天一班；同一天重跑时也带时间，
        # 否则按 openclaw 的幂等规则第二段会被整段丢掉。
        if job == "arxiv_monitor" or marker in old.splitlines():
            marker += f" {now:%H:%M}"
        n, base = 2, marker
        while marker in old.splitlines():
            marker, n = f"{base} ({n})", n + 1
        # 段标记之外的二级标题降级，否则下游会把当日段切断
        body = "\n".join("#" + l if l.startswith("## ") else l for l in message.split("\n"))
        out += f"\n{marker}\n{body}"
    with path.open("a", encoding="utf-8") as f:
        f.write(out)
    return marker


def load_seen(job: str, data_dir: Path, home: Path) -> List[str]:
    """RSI 自己的去重记录。首次运行没有记录时，从 openclaw 的记录只读导入，避免把旧文章重做一遍。"""
    own = data_dir / job / "seen.txt"
    if own.exists():
        return own.read_text(encoding="utf-8").splitlines()
    src = home / JOBS[job].openclaw_seen
    if not src.is_file():
        return []
    text = src.read_text(encoding="utf-8", errors="replace")
    if job == "run_hn_fixed":
        keys = re.findall(r"^- (https?://\S+)", text, re.M)
    else:
        keys = [l.strip() for l in text.splitlines() if l.strip()]
    log(f"{job}: 首次运行，从 {src} 导入 {len(keys)} 条去重记录（只读）")
    return keys


@contextmanager
def run_lock(data_dir: Path, home: Path, wait_s: int = LOCK_WAIT_S):
    """同一时间只跑一个采集任务：它们共用本地模型。"""
    guard_path(data_dir, home).mkdir(parents=True, exist_ok=True)
    with (data_dir / ".lock").open("w") as f:
        deadline = time.time() + wait_s
        while True:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.time() >= deadline:
                    raise CollectError("busy", "等待上一个采集任务超时")
                time.sleep(5)
        yield


def run_job(job: str, data_dir: Path, generate: Callable[[str], dict],
            fetcher: Callable[[str], bytes] = fetch, home: Optional[Path] = None,
            limit: Optional[int] = None, sample: bool = False,
            now: Optional[datetime] = None) -> dict:
    """跑一轮，返回写进 last_run.json 的状态。sample 不读也不写去重记录。"""
    home = home or Path.home()
    out = data_dir / job
    guard_path(out, home)
    now = now or datetime.now(HKT)
    day = f"{now:%Y-%m-%d}"
    status = {"time": f"{now:%Y-%m-%d %H:%M:%S}", "status": "ok", "new": 0, "sent": False, "mode": "shadow"}
    try:
        seen = [] if sample else load_seen(job, data_dir, home)
        items, failed_feeds = collect_items(job, set(seen), fetcher)
        if failed_feeds:
            status["failed_feeds"] = failed_feeds
        items = items[:limit]
        status["new"] = len(items)
        if not items:
            log(f"{job}: 没有新内容")
            if not sample and not (out / "seen.txt").exists():
                _write(out / "seen.txt", "".join(k + "\n" for k in seen), home)
            return status
        results = []
        for i, it in enumerate(items):
            res = analyze(job, it, generate)
            log(f"{job}: {i + 1}/{len(items)} " + (f"失败 {res['fail_reason']}" if res["failed"]
                                                  else f"{res['elapsed_s']}s {it['title'][:50]}"))
            results.append(dict(idx=i, **res))
        n_failed = sum(r["failed"] for r in results)
        if n_failed == len(items):             # 不落盘、不记去重，下一轮重来
            raise CollectError("llm_failed", f"全部 {len(items)} 条分析失败：{results[-1]['fail_reason']}")
        if n_failed:
            status.update(status="partial_degraded", failed=n_failed)

        message = render_message(job, items, results, day)
        _write(out / "message.txt", message, home)
        # 与 openclaw 的 cache/llm_results.jsonl 同格式，Top 5 选取读的是它
        _write(out / "llm_results.jsonl", "".join(json.dumps(
            {k: r[k] for k in ("idx", "content", "failed", "fail_reason")}, ensure_ascii=False) + "\n"
            for r in results), home)
        _write(out / "runs" / f"{now:%Y%m%d-%H%M%S}.json", json.dumps(
            {"job": job, "time": status["time"], "items": items, "results": results},
            ensure_ascii=False, indent=1), home)
        marker = append_source(data_dir / "sources" / JOBS[job].kb_file, job, message,
                               hn_lines(items, results, day), now, home)
        if marker:
            status["section"] = marker
        if not sample:
            keys = seen + [it["key"] for it in items]
            _write(out / "seen.txt", "".join(k + "\n" for k in keys[-SEEN_KEEP:]), home)
        return status
    except CollectError as e:
        status.update(status=e.status, reason=str(e)[:300])
        return status
    finally:
        _write(out / "last_run.json", json.dumps(status, ensure_ascii=False) + "\n", home)


# ───────────────────────────── 对照 ─────────────────────────────

_HN_LINE = re.compile(r"^- \*\*\[.*\]\((\S+)\)\*\* \| (\d{4}-\d{2}-\d{2}) \| (.*)$", re.M)


def read_entries(job: str, path: Path) -> Dict[str, Tuple[str, int]]:
    """从 sources 文件取全部条目：链接 -> (日期, 评级)。"""
    if not path.is_file():
        return {}
    text = path.read_text(encoding="utf-8", errors="replace")
    if job == "run_hn_fixed":
        return {m.group(1): (m.group(2), stars(m.group(3))) for m in _HN_LINE.finditer(text)}
    out = {}
    for sec in re.split(r"^(?=## )", text, flags=re.M):
        day = re.match(r"## (\d{4}-\d{2}-\d{2})", sec)
        if not day:
            continue
        for block in re.split(r"^---$", sec, flags=re.M):
            link = re.search(r"^链接: (\S+)", block, re.M)
            if link:
                r = re.search(r"^⭐ ?评级.*$", block, re.M)
                out[link.group(1)] = (day.group(1), stars(r.group(0)) if r else 0)
    return out


def compare(data_dir: Path, day: str, home: Optional[Path] = None, verbose: bool = False) -> str:
    """按链接配对。两边的去重记录各自独立，同一条可能一边今天做、另一边明天做，
    所以当天的条目在对方的全部日期里找。"""
    kb = (home or Path.home()) / ".kb" / "sources"
    lines = [f"{day} 对照（openclaw 一侧只读；相同条目含对方在其他日期做过的）"]
    for job, j in JOBS.items():
        old, new = read_entries(job, kb / j.kb_file), read_entries(job, data_dir / "sources" / j.kb_file)
        old_day = [k for k, v in old.items() if v[0] == day]
        new_day = [k for k, v in new.items() if v[0] == day]
        both = [k for k in dict.fromkeys(old_day + new_day) if k in old and k in new]
        rated = [(old[k][1], new[k][1]) for k in both if old[k][1] and new[k][1]]
        lines.append(f"{job}: openclaw {len(old_day)} 条，RSI {len(new_day)} 条，相同条目 {len(both)}；"
                     + (f"评级相差 1 星以内 {sum(abs(a - b) <= 1 for a, b in rated)}/{len(rated)}"
                        if rated else "没有可比的评级"))
        if verbose:
            lines += [f"  仅 openclaw: {k}" for k in old_day if k not in new]
            lines += [f"  仅 RSI: {k}" for k in new_day if k not in old]
    return "\n".join(lines)


def main(argv=None) -> int:
    root = Path(__file__).resolve().parent.parent / "data"
    ap = argparse.ArgumentParser(prog="python3 -m rsi_news.collect", description="接替 openclaw 的四个采集任务（影子模式）")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name, text in (("run", "正式跑一轮，结果追加到 data/collect/"),
                       ("sample", "试跑：每个任务 2 条，写到 data/collect-sample/，不影响去重记录")):
        p = sub.add_parser(name, help=text)
        p.add_argument("jobs", nargs="*" if name == "sample" else "+", metavar="任务",
                       help="、".join(JOBS) + "，或 all")
        p.add_argument("--limit", type=int, default=2 if name == "sample" else None, help="每个任务最多处理几条")
        p.add_argument("--url", default="http://localhost:11434")
        p.add_argument("--model", default="qwen3.5:9b")
        p.add_argument("--timeout", type=int, default=300)
    c = sub.add_parser("compare", help="与 openclaw 同一天的 sources 内容对照")
    c.add_argument("--date", default=f"{datetime.now(HKT):%Y-%m-%d}")
    c.add_argument("-v", "--verbose", action="store_true", help="列出只有一边有的条目")
    a = ap.parse_args(argv)

    if a.cmd == "compare":
        print(compare(root / "collect", a.date, verbose=a.verbose))
        return 0
    names = list(JOBS) if not a.jobs or "all" in a.jobs else a.jobs
    unknown = [n for n in names if n not in JOBS]
    if unknown:
        ap.error(f"没有这个任务：{'、'.join(unknown)}")
    sample = a.cmd == "sample"
    data_dir = root / ("collect-sample" if sample else "collect")
    rc = 0
    try:
        with run_lock(data_dir, Path.home()):
            if sample:
                shutil.rmtree(data_dir / "sources", ignore_errors=True)
            ollama_check(a.url, a.model)
            for name in names:
                st = run_job(name, data_dir, lambda p: ollama_generate(a.url, a.model, p, a.timeout),
                             limit=a.limit, sample=sample)
                print(f"{name}: {json.dumps(st, ensure_ascii=False)}")
                rc = rc or int(st["status"] not in ("ok", "partial_degraded"))
    except RuntimeError as e:
        print(f"[错误] {e}", file=sys.stderr)
        return 2
    print(f"输出目录：{data_dir}")
    return rc


if __name__ == "__main__":
    sys.exit(main())
