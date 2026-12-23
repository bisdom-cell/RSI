"""读取 TOML 配置，带默认值。"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.9 / 3.10
    from . import minitoml as tomllib


@dataclass
class SourceCfg:
    name: str
    type: str  # rss | arxiv
    url: str = ""
    query: str = ""
    weight: float = 1.0
    enabled: bool = True
    lookback_hours: int | None = None   # 覆盖全局时间窗，例如 arXiv 周末不更新
    note: str = ""


@dataclass
class Config:
    llm: dict[str, Any] = field(default_factory=dict)
    interests: list[str] = field(default_factory=list)
    language: str = "中文"
    lookback_hours: int = 72
    max_items_per_source: int = 30
    max_items_to_summarize: int = 25
    top_k_in_brief: int = 12
    top_k_papers: int = 5
    dedup_title_threshold: float = 0.85
    fetch_fulltext: bool = True         # 缺正文的条目抓链接页面补正文
    fulltext_chars: int = 3000          # 补来的正文最多交给模型多少字符
    fact_check: bool = True             # 摘要逐条对照原文核对，有硬矛盾的标“核对存疑”
    self_critique: bool = True
    notify: bool = True
    open_brief: bool = False
    db_path: Path = Path("data/rsi_news.db")
    brief_dir: Path = Path("briefs")
    sources: list[SourceCfg] = field(default_factory=list)


def load_config(path: str | Path) -> Config:
    path = Path(path)
    raw = tomllib.loads(path.read_text(encoding="utf-8"))
    base = path.parent.resolve()
    pipe = raw.get("pipeline", {})
    prof = raw.get("profile", {})
    stor = raw.get("storage", {})
    llm = {"backend": "ollama", "base_url": "http://localhost:11434",
           "model": "qwen3.5:9b", "temperature": 0.2, "timeout": 180}
    llm.update(raw.get("llm", {}))
    return Config(
        llm=llm,
        interests=list(prof.get("interests", [])),
        language=prof.get("language", "中文"),
        lookback_hours=int(pipe.get("lookback_hours", 72)),
        max_items_per_source=int(pipe.get("max_items_per_source", 30)),
        max_items_to_summarize=int(pipe.get("max_items_to_summarize", 25)),
        top_k_in_brief=int(pipe.get("top_k_in_brief", 12)),
        top_k_papers=int(pipe.get("top_k_papers", 5)),
        dedup_title_threshold=float(pipe.get("dedup_title_threshold", 0.85)),
        fetch_fulltext=bool(pipe.get("fetch_fulltext", True)),
        fulltext_chars=int(pipe.get("fulltext_chars", 3000)),
        fact_check=bool(pipe.get("fact_check", True)),
        self_critique=bool(pipe.get("self_critique", True)),
        notify=bool(pipe.get("notify", True)),
        open_brief=bool(pipe.get("open_brief", False)),
        db_path=base / stor.get("db_path", "data/rsi_news.db"),
        brief_dir=base / stor.get("brief_dir", "briefs"),
        sources=[SourceCfg(**s) for s in raw.get("sources", []) if s.get("enabled", True)],
    )
