"""Deterministic prompts with ~500 input tokens and a bounded ~100-token answer.

Every treatment uses the same prompt list in the same order, so only
max_tokens differs. Token counts here are estimates for planning; the real
counts come from Bedrock usage metadata and are what the analysis uses.
Calibration of `padding_sentences` is allowed only in the smoke stage, before
formal runs, and must be recorded in the protocol's deviations table.
"""

from __future__ import annotations

TOPICS = (
    "warehouse inventory", "network maintenance", "payroll processing", "customer onboarding",
    "data backup", "fleet scheduling", "security patching", "invoice reconciliation",
    "capacity planning", "incident review", "vendor contracts", "release management",
    "office relocation", "budget forecasting", "access reviews", "training rollout",
)

_SENTENCE = (
    "Operations note {i} on {topic}: the team reviewed the queue, confirmed owners for each open item, "
    "recorded the expected completion date, and flagged one dependency that needs a decision this week."
)

_INSTRUCTION = (
    "Using only the notes above, write exactly 8 numbered points about {topic}. "
    "Each point must be one sentence of 8 to 10 words. "
    "Do not add a title, introduction, or conclusion."
)


def build_prompt(index: int, *, padding_sentences: int = 9) -> str:
    topic = TOPICS[index % len(TOPICS)]
    body = " ".join(_SENTENCE.format(i=i + 1, topic=topic) for i in range(padding_sentences))
    return f"{body}\n\n{_INSTRUCTION.format(topic=topic)}"


def estimate_tokens(text: str) -> int:
    """Rough planning estimate (~4 characters per token). Never used as a measurement."""
    return max(1, round(len(text) / 4))


def prompt_set(n: int, *, padding_sentences: int = 9) -> list[str]:
    return [build_prompt(i, padding_sentences=padding_sentences) for i in range(n)]


def messages_for(text: str) -> list[dict]:
    return [{"role": "user", "content": [{"text": text}]}]


def build_long_prompt(index: int, *, target_input_tokens: int = 20_000) -> str:
    """Same family and instruction as build_prompt, padded to ~target tokens.

    Padding is estimated (~4 chars/token). The calibration stage measures the
    real inputTokens; the formal design uses the measured value.
    """
    one = estimate_tokens(_SENTENCE.format(i=999, topic=TOPICS[0])) + 1
    instr = estimate_tokens(_INSTRUCTION.format(topic=TOPICS[0]))
    n = max(1, round((target_input_tokens - instr) / one))
    return build_prompt(index, padding_sentences=n)
