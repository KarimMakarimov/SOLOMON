"""Planner: one bounded model call that turns a request into a plan (roadmap 5.2).

The call goes through the LLM Gateway (one model turn at a time), uses
llama-server's JSON-schema grammar (the model can only name registered
tools), and is followed by at most one repair call when the plan fails
validation. Any failure returns no plan with a reason: the request then runs
unplanned, exactly as before 5.2. No reasoning is requested or stored.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from .plan import PlanBody, PlanInvalid, response_schema, validate_plan

logger = logging.getLogger(__name__)

TEMPERATURE = 0.2
OUTPUT_TOKENS = 1600
HISTORY_MESSAGES = 6
HISTORY_MESSAGE_CHARS = 600
MAX_INPUT_TOKENS = 3500

INSTRUCTION = """You are the planner of SOLOMON, a local AI agent. You do not answer the request and you do not call tools: you return ONE compact JSON object (no line breaks, no indentation) that matches the schema, describing how the executor should handle the user's latest request.

Fields:
- objective: the required outcome in one sentence.
- steps: the tool work needed, in order. Use a tool whenever the request asks for something a catalogue tool does — a calculation, a unit conversion, creating, reading or checking a file — even if you could do it in your head: tools give exact, checkable results. steps = [] only when no catalogue tool fits (greeting, opinion, explanation, general knowledge, a question about the selected documents).
- acceptance_criteria: checkable statements about the finished result (for example "the workbook passed validation"); at least one when there are steps.
- assumptions, constraints: what you assume and what the request requires (may be empty).
- question and missing_information: null and [] unless the work cannot start at all without information that only the user has (for example the data to process is missing); then steps = [] and the question is one short question. When a reasonable assumption is possible, plan and write the assumption instead.

Rules for steps:
- One step per kind of tool work: several calls of the same tool are ONE step with "calls" = the number of calls (eight averages = one calculate_average step with calls 8).
- A tool step names exactly one tool from the catalogue. Add a final step with tool null only when the answer must contain something specific (a link, a table, a list of results).
- depends_on lists ids of earlier steps whose results the step needs. Ids are s1, s2, ...
- Titles are short (at most 10 words).
- Write objective, titles, assumptions, criteria and the question in the language of the user's request."""


@dataclass
class Attempt:
    source: str  # model | repaired
    raw: Any
    errors: list[str]
    ms: int
    prompt_tokens: int = 0
    completion_tokens: int = 0


@dataclass
class PlannerResult:
    plan: PlanBody | None
    outcome: str  # planned | repaired | skipped:<why> | failed:<why> | invalid
    attempts: list[Attempt] = field(default_factory=list)

    @property
    def accepted(self) -> Attempt | None:
        return self.attempts[-1] if self.plan is not None and self.attempts else None


def tool_catalogue(specs: list[Any]) -> str:
    lines = []
    for spec in specs:
        first = spec.description.strip().split(". ")[0].rstrip(".")
        required = spec.input_schema.get("required") or []
        effect = "read-only" if spec.idempotent else "has side effects"
        args = f" Arguments: {', '.join(required)}." if required else ""
        lines.append(f"- {spec.name} [{spec.capability}, {spec.risk_level.value} risk, {effect}]: {first}.{args}")
    return "\n".join(lines)


def _history_text(history: list[dict[str, Any]]) -> str:
    lines = []
    for message in history[-HISTORY_MESSAGES:]:
        content = message.get("content")
        if message.get("role") in ("user", "assistant") and isinstance(content, str) and content.strip():
            text = " ".join(content.split())
            if len(text) > HISTORY_MESSAGE_CHARS:
                text = text[:HISTORY_MESSAGE_CHARS] + " …"
            lines.append(f"{message['role']}: {text}")
    return "\n".join(lines)


class Planner:
    def __init__(
        self,
        *,
        client: Any,
        model: str,
        gateway: Any,
        count_prompt: Callable[[list[dict[str, Any]]], int],
        specs: list[Any],
        denied: Callable[[Any], bool],
        asks: Callable[[Any], bool] = lambda spec: False,
        extra_body: dict[str, Any] | None = None,
        max_steps: int = 8,
        timeout_s: float = 60.0,
    ) -> None:
        self.client = client
        self.model = model
        self.gateway = gateway
        self.count_prompt = count_prompt
        self.specs = [spec for spec in specs if not denied(spec)]
        self.tools = {spec.name: spec for spec in specs}
        self.denied = denied
        self.asks = asks
        self.extra_body = extra_body or {}
        self.max_steps = max_steps
        self.timeout_s = timeout_s

    def messages(self, *, request: str, history: list[dict[str, Any]], documents: int,
                 clarify_allowed: bool) -> list[dict[str, Any]]:
        parts = [f"Tool catalogue:\n{tool_catalogue(self.specs) or '(no tools available)'}"]
        recent = _history_text(history)
        if recent:
            parts.append(f"Recent conversation (oldest first):\n{recent}")
        if documents:
            parts.append("The user selected documents; their text is given to the executor, not to you.")
        if not clarify_allowed:
            parts.append("The previous reply already asked the user a question: do not use mode \"clarify\".")
        parts.append(f"Latest request:\n{request}")
        return [{"role": "system", "content": INSTRUCTION}, {"role": "user", "content": "\n\n".join(parts)}]

    def plan(self, *, request: str, history: list[dict[str, Any]], documents: int = 0,
             clarify_allowed: bool = True, max_tool_calls: int = 20) -> PlannerResult:
        messages = self.messages(request=request, history=history, documents=documents,
                                 clarify_allowed=clarify_allowed)
        try:
            tokens = self.count_prompt(messages)
            if tokens > MAX_INPUT_TOKENS:
                messages = self.messages(request=request, history=[], documents=documents,
                                         clarify_allowed=clarify_allowed)
                tokens = self.count_prompt(messages)
            if tokens > MAX_INPUT_TOKENS:
                return PlannerResult(None, "skipped:request too long for planning")
        except Exception as error:  # counting is part of planning: never fail the request over it
            return PlannerResult(None, f"skipped:token count failed ({type(error).__name__})")

        result = PlannerResult(None, "failed")
        for source in ("model", "repaired"):
            attempt = self._ask(messages, source)
            result.attempts.append(attempt)
            if attempt.errors and attempt.raw is None:
                result.outcome = f"failed:{attempt.errors[0]}"
                return result
            try:
                plan = validate_plan(attempt.raw, tools=self.tools, denied=self.denied, max_steps=self.max_steps,
                                     max_tool_calls=max_tool_calls, clarify_allowed=clarify_allowed,
                                     request=request, context_text=_history_text(history))
            except PlanInvalid as error:
                attempt.errors = error.problems
                logger.info("Plan rejected (%s): %s", source, "; ".join(error.problems))
                messages = [*messages,
                            {"role": "assistant", "content": json.dumps(attempt.raw, ensure_ascii=False)
                             if not isinstance(attempt.raw, str) else attempt.raw},
                            {"role": "user", "content": "This plan is invalid:\n- " + "\n- ".join(error.problems)
                             + "\nReturn a corrected JSON object."}]
                result.outcome = "invalid"
                continue
            result.plan = plan
            result.outcome = "planned" if source == "model" else "repaired"
            return result
        return result

    def _ask(self, messages: list[dict[str, Any]], source: str) -> Attempt:
        started = time.monotonic()
        reservation = None
        try:
            reservation = self.gateway.reserve()
            reservation.wait()
            response = self.client.with_options(timeout=self.timeout_s).chat.completions.create(
                model=self.model,
                messages=messages,
                temperature=TEMPERATURE,
                max_tokens=OUTPUT_TOKENS,
                response_format={"type": "json_schema",
                                 "json_schema": {"name": "plan",
                                                 "schema": response_schema(self.tools, self.max_steps)}},
                extra_body=self.extra_body or None,
            )
        except Exception as error:
            logger.warning("Planner call failed: %s: %s", type(error).__name__, error)
            return Attempt(source, None, [f"model call failed ({type(error).__name__})"],
                           int((time.monotonic() - started) * 1000))
        finally:
            if reservation is not None:
                reservation.release()
        ms = int((time.monotonic() - started) * 1000)
        usage = getattr(response, "usage", None)
        prompt_tokens = int(getattr(usage, "prompt_tokens", 0) or 0)
        completion_tokens = int(getattr(usage, "completion_tokens", 0) or 0)
        choice = response.choices[0]
        if choice.finish_reason == "length":
            return Attempt(source, None, [f"plan cut off at {OUTPUT_TOKENS} tokens"], ms, prompt_tokens,
                           completion_tokens)
        text = choice.message.content or ""
        try:
            raw: Any = json.loads(text)
        except ValueError:
            raw = text
        return Attempt(source, raw, [], ms, prompt_tokens, completion_tokens)
