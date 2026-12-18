"""Context budget (roadmap 5.1): how many prompt tokens one model turn may use.

::

    limit       = min(n_ctx of a server slot, SOLOMON_CONTEXT_LIMIT_TOKENS if set)
    usable      = limit - output reserve - safety margin
    compact_at  = usable * SOLOMON_CONTEXT_COMPACT_PERCENT / 100

The output reserve comes from the model profile (or
``SOLOMON_CONTEXT_RESERVE_TOKENS``). llama-server does not protect it — a
request whose prompt fits but prompt + ``max_tokens`` does not is accepted
and cut off at the end of the context (verified 2026-12-18) — so every turn
gets an explicit ``max_tokens``.
"""

from __future__ import annotations

from dataclasses import dataclass

from llm.errors import ErrorCode, LLMError

MIN_USABLE_TOKENS = 1024


@dataclass(frozen=True)
class ContextBudget:
    limit: int
    reserve_output: int
    safety: int
    compact_percent: int

    def __post_init__(self) -> None:
        if self.usable < MIN_USABLE_TOKENS:
            raise LLMError(
                ErrorCode.INTERNAL_ERROR,
                cause=(f"context budget too small: limit {self.limit} - reserve {self.reserve_output} "
                       f"- safety {self.safety} < {MIN_USABLE_TOKENS}"),
            )

    @property
    def usable(self) -> int:
        """Prompt tokens a turn may use."""

        return self.limit - self.reserve_output - self.safety

    @property
    def compact_at(self) -> int:
        """Prompt size at which the context is compacted before the next turn."""

        return self.usable * self.compact_percent // 100

    def max_tokens_for(self, prompt_tokens: int) -> int:
        """``max_tokens`` for a turn: all room left, never less than the reserve."""

        return max(self.reserve_output, self.limit - prompt_tokens - self.safety)

    @classmethod
    def build(cls, *, n_ctx: int, settings, profile) -> "ContextBudget":
        limit = n_ctx
        if settings.context_limit_tokens:
            limit = min(limit, settings.context_limit_tokens)
        reserve = settings.context_reserve_tokens or profile.reserve_output_tokens
        return cls(limit=limit, reserve_output=reserve, safety=settings.context_safety_tokens,
                   compact_percent=settings.context_compact_percent)
