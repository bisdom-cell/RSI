from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime


@dataclass
class Item:
    source: str
    title: str
    url: str
    published: datetime | None
    content: str = ""          # 原文摘要/正文片段
    authors: list[str] = field(default_factory=list)
    weight: float = 1.0
    kind: str = "news"        # news | paper
    lookback: float = 72.0     # 来源时间窗（小时），也决定时效衰减速度
    # 以下由流水线填充
    fetched: bool = False      # content 是否为抓取链接页面得到的正文
    key: str = ""            # 规范化 URL，去重主键
    id: int | None = None
    summary: str = ""
    check: str = ""            # 事实核对：空=没发现硬矛盾或没核对，doubt=存疑
    check_note: str = ""       # 存疑时写进简报的疑点
    relevance: float = 0.0     # 0-5，模型给出
    score: float = 0.0         # 排序分 = relevance * weight * 时效
