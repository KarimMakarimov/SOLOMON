"""Time-budget enforcement in ToolExecutor (roadmap task 2.2)."""

import json
import logging
import threading
import time

import pytest

from tools import RiskLevel, ToolErrorCode, ToolExecutor, ToolRegistry, ToolSpec


pytestmark = pytest.mark.unit

SCHEMA = {"type": "object", "properties": {}, "additionalProperties": False}


def _spec(name, handler, timeout_s):
    return ToolSpec(
        name=name,
        description="Test tool.",
        input_schema=SCHEMA,
        handler=handler,
        risk_level=RiskLevel.LOW,
        timeout_s=timeout_s,
    )


@pytest.fixture
def release():
    """Event that unblocks hanging handlers; always set at teardown."""

    event = threading.Event()
    yield event
    event.set()


def _wait_until(predicate, timeout=2.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


def test_fast_handler_within_budget():
    executor = ToolExecutor(ToolRegistry([_spec("fast", lambda a: {"v": 1}, 1.0)]))
    result = executor.execute("fast", {})
    assert result.ok
    assert result.result == {"v": 1}


def test_handler_runs_in_worker_thread():
    names = []
    executor = ToolExecutor(ToolRegistry([
        _spec("who", lambda a: names.append(threading.current_thread().name) or {}, 1.0)
    ]))
    assert executor.execute("who", {}).ok
    assert names[0].startswith("solomon-tool")


def test_slow_handler_times_out_promptly(release):
    executor = ToolExecutor(ToolRegistry([_spec("slow", lambda a: release.wait(10) and {}, 0.2)]))

    started = time.monotonic()
    result = executor.execute("slow", {})
    elapsed = time.monotonic() - started

    assert not result.ok
    assert result.error.code == ToolErrorCode.TIMEOUT
    assert result.to_model_payload() == {
        "ok": False,
        "error": "Tool 'slow' did not finish within 0.2 seconds.",
    }
    assert 0.2 <= elapsed < 1.0
    assert executor.abandoned_runs == 1

    release.set()
    assert _wait_until(lambda: executor.abandoned_runs == 0)


def test_abandoned_completion_is_audited(release, caplog):
    executor = ToolExecutor(ToolRegistry([_spec("slow", lambda a: release.wait(10) and {}, 0.1)]))
    with caplog.at_level(logging.INFO, logger="solomon.audit"):
        executor.execute("slow", {}, call_id="late-1")
        release.set()
        assert _wait_until(lambda: executor.abandoned_runs == 0)

    events = [json.loads(r.getMessage()) for r in caplog.records if r.name == "solomon.audit"]
    assert events[0]["event"] == "tool_call"
    assert events[0]["error_code"] == "TIMEOUT"
    assert events[1] == {
        "event": "abandoned_tool_call_finished",
        "call_id": "late-1",
        "tool": "slow",
        "ok": True,
        "error_type": None,
    }


def test_queued_call_is_cancelled_and_never_runs(release):
    ran = []
    executor = ToolExecutor(
        ToolRegistry([
            _spec("blocker", lambda a: release.wait(10) and {}, 0.1),
            _spec("queued", lambda a: ran.append(True) or {}, 0.2),
        ]),
        max_workers=1,
    )

    assert executor.execute("blocker", {}).error.code == ToolErrorCode.TIMEOUT
    # The only worker is still busy with the abandoned blocker.
    queued = executor.execute("queued", {})
    assert queued.error.code == ToolErrorCode.TIMEOUT

    release.set()
    assert _wait_until(lambda: executor.abandoned_runs == 0)
    time.sleep(0.1)
    assert ran == []  # cancelled before start: no hidden side effects


def test_worker_freed_after_abandoned_run_finishes(release):
    executor = ToolExecutor(
        ToolRegistry([
            _spec("blocker", lambda a: release.wait(10) and {}, 0.1),
            _spec("fast", lambda a: {"v": 2}, 1.0),
        ]),
        max_workers=1,
    )
    executor.execute("blocker", {})
    release.set()
    assert _wait_until(lambda: executor.abandoned_runs == 0)
    assert executor.execute("fast", {}).ok


def test_handler_errors_still_classified_from_worker():
    def bad(arguments):
        raise ValueError("bad input")

    def broken(arguments):
        raise RuntimeError("boom")

    executor = ToolExecutor(ToolRegistry([_spec("bad", bad, 1.0), _spec("broken", broken, 1.0)]))
    assert executor.execute("bad", {}).error.code == ToolErrorCode.TOOL_ERROR
    assert executor.execute("broken", {}).error.code == ToolErrorCode.INTERNAL_ERROR


def test_handler_raising_timeout_error_is_internal_error():
    def handler(arguments):
        raise TimeoutError("socket timeout inside the tool")

    executor = ToolExecutor(ToolRegistry([_spec("net", handler, 1.0)]))
    result = executor.execute("net", {})
    assert result.error.code == ToolErrorCode.INTERNAL_ERROR
    assert executor.abandoned_runs == 0


def test_parallel_calls_use_separate_workers():
    barrier = threading.Barrier(2, timeout=1)
    executor = ToolExecutor(
        ToolRegistry([_spec("pair", lambda a: barrier.wait() is not None and {}, 2.0)]),
        max_workers=2,
    )
    results = []
    threads = [threading.Thread(target=lambda: results.append(executor.execute("pair", {}))) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(3)
    assert [r.ok for r in results] == [True, True]


@pytest.mark.parametrize("workers", [0, -1, 1.5])
def test_invalid_worker_count(workers):
    with pytest.raises(ValueError):
        ToolExecutor(ToolRegistry(), max_workers=workers)


def test_default_tools_have_budgets_above_internal_limits(registry):
    # The Excel validator stops LibreOffice after 120 s; the executor budget
    # must leave room for that internal limit to act first.
    assert registry.get("validate_excel_workbook").timeout_s > 120
