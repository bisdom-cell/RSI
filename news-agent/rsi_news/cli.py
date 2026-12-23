"""命令行入口：run / feedback / stats / improve / approve / rollback / export / web。"""
from __future__ import annotations

import argparse
import json
import logging
from pathlib import Path

from .config import load_config
from .evaluate import Evaluator
from .llm import LLMUnavailable, make_llm
from .pipeline import run
from .store import Store


def check_fulltext(cfg, urls: list[str]) -> int:
    from collections import Counter
    from .fulltext import enrich
    from .models import Item
    from .pipeline import THIN, coarse_select, collect
    logging.getLogger("rsi_news").setLevel(logging.WARNING)
    items = [Item("手动", u, u, None) for u in urls] or coarse_select(collect(cfg), cfg.max_items_to_summarize)
    thin = [i for i in items if len(i.content) < THIN]
    result = enrich(thin, cfg.fulltext_chars, THIN)
    for i in thin:
        why = result[i.url]
        print(f"{'失败' if why else '成功'}  {i.source}  {i.title[:50]}\n      "
              + (why[:100] if why else f"{len(i.content)} 字：{i.content[:80]}"))
    total, good = Counter(i.source for i in thin), Counter(i.source for i in thin if i.fetched)
    print(f"\n共 {len(items)} 条，缺正文 {len(thin)} 条，补到 {sum(good.values())} 条")
    for s, n in total.most_common():
        print(f"  {s}：{good[s]}/{n}")
    return 0


def check_facts(cfg, brief: int | None, runs: int = 1) -> int:
    """把已生成的简报重新对照原文核对。只显示结果并写核对记录，不改简报和数据库。"""
    import re
    import time
    from collections import Counter
    from dataclasses import replace
    from datetime import datetime
    from .factcheck import check_items, check_overview, recorder
    from .llm import preflight
    from .models import Item
    from .pipeline import THIN
    logging.getLogger("rsi_news").setLevel(logging.ERROR)
    if not cfg.db_path.exists():
        print("库里还没有简报，先运行一次 run。")
        return 1
    store = Store(cfg.db_path)
    bid = brief or store.latest_brief_id()
    row = store.db.execute("SELECT path FROM briefs WHERE id=?", (bid,)).fetchone()
    if row is None:
        print("没有这份简报。")
        return 1
    items = [Item(r["source"], r["title"], r["url"], None, r["content"] or "", summary=r["summary"] or "")
             for r in store.db.execute("""SELECT i.* FROM brief_items b JOIN items i ON i.id=b.item_id
                                          WHERE b.brief_id=? ORDER BY b.rank""", (bid,))]
    llm = make_llm(cfg.llm)
    try:
        preflight(llm)
    except LLMUnavailable as e:
        print(f"[提示] {e}")
        return 2
    path = cfg.brief_dir / Path(row["path"]).name     # 只取文件名：目录搬过家也能找到
    out = cfg.db_path.parent / "factcheck" / f"check-facts-{datetime.now():%Y%m%d-%H%M%S}.jsonl"
    print(f"核对简报 #{bid}（{path.name}）。只显示结果、写核对记录，不改简报和数据库。")
    start, hits = time.time(), Counter()
    if hasattr(llm, "describe"):
        recorder(out, brief=bid)({"kind": "backend", "model": llm.name, **llm.describe()})

    def show(label: str, res) -> None:
        state = "没核对成" if res.failed else "改写" if res.fixed else "存疑" if res.doubted else "通过"
        print(f"{state}  {label}", flush=True)
        for _, i in res.issues:
            tag = "" if i.hard else "（复核时没有再判出，只记录）" if i.kind == "未复现" else "（只记录）"
            print(f"      {tag}{i.text}" + (f"（原文：{i.quote}）" if i.quote else ""))

    for run in range(1, runs + 1):
        print(f"\n第 {run} 遍，共 {runs} 遍：" if runs > 1 else "")
        record, batch = recorder(out, brief=bid, run=run), [replace(it) for it in items]
        for n, it in enumerate(batch, 1):
            res = check_items([it], llm, cfg.fulltext_chars, THIN, record)
            hits[n] += bool(res.doubted)
            show(f"{n}. {it.title[:60]}", res)
    if runs > 1:
        print("\n各条被判存疑的遍数：" + ("，".join(f"第 {n} 条 {k}/{runs}" for n, k in sorted(hits.items()) if k) or "没有"))
    if path.is_file():
        body = path.read_text(encoding="utf-8").partition("## 今日要点与趋势")[2].partition("\n## ")[0]
        print("\n总览（对照的是简报里的摘要）：")
        for line in filter(None, map(str.strip, body.splitlines())):
            line = re.sub(r"（核对存疑：.*）$", "", line)      # 生成简报时加在句末的标注不是总览本身，不拿去再核对
            new, res = check_overview(line, items, llm, recorder(out, brief=bid, run=1))
            if res.checked or res.failed:
                show(line[:60], res)
                if res.fixed:
                    print(f"      改写为：{new}")
    secs = int(time.time() - start)
    print(f"\n用时 {secs // 60} 分 {secs % 60} 秒。核对记录：{out}")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="rsi-news", description="RSI 数字人 · 资讯收集智能体")
    ap.add_argument("-c", "--config", default="config.toml")
    sub = ap.add_subparsers(dest="cmd", required=True)

    r = sub.add_parser("run", help="抓取并生成今日简报")
    r.add_argument("--fake-llm", action="store_true", help="不调用模型，离线跑通流程")

    ck = sub.add_parser("check-fulltext", help="试抓缺正文的条目并显示结果，不调模型、不写数据库")
    ck.add_argument("url", nargs="*", help="只试这几个链接；不填则从各来源里找缺正文的条目")

    cf = sub.add_parser("check-facts", help="把已生成的简报重新对照原文核对，只显示结果，不改简报")
    cf.add_argument("--brief", type=int, help="简报编号，默认最新")
    cf.add_argument("--runs", type=int, default=1, help="重复核对几遍，用来看判断稳不稳定")

    f = sub.add_parser("feedback", help="给简报或某一条打分（1-5）")
    f.add_argument("--rating", type=int, required=True, choices=range(1, 6))
    f.add_argument("--brief", type=int, help="简报编号，默认最新")
    f.add_argument("--item", type=int, help="简报中的序号；不填表示评价整份简报")
    f.add_argument("--comment", default="")

    sub.add_parser("stats", help="查看反馈统计与改进建议")
    im = sub.add_parser("improve", help="根据自评与反馈生成候选提示词，并做新旧 A/B 评估（不会自动生效）")
    im.add_argument("--n", type=int, default=16, help="评估用的条目数")
    im.add_argument("--fake-llm", action="store_true")
    sub.add_parser("approve", help="批准最新的候选提示词")
    sub.add_parser("rollback", help="回退到上一个提示词版本")
    e = sub.add_parser("export", help="导出反馈信号为 JSONL")
    e.add_argument("--out", default="data/signals.jsonl")

    w = sub.add_parser("web", help="本机网页：看简报、打分、审批提示词提案（只监听 127.0.0.1）")
    w.add_argument("--port", type=int, default=8787)

    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
    cfg = load_config(a.config)

    if a.cmd == "run":
        if a.fake_llm:  # 模拟运行用独立的库和目录，不污染正式的去重历史和反馈数据
            cfg.llm["backend"] = "fake"
            cfg.db_path = cfg.db_path.with_name(cfg.db_path.stem + ".fake.db")
            cfg.brief_dir = cfg.brief_dir / "fake"
        try:
            path = run(cfg, make_llm(cfg.llm))
        except LLMUnavailable as e:
            print(f"\n[错误] {e}")
            return 2
        print(f"\n简报：{path}")
        return 0

    if a.cmd == "check-fulltext":
        return check_fulltext(cfg, a.url)

    if a.cmd == "check-facts":
        return check_facts(cfg, a.brief, max(1, a.runs))

    if a.cmd == "web":
        from .web import serve
        return serve(cfg, a.port)

    if a.cmd in ("approve", "rollback"):
        from . import improve
        try:
            ver = improve.approve(cfg) if a.cmd == "approve" else improve.rollback(cfg)
        except ValueError as e:
            print(f"[提示] {e}")
            return 1
        print(f"当前摘要提示词版本：{ver}")
        return 0

    ev = Evaluator(Store(cfg.db_path))
    if a.cmd == "improve":
        from . import improve
        from .llm import preflight
        if a.fake_llm:
            cfg.llm["backend"] = "fake"
        llm = make_llm(cfg.llm)
        try:
            preflight(llm)
            report = improve.propose(ev.store, llm, cfg, a.n)
        except (ValueError, LLMUnavailable) as e:
            print(f"[提示] {e}")
            return 1
        print(report.read_text(encoding="utf-8").split("## 改动说明")[0])
        print(f"完整报告：{report}")
        return 0
    if a.cmd == "feedback":
        fid = ev.record_feedback(a.rating, a.brief, a.item, a.comment)
        print(f"已记录反馈 #{fid}")
    elif a.cmd == "stats":
        print(json.dumps(ev.stats(), ensure_ascii=False, indent=2))
        print("\n建议：")
        for s in ev.suggest():
            print(" -", s)
    elif a.cmd == "export":
        n = ev.export_signals(Path(a.out))
        print(f"导出 {n} 条到 {a.out}")
    return 0
