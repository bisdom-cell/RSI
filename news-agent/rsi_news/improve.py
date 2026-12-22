"""RSI 第一个闭环：提示词自我改进。

流程（遵循"固定内核 + 可演化外壳"）：
  1. 收集信号：近期模型自评的改进建议 + 你给的低分反馈评语
  2. 提案：让模型改写"单条摘要提示词"（可演化外壳）
  3. 评估：在近期真实条目上，新旧提示词各摘要一遍，由固定评审（内核，不允许被改）
     逐条打"忠实度"分，比较均分和 JSON 成功率
  4. 审批：只生成提案和报告，必须你运行 approve 才生效；rollback 可随时回退

可演化的只有 data/prompts/active.json 里的 item_system；评审提示词写死在本文件。
"""
from __future__ import annotations

import json
import random
import string
from datetime import datetime
from pathlib import Path

from . import prompts as P
from .llm import parse_json
from .store import Store

# ---- 固定内核：评审提示词，不参与自我改进 ----
JUDGE_SYSTEM = """TASK:judge
你是严格的事实核查员。给你一条资讯的原文（标题+内容）和一段摘要。
只看摘要是否忠于原文，输出严格 JSON：
{"faithful": <1-5 整数，5=完全忠实，1=有明显编造或张冠李戴>, "issue": "<若有问题，一句话指出>"}
判分要点：摘要里出现原文没有的主体、数字、结论即为编造；原文只有标题时，摘要若写成确定事实要扣分。"""

IMPROVE_SYSTEM = """TASK:improve
你在优化一个本地资讯助理的"单条摘要提示词"。根据下面的问题反馈改写它，目标是减少编造、提高忠实度，
同时保持摘要简洁。硬性要求：
- 保留占位符 {lang} 和 {interests}（各至少出现一次），不要新增其他花括号占位符；
- 输出 JSON 格式说明中的花括号必须写成双花括号 {{ }}；
- 仍要求模型输出 {{"summary": ..., "relevance": 0-5 整数}}。
输出严格 JSON：{"prompt": "<新提示词全文>", "rationale": "<改了什么、为什么，2-3 句>"}"""

FIELDS = {"lang", "interests"}


def prompt_dir(store_path: Path) -> Path:
    d = store_path.parent / "prompts"
    d.mkdir(parents=True, exist_ok=True)
    return d


def load_active(store_path: Path) -> tuple[str, str]:
    """返回 (版本号, 单条摘要提示词)。没有批准过的改进时用代码里的默认版本。"""
    f = prompt_dir(store_path) / "active.json"
    if f.exists():
        d = json.loads(f.read_text(encoding="utf-8"))
        return d["version"], d["item_system"]
    return P.PROMPT_VERSION, P.ITEM_SYSTEM


def validate(prompt: str) -> str:
    names = {n for _, n, _, _ in string.Formatter().parse(prompt) if n}
    if names - FIELDS or not FIELDS <= names:
        raise ValueError(f"占位符不合法：{sorted(names)}，必须且只能有 {sorted(FIELDS)}")
    prompt.format(lang="中文", interests="x")  # 能正常渲染
    if not prompt.startswith("TASK:item"):
        prompt = "TASK:item\n" + prompt
    return prompt


def collect_signals(store: Store, days: int = 14) -> list[str]:
    q = store.db.execute
    notes = [r[0] for r in q("SELECT notes FROM self_evals WHERE notes != '' ORDER BY id DESC LIMIT 10")]
    fb = [f"（{r[0]} 分）{r[1]}" for r in q(
        "SELECT rating, comment FROM feedback WHERE comment != '' AND rating <= 3 ORDER BY id DESC LIMIT 10")]
    return notes + fb


def sample_items(store: Store, n: int, seed: int = 0) -> list[dict]:
    rows = [dict(r) for r in store.db.execute(
        "SELECT source, title, content FROM items ORDER BY id DESC LIMIT 200")]
    random.Random(seed).shuffle(rows)
    # 一半"只有标题"的薄内容（最容易编造），一半正常内容
    thin = [r for r in rows if len(r["content"] or "") < 200]
    rich = [r for r in rows if len(r["content"] or "") >= 200]
    k = n // 2
    return (thin[:k] + rich[:n - k] + thin[k:] + rich[n - k:])[:n]


def score_prompt(llm, item_system: str, items: list[dict], cfg) -> dict:
    sys = item_system.format(lang=cfg.language, interests="、".join(cfg.interests))
    scores, ok, issues = [], 0, []
    for it in items:
        content = (it["content"] or "")[:1500]
        if len(content) < 200:
            content += P.THIN_NOTE
        try:
            out = parse_json(llm.chat(sys, P.ITEM_USER.format(
                source=it["source"], title=it["title"], content=content), json_mode=True))
            summary = str(out["summary"])
            int(out["relevance"])
            ok += 1
        except Exception:
            scores.append(1)
            continue
        try:
            j = parse_json(llm.chat(JUDGE_SYSTEM, f"标题：{it['title']}\n内容：{it['content'] or '（无，仅标题）'}\n\n摘要：{summary}",
                                    json_mode=True))
            s = max(1, min(5, int(j["faithful"])))
        except Exception:
            s = 3
        scores.append(s)
        if s <= 2:
            issues.append(f"{it['title'][:40]} → {summary[:60]}（{j.get('issue', '')}）")
    return {"faithful": round(sum(scores) / max(len(scores), 1), 2),
            "json_ok": f"{ok}/{len(items)}", "issues": issues[:5]}


def propose(store: Store, llm, cfg, n_eval: int = 16) -> Path:
    signals = collect_signals(store)
    if not signals:
        raise ValueError("还没有可用的改进信号（模型自评建议或 ≤3 分且带评语的反馈）")
    cur_ver, cur = load_active(cfg.db_path)
    out = parse_json(llm.chat(IMPROVE_SYSTEM, f"当前提示词：\n{cur}\n\n问题反馈：\n- " + "\n- ".join(signals),
                              json_mode=False))
    cand = validate(str(out["prompt"]))
    items = sample_items(store, n_eval)
    if len(items) < 3:
        raise ValueError("库里的条目太少，先多跑几天再改进")
    base = score_prompt(llm, cur, items, cfg)
    new = score_prompt(llm, cand, items, cfg)

    new_ver = f"{cur_ver}.{datetime.now():%m%d%H%M}"
    d = prompt_dir(cfg.db_path)
    cand_file = d / "candidate.json"
    cand_file.write_text(json.dumps({
        "version": new_ver, "parent": cur_ver, "item_system": cand,
        "rationale": out.get("rationale", ""), "signals": signals,
        "eval": {"n": len(items), "baseline": base, "candidate": new},
        "created_at": datetime.now().isoformat(timespec="seconds"),
    }, ensure_ascii=False, indent=2), encoding="utf-8")

    better = new["faithful"] > base["faithful"]
    report = d / f"proposal-{new_ver}.md"
    report.write_text("\n".join([
        f"# 提示词改进提案 {new_ver}（基于 {cur_ver}）", "",
        f"**结论：{'候选更好，建议批准' if better else '候选没有更好，建议不批准'}**", "",
        f"| | 忠实度均分 (1-5) | JSON 成功 |", "|---|---|---|",
        f"| 当前 {cur_ver} | {base['faithful']} | {base['json_ok']} |",
        f"| 候选 {new_ver} | {new['faithful']} | {new['json_ok']} |", "",
        f"评估样本：近期 {len(items)} 条（约一半只有标题）。评审是固定提示词，但与被评模型是同一个本地模型，结果有自评偏差，仅供参考。", "",
        "## 改动说明", "", str(out.get("rationale", "")), "",
        "## 依据的问题信号", "", *[f"- {s}" for s in signals], "",
        "## 候选的低分样例", "", *([f"- {s}" for s in new["issues"]] or ["- 无"]), "",
        "## 候选提示词全文", "", "```", cand, "```", "",
        "批准：`python3 -m rsi_news approve`　放弃：什么都不做　回退：`python3 -m rsi_news rollback`",
    ]), encoding="utf-8")
    return report


def approve(cfg, expect: str | None = None) -> str:
    """expect：调用方看到的候选版本号；与当前候选不一致就拒绝，避免批准了没看过的内容。"""
    d = prompt_dir(cfg.db_path)
    cand = d / "candidate.json"
    if not cand.exists():
        raise ValueError("没有待批准的提案，先运行 improve")
    data = json.loads(cand.read_text(encoding="utf-8"))
    if expect is not None and data["version"] != expect:
        raise ValueError(f"候选已变成 {data['version']}，请重新看过再批准")
    hist = d / "history"
    hist.mkdir(exist_ok=True)
    active = d / "active.json"
    if active.exists():
        old = json.loads(active.read_text(encoding="utf-8"))
        (hist / f"{old['version']}.json").write_text(active.read_text(encoding="utf-8"), encoding="utf-8")
    active.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    cand.rename(hist / f"{data['version']}.approved.json")
    return data["version"]


def _parent_file(d: Path, cur: dict) -> Path:
    return d / "history" / f"{cur.get('parent')}.json"


def rollback_target(cfg) -> str | None:
    """回退后会生效的版本；已经是默认版本时返回 None。"""
    d = prompt_dir(cfg.db_path)
    active = d / "active.json"
    if not active.exists():
        return None
    cur = json.loads(active.read_text(encoding="utf-8"))
    return cur["parent"] if _parent_file(d, cur).exists() else P.PROMPT_VERSION + "（默认版本）"


def rollback(cfg, expect: str | None = None) -> str:
    """expect：调用方看到的当前版本号；不一致就拒绝，避免重复点击连退两版。"""
    d = prompt_dir(cfg.db_path)
    active = d / "active.json"
    if expect is not None and load_active(cfg.db_path)[0] != expect:
        raise ValueError("当前版本已经变了，请刷新后再操作")
    if not active.exists():
        return P.PROMPT_VERSION + "（已经是默认版本）"
    cur = json.loads(active.read_text(encoding="utf-8"))
    parent = _parent_file(d, cur)
    (d / "history" / f"{cur['version']}.rolledback.json").write_text(active.read_text(encoding="utf-8"), encoding="utf-8")
    if parent.exists():
        active.write_text(parent.read_text(encoding="utf-8"), encoding="utf-8")
        return cur["parent"]
    active.rename(d / "history" / f"{cur['version']}.retired.json")
    return P.PROMPT_VERSION + "（默认版本）"
