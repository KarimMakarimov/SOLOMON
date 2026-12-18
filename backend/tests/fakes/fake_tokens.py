"""Deterministic stand-in for ``context.LlamaServerTokenCounter`` (tests only).

Production counts come from the model server's own template and tokenizer;
tests need stable numbers without a server, so this fake charges one token
per ``chars_per_token`` characters of the JSON of each message, plus a fixed
overhead per message and for the tool declarations. Every call is recorded.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from typing import Any

from context.tokens import ContextInfo

MESSAGE_OVERHEAD = 4


@dataclass
class FakeTokenCounter:
    n_ctx: int = 32768
    model_id: str = "Qwen3.5-4B-Q4_K_M.gguf"
    chars_per_token: int = 4
    prompt_calls: int = 0
    text_calls: int = 0
    fail: BaseException | None = None
    counted: list[int] = field(default_factory=list)

    def context_info(self) -> ContextInfo:
        if self.fail:
            raise self.fail
        return ContextInfo(n_ctx=self.n_ctx, slots=1, model_id=self.model_id, template_sha256="t" * 64)

    def count_text(self, text: str) -> int:
        self.text_calls += 1
        return math.ceil(len(text) / self.chars_per_token) if text else 0

    def count_prompt(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None = None) -> int:
        if self.fail:
            raise self.fail
        self.prompt_calls += 1
        total = sum(math.ceil(len(json.dumps(m, ensure_ascii=False)) / self.chars_per_token) + MESSAGE_OVERHEAD
                    for m in messages)
        if tools:
            total += math.ceil(len(json.dumps(tools)) / self.chars_per_token)
        self.counted.append(total)
        return total
