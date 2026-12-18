"""Model profiles: the one place for model-specific request settings (roadmap 5.1).

Everything above the LLM Gateway (agent loop, Context Manager, tools) sees
only the numbers and switches of a :class:`ModelProfile`, never a model
name, so replacing the GGUF needs at most a new entry here.

A profile is chosen by the configured model file name (``SOLOMON_MODEL_PATH``);
the Runtime Manager checks at every start that llama-server loaded exactly
that file (``/props``), so the file name identifies the running model.

Values come from the 2026-12-18 assessment
(``docs/benchmarks/2026-12-18-model-selection-phase5.md``):

* Qwen3.5 thinks by default; with thinking 5–8 of 28 agent answers ran into
  the 4 096-token limit and scenarios took 7–11x longer, so it is switched
  off per request (``enable_thinking: false``);
* GPT-OSS reasons inside the output budget (``reasoning_content``), so it
  needs a larger output reserve.

Sampling (temperature 0.7, llama-server's top_p/top_k) was chosen by the
5.10 evaluation (``docs/benchmarks/2026-12-18-sampling-evaluation.md``);
``SOLOMON_TEMPERATURE`` / ``SOLOMON_TOP_P`` / ``SOLOMON_TOP_K`` override it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class ModelProfile:
    name: str
    # Minimum free tokens kept for the answer (and tool calls) of every turn.
    reserve_output_tokens: int
    # Passed to the GGUF's chat template by llama-server (``chat_template_kwargs``).
    chat_template_kwargs: dict[str, Any] = field(default_factory=dict)
    temperature: float = 0.7
    top_p: float | None = None  # None: llama-server's default
    top_k: int | None = None

    def extra_body(self) -> dict[str, Any]:
        """Extra request fields for the OpenAI client (and the token counter)."""

        return {"chat_template_kwargs": dict(self.chat_template_kwargs)} if self.chat_template_kwargs else {}

    def sampling(self, settings: Any = None) -> "Sampling":
        """The agent turns' sampling: this profile's, unless settings override it (5.10)."""

        def pick(name: str) -> Any:
            value = getattr(settings, name, None) if settings is not None else None
            return value if value is not None else getattr(self, name)

        return Sampling(pick("temperature"), pick("top_p"), pick("top_k"))


@dataclass(frozen=True)
class Sampling:
    temperature: float
    top_p: float | None = None
    top_k: int | None = None

    def body(self) -> dict[str, Any]:
        """llama-server sampling fields beyond ``temperature`` (sent as extra body fields)."""

        return {name: value for name, value in (("top_p", self.top_p), ("top_k", self.top_k)) if value is not None}

    def describe(self) -> str:
        return ", ".join(f"{n}={v:g}" for n, v in (("temperature", self.temperature), ("top_p", self.top_p),
                                                    ("top_k", self.top_k)) if v is not None)


# (lower-case file-name prefix, profile); the first match wins.
PROFILES: tuple[tuple[str, ModelProfile], ...] = (
    ("qwen3.5-", ModelProfile("qwen3.5", reserve_output_tokens=2048,
                              chat_template_kwargs={"enable_thinking": False})),
    ("gpt-oss-", ModelProfile("gpt-oss", reserve_output_tokens=4096)),
    ("qwen3-", ModelProfile("qwen3", reserve_output_tokens=4096)),
)

DEFAULT_PROFILE = ModelProfile("default", reserve_output_tokens=2048)


def profile_for(model_path: str | Path) -> ModelProfile:
    name = Path(str(model_path)).name.lower()
    for prefix, profile in PROFILES:
        if name.startswith(prefix):
            return profile
    return DEFAULT_PROFILE
