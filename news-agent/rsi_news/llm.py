"""本地模型客户端。默认走 Ollama 的 /api/chat；fake 后端用于离线自测。"""
from __future__ import annotations

import json
import re
import urllib.request
from typing import Protocol

_THINK = re.compile(r"<think>.*?</think>", re.S)
JSON_MAX_TOKENS = 512
JSON_TIMEOUT = 60


class LLM(Protocol):
    name: str
    def chat(self, system: str, user: str, json_mode: bool = False,
             max_tokens: int = JSON_MAX_TOKENS, schema: dict | None = None) -> str: ...


class LLMUnavailable(RuntimeError):
    pass


def preflight(llm) -> None:
    """正式摘要前先确认模型服务可用，避免整批失败还把条目写进去重历史。"""
    if isinstance(llm, FakeLLM):
        return
    try:
        llm.chat("只回复 OK", "ping")
    except Exception as e:
        hint = ""
        if isinstance(llm, OllamaLLM):
            hint = (f"\n  · 没装 Ollama：brew install ollama 或从 https://ollama.com 下载桌面版"
                    f"\n  · 没启动：ollama serve（桌面版打开即可）"
                    f"\n  · 没拉模型：ollama pull {llm.model}")
        raise LLMUnavailable(f"连不上本地模型 {llm.name}：{e}{hint}") from e


class OllamaLLM:
    def __init__(self, base_url: str, model: str, temperature: float = 0.2,
                 timeout: int = 180, think: bool | None = None, **_):
        self.url = base_url.rstrip("/") + "/api/chat"
        self.model, self.temperature, self.timeout, self.think = model, temperature, timeout, think
        self.name = f"ollama:{model}"
        self.last: dict = {}      # 最近一次调用的情况（写了多少、为什么停、花了多久），排查用

    def chat(self, system: str, user: str, json_mode: bool = False,
             max_tokens: int = JSON_MAX_TOKENS, schema: dict | None = None) -> str:
        body = {
            "model": self.model, "stream": False,
            "messages": [{"role": "system", "content": system},
                         {"role": "user", "content": user}],
            "options": {"temperature": self.temperature},
        }
        timeout = self.timeout
        if json_mode:
            # 给了 JSON Schema 就按它约束输出：字段不会漏，枚举值不会写歪
            body["format"] = schema or "json"
            # 单条摘要/评分输出很短：限制 token 数和等待时间，防止模型偶发陷入重复生成卡几分钟
            body["options"]["num_predict"] = max_tokens
            timeout = min(timeout, JSON_TIMEOUT * max(1, max_tokens / JSON_MAX_TOKENS))
        if self.think is not None:
            body["think"] = self.think
        req = urllib.request.Request(self.url, data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            out = json.loads(r.read())
        text = out["message"]["content"]
        # done_reason 是 length 说明写到了 num_predict 上限；结尾的空白个数用来认出“写完一个值以后一直输出空白”
        self.last = {"tokens": out.get("eval_count"), "reason": out.get("done_reason"),
                     "secs": round((out.get("total_duration") or 0) / 1e9, 1),
                     "tail_blank": len(text) - len(text.rstrip())}
        return _THINK.sub("", text).strip()

    def describe(self) -> dict:
        """模型的量化方式和默认生成参数。同一个模型在两台机器上判断不一样时，靠它排查。"""
        base, out = self.url[:-len("/api/chat")], {}
        try:
            req = urllib.request.Request(base + "/api/show", data=json.dumps({"model": self.model}).encode(),
                                         headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=10) as r:
                d = json.loads(r.read())
            out = {"details": d.get("details"), "parameters": d.get("parameters"),
                   "template": str(d.get("template") or "")[:3000],
                   "info": {k: v for k, v in (d.get("model_info") or {}).items() if isinstance(v, (int, float, str, bool))}}
            with urllib.request.urlopen(base + "/api/version", timeout=10) as r:
                out["version"] = json.loads(r.read()).get("version")
        except Exception as e:      # 只是辅助信息，拿不到不影响核对
            out["error"] = str(e)
        return out


class OpenAICompatLLM:
    """OpenAI 兼容接口（LM Studio、vllm-metal、mlx_lm.server、llama.cpp server 等本地服务）。"""
    def __init__(self, base_url: str, model: str, temperature: float = 0.2,
                 timeout: int = 180, api_key: str = "local", **_):
        self.url = base_url.rstrip("/") + "/chat/completions"
        self.model, self.temperature, self.timeout, self.key = model, temperature, timeout, api_key
        self.name = f"openai:{model}"

    def chat(self, system: str, user: str, json_mode: bool = False,
             max_tokens: int = JSON_MAX_TOKENS, schema: dict | None = None) -> str:
        # schema 在这里不用：各家兼容服务对 json_schema 的支持不一，调用方要能容忍缺字段
        body = {"model": self.model, "temperature": self.temperature,
                "messages": [{"role": "system", "content": system},
                             {"role": "user", "content": user}]}
        timeout = self.timeout
        if json_mode:
            body["response_format"] = {"type": "json_object"}
            body["max_tokens"] = max_tokens
            timeout = min(timeout, JSON_TIMEOUT * max(1, max_tokens / JSON_MAX_TOKENS))
        req = urllib.request.Request(self.url, data=json.dumps(body).encode(), headers={
            "Content-Type": "application/json", "Authorization": f"Bearer {self.key}"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            out = json.loads(r.read())
        return _THINK.sub("", out["choices"][0]["message"]["content"] or "").strip()


class FakeLLM:
    """不调用模型：用确定性规则返回结果，让整条流水线可离线跑通。"""
    name = "fake"

    def chat(self, system: str, user: str, json_mode: bool = False,
             max_tokens: int = JSON_MAX_TOKENS, schema: dict | None = None) -> str:
        if "TASK:item" in system:
            title = re.search(r"标题：(.*)", user)
            t = title.group(1) if title else ""
            rel = 4 if re.search(r"(?i)llm|agent|language|模型|智能体", user) else 2
            tag = "（模拟严格摘要）" if "更严格" in system else "（模拟摘要）"
            return json.dumps({"summary": f"{tag}{t[:60]}", "relevance": rel}, ensure_ascii=False)
        if "TASK:overview" in system:
            return "- （模拟）今日要点一\n- （模拟）今日要点二\n- （模拟）趋势判断：待接入真实模型"
        if "TASK:improve" in system:
            return json.dumps({"prompt": "TASK:item\n更严格的模拟提示词。用{lang}摘要，兴趣：{interests}。"
                               "输出 {{\"summary\": \"...\", \"relevance\": 3}}",
                               "rationale": "模拟改写"}, ensure_ascii=False)
        if "TASK:judge" in system:
            return json.dumps({"faithful": 5 if "模拟严格摘要" in user else 3, "issue": ""}, ensure_ascii=False)
        if "TASK:factcheck" in system or "TASK:linecheck" in system:
            return '{"claims": []}'
        if "TASK:critique" in system:
            return json.dumps({"coverage": 3, "relevance": 3, "accuracy": 3, "readability": 3,
                               "notes": "模拟自评"}, ensure_ascii=False)
        return ""


def make_llm(cfg: dict) -> LLM:
    backend = cfg.get("backend", "ollama")
    if backend == "fake":
        return FakeLLM()
    if backend == "ollama":
        kw = {k: v for k, v in cfg.items() if k != "backend"}
        return OllamaLLM(**kw)
    if backend == "openai":
        kw = {k: v for k, v in cfg.items() if k not in ("backend", "think")}
        return OpenAICompatLLM(**kw)
    raise ValueError(f"未知 llm.backend: {backend}")


def parse_json(text: str) -> dict:
    """容忍模型在 JSON 外包裹 ```json 等多余文字。"""
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        raise ValueError(f"模型没有返回 JSON: {text[:200]}")
    return json.loads(m.group(0))
