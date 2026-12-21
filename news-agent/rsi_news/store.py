"""SQLite 存储：条目、简报、反馈、自评。也是后续"自我改进"的数据底座。"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .models import Item

SCHEMA = """
CREATE TABLE IF NOT EXISTS items (
  id INTEGER PRIMARY KEY,
  key TEXT UNIQUE NOT NULL,          -- 规范化 URL
  url TEXT NOT NULL,
  source TEXT NOT NULL,
  title TEXT NOT NULL,
  published TEXT,
  content TEXT,
  summary TEXT,
  relevance REAL,
  score REAL,
  fetched_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS briefs (
  id INTEGER PRIMARY KEY,
  created_at TEXT NOT NULL,
  path TEXT NOT NULL,
  model TEXT,
  prompt_version TEXT,
  config_json TEXT                   -- 生成时的关键参数快照，便于做 A/B 与回溯
);
CREATE TABLE IF NOT EXISTS brief_items (
  brief_id INTEGER NOT NULL REFERENCES briefs(id),
  item_id INTEGER NOT NULL REFERENCES items(id),
  rank INTEGER NOT NULL,             -- 简报中的序号（从 1 开始）
  PRIMARY KEY (brief_id, item_id)
);
CREATE TABLE IF NOT EXISTS feedback (
  id INTEGER PRIMARY KEY,
  brief_id INTEGER NOT NULL REFERENCES briefs(id),
  item_id INTEGER REFERENCES items(id),   -- NULL 表示对整份简报的评价
  rating INTEGER NOT NULL CHECK (rating BETWEEN 1 AND 5),
  comment TEXT,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS self_evals (
  id INTEGER PRIMARY KEY,
  brief_id INTEGER NOT NULL REFERENCES briefs(id),
  evaluator TEXT NOT NULL,           -- 例如 llm:qwen3:8b
  scores_json TEXT NOT NULL,
  notes TEXT,
  created_at TEXT NOT NULL
);
"""


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Store:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)

    # ---- 条目 ----
    def seen(self, days: int = 14) -> tuple[set[str], list[str]]:
        since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
        rows = self.db.execute("SELECT key, title FROM items WHERE fetched_at >= ?", (since,)).fetchall()
        return {r["key"] for r in rows}, [r["title"] for r in rows]

    def save_item(self, it: Item) -> int:
        self.db.execute(
            """INSERT INTO items(key,url,source,title,published,content,summary,relevance,score,fetched_at)
               VALUES(?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(key) DO UPDATE SET summary=excluded.summary,
                 relevance=excluded.relevance, score=excluded.score""",
            (it.key, it.url, it.source, it.title,
             it.published.isoformat() if it.published else None,
             it.content[:4000], it.summary, it.relevance, it.score, now()))
        it.id = self.db.execute("SELECT id FROM items WHERE key=?", (it.key,)).fetchone()[0]
        return it.id

    # ---- 简报 ----
    def save_brief(self, path: Path, items: list[Item], model: str,
                   prompt_version: str, cfg: dict) -> int:
        cur = self.db.execute(
            "INSERT INTO briefs(created_at,path,model,prompt_version,config_json) VALUES(?,?,?,?,?)",
            (now(), str(path), model, prompt_version, json.dumps(cfg, ensure_ascii=False)))
        bid = cur.lastrowid
        self.db.executemany("INSERT INTO brief_items VALUES(?,?,?)",
                            [(bid, it.id, r) for r, it in enumerate(items, 1)])
        self.db.commit()
        return bid

    def latest_brief_id(self) -> int | None:
        r = self.db.execute("SELECT max(id) FROM briefs").fetchone()
        return r[0]

    def item_id_at(self, brief_id: int, rank: int) -> int | None:
        r = self.db.execute("SELECT item_id FROM brief_items WHERE brief_id=? AND rank=?",
                            (brief_id, rank)).fetchone()
        return r[0] if r else None

    def commit(self) -> None:
        self.db.commit()
