"""LLM Gateway (roadmap 4.4): serialised model turns and typed model errors.

Acceptance: parallel requests are serialised; a model that is down gives
``MODEL_UNAVAILABLE``.
"""

from __future__ import annotations

import socket
import threading
import time

import httpx2 as httpx
import openai
import pytest

import api
from llm import ErrorCode, LLMError, LLMGateway, classify
from llm.errors import overflow_details
from tests.fakes.fake_llm import FakeChatClient, parse_sse, reply

pytestmark = pytest.mark.unit

REQUEST = httpx.Request("POST", "http://127.0.0.1:8080/v1/chat/completions")
HISTORY = [{"role": "user", "content": "Hello"}]


def status_error(status: int, text: str) -> openai.APIStatusError:
    response = httpx.Response(status, request=REQUEST, json={"error": {"message": text}})
    return openai.APIStatusError(text, response=response, body={"error": {"message": text}})


# ---------------------------------------------------------------------------
# Classification
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("error", "code", "retryable"),
    [
        (openai.APIConnectionError(request=REQUEST), ErrorCode.MODEL_UNAVAILABLE, True),
        (httpx.ConnectError("refused"), ErrorCode.MODEL_UNAVAILABLE, True),
        (httpx.RemoteProtocolError("peer closed connection"), ErrorCode.MODEL_UNAVAILABLE, True),
        (openai.APITimeoutError(request=REQUEST), ErrorCode.MODEL_TIMEOUT, True),
        (httpx.ReadTimeout("slow"), ErrorCode.MODEL_TIMEOUT, True),
        (status_error(503, "Loading model"), ErrorCode.MODEL_UNAVAILABLE, True),
        (status_error(400, "the request exceeds the available context size, try increasing it"),
         ErrorCode.CONTEXT_OVERFLOW, False),
        (status_error(400, "invalid tool schema"), ErrorCode.MODEL_ERROR, True),
        (status_error(500, "internal server error"), ErrorCode.MODEL_ERROR, True),
        (RuntimeError("bug"), ErrorCode.INTERNAL_ERROR, False),
    ],
)
def test_classify(error, code, retryable):
    typed = classify(error)

    assert typed.code is code
    assert typed.retryable is retryable
    assert typed.body() == {"code": code.value, "message": typed.message, "retryable": retryable}
    assert typed.message and "bug" not in typed.message  # causes stay in the log


# The body llama-server b13326 sends for an oversized prompt (recorded 2026-12-18).
LLAMA_OVERFLOW = {"error": {
    "code": 400, "type": "exceed_context_size_error", "n_prompt_tokens": 9000, "n_ctx": 8192,
    "message": "request (9000 tokens) exceeds the available context size (8192 tokens), try increasing it",
}}


def test_classify_reads_llama_servers_structured_overflow():
    response = httpx.Response(400, request=REQUEST, json=LLAMA_OVERFLOW)
    error = openai.BadRequestError("Error code: 400", response=response, body=LLAMA_OVERFLOW["error"])

    assert overflow_details(error) == {"n_prompt_tokens": 9000, "n_ctx": 8192}
    typed = classify(error)
    assert typed.code is ErrorCode.CONTEXT_OVERFLOW
    assert "9000" in typed.cause and "9000" not in typed.message


def test_other_bad_requests_have_no_overflow_details():
    assert overflow_details(status_error(400, "invalid tool schema")) is None
    assert overflow_details(RuntimeError("x")) is None


def test_classify_keeps_a_typed_error():
    error = LLMError(ErrorCode.MODEL_BUSY)
    assert classify(error) is error


def test_http_statuses():
    assert {code: LLMError(code).http_status for code in ErrorCode} == {
        ErrorCode.MODEL_UNAVAILABLE: 503,
        ErrorCode.MODEL_BUSY: 503,
        ErrorCode.MODEL_TIMEOUT: 504,
        ErrorCode.CONTEXT_OVERFLOW: 413,
        ErrorCode.CONTEXT_CHECKPOINT_FAILED: 500,
        ErrorCode.CONTEXT_RESTORE_FAILED: 500,
        ErrorCode.MODEL_ERROR: 502,
        ErrorCode.TASK_CANCELLED: 409,
        ErrorCode.BUDGET_EXCEEDED: 422,
        ErrorCode.UNSUPPORTED_TASK: 422,
        ErrorCode.INTERNAL_ERROR: 500,
    }


# ---------------------------------------------------------------------------
# Gateway slots
# ---------------------------------------------------------------------------


def test_reserve_and_release():
    gateway = LLMGateway(concurrency=1, queue_timeout_s=1)

    first = gateway.reserve()
    second = gateway.reserve()

    assert first.ready and not second.ready
    assert gateway.stats()["active"] == 1
    first.release()
    first.release()  # idempotent
    second.wait()
    assert second.ready and gateway.stats()["active"] == 1
    second.release()
    assert gateway.stats() == {
        "concurrency": 1, "active": 0, "waiting": 0, "queue_timeout_s": 1,
        "turns": 2, "waited": 1, "busy": 0,
    }


def test_queue_timeout_is_model_busy():
    gateway = LLMGateway(concurrency=1, queue_timeout_s=0.2)
    held = gateway.reserve()

    waiting = gateway.reserve()
    started = time.monotonic()
    with pytest.raises(LLMError) as excinfo:
        waiting.wait()

    assert excinfo.value.code is ErrorCode.MODEL_BUSY
    assert excinfo.value.retryable
    assert 0.15 < time.monotonic() - started < 2
    waiting.release()  # never acquired: must not free the held slot
    assert gateway.stats()["active"] == 1 and gateway.stats()["busy"] == 1
    held.release()


def test_concurrency_two_allows_two_turns():
    gateway = LLMGateway(concurrency=2, queue_timeout_s=1)
    assert gateway.reserve().ready and gateway.reserve().ready
    assert not gateway.reserve().ready


@pytest.mark.parametrize(("concurrency", "timeout"), [(0, 1), (1, 0)])
def test_invalid_limits(concurrency, timeout):
    with pytest.raises(ValueError):
        LLMGateway(concurrency=concurrency, queue_timeout_s=timeout)


# ---------------------------------------------------------------------------
# Through the API
# ---------------------------------------------------------------------------


class SlowClient(FakeChatClient):
    """Thread-safe fake whose streams are slow and count open model streams."""

    def __init__(self, turns, delay_s=0.02):
        super().__init__(turns)
        self.lock = threading.Lock()
        self.delay_s = delay_s
        self.open_streams = 0
        self.max_open = 0

    def _create(self, **kwargs):
        with self.lock:
            stream = super()._create(**kwargs)
            self.open_streams += 1
            self.max_open = max(self.max_open, self.open_streams)
        client = self
        inner_close = stream.close
        chunks = list(stream._chunks)

        def slow_iter():
            for chunk in chunks:
                time.sleep(client.delay_s)
                yield chunk

        return _Wrapped(stream, slow_iter, inner_close, client)


class _Wrapped:
    def __init__(self, stream, iterate, inner_close, client):
        self._iterate, self._inner_close, self._client = iterate, inner_close, client
        self._closed = False

    def __iter__(self):
        return self._iterate()

    def close(self):
        if not self._closed:
            self._closed = True
            self._inner_close()
            with self._client.lock:
                self._client.open_streams -= 1


@pytest.fixture
def gateway(monkeypatch):
    def _install(client, *, concurrency=1, queue_timeout_s=10):
        monkeypatch.setattr(api, "client", client)
        gateway = LLMGateway(concurrency=concurrency, queue_timeout_s=queue_timeout_s)
        monkeypatch.setattr(api, "LLM_GATEWAY", gateway)
        return gateway

    return _install


def run_streams(count: int) -> list[list[dict]]:
    results: list[list[dict]] = [[] for _ in range(count)]

    def worker(index: int) -> None:
        results[index] = parse_sse(list(api.stream_model_response(history=HISTORY)))

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    return results


def answer(events: list[dict]) -> str:
    return "".join(event["token"] for event in events if "token" in event)


def test_parallel_requests_are_serialised(gateway):
    client = SlowClient([reply(f"Answer number {i}.") for i in range(3)])
    limiter = gateway(client)

    results = run_streams(3)

    assert client.max_open == 1
    assert sorted(answer(events) for events in results) == [f"Answer number {i}." for i in range(3)]
    waiting = [e for events in results for e in events if e.get("status") == "waiting_for_model"]
    assert len(waiting) >= 1
    assert waiting[0] == {"type": "agent_status", "status": "waiting_for_model",
                          "message": "Waiting for the model (busy with another chat)", "round": 1}
    assert limiter.stats()["active"] == 0 and limiter.stats()["turns"] == 3


def test_concurrency_setting_allows_parallel_turns(gateway):
    client = SlowClient([reply(f"Answer {i}.") for i in range(2)], delay_s=0.05)
    gateway(client, concurrency=2)

    run_streams(2)

    assert client.max_open == 2


def test_busy_model_gives_model_busy(gateway):
    limiter = gateway(SlowClient([reply("Never sent.")]), queue_timeout_s=0.2)
    held = limiter.reserve()

    events = parse_sse(list(api.stream_model_response(history=HISTORY)))

    assert events[-1]["type"] == "error"
    assert events[-1]["code"] == "MODEL_BUSY" and events[-1]["retryable"] is True
    assert any(event.get("status") == "waiting_for_model" for event in events)
    held.release()
    assert limiter.stats()["active"] == 0


def test_slot_is_released_after_a_model_error(gateway):
    from tests.fakes.fake_llm import failure

    limiter = gateway(FakeChatClient([failure(openai.APIConnectionError(request=REQUEST))]))

    with pytest.raises(LLMError):
        api.generate_reply(HISTORY)

    assert limiter.stats()["active"] == 0


def test_slot_is_released_when_the_client_disconnects(gateway):
    limiter = gateway(FakeChatClient([reply("A long answer that nobody reads.")]))
    generator = api.stream_model_response(history=HISTORY)

    next(generator)  # thinking
    next(generator)  # first token: the turn is open
    assert limiter.stats()["active"] == 1
    generator.close()

    assert limiter.stats()["active"] == 0


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def test_model_down_is_model_unavailable(gateway):
    """A real OpenAI client against a closed port, as when llama-server is down."""

    client = openai.OpenAI(
        base_url=f"http://127.0.0.1:{free_port()}/v1",
        api_key="local",
        timeout=openai.Timeout(300.0, connect=5.0),
        max_retries=0,
    )
    gateway(client)

    started = time.monotonic()
    events = parse_sse(list(api.stream_model_response(history=HISTORY)))
    with pytest.raises(LLMError) as excinfo:
        api.generate_reply(HISTORY)

    assert time.monotonic() - started < 5
    assert events[-1]["code"] == "MODEL_UNAVAILABLE"
    assert excinfo.value.code is ErrorCode.MODEL_UNAVAILABLE


def test_http_model_down(gateway):
    from tests.api_client import api_client
    from tests.fakes.fake_llm import failure

    gateway(FakeChatClient([failure(openai.APIConnectionError(request=REQUEST))]))

    response = api_client().post("/temporary-chat", json={"content": "Hello"})

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "MODEL_UNAVAILABLE"
    assert response.headers["retry-after"] == "30"


def test_api_client_settings():
    assert api.client.max_retries == 0
    assert api.client.timeout.connect == 5.0
    assert api.client.timeout.read == 300.0
    assert api.LLM_GATEWAY.concurrency == api.SETTINGS.llm_concurrency

