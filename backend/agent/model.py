"""One model turn, requested with or without streaming.

Both kinds expose the same shape to the agent loop: iterate to receive the
assistant text in pieces, then read ``tool_calls``; ``close()`` releases the
underlying HTTP stream. Reasoning (``reasoning_content``) is never read.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterator, Protocol


@dataclass
class ModelToolCall:
    """A tool call requested by the model. ``id`` may be empty."""

    id: str
    name: str
    arguments: str


@dataclass(frozen=True)
class ModelSettings:
    """Fixed request parameters for every agent turn."""

    model: str
    tools: list[dict[str, Any]]
    temperature: float = 0.7
    tool_choice: str = "auto"


class ModelTurn(Protocol):
    tool_calls: list[ModelToolCall]

    def __iter__(self) -> Iterator[str]: ...

    def close(self) -> None: ...


class BlockingTurn:
    """``stream=False``: the whole message arrives in one response."""

    def __init__(self, client: Any, settings: ModelSettings, messages: list[dict[str, Any]]):
        response = client.chat.completions.create(
            model=settings.model,
            messages=messages,
            tools=settings.tools,
            tool_choice=settings.tool_choice,
            temperature=settings.temperature,
        )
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

    def __init__(self, client: Any, settings: ModelSettings, messages: list[dict[str, Any]]):
        self._stream = client.chat.completions.create(
            model=settings.model,
            messages=messages,
            tools=settings.tools,
            tool_choice=settings.tool_choice,
            temperature=settings.temperature,
            stream=True,
        )
        self._partial: dict[int, _PartialCall] = {}
        self.tool_calls: list[ModelToolCall] = []

    def __iter__(self) -> Iterator[str]:
        for chunk in self._stream:
            if not chunk.choices:
                continue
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


@dataclass
class ChatModel:
    """Opens model turns on an OpenAI-compatible client."""

    client: Any
    settings: ModelSettings
    stream: bool = field(default=False)

    def open_turn(self, messages: list[dict[str, Any]]) -> ModelTurn:
        turn_type = StreamingTurn if self.stream else BlockingTurn
        return turn_type(self.client, self.settings, messages)
