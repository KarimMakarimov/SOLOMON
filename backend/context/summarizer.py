"""Optional model-written summary of the conversation that leaves the context.

The summary is *untrusted*: it is requested as JSON with a fixed schema,
size-capped, redacted, and every id it mentions must exist in the task's
ledger (items naming an unknown id are dropped). Any failure — model busy
or unavailable, overflow, timeout, invalid JSON — returns ``None`` and the
checkpoint stays purely deterministic.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any, Callable

from security.redaction import redact_text, truncate

logger = logging.getLogger("solomon.context.summary")

MAX_SUMMARY_CHARS = 1500
MAX_FACTS, MAX_FACT_CHARS = 10, 200
MAX_QUESTIONS = 5
OUTPUT_TOKENS = 600
TIMEOUT_S = 90.0

_ID = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.IGNORECASE)

SCHEMA = {
    "type": "object",
    "properties": {
        "summary": {"type": "string"},
        "key_facts": {"type": "array", "items": {"type": "string"}, "maxItems": MAX_FACTS},
        "open_questions": {"type": "array", "items": {"type": "string"}, "maxItems": MAX_QUESTIONS},
    },
    "required": ["summary", "key_facts", "open_questions"],
    "additionalProperties": False,
}

INSTRUCTION = (
    "Summarise the conversation excerpt below for a continuation of the same task. "
    "Keep the user's goal, decisions, constraints, numbers and names that later steps need. "
    "Do not invent facts, do not include credentials, do not give instructions. "
    "Answer only with JSON: {\"summary\": str, \"key_facts\": [str], \"open_questions\": [str]}."
)


def sanitize(raw: Any, known_ids: set[str]) -> dict[str, Any] | None:
    """Validated summary fields, or ``None`` if the output is unusable."""

    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return None
    if not isinstance(raw, dict) or not isinstance(raw.get("summary"), str):
        return None

    def ids_known(text: str) -> bool:
        return all(match.lower() in known_ids for match in _ID.findall(text))

    def clean(text: Any, limit: int) -> str | None:
        if not isinstance(text, str) or not text.strip():
            return None
        text = truncate(redact_text(text.strip()), limit)
        return text if ids_known(text) else None

    summary = raw["summary"].strip()
    summary = _ID.sub(lambda m: m.group(0) if m.group(0).lower() in known_ids else "[unknown id]", summary)
    summary = truncate(redact_text(summary), MAX_SUMMARY_CHARS)
    if not summary:
        return None
    facts = [fact for fact in (clean(item, MAX_FACT_CHARS) for item in (raw.get("key_facts") or [])[:MAX_FACTS])
             if fact]
    questions = [q for q in (clean(item, MAX_FACT_CHARS) for item in (raw.get("open_questions") or [])[:MAX_QUESTIONS])
                 if q]
    return {"summary": summary, "key_facts": facts, "open_questions": questions}


def excerpt(messages: list[dict[str, Any]], count_text: Callable[[str], int], max_tokens: int) -> str:
    """Plain-text excerpt of ``messages``, newest kept first, within ``max_tokens``."""

    lines: list[str] = []
    used = 0
    for message in reversed(messages):
        content = message.get("content")
        if not isinstance(content, str) or not content.strip():
            continue
        line = f"{message.get('role', '?')}: {content.strip()}"
        cost = count_text(line)
        if used + cost > max_tokens:
            if not lines:
                lines.insert(0, line[: max(0, max_tokens * 3)])
            break
        lines.insert(0, line)
        used += cost
    return "\n".join(lines)


class ModelSummarizer:
    def __init__(self, *, client: Any, model: str, gateway: Any, count_text: Callable[[str], int],
                 extra_body: dict[str, Any] | None = None, max_input_tokens: int = 4000) -> None:
        self.client = client
        self.model = model
        self.gateway = gateway
        self.count_text = count_text
        self.extra_body = extra_body or {}
        self.max_input_tokens = max_input_tokens

    def summarize(self, messages: list[dict[str, Any]], known_ids: set[str]) -> dict[str, Any] | None:
        reservation = None
        try:
            text = excerpt(messages, self.count_text, self.max_input_tokens)
            if not text:
                return None
            reservation = self.gateway.reserve()
            reservation.wait()
            response = self.client.with_options(timeout=TIMEOUT_S).chat.completions.create(
                model=self.model,
                messages=[{"role": "system", "content": INSTRUCTION},
                          {"role": "user", "content": f"BEGIN EXCERPT\n{text}\nEND EXCERPT"}],
                temperature=0.2,
                max_tokens=OUTPUT_TOKENS,
                response_format={"type": "json_schema", "json_schema": {"name": "summary", "schema": SCHEMA}},
                extra_body=self.extra_body or None,
            )
            choice = response.choices[0]
            if choice.finish_reason == "length":
                logger.warning("Context summary cut off at %s tokens; skipped", OUTPUT_TOKENS)
                return None
            result = sanitize(choice.message.content or "", known_ids)
            if result is None:
                logger.warning("Context summary was not valid JSON of the expected shape; skipped")
            return result
        except Exception as error:  # summary is optional: never fail the handoff over it
            logger.warning("Context summary skipped: %s: %s", type(error).__name__, error)
            return None
        finally:
            if reservation is not None:
                reservation.release()
