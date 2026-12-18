"""One model turn, requested with or without streaming.

Both kinds expose the same shape to the agent loop: iterate to receive the
assistant text in pieces, then read ``tool_calls``; ``close()`` releases the
underlying HTTP stream. Reasoning (``reasoning_content``) is never read.

With an ``LLMGateway`` (roadmap 4.4) a turn holds a model slot from
``reserve()`` until ``close()``, and every failure of the model call, also
in the middle of a stream, is raised as a typed ``LLMError``.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Any, Iterator, Protocol

from llm.errors import classify


@dataclass
class ModelToolCall:
    """A tool call requested by the model. ``id`` may be empty."""

    id: str
    name: str
    arguments: str


@dataclass(frozen=True)
class ModelSettings:
    """Fixed request parameters for every agent turn.

    ``extra_body`` carries model-specific fields from the model profile
    (``llm.profiles``), e.g. ``chat_template_kwargs``. ``max_tokens`` is set
    per turn by the Context Manager (roadmap 5.1); ``None`` sends no limit.
    """

    model: str
    tools: list[dict[str, Any]]
    temperature: float = 0.7
    tool_choice: str = "auto"
    extra_body: dict[str, Any] | None = None


def _request(settings: ModelSettings, messages: list[dict[str, Any]], max_tokens: int | None) -> dict[str, Any]:
    request: dict[str, Any] = {
        "model": settings.model,
        "messages": messages,
        "temperature": settings.temperature,
    }
    if settings.tools:
        # An agent without tools (5.3) sends none: an empty list is invalid for OpenAI-style servers.
        request["tools"] = settings.tools
        request["tool_choice"] = settings.tool_choice
    if max_tokens is not None:
        request["max_tokens"] = max_tokens
    if settings.extra_body:
        request["extra_body"] = settings.extra_body
    return request


class ModelTurn(Protocol):
    tool_calls: list[ModelToolCall]

    def __iter__(self) -> Iterator[str]: ...

    def close(self) -> None: ...


class BlockingTurn:
    """``stream=False``: the whole message arrives in one response."""

    def __init__(self, client: Any, settings: ModelSettings, messages: list[dict[str, Any]],
                 max_tokens: int | None = None):
        response = client.chat.completions.create(**_request(settings, messages, max_tokens))
        self.finish_reason = response.choices[0].finish_reason
        message = response.choices[0].message
        self._content = message.content or ""
        self.tool_calls = [
            ModelToolCall(
                id=call.id or "",
                name=call.function.name or "",
                arguments=call.function.arguments or "",
            )
            for call in (message.tool_calls or [])
        ]

    def __iter__(self) -> Iterator[str]:
        if self._content:
            yield self._content

    def close(self) -> None:
        pass


@dataclass
class _PartialCall:
    id: str = ""
    name: str = ""
    arguments: str = ""


class StreamingTurn:
    """``stream=True``: text tokens and tool-call fragments arrive in chunks.

    llama-server sends a tool call's id and name first and its arguments in
    later fragments, keyed by ``index``; fragments are concatenated.
    """

    def __init__(self, client: Any, settings: ModelSettings, messages: list[dict[str, Any]],
                 max_tokens: int | None = None):
        self._stream = client.chat.completions.create(**_request(settings, messages, max_tokens), stream=True)
        self.finish_reason: str | None = None
        self._partial: dict[int, _PartialCall] = {}
        self.tool_calls: list[ModelToolCall] = []

    def __iter__(self) -> Iterator[str]:
        for chunk in self._stream:
            if not chunk.choices:
                continue
            if chunk.choices[0].finish_reason:
                self.finish_reason = chunk.choices[0].finish_reason
            delta = chunk.choices[0].delta
            if delta.content:
                yield delta.content
            for fragment in delta.tool_calls or []:
                self._collect(fragment)

        self.tool_calls = [
            ModelToolCall(id=part.id, name=part.name, arguments=part.arguments)
            for _, part in sorted(self._partial.items())
        ]

    def _collect(self, fragment: Any) -> None:
        index = fragment.index if fragment.index is not None else 0
        part = self._partial.setdefault(index, _PartialCall())
        if fragment.id:
            part.id = fragment.id
        function = fragment.function
        if function is not None:
            if function.name:
                part.name += function.name
            if function.arguments:
                part.arguments += function.arguments

    def close(self) -> None:
        self._stream.close()


class _FreeSlot:
    """Reservation used without a gateway: always ready, nothing to release."""

    ready = True

    def wait(self) -> None:
        pass

    def release(self) -> None:
        pass


class _GuardedTurn:
    """Classifies errors while the turn is read and frees its slot on ``close()``."""

    def __init__(self, turn: ModelTurn, reservation: Any) -> None:
        self._turn = turn
        self._reservation = reservation

    @property
    def tool_calls(self) -> list[ModelToolCall]:
        return self._turn.tool_calls

    @property
    def finish_reason(self) -> str | None:
        return getattr(self._turn, "finish_reason", None)

    def __iter__(self) -> Iterator[str]:
        try:
            yield from self._turn
        except GeneratorExit:
            raise
        except Exception as error:
            raise classify(error) from error

    def close(self) -> None:
        try:
            self._turn.close()
        finally:
            self._reservation.release()


@dataclass
class ChatModel:
    """Opens model turns on an OpenAI-compatible client."""

    client: Any
    settings: ModelSettings
    stream: bool = field(default=False)
    gateway: Any = None  # llm.LLMGateway; None: no concurrency limit

    def reserve(self) -> Any:
        """A model slot for the next turn; ``ready`` False means wait first."""

        return self.gateway.reserve() if self.gateway is not None else _FreeSlot()

    def open_turn(self, messages: list[dict[str, Any]], reservation: Any = None,
                  max_tokens: int | None = None, tool_choice: str | None = None) -> ModelTurn:
        """Start a turn; it owns ``reservation`` (released on close or failure).

        ``tool_choice="none"`` asks for an answer without tool calls (5.8).
        """

        reservation = reservation or _FreeSlot()
        turn_type = StreamingTurn if self.stream else BlockingTurn
        settings = self.settings if tool_choice is None else replace(self.settings, tool_choice=tool_choice)
        try:
            turn = turn_type(self.client, settings, messages, max_tokens)
        except Exception as error:
            reservation.release()
            raise classify(error) from error
        return _GuardedTurn(turn, reservation)
