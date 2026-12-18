"""The controlled tool-calling agent loop, shared by every endpoint.

``run_agent`` asks the model for a turn, runs the requested tools through
``execute_tool`` and feeds the results back, until the model answers without
tool calls. It yields typed events (``agent.events``) and raises on failure;
the caller decides how to present both.

Rules:

* at most ``max_rounds`` tool-use rounds, plus one round reserved for the
  answer; tool calls in that last round are refused with
  ``ROUND_LIMIT_REPLY``;
* at most ``max_tool_calls`` tool executions per run; further calls get a
  limit error as their result, which the model sees;
* the final answer is all assistant text of every round, in order; text of
  the reserved last round is held back until it is known to be an answer;
* an empty (whitespace-only) last round is an ``EmptyModelResponse``, even if
  earlier rounds had text;
* a tool call without an id gets ``solomon_tool_<round index>_<call index>``
  once, used in the transcript, for execution and in events;
* the open model turn is always closed, also when the consumer stops early
  (``GeneratorExit``);
* each turn holds a model slot (roadmap 4.4); when none is free the loop
  announces ``ModelWaiting`` and blocks until one is (or ``MODEL_BUSY``);
* with an ``approvals`` broker, a call that needs approval is announced
  (``ApprovalRequested``), the loop blocks until the broker returns the
  outcome (``ApprovalResolved``) and the outcome is passed to
  ``execute_tool(..., approval=outcome)``; a request still pending when the
  consumer stops is cancelled;
* with a ``context`` (roadmap 5.1, ``context.TaskContext``) every turn's
  prompt and ``max_tokens`` come from ``context.prepare_turn``, tool calls
  run through ``context.execute`` (the execution ledger), a call the ledger
  already answered is not run or approved again, and after each round
  ``context.round_finished`` may compact the context (``ContextCompacted``).
  Without one the loop behaves as before.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Generator
from typing import Any, Protocol

from .events import (
    AgentEvent,
    AgentFinished,
    ApprovalRequested,
    ApprovalResolved,
    ModelRetrying,
    ModelWaiting,
    RoundFinished,
    RoundStarted,
    TextDelta,
    ToolFinished,
    ToolStarted,
)
from llm.errors import LLMError

from .model import ChatModel, ModelTurn


logger = logging.getLogger("solomon.agent")

NO_PROGRESS_REPLY = (
    "I stopped: my last steps made no progress on this request. "
    "The results so far are above; please check the request or try a smaller step."
)
ROUND_LIMIT_REPLY = (
    "I've reached the maximum number of tool-use rounds "
    "for this request. Please split the task into smaller steps."
)
TOOL_LIMIT_ERROR = "The maximum number of tool calls for this request was reached."

ExecuteTool = Callable[..., str]


class ApprovalBroker(Protocol):
    """Obtains the user's decision for calls the permission policy marks ``ask``.

    ``request`` returns a ticket (with ``id``, ``risk_level``, ``policy_rule``,
    ``arguments_preview``) or ``None`` if no approval is needed or possible;
    ``wait`` blocks and returns the final ticket (with ``status``).
    """

    timeout_s: float

    def request(self, tool_call: dict[str, Any], call_id: str) -> Any | None: ...

    def wait(self, ticket: Any) -> Any: ...

    def cancel(self, ticket: Any) -> None: ...


class RunContext(Protocol):
    """Context Manager collaborator of one run (see ``context.TaskContext``)."""

    def prepare_turn(self, messages: list[dict[str, Any]], round_number: int) -> tuple[list[dict[str, Any]], int]: ...

    def turn_finished(self, round_number: int, finish_reason: str | None) -> None: ...

    def recorded_result(self, tool_call: dict[str, Any], call_id: str, round_number: int) -> str | None: ...

    def execute(self, tool_call: dict[str, Any], *, call_id: str, round_number: int, approval: Any = None) -> str: ...

    def round_finished(self, messages: list[dict[str, Any]], round_number: int,
                       tool_calls_used: int) -> list[AgentEvent]: ...


class EmptyModelResponse(RuntimeError):
    """The model ended without tool calls and without answer text."""


def run_agent(
    messages: list[dict[str, Any]],
    *,
    model: ChatModel,
    execute_tool: ExecuteTool,
    max_rounds: int,
    max_tool_calls: int,
    approvals: ApprovalBroker | None = None,
    context: RunContext | None = None,
) -> Generator[AgentEvent, None, None]:
    """Run the loop over ``messages`` (extended in place with the transcript).

    ``execute_tool(tool_call, call_id=...)`` receives an OpenAI-style tool call
    dict and returns the JSON string for the model.
    """

    def run_tool(tool_call: dict[str, Any], call_id: str, round_number: int, approval: Any = None) -> str:
        if context:
            return context.execute(tool_call, call_id=call_id, round_number=round_number, approval=approval)
        if approval is None:
            return execute_tool(tool_call, call_id=call_id)
        return execute_tool(tool_call, call_id=call_id, approval=approval)

    answer_parts: list[str] = []
    executed_tool_calls = 0
    turn: ModelTurn | None = None
    reservation: Any | None = None
    pending_ticket: Any | None = None

    try:
        for round_index in range(max_rounds + 1):
            round_number = round_index + 1
            # The execution loop (5.8) stops asking for tool calls once rounds stop making progress.
            stalled = bool(context) and bool(getattr(context, "answer_now", False))
            answer_round = round_index >= max_rounds or stalled

            yield RoundStarted(round_number)
            logger.info("Starting agent round %s", round_number)
            attempt = 0
            while True:
                round_text: list[str] = []
                try:
                    # Counted before a model slot is taken: counting needs none. It does
                    # need llama-server, so it is repeated with the turn (5.7).
                    prompt, max_tokens = (context.prepare_turn(messages, round_number) if context
                                          else (messages, None))
                    reservation = model.reserve()
                    if not reservation.ready:
                        yield ModelWaiting(round_number)
                        reservation.wait()
                    options: dict[str, Any] = {}
                    if max_tokens is not None:
                        options["max_tokens"] = max_tokens
                    if stalled:
                        options["tool_choice"] = "none"
                    turn = model.open_turn(prompt, reservation, **options)
                    reservation = None  # the turn owns it now

                    for piece in turn:
                        round_text.append(piece)
                        if not answer_round:
                            answer_parts.append(piece)
                            yield TextDelta(piece, round_number)
                    break
                except LLMError as error:
                    # Error recovery (5.7): a model turn has no side effects, so it is
                    # repeated after a wait while nothing of it reached the user.
                    delay = (context.model_retry(round_number, error, attempt)
                             if context and not round_text and hasattr(context, "model_retry") else None)
                    if delay is None:
                        raise
                    for held in (turn, reservation):
                        if held is not None:
                            try:
                                held.close() if held is turn else held.release()
                            except Exception:
                                logger.warning("Could not release the model after a failed turn")
                    turn = reservation = None
                    attempt += 1
                    yield ModelRetrying(round_number, attempt, delay, error.code.value)
                    context.wait(delay)

            turn.close()
            tool_calls = turn.tool_calls
            finish_reason = getattr(turn, "finish_reason", None)
            turn = None
            if context:
                context.turn_finished(round_number, finish_reason)
                if hasattr(context, "turn_output"):
                    context.turn_output(round_number, "".join(round_text), tool_calls)

            if not tool_calls:
                if answer_round:
                    for piece in round_text:
                        answer_parts.append(piece)
                        yield TextDelta(piece, round_number)
                if not "".join(round_text).strip():
                    raise EmptyModelResponse("The model returned an empty response.")
                yield AgentFinished("".join(answer_parts))
                return

            if answer_round:
                logger.warning(
                    "Maximum tool-use rounds reached (%s). "
                    "Rejecting %s additional tool call(s).",
                    max_rounds,
                    len(tool_calls),
                )
                reply = NO_PROGRESS_REPLY if stalled else ROUND_LIMIT_REPLY
                answer_parts.append(reply)
                yield TextDelta(reply, round_number)
                yield AgentFinished("".join(answer_parts), hit_round_limit=True)
                return

            calls = [
                (call.id or f"solomon_tool_{round_index}_{position}", call)
                for position, call in enumerate(tool_calls)
            ]
            messages.append({
                "role": "assistant",
                "content": "".join(round_text) or None,
                "tool_calls": [
                    {
                        "id": call_id,
                        "type": "function",
                        "function": {"name": call.name, "arguments": call.arguments},
                    }
                    for call_id, call in calls
                ],
            })

            for call_id, call in calls:
                yield ToolStarted(call_id, call.name, call.arguments, round_number)

                tool_call = {
                    "id": call_id,
                    "type": "function",
                    "function": {"name": call.name, "arguments": call.arguments},
                }
                recorded = (context.recorded_result(tool_call, call_id, round_number)
                            if context and executed_tool_calls < max_tool_calls else None)
                if executed_tool_calls >= max_tool_calls:
                    content = json.dumps({"ok": False, "error": TOOL_LIMIT_ERROR})
                elif recorded is not None:
                    # The ledger already holds this call's outcome: not run, not approved again.
                    content = recorded
                    executed_tool_calls += 1
                else:
                    ticket = approvals.request(tool_call, call_id) if approvals else None
                    if ticket is None:
                        content = run_tool(tool_call, call_id, round_number)
                    else:
                        pending_ticket = ticket
                        if context and hasattr(context, "approval_requested"):
                            context.approval_requested(call_id, call.name, ticket.id)
                        yield ApprovalRequested(
                            approval_id=ticket.id,
                            call_id=call_id,
                            name=call.name,
                            risk_level=ticket.risk_level,
                            reason=ticket.policy_rule,
                            arguments_preview=ticket.arguments_preview,
                            expires_in_s=int(approvals.timeout_s),
                            round=round_number,
                        )
                        outcome = approvals.wait(ticket)
                        pending_ticket = None
                        if context and hasattr(context, "approval_resolved"):
                            context.approval_resolved(call_id, getattr(outcome.status, "value", outcome.status))
                        yield ApprovalResolved(
                            approval_id=ticket.id,
                            call_id=call_id,
                            name=call.name,
                            status=getattr(outcome.status, "value", outcome.status),
                            round=round_number,
                        )
                        content = run_tool(tool_call, call_id, round_number, outcome)
                    executed_tool_calls += 1

                messages.append({
                    "role": "tool",
                    "tool_call_id": call_id,
                    "name": call.name,
                    "content": content,
                })
                yield ToolFinished(call_id, call.name, content, round_number)

            logger.info(
                "Agent round %s completed; tool calls executed: %s",
                round_number,
                executed_tool_calls,
            )
            yield RoundFinished(round_number)
            if context:
                yield from context.round_finished(messages, round_number, executed_tool_calls)

        raise RuntimeError("Unexpected agent loop termination.")  # pragma: no cover

    finally:
        if pending_ticket is not None and approvals is not None:
            approvals.cancel(pending_ticket)
        if turn is not None:
            try:
                turn.close()
            except Exception:
                logger.warning("Could not close model stream")
        if reservation is not None:
            reservation.release()
