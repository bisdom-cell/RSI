"""影子对比评测：把 openclaw 采集任务发给 Doubao 的原始提示词，原样交给本地模型，逐条比对。

三步，均可重复执行：

  snapshot  从 ~/.openclaw/jobs/<任务>/cache 只读复制最近一轮的提示词和 Doubao 输出
  replay    把还没跑过的提示词交给本地 Ollama 模型（默认 qwen3.5:9b）
  report    用确定性规则对比两边输出，生成日报表；不让本地模型给自己打分

对 openclaw 只读：只读取文件，不写、不删、不触发任务。快照写在本仓库的 data/shadow/
（已被 .gitignore 排除，含个人数据，不入库）。

用法（在 news-agent 目录下）：
  python3 -m rsi_news.shadow snapshot
  python3 -m rsi_news.shadow replay
  python3 -m rsi_news.shadow report
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional

# registry id -> ~/.openclaw/jobs 下的目录名（hn 的目录名与 id 不同）
JOBS: Dict[str, str] = {
    "arxiv_monitor": "arxiv_monitor",
    "rss_blogs": "rss_blogs",
    "ai_leaders_blogs": "ai_leaders_blogs",
    "run_hn_fixed": "hn_watcher",
}
# openclaw 与 Doubao 调用一致的生成参数
MAX_TOKENS = 2500
TEMPERATURE = 0.3
# 结果文件最后修改后至少静置这么久才算本轮跑完（逐条调用之间最长约 5 分钟）
SETTLE_MINUTES = 15
# 提示词文件必须在结果文件之前、且同一轮内写出；早于此窗口的是上一轮残留
PROMPT_WINDOW_HOURS = 6
# 2026-12-21 openclaw 远程模型大面积失败，Doubao 侧基线不可信
DEFAULT_EXCLUDE_DATES = ("2026-12-21",)
PASS_RATE = 0.80
PASS_DAYS = 5
MIN_DAILY_PAIRS = 10
MAX_ATTEMPTS = 2

_THINK = re.compile(r"<think>.*?</think>", re.S)
_ADAPTER_TS = re.compile(r"^\[adapter:[^\]]*\]\s+(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\s+(.*)")
_INPUT_START = re.compile(r"\n(论文标题|博文标题|原文标题)\s*[:：]")
_TITLE_LINE = re.compile(r"(?:论文标题|博文标题|原文标题)\s*[:：]\s*(.*)")
_NUM = re.compile(r"\d+(?:\.\d+)?%?")
_URL = re.compile(r"https?://[^\s)\]>，。、\"']+")
_CJK = re.compile(r"[\u4e00-\u9fff]")


def default_data_dir() -> Path:
    return Path(__file__).resolve().parent.parent / "data" / "shadow"


def _atomic_write_json(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".tmp{os.getpid()}")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


# ───────────────────────────── snapshot ─────────────────────────────

def _fallback_activity(adapter_log: Path, start: datetime, end: datetime) -> Dict[str, int]:
    """统计时间窗内 adapter 的降级记录。窗内含其他任务的流量，所以是保守标记。"""
    counts = {"fallback_ok": 0, "primary_failed": 0, "all_failed": 0, "log_found": 0}
    if not adapter_log.is_file():
        return counts
    counts["log_found"] = 1
    size = adapter_log.stat().st_size
    with adapter_log.open("rb") as f:
        f.seek(max(0, size - 30 * 1024 * 1024))
        data = f.read().decode("utf-8", "replace")
    lo, hi = start.strftime("%Y-%m-%d %H:%M:%S"), end.strftime("%Y-%m-%d %H:%M:%S")
    for line in data.splitlines():
        m = _ADAPTER_TS.match(line)
        if not m or not (lo <= m.group(1) <= hi):
            continue
        msg = m.group(2)
        if "FALLBACK OK" in msg:
            counts["fallback_ok"] += 1
        elif "PRIMARY FAILED" in msg or "CIRCUIT" in msg:
            counts["primary_failed"] += 1
        if "FALLBACKS FAILED" in msg:
            counts["all_failed"] += 1
    return counts


def snapshot_job(job: str, openclaw_home: Path, data_dir: Path, adapter_log: Path,
                 now: Optional[float] = None, settle_minutes: int = SETTLE_MINUTES,
                 lock_root: Path = Path("/tmp")) -> str:
    """复制一个任务最近一轮的 (提示词, Doubao 输出)。返回状态说明。只读 openclaw。"""
    now = time.time() if now is None else now
    jobdir = JOBS[job]
    cache = openclaw_home / "jobs" / jobdir / "cache"
    results = cache / "llm_results.jsonl"
    if not results.is_file():
        return "无结果文件"
    if (lock_root / f"{jobdir}.lockdir").exists():
        return "任务正在运行，跳过"
    r_mtime = results.stat().st_mtime
    if now - r_mtime < settle_minutes * 60:
        return "本轮刚写完，等静置后再取"
    run_id = datetime.fromtimestamp(r_mtime).strftime("%Y%m%d-%H%M%S")
    out = data_dir / "runs" / job / f"{run_id}.json"
    if out.exists():
        return f"{run_id} 已取过"

    items, skipped = [], defaultdict(int)
    prompt_mtimes = []
    for line in results.read_text(encoding="utf-8", errors="replace").splitlines():
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            skipped["结果行无法解析"] += 1
            continue
        idx = rec.get("idx")
        if rec.get("failed") or not (rec.get("content") or "").strip():
            skipped["Doubao 本条失败"] += 1
            continue
        pf = cache / f"llm_single_prompt_{idx}.txt"
        if not pf.is_file():
            skipped["缺提示词文件"] += 1
            continue
        p_mtime = pf.stat().st_mtime
        if p_mtime > r_mtime + 2 or r_mtime - p_mtime > PROMPT_WINDOW_HOURS * 3600:
            skipped["提示词不属于本轮"] += 1
            continue
        prompt = pf.read_text(encoding="utf-8", errors="replace")
        prompt_mtimes.append(p_mtime)
        items.append({
            "idx": idx,
            "prompt": prompt,
            "prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
            "doubao": rec["content"],
        })
    if not items:
        return f"{run_id} 无可对比条目 {dict(skipped)}"
    start = datetime.fromtimestamp(min(prompt_mtimes) - 300)
    end = datetime.fromtimestamp(r_mtime)
    _atomic_write_json(out, {
        "job": job,
        "run_id": run_id,
        "run_date": end.strftime("%Y-%m-%d"),
        "results_mtime": end.isoformat(timespec="seconds"),
        "snapshot_at": datetime.fromtimestamp(now).isoformat(timespec="seconds"),
        "skipped": dict(skipped),
        "adapter_window": _fallback_activity(adapter_log, start, end),
        "items": items,
    })
    return f"{run_id} 取到 {len(items)} 条" + (f"，跳过 {dict(skipped)}" if skipped else "")


def snapshot(openclaw_home: Path, data_dir: Path, adapter_log: Path, **kw) -> Dict[str, str]:
    return {job: snapshot_job(job, openclaw_home, data_dir, adapter_log, **kw) for job in JOBS}


# ───────────────────────────── replay ─────────────────────────────

def ollama_generate(url: str, model: str, prompt: str, timeout: int) -> dict:
    body = {
        "model": model, "stream": False, "think": False,
        "messages": [{"role": "user", "content": prompt}],
        "options": {"temperature": TEMPERATURE, "num_predict": MAX_TOKENS},
    }
    req = urllib.request.Request(url.rstrip("/") + "/api/chat",
                                 data=json.dumps(body).encode("utf-8"),
                                 headers={"Content-Type": "application/json"})
    t0 = time.time()
    with urllib.request.urlopen(req, timeout=timeout) as r:
        out = json.loads(r.read())
    raw = out.get("message", {}).get("content", "") or ""
    return {
        "content": _THINK.sub("", raw).strip(),
        "think_leak": "<think>" in raw or "</think>" in raw,
        "elapsed_s": round(time.time() - t0, 1),
        "eval_count": out.get("eval_count"),
        "done_reason": out.get("done_reason"),
    }


def iter_run_files(data_dir: Path):
    return sorted((data_dir / "runs").glob("*/*.json"))


def ollama_check(url: str, model: str) -> None:
    """开跑前确认服务在、模型已拉取，避免每条都失败把重试次数耗光。"""
    try:
        with urllib.request.urlopen(url.rstrip("/") + "/api/tags", timeout=10) as r:
            names = {m.get("name") for m in json.loads(r.read()).get("models", [])}
    except Exception as e:
        raise RuntimeError(f"连不上本地模型服务 {url}：{e}") from e
    if model not in names and f"{model}:latest" not in names:
        raise RuntimeError(f"本地没有模型 {model}，先 ollama pull {model}（现有：{', '.join(sorted(n for n in names if n)) or '无'}）")


def replay(data_dir: Path, url: str, model: str, timeout: int = 300,
           limit: Optional[int] = None, generate=ollama_generate, log=print,
           check=ollama_check) -> int:
    """逐条补跑本地模型，每条写回一次，可随时中断后续跑。返回本次跑的条数。"""
    done = 0
    pending = any(not (it.get("local") or {}).get("content")
                  and (it.get("local") or {}).get("attempts", 0) < MAX_ATTEMPTS
                  for path in iter_run_files(data_dir)
                  for it in json.loads(path.read_text(encoding="utf-8"))["items"])
    if not pending:
        return 0
    if check:
        check(url, model)
    for path in iter_run_files(data_dir):
        run = json.loads(path.read_text(encoding="utf-8"))
        changed = False
        for it in run["items"]:
            loc = it.get("local") or {}
            if loc.get("content") or loc.get("attempts", 0) >= MAX_ATTEMPTS:
                continue
            if limit is not None and done >= limit:
                break
            try:
                res = generate(url, model, it["prompt"], timeout)
                res.update(model=model, attempts=loc.get("attempts", 0) + 1)
                it["local"] = res
            except urllib.error.URLError as e:
                if isinstance(getattr(e, "reason", None), ConnectionRefusedError):
                    if changed:
                        _atomic_write_json(path, run)
                    raise RuntimeError(f"连不上本地模型 {url}：{e}") from e
                it["local"] = {"content": "", "error": str(e)[:200], "model": model,
                               "attempts": loc.get("attempts", 0) + 1}
            except Exception as e:  # 超时、坏 JSON 等：记一次失败，下次再试
                it["local"] = {"content": "", "error": f"{type(e).__name__}: {e}"[:200],
                               "model": model, "attempts": loc.get("attempts", 0) + 1}
            changed = True
            done += 1
            _atomic_write_json(path, run)
            st = it["local"]
            log(f"{run['job']} {run['run_id']} #{it['idx']}: "
                + (f"{st.get('elapsed_s')}s {len(st['content'])} 字" if st.get("content")
                   else f"失败 {st.get('error')}"))
        if limit is not None and done >= limit:
            break
    return done


# ───────────────────────────── 解析 ─────────────────────────────

def _clean_line(line: str) -> str:
    s = line.strip()
    s = re.sub(r"^(?:[#>\-*\s]|\*\*)+", "", s)
    return s.replace("**", "")


def _max_stars(text: str) -> int:
    text = text.replace("\ufe0f", "")
    runs = re.findall(r"[⭐★]+", text)
    if runs:
        return min(5, max(len(r) for r in runs))
    m = re.search(r"([1-5])\s*(?:星|颗星|/\s*5)", text)
    return int(m.group(1)) if m else 0


_HEADERS = [("title", "📌"), ("points", "🔑"), ("insight", "💡"), ("practice", "🎯"), ("align", "🎚")]
FIELDS = ["title", "points", "insight", "practice", "rating", "align"]


def parse_fields(text: str) -> dict:
    """把 6 字段输出切成字段。容忍 markdown 加粗、标题符号、字段乱序。"""
    buf: Dict[str, List[str]] = {}
    cur: Optional[str] = None
    for raw in (text or "").splitlines():
        s = _clean_line(raw)
        hit = next((k for k, emo in _HEADERS if s.startswith(emo)), None)
        if hit:
            cur = hit
            rest = s.lstrip("📌🔑💡🎯🎚\ufe0f ").strip()
            if hit == "align":
                rest = re.sub(r"^(项目)?对齐度?\s*[:：]?", "", rest).strip()
            else:
                rest = re.sub(r"^[^:：]{0,12}[:：]", "", rest, count=1).strip()
            buf.setdefault(cur, []).append(rest)
            continue
        if s.startswith("⭐") or s.startswith("★"):
            labeled = re.match(r"^[⭐★]\ufe0f?\s*(评级|评分)\s*[:：]?(.*)", s)
            if labeled:  # 带标签的评级行是字段头，覆盖之前按位置猜的无标签星串
                cur = "rating"
                buf[cur] = [labeled.group(2)]
                continue
            # 无标签的星串只在 🎯 之后或开头才当评级；💡 里模型复述"按评级调长度"的星串不算
            if cur in (None, "practice") and "rating" not in buf:
                cur = "rating"
                buf.setdefault(cur, []).append(s)
                continue
        if cur:
            buf.setdefault(cur, []).append(raw.strip())
    fields = {k: "\n".join(v).strip() for k, v in buf.items()}
    present = [k for k in FIELDS if fields.get(k)]
    return {
        "fields": fields,
        "present": present,
        "missing": [k for k in FIELDS if k not in present],
        "rating": _max_stars(fields.get("rating", "")),
        "align": _max_stars(fields.get("align", "")),
        "title": (fields.get("title", "").splitlines() or [""])[0],
    }


def split_prompt(prompt: str):
    """(模板, 原文输入)。原文输入是从“xx标题:”到反幻觉守卫之前；找不到标题行时整段都算模板。"""
    m = _INPUT_START.search(prompt)
    if not m:
        return prompt, ""
    rest = prompt[m.start():]
    g = rest.find("⚠️ 反幻觉守卫")
    if g < 0:
        g = rest.find("反幻觉守卫")
    return prompt[:m.start()] + (rest[g:] if g >= 0 else ""), (rest[:g] if g >= 0 else rest)


def prompt_input(prompt: str) -> str:
    return split_prompt(prompt)[1] or prompt


# 常见机构/媒体的中文名与其英文写法；输出写了中文名而原文两种写法都没有，算原文没有的专名
CN_ENTITIES = {
    "路透社": ["reuters"], "路透": ["reuters"], "彭博": ["bloomberg"], "美联社": ["associated press", "apnews"],
    "华尔街日报": ["wall street journal", "wsj"], "纽约时报": ["new york times", "nytimes"],
    "金融时报": ["financial times", "ft.com"], "卫报": ["guardian"], "英国广播公司": ["bbc"],
    "谷歌": ["google"], "微软": ["microsoft"], "苹果公司": ["apple"], "英伟达": ["nvidia"],
    "亚马逊": ["amazon"], "脸书": ["facebook", "meta"], "特斯拉": ["tesla"], "字节跳动": ["bytedance"],
    "阿里巴巴": ["alibaba"], "腾讯": ["tencent"], "百度": ["baidu"], "华为": ["huawei"],
    "斯坦福": ["stanford"], "麻省理工": ["mit"], "伯克利": ["berkeley"], "卡内基梅隆": ["carnegie mellon", "cmu"],
}
GENERIC_LATIN = {"ai", "agi", "llm", "llms", "api", "apis", "ml", "nlp", "gpu", "gpus", "cpu", "sota", "rl",
                 "rag", "kb", "ok", "vs", "id", "ui", "ux", "url", "http", "https", "json", "sdk", "cli",
                 "html", "css", "sql", "ide", "saas", "mvp", "unix", "os", "io", "faq", "pdf", "csv", "javascript"}
KNOWN_ORGS = {e for ens in CN_ENTITIES.values() for e in ens if " " not in e and "." not in e} | {
    "openai", "anthropic", "deepmind", "meta", "xai", "mistral", "deepseek", "moonshot", "zhipu", "cohere",
    "reuters", "bloomberg", "techcrunch", "verge", "wired", "arxiv", "github", "huggingface"}
_LATIN = re.compile(r"[A-Za-z][A-Za-z0-9\-.]*[A-Za-z0-9]|[A-Z]")


def ungrounded_entities(output: str, prompt: str) -> List[str]:
    """输出里出现、但原文输入里没有的专名（英文专名 + 常见机构中文名）。

    允许来源：原文输入全部内容 + 模板里非“严禁”行的词（项目术语如 OpenClaw）。
    模板里“严禁推断 Hugging Face / OpenAI / GitHub…”这类行不算来源，否则会把禁止编造的名字当成已给出。
    """
    template, src = split_prompt(prompt)
    allowed_text = src + "\n" + "\n".join(l for l in template.splitlines() if "严禁" not in l and "禁字面" not in l)
    allowed = {w.lower() for w in _LATIN.findall(allowed_text)}
    src_low = src.lower()
    found = set()
    for w in _LATIN.findall(output):
        lw = w.lower().strip(".-")
        if len(lw) < 2 or lw in GENERIC_LATIN or lw in allowed:
            continue
        # 只看像专名的词：驼峰（OpenAI、LangChain）、含数字（GPT-4）、全大写缩写，或已知机构名；
        # 首字母大写的普通英文词（Data、Learning）多是 9B 夹带的英文术语，不算编造主体
        core = w.strip(".-")
        camel = any(c.isupper() for c in core[1:]) and not core.isupper()
        acronym = core.isupper() and len(core) >= 2
        if not (camel or acronym or any(c.isdigit() for c in core) or lw in KNOWN_ORGS):
            continue
        if lw in src_low:
            continue
        found.add(w.strip(".-"))
    for cn, ens in CN_ENTITIES.items():
        if cn in output and cn not in src and not any(e in src_low for e in ens):
            found.add(cn)
    found = {f for f in found if not any(f != g and f in g for g in found)}  # “路透”与“路透社”只留长的
    return sorted(found)


def source_title(prompt: str) -> str:
    m = _TITLE_LINE.search(prompt_input(prompt))
    return m.group(1).strip() if m else ""


def ungrounded(output: str, prompt: str) -> dict:
    """输出里出现、但原文没有的数字和链接：确定性的编造信号，不判对错，只计数。"""
    src = prompt
    nums = {n for n in _NUM.findall(output) if len(n.rstrip("%")) >= 2} - set(_NUM.findall(src))
    urls = {u for u in _URL.findall(output) if u not in src}
    return {"numbers": sorted(nums), "urls": sorted(urls)}


# ───────────────────────────── report ─────────────────────────────

def _rate(a: int, b: int) -> Optional[float]:
    return a / b if b else None


def _pct(x: Optional[float]) -> str:
    return "—" if x is None else f"{x * 100:.0f}%"


class Tally:
    def __init__(self):
        self.n = 0
        self.local_failed = 0
        self.doubao_hist = [0] * 6  # Doubao 评级分布，用来算“永远给同一个星数”的基线
        self.r = {"within1": 0, "exact": 0, "ge4_same": 0, "lost4": 0, "gained4": 0, "diff": 0}
        self.a = {"within1": 0, "exact": 0, "ge4_same": 0, "lost4": 0, "gained4": 0, "diff": 0}
        self.fields_full_local = 0
        self.fields_full_doubao = 0
        self.ungrounded_local = 0
        self.ungrounded_doubao = 0
        self.entities_local = 0
        self.entities_doubao = 0
        self.think_leak = 0
        self.chars_local = 0
        self.chars_doubao = 0

    def add(self, d: dict, loc: dict, prompt: str, local_meta: dict):
        self.n += 1
        self.doubao_hist[d["rating"]] += 1
        if not loc.get("ok"):
            self.local_failed += 1
        for key, store in (("rating", self.r), ("align", self.a)):
            ds, ls = d[key], loc.get(key, 0)
            store["within1"] += int(ls > 0 and abs(ds - ls) <= 1)
            store["exact"] += int(ls == ds)
            store["ge4_same"] += int(ls > 0 and (ds >= 4) == (ls >= 4))
            store["lost4"] += int(ds >= 4 and ls < 4)
            store["gained4"] += int(ds < 4 and ls >= 4)
            store["diff"] += (ls - ds) if ls else 0
        self.fields_full_doubao += int(not d["missing"])
        self.fields_full_local += int(loc.get("ok") and not loc["missing"])
        self.think_leak += int(bool(local_meta.get("think_leak")))
        self.chars_doubao += len(d["_text"])
        self.chars_local += len(loc.get("_text", ""))
        ug_d, ug_l = ungrounded(d["_text"], prompt), ungrounded(loc.get("_text", ""), prompt)
        self.ungrounded_doubao += len(ug_d["numbers"]) + len(ug_d["urls"])
        self.ungrounded_local += len(ug_l["numbers"]) + len(ug_l["urls"])
        self.entities_doubao += len(d.get("_entities", []))
        self.entities_local += len(loc.get("_entities", []))

    def merge(self, o: "Tally"):
        for k, v in vars(o).items():
            if isinstance(v, dict):
                for kk, vv in v.items():
                    getattr(self, k)[kk] += vv
            elif isinstance(v, list):
                mine = getattr(self, k)
                for i, vv in enumerate(v):
                    mine[i] += vv
            else:
                setattr(self, k, getattr(self, k) + v)


def collect(data_dir: Path, exclude_dates=DEFAULT_EXCLUDE_DATES, include_fallback=False):
    """返回 (按 (日期, 任务) 的 Tally, 分歧样例, 统计说明)。"""
    tallies: Dict[tuple, Tally] = defaultdict(Tally)
    disagreements, notes = [], defaultdict(int)
    entity_cases = []
    for path in iter_run_files(data_dir):
        run = json.loads(path.read_text(encoding="utf-8"))
        if run["run_date"] in exclude_dates:
            notes[f"排除日期 {run['run_date']} 的轮次"] += 1
            continue
        aw = run.get("adapter_window", {})
        if not include_fallback and (aw.get("fallback_ok") or aw.get("all_failed")):
            notes["该轮时间窗内 adapter 有降级记录，Doubao 输出可能来自后备模型，已排除"] += 1
            continue
        for it in run["items"]:
            loc_meta = it.get("local")
            if not loc_meta or (not loc_meta.get("content") and loc_meta.get("attempts", 0) < MAX_ATTEMPTS):
                notes["本地模型尚未跑完的条目"] += 1
                continue
            d = parse_fields(it["doubao"])
            if not d["rating"]:
                notes["Doubao 输出解析不出评级，不计入"] += 1
                continue
            d["_text"] = it["doubao"]
            text = loc_meta.get("content", "")
            loc = parse_fields(text) if text else {"rating": 0, "align": 0, "missing": FIELDS}
            loc["_text"] = text
            loc["ok"] = bool(text) and loc["rating"] > 0
            d["_entities"] = ungrounded_entities(it["doubao"], it["prompt"])
            loc["_entities"] = ungrounded_entities(text, it["prompt"]) if text else []
            if d["_entities"] or loc["_entities"]:
                entity_cases.append({"date": run["run_date"], "job": run["job"], "idx": it["idx"],
                                     "title": source_title(it["prompt"])[:60],
                                     "doubao": d["_entities"], "local": loc["_entities"]})
            tallies[(run["run_date"], run["job"])].add(d, loc, it["prompt"], loc_meta)
            if abs(d["rating"] - loc["rating"]) >= 2 or (d["rating"] >= 4) != (loc["rating"] >= 4):
                disagreements.append({
                    "date": run["run_date"], "job": run["job"], "run": run["run_id"], "idx": it["idx"],
                    "title": source_title(it["prompt"])[:80],
                    "doubao": d["rating"], "local": loc["rating"],
                    "doubao_align": d["align"], "local_align": loc["align"],
                })
    return tallies, disagreements, dict(notes), entity_cases


def constant_baseline(t: "Tally"):
    """不看内容、每条都给同一个星数时，能拿到的最高 ±1 一致率及对应星数。"""
    if not t.n:
        return None, None
    best = max(range(1, 6), key=lambda c: sum(t.doubao_hist[s] for s in range(1, 6) if abs(s - c) <= 1))
    hit = sum(t.doubao_hist[s] for s in range(1, 6) if abs(s - best) <= 1)
    return hit / t.n, best


def consecutive_pass(daily: List[tuple], min_n: int = MIN_DAILY_PAIRS, rate: float = PASS_RATE):
    """daily: [(日期, n, 一致率)] 按日期排序。样本不足的日子不计数也不打断。"""
    streak, best, verdicts = 0, 0, {}
    for day, n, r in daily:
        if n < min_n or r is None:
            verdicts[day] = "样本不足"
            continue
        if r >= rate:
            streak += 1
            verdicts[day] = "达标"
        else:
            streak = 0
            verdicts[day] = "未达标"
        best = max(best, streak)
    return streak, best, verdicts


def render_report(data_dir: Path, exclude_dates=DEFAULT_EXCLUDE_DATES, include_fallback=False,
                  model_hint: str = "") -> str:
    tallies, dis, notes, ents = collect(data_dir, exclude_dates, include_fallback)
    days = sorted({d for d, _ in tallies})
    by_day: Dict[str, Tally] = {}
    for day in days:
        t = Tally()
        for (d, _), v in tallies.items():
            if d == day:
                t.merge(v)
        by_day[day] = t
    daily = [(day, t.n, _rate(t.r["within1"], t.n)) for day, t in by_day.items()]
    streak, best, verdict = consecutive_pass(daily)

    L = [f"# 影子对比评测：本地模型 vs Doubao{('（' + model_hint + '）') if model_hint else ''}", ""]
    L.append(f"通过标准：评级与 Doubao 相差 1 星以内的比例 ≥ {PASS_RATE:.0%}，连续 {PASS_DAYS} 天；"
             f"单日少于 {MIN_DAILY_PAIRS} 条记为样本不足，不计数也不打断。")
    L.append(f"当前连续达标 {streak} 天，历史最长 {best} 天 → "
             + ("**已满足**" if streak >= PASS_DAYS else "未满足"))
    L.append("")
    L.append("## 每日（四个任务合计）")
    L.append("")
    L.append("| 日期 | 条数 | 评级 ±1 一致 | 评级完全相同 | ≥4 星判断一致 | Doubao≥4 而本地<4 | 本地≥4 而 Doubao<4 | 对齐度 ±1 | 对齐度 ≥4 一致 | 本地失败 | 常数基线 ±1 | 判定 |")
    L.append("|---|---|---|---|---|---|---|---|---|---|---|---|")
    for day, t in by_day.items():
        L.append(f"| {day} | {t.n} | {_pct(_rate(t.r['within1'], t.n))} | {_pct(_rate(t.r['exact'], t.n))} | "
                 f"{_pct(_rate(t.r['ge4_same'], t.n))} | {t.r['lost4']} | {t.r['gained4']} | "
                 f"{_pct(_rate(t.a['within1'], t.n))} | {_pct(_rate(t.a['ge4_same'], t.n))} | "
                 f"{t.local_failed} | {_pct(constant_baseline(t)[0])}（全给 {constant_baseline(t)[1]} 星） | "
                 f"{verdict[day]} |")
    L.append("")
    L.append("「常数基线」：不看内容、每条都给同一个星数时能拿到的最高 ±1 一致率。Doubao 的评级集中在 2–4 星时，"
             "这个基线本身就很高；本地模型的 ±1 一致率只有明显高于它，才说明它真的在读内容。")
    L.append("")
    L.append("「评级 ±1 一致」决定通过与否；「完全相同」和「≥4 星判断一致」只观察，不卡通过。"
             "下游深度分析与机会雷达以 4 星为门槛，「Doubao≥4 而本地<4」的条目切换后可能从下游消失。"
             "对齐度（🎚️）同理，Top 5 高对齐用的是它。")
    L.append("")
    L.append("## 按任务（全部日期合计）")
    L.append("")
    L.append("| 任务 | 条数 | 评级 ±1 | 完全相同 | ≥4 一致 | 平均偏差（本地−Doubao） | 六字段齐全 本地/Doubao | 原文没有的数字和链接 本地/Doubao | 原文没有的专名 本地/Doubao | 字数比 本地/Doubao | 思考过程外泄 |")
    L.append("|---|---|---|---|---|---|---|---|---|---|---|")
    for job in JOBS:
        t = Tally()
        for (_, j), v in tallies.items():
            if j == job:
                t.merge(v)
        if not t.n:
            L.append(f"| {job} | 0 | — | — | — | — | — | — | — | — | — |")
            continue
        scored = t.n - t.local_failed
        bias = (t.r["diff"] / scored) if scored else None
        L.append(f"| {job} | {t.n} | {_pct(_rate(t.r['within1'], t.n))} | {_pct(_rate(t.r['exact'], t.n))} | "
                 f"{_pct(_rate(t.r['ge4_same'], t.n))} | {('—' if bias is None else f'{bias:+.2f}')} | "
                 f"{_pct(_rate(t.fields_full_local, t.n))} / {_pct(_rate(t.fields_full_doubao, t.n))} | "
                 f"{t.ungrounded_local / t.n:.2f} / {t.ungrounded_doubao / t.n:.2f} 每条 | "
                 f"{t.entities_local / t.n:.2f} / {t.entities_doubao / t.n:.2f} 每条 | "
                 f"{(t.chars_local / t.chars_doubao if t.chars_doubao else 0):.2f} | {t.think_leak} |")
    L.append("")
    L.append("「原文没有的数字和链接」：输出中出现、但提示词（含原文摘要）里没有的数字和网址个数，是编造的确定性信号，"
             "两边都算，看相对高低。"
             "「原文没有的专名」：输出里出现、但原文输入里没有的英文专名和常见机构中文名（如路透社、谷歌），"
             "抓的是编造主体和来源；模板里“严禁推断 OpenAI…”这类行里的名字不算已给出。")
    if ents:
        L.append("")
        L.append(f"## 原文没有的专名样例（共 {len(ents)} 条，列前 20）")
        L.append("")
        L.append("| 日期 | 任务 | 原文标题 | 本地 | Doubao |")
        L.append("|---|---|---|---|---|")
        ents.sort(key=lambda x: (-len(x["local"]), x["date"]))
        for x in ents[:20]:
            L.append(f"| {x['date']} | {x['job']} | {x['title'].replace('|', '/')} | "
                     f"{'、'.join(x['local']) or '—'} | {'、'.join(x['doubao']) or '—'} |")
    if dis:
        L.append("")
        L.append(f"## 评级分歧样例（相差 ≥2 星或跨 4 星门槛，共 {len(dis)} 条，列前 20）")
        L.append("")
        L.append("| 日期 | 任务 | 原文标题 | Doubao | 本地 | 对齐度 Doubao/本地 |")
        L.append("|---|---|---|---|---|---|")
        dis.sort(key=lambda x: (-abs(x["doubao"] - x["local"]), x["date"]))
        for x in dis[:20]:
            title = x["title"].replace("|", "/")
            L.append(f"| {x['date']} | {x['job']} | {title} | {x['doubao']} | {x['local'] or '失败'} | "
                     f"{x['doubao_align']} / {x['local_align']} |")
    if notes:
        L.append("")
        L.append("## 未计入")
        L.append("")
        for k, v in notes.items():
            L.append(f"- {k}：{v}")
    return "\n".join(L) + "\n"


# ───────────────────────────── CLI ─────────────────────────────

def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python3 -m rsi_news.shadow", description="本地模型 vs Doubao 影子对比评测")
    ap.add_argument("--data-dir", default=str(default_data_dir()))
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("snapshot", help="只读复制 openclaw 最近一轮的提示词和 Doubao 输出")
    s.add_argument("--openclaw-home", default=str(Path.home() / ".openclaw"))
    s.add_argument("--adapter-log", default=str(Path.home() / "adapter.log"))
    r = sub.add_parser("replay", help="把待跑的提示词交给本地模型")
    r.add_argument("--url", default="http://localhost:11434")
    r.add_argument("--model", default="qwen3.5:9b")
    r.add_argument("--timeout", type=int, default=300)
    r.add_argument("--limit", type=int)
    p = sub.add_parser("report", help="生成对比报告")
    p.add_argument("--include-fallback", action="store_true", help="也计入时间窗内 adapter 有降级记录的轮次")
    p.add_argument("--exclude-date", action="append", default=None, help="排除某日，可重复；默认排除 2026-12-21")
    p.add_argument("--out", help="同时写到文件，默认 <data-dir>/report.md")
    sub.add_parser("status", help="已快照的轮次与本地模型完成进度")
    a = ap.parse_args(argv)
    data_dir = Path(a.data_dir)

    if a.cmd == "snapshot":
        for job, msg in snapshot(Path(a.openclaw_home), data_dir, Path(a.adapter_log)).items():
            print(f"{job}: {msg}")
        return 0
    if a.cmd == "replay":
        try:
            n = replay(data_dir, a.url, a.model, a.timeout, a.limit)
        except RuntimeError as e:
            print(f"[错误] {e}", file=sys.stderr)
            return 2
        print(f"本次跑了 {n} 条")
        return 0
    if a.cmd == "status":
        for path in iter_run_files(data_dir):
            run = json.loads(path.read_text(encoding="utf-8"))
            done = sum(1 for it in run["items"] if (it.get("local") or {}).get("content"))
            aw = run.get("adapter_window", {})
            flag = " 时间窗内有降级" if aw.get("fallback_ok") or aw.get("all_failed") else ""
            print(f"{run['job']} {run['run_id']}: {done}/{len(run['items'])}{flag}")
        return 0
    excl = tuple(a.exclude_date) if a.exclude_date else DEFAULT_EXCLUDE_DATES
    text = render_report(data_dir, excl, a.include_fallback)
    out = Path(a.out) if a.out else data_dir / "report.md"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(text, encoding="utf-8")
    print(text)
    print(f"已写入 {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
