"""主流程：抓取 → 去重 → 粗排 → 补正文 → 摘要打分 → 排序 → 核对事实 → 生成简报 → 自评。"""
from __future__ import annotations

import logging
import math
import subprocess
import sys
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import prompts as P
from .config import Config
from .dedup import dedup
from .evaluate import Evaluator
from .factcheck import Result, check_items, check_overview, digest_of, recorder
from .fulltext import enrich
from .improve import load_active
from .llm import LLM, parse_json, preflight
from .models import Item
from .sources import fetch_source
from .store import Store

log = logging.getLogger("rsi_news")


def collect(cfg: Config) -> list[Item]:
    items: list[Item] = []
    now = datetime.now(timezone.utc)
    ok = 0
    for src in cfg.sources:
        try:
            got = fetch_source(src, cfg.max_items_per_source)
        except Exception as e:  # 单个来源失败不影响整体
            log.warning("抓取 %s 失败：%s", src.name, e)
            continue
        ok += 1
        lb = src.lookback_hours or cfg.lookback_hours
        cutoff = now - timedelta(hours=lb)
        for i in got:
            i.lookback = lb
        fresh = [i for i in got if i.published is None or i.published >= cutoff]
        log.info("抓取 %-20s %2d 条，时间窗内 %2d 条", src.name, len(got), len(fresh))
        items += fresh
    log.info("来源成功 %d/%d", ok, len(cfg.sources))
    return items


def recency(it: Item) -> float:
    if not it.published:
        return 0.8
    hours = (datetime.now(timezone.utc) - it.published).total_seconds() / 3600
    # 按来源自己的时间窗衰减：时间窗末尾降到约 0.37。arXiv 窗口 96 小时，论文不会因为晚发两天就被压到底
    return math.exp(-max(hours, 0) / max(it.lookback, 1))


def coarse_select(items: list[Item], n: int) -> list[Item]:
    """粗排：各来源轮流取（来源内按权重×时效排序），保证每个来源都有机会进入模型精排，
    避免 HN 这类更新快的来源挤掉 arXiv 论文。"""
    by_src: dict[str, list[Item]] = {}
    for it in sorted(items, key=lambda i: i.weight * recency(i), reverse=True):
        by_src.setdefault(it.source, []).append(it)
    queues = sorted(by_src.values(), key=lambda q: q[0].weight, reverse=True)
    out: list[Item] = []
    while len(out) < n and any(queues):
        for q in queues:
            if q and len(out) < n:
                out.append(q.pop(0))
    return out


THIN = 200  # 原文少于这么多字符时，提醒模型不要脑补


def summarize(items: list[Item], llm: LLM, cfg: Config, item_system: str = P.ITEM_SYSTEM) -> None:
    interests = "、".join(cfg.interests)
    sys = item_system.format(lang=cfg.language, interests=interests)
    for n, it in enumerate(items, 1):
        try:
            content = it.content[:1500]
            if it.fetched:
                body = it.content[:cfg.fulltext_chars].replace("<<<", "").replace(">>>", "")
                content = P.FETCHED_BODY.format(body=body)
            elif len(content) < THIN:
                content += P.THIN_NOTE
            user = P.ITEM_USER.format(source=it.source, title=it.title, content=content)
            try:
                out = parse_json(llm.chat(sys, user, json_mode=True))
            except (ValueError, KeyError):
                # 偶发：模型陷入重复输出被 token 上限截断，JSON 不完整。重试一次即可
                log.info("JSON 不完整，重试：%s", it.title[:40])
                out = parse_json(llm.chat(sys, user + "\n（请只输出一行简短 JSON。）", json_mode=True))
            it.summary = str(out.get("summary", "")).strip()
            it.relevance = float(out.get("relevance", 0))
        except Exception as e:
            log.warning("摘要失败 %s：%s", it.title[:40], e)
            it.summary, it.relevance = it.content[:120], 1.0
        it.score = it.relevance * it.weight * recency(it)
        log.info("[%d/%d] rel=%.0f %s", n, len(items), it.relevance, it.title[:50])


def render(news: list[Item], papers: list[Item], overview: str, date: str, checked: str = "") -> str:
    lines = [f"# 每日资讯简报 · {date}", ""] + ([f"*{checked}*", ""] if checked else [])
    lines += ["## 今日要点与趋势", "", overview.strip(), ""]
    r = 0
    for title, group in (("精选资讯", news), ("论文精选", papers)):
        if not group:
            continue
        lines += [f"## {title}", ""]
        for it in group:
            r += 1
            when = it.published.strftime("%m-%d %H:%M") if it.published else "时间未知"
            lines += [f"### {r}. [{it.title}]({it.url})",
                      f"*{it.source} · {when} · 相关度 {it.relevance:.0f}/5{' · 核对存疑' if it.check == 'doubt' else ''}*",
                      "", it.summary, ""]
            if it.check == "doubt":
                lines += [f"核对存疑：{it.check_note}", ""]
    lines += ["---", "反馈：`rsi-news feedback --rating 1-5 [--item 序号] [--comment 文字]`"]
    return "\n".join(lines)


def run(cfg: Config, llm: LLM) -> Path:
    preflight(llm)
    store = Store(cfg.db_path)
    raw = collect(cfg)
    seen_urls, seen_titles = store.seen()
    fresh = dedup(raw, seen_urls, seen_titles, cfg.dedup_title_threshold)
    log.info("抓到 %d 条，去重后 %d 条", len(raw), len(fresh))

    batch = coarse_select(fresh, cfg.max_items_to_summarize)
    if cfg.fetch_fulltext:
        enrich(batch, cfg.fulltext_chars, THIN)
    prompt_ver, item_system = load_active(cfg.db_path)
    log.info("摘要提示词版本 %s", prompt_ver)
    summarize(batch, llm, cfg, item_system)
    for it in batch:
        store.save_item(it)
    store.commit()

    ranked = sorted(batch, key=lambda i: i.score, reverse=True)
    news = [i for i in ranked if i.kind != "paper"][:cfg.top_k_in_brief]
    papers = [i for i in ranked if i.kind == "paper"][:cfg.top_k_papers]
    top = news + papers   # 序号与简报中一致，feedback --item 用
    date = datetime.now().strftime("%Y-%m-%d")
    checks, record = Result(), None
    if cfg.fact_check and top:
        record = recorder(cfg.db_path.parent / "factcheck" / f"{date}.jsonl",
                          at=datetime.now().isoformat(timespec="seconds"), model=llm.name)
        checks = check_items(top, llm, cfg.fulltext_chars, THIN, record)
    # 硬矛盾和漏掉的标题数字留给 improve 参考；“原文没提”一类模型爱挑措辞，不拿去改提示词
    signals = [(name, i.text) for name, i in checks.issues if i.hard or i.kind == "遗漏"]
    digest = digest_of(top)
    overview = llm.chat(P.OVERVIEW_SYSTEM.format(lang=cfg.language, interests="、".join(cfg.interests)),
                        digest or "（今天没有新资讯）") if top else "- 今天没有新的资讯。"
    if record:
        overview, res = check_overview(overview, top, llm, record)
        checks.add(res)

    cfg.brief_dir.mkdir(parents=True, exist_ok=True)
    path = cfg.brief_dir / f"{date}.md"
    if path.exists():
        path = cfg.brief_dir / f"{date}-{datetime.now():%H%M%S}.md"
    text = render(news, papers, overview, date, checks.line() if checks.checked or checks.failed else "")
    path.write_text(text, encoding="utf-8")

    snapshot = {"interests": cfg.interests, "top_k": cfg.top_k_in_brief, "fact_check": cfg.fact_check,
                "sources": [asdict(s) for s in cfg.sources]}
    bid = store.save_brief(path, top, llm.name, prompt_ver, snapshot)
    log.info("简报 #%d 已写入 %s", bid, path)

    if checks.checked or checks.failed:
        log.info(checks.line())
        Evaluator(store).record_checks(bid, checks, signals, llm.name)
    if cfg.self_critique and top:
        Evaluator(store).self_critique(bid, text, llm, cfg)
    notify(cfg, path, len(news), len(papers))
    return path


def notify(cfg: Config, path: Path, n_news: int, n_papers: int) -> None:
    """macOS 上生成后弹通知；open_brief = true 时顺便用默认程序打开简报。"""
    if sys.platform != "darwin" or not (cfg.notify or cfg.open_brief):
        return
    try:
        if cfg.notify:
            msg = f"资讯 {n_news} 条，论文 {n_papers} 篇：{path.name}"
            subprocess.run(["osascript", "-e",
                            f'display notification "{msg}" with title "RSI 每日简报已生成" sound name "Glass"'],
                           timeout=10, check=False)
        if cfg.open_brief:
            subprocess.run(["open", str(path)], timeout=10, check=False)
    except Exception as e:
        log.warning("通知失败：%s", e)
