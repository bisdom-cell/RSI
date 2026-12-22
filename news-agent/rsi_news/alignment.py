"""项目对齐度的关键词核对：模型给的 🎚️ 星数与关键词命中数对不上时，加一行 ⚠️ 提示。

关键词表取自 openclaw-model-bridge 的 project_concepts.yaml v0.3，规则取自 project_alignment_scorer.py
（main 0510ad6）。只提示，不改模型的评分。
"""
from __future__ import annotations

POSITIVE = [
    "governance", "audit", "fail-fast", "slo", "circuit breaker", "fallback", "rate limiting",
    "observability", "ontology", "policy engine", "control plane", "agent runtime",
    "convergence framework", "drift detection", "machine sync", "declared state", "silent failure",
    "ai reliability", "sre for ai", "runtime monitoring", "agent governance", "audit trail", "guardrail",
    "llm observability", "agent gateway", "provider abstraction", "tool calling", "multimodal routing",
    "function calling", "agent orchestration", "tool plugin", "capability based routing", "fallback chain",
    "reasoning budget", "thinking budget", "workload routing", "model context protocol", "mcp",
    "tool protocol", "capability router", "cost-aware routing", "reasoning model", "vector index", "rag",
    "semantic search", "embedding", "knowledge graph", "kb harvest", "dedup", "memory plane",
    "long term memory", "conflict resolution", "agent memory", "memory consolidation",
    "context engineering", "memory governance", "tool ontology", "declarative policy",
    "semantic reasoning", "domain ontology", "governance checker", "bfo", "dolce", "ufo",
    "ontology engine", "three gate", "policy ontology", "fail-plausible", "llm-as-a-judge", "llm judge",
    "runtime observer", "hallucination detection", "evidence grounding", "pre-registration",
    "sabotage validation", "audit-as-regression", "seams", "detection latency", "false positive",
    "taxonomy of failures", "postmortem", "semantic failure", "scenario testing", "failure injection",
    "gameday", "recovery time", "resilience", "chaos engineering", "blood lesson", "fault injection",
    "agent evaluation", "evals", "tracing", "agentops", "quality monitoring", "production monitoring",
    "agent security", "prompt injection", "agent benchmark", "knowledge accumulation",
    "signal aggregation", "weak signal", "trend acceleration", "opportunity radar",
    "cross source resonance", "project alignment", "opportunity mining", "world model", "world models",
    "世界模型", "jepa", "joint embedding predictive", "latent world model", "latent dynamics",
    "dynamics model", "learned simulator", "world simulator", "interactive world model",
    "world action model", "model-based reinforcement learning", "model-based rl", "physical reasoning",
    "video prediction", "predictive architecture", "world foundation model", "embodied ai",
    "embodied agent", "embodied intelligence", "具身智能", "具身机器人", "机器人", "robot", "robot learning",
    "robot foundation model", "humanoid", "vision-language-action", "vla model", "robot manipulation",
    "dexterous manipulation", "bimanual", "locomotion", "sim-to-real", "sim2real", "teleoperation",
    "imitation learning", "cross-embodiment", "robot policy", "physical world interaction",
]

# 明确不感兴趣的主题，命中一个抵两个正向词
NEGATIVE = [
    "lora optimization details", "distillation tricks", "hyperparameter sweep",
    "prompt template engineering", "cuda kernel", "gpu sharding", "hardware specific optimization",
    "nvlink", "tensor core programming", "diffusion model", "text-to-image", "image synthesis",
    "text-to-video", "music generation",
]


def expected_range(score: int) -> tuple:
    if score <= 0:
        return 1, 2
    if score <= 2:
        return 2, 3
    if score <= 4:
        return 3, 4
    return 4, 5


def marker(text: str, stars: int) -> str:
    """一致返回空串，不一致返回 “⚠️ …” 一行。"""
    low = text.lower()
    pos = sum(k in low for k in POSITIVE)
    neg = sum(k in low for k in NEGATIVE)
    lo, hi = expected_range(pos - 2 * neg)
    if stars > hi:
        return f"⚠️ LLM 评 ⭐{stars} 偏高 (rule 预期 ⭐{lo}-{hi}, 仅命中 {pos} 关键词)"
    if stars < lo:
        return f"⚠️ LLM 评 ⭐{stars} 偏低 (rule 预期 ⭐{lo}-{hi}, 命中 {pos} 关键词暗示更高对齐)"
    return ""
