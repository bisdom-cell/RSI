"""极简 TOML 解析器：让 macOS 自带的 Python 3.9/3.10（没有 tomllib）也能直接运行。

只支持本项目配置用到的子集：[table]、[[array.of.tables]]、key = 值，
值可以是 "字符串"、'字面字符串'、整数、浮点数、true/false、可跨行的数组。
Python 3.11+ 会优先使用标准库 tomllib。
"""
from __future__ import annotations

import ast
import re


def _strip_comment(line: str) -> str:
    out, quote = [], None
    for ch in line:
        if quote:
            if ch == quote:
                quote = None
        elif ch in "\"'":
            quote = ch
        elif ch == "#":
            break
        out.append(ch)
    return "".join(out).strip()


def _value(s: str):
    s = s.strip()
    if s in ("true", "false"):
        return s == "true"
    if s.startswith("["):
        inner = s[1:-1].strip().rstrip(",")
        parts, buf, quote = [], "", None
        for ch in inner:
            if quote:
                buf += ch
                if ch == quote:
                    quote = None
            elif ch in "\"'":
                quote = ch
                buf += ch
            elif ch == ",":
                parts.append(buf)
                buf = ""
            else:
                buf += ch
        if buf.strip():
            parts.append(buf)
        return [_value(p) for p in parts if p.strip()]
    if s.startswith("'"):
        return s[1:-1]                      # 字面字符串，不转义
    if s.startswith('"'):
        return ast.literal_eval(s)          # 基本字符串，处理 \" \n 等转义
    if re.fullmatch(r"[+-]?\d+", s.replace("_", "")):
        return int(s.replace("_", ""))
    return float(s.replace("_", ""))


def loads(text: str) -> dict:
    root: dict = {}
    cur = root
    pending = ""
    for raw in text.splitlines():
        line = _strip_comment(raw)
        if pending:                          # 跨行数组
            pending += " " + line
            if pending.count("[") > pending.count("]"):
                continue
            line, pending = pending, ""
        if not line:
            continue
        if line.startswith("[["):
            name = line[2:-2].strip()
            cur = {}
            root.setdefault(name, []).append(cur)
        elif line.startswith("["):
            cur = root.setdefault(line[1:-1].strip(), {})
        else:
            key, _, val = line.partition("=")
            val = val.strip()
            if val.startswith("[") and val.count("[") > val.count("]"):
                pending = f"{key.strip()} = {val}"
                continue
            cur[key.strip().strip('"')] = _value(val)
    return root
