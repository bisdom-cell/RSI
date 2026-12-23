"""自我评估接口：为后续"递归自我改进"积累信号。

三类信号：
1. 人类反馈   record_feedback()  —— 整份简报或单条的 1-5 分与评语
2. 模型自评   self_critique()     —— 本地模型当评审，打多维分
3. 导出与建议 export_signals() / suggest()  —— 给下一阶段的优化器（调来源权重、改提示词、
   甚至微调）提供 JSONL 数据和简单的启发式建议
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from . import prompts as P
from .llm import parse_json
from .store import Store, now


class Evaluator:
    def __init__(self, store: Store):
        self.store = store
        self.db = store.db

    def record_feedback(self, rating: int, brief_id: int | None = None,
                        rank: int | None = None, comment: str = "") -> int:
        bid = brief_id or self.store.latest_brief_id()
        if bid is None:
            raise ValueError("还没有任何简报")
        item_id = None
        if rank is not None:
            item_id = self.store.item_id_at(bid, rank)
            if item_id is None:
                raise ValueError(f"简报 #{bid} 中没有第 {rank} 条")
        cur = self.db.execute(
            "INSERT INTO feedback(brief_id,item_id,rating,comment,created_at) VALUES(?,?,?,?,?)",
            (bid, item_id, rating, comment, now()))
        self.db.commit()
        return cur.lastrowid

    def set_feedback(self, rating: int, brief_id: int, rank: int | None = None,
                     comment: str = "") -> int:
        """网页打分用：同一条再次打分时改掉上一次，而不是多记一条，免得改分把平均分带偏。"""
        item_id = self.store.item_id_at(brief_id, rank) if rank is not None else None
        r = self.db.execute("SELECT max(id) FROM feedback WHERE brief_id=? AND item_id IS ?",
                            (brief_id, item_id)).fetchone()
        if r[0] is None or (rank is not None and item_id is None):
            return self.record_feedback(rating, brief_id, rank, comment)
        self.db.execute("UPDATE feedback SET rating=?, comment=?, created_at=? WHERE id=?",
                        (rating, comment, now(), r[0]))
        self.db.commit()
        return r[0]

    def self_critique(self, brief_id: int, brief_text: str, llm, cfg) -> dict:
        sys = P.CRITIQUE_SYSTEM.format(interests="、".join(cfg.interests))
        try:
            scores = parse_json(llm.chat(sys, brief_text[:8000], json_mode=True))
        except Exception as e:
            scores = {"error": str(e)}
        notes = str(scores.pop("notes", "")) if isinstance(scores, dict) else ""
        self.db.execute(
            "INSERT INTO self_evals(brief_id,evaluator,scores_json,notes,created_at) VALUES(?,?,?,?,?)",
            (brief_id, f"llm:{llm.name}", json.dumps(scores, ensure_ascii=False), notes, now()))
        self.db.commit()
        return scores

    def record_checks(self, brief_id: int, res, model: str) -> None:
        """事实核对的结果也记进自评表。问题清单写在 notes 里，improve 改写摘要提示词时会读到。"""
        scores = {"checked": res.checked, "fixed": len(res.fixed),
                  "withdrawn": len(res.withdrawn), "failed": len(res.failed)}
        self.db.execute(
            "INSERT INTO self_evals(brief_id,evaluator,scores_json,notes,created_at) VALUES(?,?,?,?,?)",
            (brief_id, f"factcheck:{model}", json.dumps(scores, ensure_ascii=False),
             # 不带原文引句（外部内容），并限制长度，避免把 improve 的提示词撑爆
             "\n".join(re.sub(r"（原文：.*?）(?=；|$)", "", s) for s in res.issues)[:400], now()))
        self.db.commit()

    def stats(self) -> dict:
        q = self.db.execute
        return {
            "briefs": q("SELECT count(*) FROM briefs").fetchone()[0],
            "feedback": q("SELECT count(*) FROM feedback").fetchone()[0],
            "avg_brief_rating": q("SELECT round(avg(rating),2) FROM feedback WHERE item_id IS NULL").fetchone()[0],
            "by_source": [dict(r) for r in q(
                """SELECT i.source, count(*) n, round(avg(f.rating),2) avg_rating
                   FROM feedback f JOIN items i ON i.id=f.item_id GROUP BY i.source ORDER BY avg_rating DESC""")],
            "by_prompt_version": [dict(r) for r in q(
                """SELECT b.prompt_version, count(*) n, round(avg(f.rating),2) avg_rating
                   FROM feedback f JOIN briefs b ON b.id=f.brief_id
                   WHERE f.item_id IS NULL GROUP BY b.prompt_version""")],
        }

    def suggest(self, min_n: int = 3) -> list[str]:
        """最朴素的改进建议：按单条反馈调整来源权重。后续可替换为真正的优化器。"""
        out = []
        for r in self.stats()["by_source"]:
            if r["n"] < min_n:
                continue
            if r["avg_rating"] >= 4:
                out.append(f"来源「{r['source']}」评分 {r['avg_rating']}（{r['n']} 条），建议 weight 上调 20%")
            elif r["avg_rating"] <= 2:
                out.append(f"来源「{r['source']}」评分 {r['avg_rating']}（{r['n']} 条），建议 weight 下调或移除")
        return out or ["反馈数据还不够，先多打几次分。"]

    def export_signals(self, path: Path) -> int:
        """导出 (条目, 模型摘要, 模型相关度, 人类评分) JSONL，供提示词优化/偏好学习使用。"""
        rows = self.db.execute(
            """SELECT b.id brief_id, b.model, b.prompt_version, i.source, i.title, i.content,
                      i.summary, i.relevance, f.rating, f.comment
               FROM feedback f JOIN briefs b ON b.id=f.brief_id
               LEFT JOIN items i ON i.id=f.item_id ORDER BY f.id""").fetchall()
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", encoding="utf-8") as fp:
            for r in rows:
                fp.write(json.dumps(dict(r), ensure_ascii=False) + "\n")
        return len(rows)
