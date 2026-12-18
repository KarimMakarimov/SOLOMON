"""Scripted stand-in for the OpenAI client used by ``api.py``.

``FakeChatClient`` replays a fixed script of model turns through
``client.chat.completions.create`` without any network access. It supports
both call styles used by the agent:

* ``stream=False`` returns a real ``openai`` ``ChatCompletion`` object;
* ``stream=True`` returns an iterable of real ``ChatCompletionChunk`` objects
  shaped like llama-server output: a role chunk, ``reasoning_content``
  chunks, text tokens, tool calls split into fragments (name and id first,
  then argument pieces), a ``finish_reason`` chunk and a trailing usage chunk
  with no choices.

Every request is recorded (a deep copy of ``messages`` plus the other
arguments) so tests can assert exactly what the agent sent to the model.

Example::

    fake = FakeChatClient([
        tool_turn(call("calculate_area", {"width": 2, "height": 3}, id="c1")),
        reply("The area is 6."),
    ])
    monkeypatch.setattr(api, "client", fake)
"""

from __future__ import annotations

import copy
import json
import re
from dataclasses import dataclass, field
from typing import Any, Iterator, Sequence

from openai.types.chat import ChatCompletion, ChatCompletionChunk


_MISSING = object()


@dataclass(frozen=True)
class FakeToolCall:
    """One tool call the scripted model makes."""

    name: str
    arguments: str = "{}"
    # ``None`` means the model sent no id (the field is omitted).
    id: str | None = None


@dataclass(frozen=True)
class FakeTurn:
    """One scripted model response.

    ``tokens`` is the assistant text, already split into the chunks a
    streaming client receives. ``error`` is raised by ``create()`` instead of
    returning a response. ``fail_after_chunks`` makes a streaming response
    raise ``stream_error`` after that many chunks were delivered.
    """

    tokens: tuple[str, ...] = ()
    tool_calls: tuple[FakeToolCall, ...] = ()
    reasoning: str = ""
    error: BaseException | None = None
    fail_after_chunks: int | None = None
    stream_error: BaseException | None = None

    @property
    def text(self) -> str:
        return "".join(self.tokens)


def tokenize(text: str) -> tuple[str, ...]:
    """Split text into word-like tokens: ``"a b."`` → ``("a", " b.")``."""

    return tuple(re.findall(r"\s*\S+|\s+", text))


def call(name: str, arguments: Any = None, *, id: str | None = None) -> FakeToolCall:
    """Build a tool call; dict/list arguments are JSON-encoded."""

    if arguments is None:
        arguments = {}
    if not isinstance(arguments, str):
        arguments = json.dumps(arguments)
    return FakeToolCall(name=name, arguments=arguments, id=id)


def reply(text: str, *, reasoning: str = "") -> FakeTurn:
    """A final answer with no tool calls."""

    return FakeTurn(tokens=tokenize(text), reasoning=reasoning)


def tool_turn(*calls: FakeToolCall, text: str = "", reasoning: str = "") -> FakeTurn:
    """A response that requests one or more tool calls."""

    return FakeTurn(tokens=tokenize(text), tool_calls=tuple(calls), reasoning=reasoning)


def failure(error: BaseException) -> FakeTurn:
    """``create()`` raises ``error`` (e.g. connection refused)."""

    return FakeTurn(error=error)


@dataclass
class FakeRequest:
    """What the agent passed to ``create()``."""

    messages: list[dict[str, Any]]
    stream: bool
    kwargs: dict[str, Any]


class ScriptExhausted(AssertionError):
    """The agent asked the model for more turns than the script holds."""


class FakeStream:
    """Iterable stream with ``close()``, like ``openai.Stream``."""

    def __init__(self, chunks: Sequence[ChatCompletionChunk], turn: FakeTurn) -> None:
        self._chunks = list(chunks)
        self._turn = turn
        self.delivered = 0
        self.closed = False

    def __iter__(self) -> Iterator[ChatCompletionChunk]:
        for chunk in self._chunks:
            if self.closed:
                return
            if (
                self._turn.fail_after_chunks is not None
                and self.delivered >= self._turn.fail_after_chunks
            ):
                raise self._turn.stream_error or RuntimeError("stream broken")
            self.delivered += 1
            yield chunk

    def close(self) -> None:
        self.closed = True


@dataclass
class _Completions:
    owner: "FakeChatClient"

    def create(self, **kwargs: Any) -> Any:
        return self.owner._create(**kwargs)


@dataclass
class _Chat:
    completions: _Completions


@dataclass
class FakeChatClient:
    """Replays ``script`` one turn per ``chat.completions.create`` call."""

    script: list[FakeTurn]
    requests: list[FakeRequest] = field(default_factory=list)
    streams: list[FakeStream] = field(default_factory=list)
    argument_fragment_size: int = 7

    def __post_init__(self) -> None:
        self.script = list(self.script)
        self._position = 0
        self.chat = _Chat(_Completions(self))

    # -- inspection -------------------------------------------------------

    @property
    def remaining(self) -> int:
        return len(self.script) - self._position

    def assert_finished(self) -> None:
        """Every scripted turn was consumed, and no extra one was asked for."""

        assert self.remaining == 0, f"{self.remaining} scripted turn(s) not used"

    def with_options(self, **options: Any) -> "FakeChatClient":
        """Like ``OpenAI.with_options`` (used by the planner and summarizer): same client."""

        return self

    # -- create() ---------------------------------------------------------

    def _create(
        self,
        *,
        messages: list[dict[str, Any]],
        stream: bool = False,
        **kwargs: Any,
    ) -> Any:
        self.requests.append(
            FakeRequest(messages=copy.deepcopy(messages), stream=stream, kwargs=kwargs)
        )
        if self._position >= len(self.script):
            raise ScriptExhausted(
                f"model called {len(self.requests)} times; script has {len(self.script)} turns"
            )
        turn = self.script[self._position]
        self._position += 1

        if turn.error is not None:
            raise turn.error
        if stream:
            fake_stream = FakeStream(self._chunks(turn), turn)
            self.streams.append(fake_stream)
            return fake_stream
        return self._completion(turn)

    # -- response builders ------------------------------------------------

    def _completion(self, turn: FakeTurn) -> ChatCompletion:
        message: dict[str, Any] = {"role": "assistant", "content": turn.text or None}
        if turn.reasoning:
            message["reasoning_content"] = turn.reasoning
        if turn.tool_calls:
            message["tool_calls"] = [
                {
                    **({"id": tc.id} if tc.id is not None else {"id": ""}),
                    "type": "function",
                    "function": {"name": tc.name, "arguments": tc.arguments},
                }
                for tc in turn.tool_calls
            ]
        return ChatCompletion.model_validate({
            "id": f"chatcmpl-fake-{self._position}",
            "object": "chat.completion",
            "created": 0,
            "model": "fake-model",
            "choices": [{
                "index": 0,
                "message": message,
                "finish_reason": "tool_calls" if turn.tool_calls else "stop",
            }],
        })

    def _chunk(self, delta: dict[str, Any], finish_reason: Any = None) -> ChatCompletionChunk:
        return ChatCompletionChunk.model_validate({
            "id": f"chatcmpl-fake-{self._position}",
            "object": "chat.completion.chunk",
            "created": 0,
            "model": "fake-model",
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
        })

    def _chunks(self, turn: FakeTurn) -> list[ChatCompletionChunk]:
        chunks = [self._chunk({"role": "assistant", "content": None})]

        for piece in tokenize(turn.reasoning):
            chunks.append(self._chunk({"reasoning_content": piece}))

        for token in turn.tokens:
            chunks.append(self._chunk({"content": token}))

        size = self.argument_fragment_size
        for index, tool_call in enumerate(turn.tool_calls):
            head: dict[str, Any] = {
                "index": index,
                "type": "function",
                "function": {"name": tool_call.name, "arguments": ""},
            }
            if tool_call.id is not None:
                head["id"] = tool_call.id
            chunks.append(self._chunk({"tool_calls": [head]}))
            arguments = tool_call.arguments
            for start in range(0, len(arguments), size):
                chunks.append(self._chunk({"tool_calls": [{
                    "index": index,
                    "function": {"arguments": arguments[start:start + size]},
                }]}))

        chunks.append(self._chunk({}, "tool_calls" if turn.tool_calls else "stop"))
        chunks.append(ChatCompletionChunk.model_validate({
            "id": f"chatcmpl-fake-{self._position}",
            "object": "chat.completion.chunk",
            "created": 0,
            "model": "fake-model",
            "choices": [],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        }))
        return chunks


def parse_sse(events: Sequence[str]) -> list[dict[str, Any]]:
    """Decode ``make_sse_event`` strings, checking the wire framing."""

    decoded = []
    for raw in events:
        assert raw.startswith("data: ") and raw.endswith("\n\n"), raw
        decoded.append(json.loads(raw[len("data: "):-2]))
    return decoded
