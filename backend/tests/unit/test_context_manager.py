"""Context Manager (roadmap 5.1): budget, composition, ledger, checkpoints, handoff, recovery.

No network, database or llama-server: token counts come from
``FakeTokenCounter``, the model from ``FakeChatClient`` and storage from
``InMemoryContextStore``. The PostgreSQL store runs the same contract in
``tests/integration/test_context_store.py``.
"""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace

import pytest

from agent import AgentFinished, ChatModel, ContextCompacted, ModelSettings, run_agent
from context import (
    CheckpointInvalid,
    ContextBudget,
    ContextComposer,
    ContextManager,
    InMemoryContextStore,
    Sections,
    TaskRecord,
    build_checkpoint,
    render_state,
    validate_checkpoint,
)
from context.checkpoint import body_digest, short_ref, to_record
from context.ledger import DEDUPLICATED_NOTE, OUTCOME_UNKNOWN, ExecutionLedger, LedgerError
from context.store import ExecutionRecord
from context.summarizer import sanitize
from llm.errors import ErrorCode, LLMError
from llm.profiles import profile_for
from settings import load_settings
from tests.fakes.fake_llm import FakeChatClient, call, reply, tool_turn
from tests.fakes.fake_tokens import FakeTokenCounter
from tools import ToolError, ToolErrorCode, ToolExecutor, ToolResult, ToolSpec, build_default_registry
from tools.spec import RiskLevel

pytestmark = pytest.mark.unit

SYSTEM = "You are SOLOMON."
QWEN = profile_for("Qwen3.5-4B-Q4_K_M.gguf")


def settings(**values):
    environ = {f"SOLOMON_{key.upper()}": str(value) for key, value in values.items()}
    environ.setdefault("SOLOMON_CONTEXT_MODEL_SUMMARY", "off")
    return load_settings(environ)


def no_artifacts(ref):
    return None


# ------------------------------------------------------------------ tools used by the tests

class World:
    """A non-idempotent tool with a visible side effect, and a counter of runs."""

    def __init__(self):
        self.created: list[str] = []

    def create(self, arguments):
        self.created.append(arguments["name"])
        return {"created": arguments["name"], "workbook_id": None}

    def fail_inside(self, arguments):
        raise RuntimeError("disk full")


def registry(world: World):
    reg = build_default_registry()
    reg.register(ToolSpec(
        name="create_thing", description="Create a thing (side effect).",
        input_schema={"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"],
                      "additionalProperties": False},
        handler=world.create, risk_level=RiskLevel.LOW,
    ))
    reg.register(ToolSpec(
        name="broken_thing", description="Fails inside the handler.",
        input_schema={"type": "object", "properties": {}, "additionalProperties": False},
        handler=world.fail_inside, risk_level=RiskLevel.LOW,
    ))
    return reg


def make_manager(*, limit=6000, store=None, counter=None, world=None, summarizer=None, **extra):
    world = world or World()
    reg = registry(world)
    executor = ToolExecutor(reg)

    def execute(tool_call, call_id=None, approval=None):
        function = tool_call["function"]
        return executor.execute(function["name"], function["arguments"], call_id=call_id, approval=approval)

    manager = ContextManager(
        store=store or InMemoryContextStore(),
        counter=counter or FakeTokenCounter(),
        settings=settings(context_limit_tokens=limit, **extra),
        profile=QWEN, lookup=reg.get, execute=execute, resolve=no_artifacts, summarizer=summarizer,
    )
    manager.world = world
    manager.tools = reg.openai_schemas()
    return manager


def run(manager, script, *, request="Do the task", conversation_id=None, history=None, documents=""):
    fake = FakeChatClient(list(script))
    task = manager.start_task(conversation_id=conversation_id, system=SYSTEM, tools=manager.tools,
                              request=request, history=history, documents=documents,
                              max_rounds=25, max_tool_calls=20)
    messages = task.initial_messages()
    model = ChatModel(client=fake, settings=ModelSettings(model="m", tools=manager.tools,
                                                          extra_body=QWEN.extra_body()), stream=True)
    events = []
    try:
        for event in run_agent(messages, model=model, execute_tool=None, max_rounds=25, max_tool_calls=20,
                               context=task):
            events.append(event)
        task.finish("completed")
    except LLMError as error:
        task.finish("failed", error.code.value)
        raise
    return SimpleNamespace(task=task, fake=fake, events=events, store=manager.store)


def averages(count, size=60, start=0):
    return [tool_turn(call("calculate_average", {"values": list(range(i, i + size))}, id=f"avg{i}"),
                      text=f"Step {i}.") for i in range(start, start + count)]


# ================================================================== budget

def test_budget_reserves_output_and_safety():
    budget = ContextBudget.build(n_ctx=32768, settings=settings(context_limit_tokens=6000), profile=QWEN)

    assert (budget.limit, budget.reserve_output, budget.safety) == (6000, 2048, 256)
    assert budget.usable == 6000 - 2048 - 256
    assert budget.compact_at == budget.usable * 75 // 100
    assert budget.max_tokens_for(1000) == 6000 - 1000 - 256
    assert budget.max_tokens_for(budget.usable) == 2048  # never less than the reserve


def test_budget_uses_the_server_context_when_no_limit_is_set():
    budget = ContextBudget.build(n_ctx=32768, settings=settings(), profile=profile_for("gpt-oss-20b-MXFP4.gguf"))
    assert budget.limit == 32768 and budget.reserve_output == 4096


def test_budget_too_small_is_refused():
    with pytest.raises(LLMError) as raised:
        ContextBudget(limit=3000, reserve_output=2048, safety=256, compact_percent=75)
    assert raised.value.code is ErrorCode.INTERNAL_ERROR


def test_profiles():
    assert QWEN.extra_body() == {"chat_template_kwargs": {"enable_thinking": False}}
    assert profile_for("/models/gpt-oss-20b-MXFP4.gguf").extra_body() == {}
    assert profile_for("other.gguf").name == "default"


# ================================================================== composer

def composer(counter=None, keep=2, elide=50):
    return ContextComposer(counter or FakeTokenCounter(), keep_tool_rounds=keep, elide_tool_tokens=elide)


def budget(limit=6000):
    return ContextBudget(limit=limit, reserve_output=2048, safety=256, compact_percent=75)


def test_pinned_overflow_is_refused_before_the_model_is_called():
    with pytest.raises(LLMError) as raised:
        composer().fit(Sections(system=SYSTEM, tools=[], request="x" * 20000), budget())
    assert raised.value.code is ErrorCode.CONTEXT_OVERFLOW
    assert "the message" in raised.value.cause


def test_history_is_kept_newest_first_while_it_fits():
    history = [{"role": "user" if i % 2 == 0 else "assistant", "content": f"{i} " + "w" * 1000}
               for i in range(20)]
    fitted = composer().fit(Sections(system=SYSTEM, tools=[], request="now", history=history), budget())

    kept = [m["content"].split()[0] for m in fitted.messages[1:-1]]
    assert kept and kept == [str(i) for i in range(20 - len(kept), 20)]
    assert fitted.report.history_dropped == 20 - len(kept)
    assert fitted.report.prompt_tokens <= budget().usable
    assert fitted.messages[-1] == {"role": "user", "content": "now"}


def test_documents_are_capped_and_marked():
    counter = FakeTokenCounter()
    fitted = composer(counter).fit(Sections(system=SYSTEM, tools=[], request="q", documents="d" * 40000), budget())

    user = fitted.messages[-1]["content"]
    assert user.startswith("q\n\nREFERENCE MATERIAL") and user.endswith("END DOCUMENT EXCERPTS")
    assert "further excerpts left out" in user
    assert fitted.report.documents_cut
    assert fitted.report.prompt_tokens <= budget().usable


def transcript_of(rounds, size=400):
    transcript, refs = [], {}
    for number in range(rounds):
        call_id = f"c{number}"
        transcript.append({"role": "assistant", "content": None, "tool_calls": [
            {"id": call_id, "type": "function", "function": {"name": "t", "arguments": json.dumps({"n": "a" * size})}}]})
        transcript.append({"role": "tool", "tool_call_id": call_id, "name": "t",
                           "content": json.dumps({"ok": True, "result": "r" * size})})
        refs[call_id] = f"exec-{number}"
    return transcript, refs


def test_old_results_are_elided_but_stay_paired():
    transcript, refs = transcript_of(4)
    elided, count = composer(keep=2).elide(Sections(system=SYSTEM, tools=[], request="q",
                                                    transcript=transcript, refs=refs))

    assert count == 4  # two old results and two old argument blobs
    for index in (0, 2):
        assert json.loads(elided[index]["tool_calls"][0]["function"]["arguments"])["_elided"].endswith(
            f"exec:{short_ref(f'exec-{index // 2}')}")
        result = json.loads(elided[index + 1]["content"])
        assert result["ok"] is True and result["result_ref"] == f"exec:{short_ref(f'exec-{index // 2}')}"
        assert elided[index + 1]["tool_call_id"] == f"c{index // 2}"
    assert elided[4:] == transcript[4:]  # the newest two rounds are whole


# ================================================================== ledger

def ledger_for(world=None):
    store = InMemoryContextStore()
    store.create_task(TaskRecord(id="task-1", conversation_id=None, goal="g"))
    reg = registry(world or World())
    executor = ToolExecutor(reg)
    runs = []

    def execute(tool_call, call_id=None, approval=None):
        runs.append(tool_call["function"]["name"])
        function = tool_call["function"]
        return executor.execute(function["name"], function["arguments"], call_id=call_id, approval=approval)

    return ExecutionLedger(store, "task-1", reg.get), execute, runs, store


def tc(name, arguments):
    return {"id": "x", "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}


def test_completed_side_effect_is_never_repeated():
    world = World()
    ledger, execute, runs, store = ledger_for(world)
    content, first = ledger.run(tc("create_thing", {"name": "a"}), "c1", 1, execute)
    assert json.loads(content)["ok"] is True

    replayed, second = ledger.recorded_content(tc("create_thing", {"name": "a"}), "c2", 2)

    assert world.created == ["a"] and runs == ["create_thing"]
    payload = json.loads(replayed)
    assert payload["result"]["created"] == "a" and payload["note"] == DEDUPLICATED_NOTE
    assert store.get_execution(second).deduplicated_from == first
    # Different arguments are a different call.
    assert ledger.recorded_content(tc("create_thing", {"name": "b"}), "c3", 2) is None


def test_idempotent_calls_always_run_again():
    ledger, execute, runs, _ = ledger_for()
    ledger.run(tc("calculate_average", {"values": [1, 2]}), "c1", 1, execute)
    assert ledger.recorded_content(tc("calculate_average", {"values": [1, 2]}), "c2", 2) is None


def test_unknown_outcome_of_a_side_effect_is_not_repeated():
    world = World()
    ledger, execute, runs, store = ledger_for(world)
    store.begin_execution(ExecutionRecord(
        id="e1", task_id="task-1", call_id="c1", round=1, tool="create_thing",
        arguments_sha256=__import__("security.approvals", fromlist=["x"]).arguments_digest({"name": "a"}),
        arguments_preview="{}", idempotent=False,
    ))
    store.interrupt_unfinished()  # SOLOMON restarted while it ran
    assert store.get_execution("e1").status == "unknown"

    content, _ = ledger.recorded_content(tc("create_thing", {"name": "a"}), "c2", 2)

    payload = json.loads(content)
    assert payload["ok"] is False and "outcome is unknown" in payload["error"]
    assert payload["execution_ref"] == "exec:e1" and "code" not in payload
    assert world.created == [] and runs == []
    # Asking again still does not run it.
    assert ledger.recorded_content(tc("create_thing", {"name": "a"}), "c3", 3) is not None
    assert world.created == []


def test_failure_inside_the_handler_is_not_retried_but_validation_failures_are():
    ledger, execute, runs, store = ledger_for()
    ledger.run(tc("broken_thing", {}), "c1", 1, execute)
    assert store.executions("task-1")[0].result["code"] == "INTERNAL_ERROR"  # raised inside the handler
    assert ledger.recorded_content(tc("broken_thing", {}), "c2", 2) is not None  # may have done something

    ledger.run(tc("create_thing", {"wrong": 1}), "c3", 2, execute)  # schema error: handler never ran
    assert ledger.recorded_content(tc("create_thing", {"wrong": 1}), "c4", 3) is None


def test_ledger_write_failure_stops_before_the_handler_runs():
    world = World()
    ledger, execute, runs, store = ledger_for(world)
    store.fail_next["begin_execution"] = RuntimeError("database down")

    with pytest.raises(LedgerError) as raised:
        ledger.run(tc("create_thing", {"name": "a"}), "c1", 1, execute)

    assert raised.value.code is ErrorCode.CONTEXT_CHECKPOINT_FAILED
    assert world.created == [] and runs == []


def test_failure_to_record_the_outcome_stops_the_task():
    ledger, execute, runs, store = ledger_for()
    store.fail_next["finish_execution"] = RuntimeError("database down")

    with pytest.raises(LedgerError):
        ledger.run(tc("create_thing", {"name": "a"}), "c1", 1, execute)
    assert store.executions("task-1")[0].status == "started"  # becomes unknown at the next start


def test_large_results_are_stored_truncated_with_their_digest():
    from context import ledger as ledger_module

    ledger, _, _, store = ledger_for()
    big = ToolResult(ok=True, tool="t", call_id="c1", result={"rows": ["x" * 1000] * 400})
    content, execution_id = ledger.run(tc("calculate_average", {"values": [1]}), "c1", 1, lambda *a, **k: big)

    record = store.get_execution(execution_id)
    assert record.result_truncated and len(json.dumps(record.result)) < ledger_module.MAX_RESULT_BYTES + 100
    assert json.loads(content)["result"]["rows"][0] == "x" * 1000  # the model still gets the full result


def test_secrets_in_arguments_are_redacted_in_the_ledger():
    ledger, execute, _, store = ledger_for()
    ledger.run(tc("create_thing", {"name": "password=hunter2secret"}), "c1", 1, execute)
    assert "hunter2secret" not in store.executions("task-1")[0].arguments_preview


# ================================================================== checkpoints

def checkpoint_fixture(executions=2):
    store = InMemoryContextStore()
    task = TaskRecord(id=str(uuid.uuid4()), conversation_id=5, goal="Make a report", rounds_used=executions,
                      tool_calls_used=executions)
    store.create_task(task)
    for number in range(1, executions + 1):
        store.begin_execution(ExecutionRecord(
            id=str(uuid.uuid4()), task_id=task.id, call_id=f"c{number}", round=number, tool="calculate_average",
            arguments_sha256="a" * 64, arguments_preview="{}", idempotent=True, status="completed", ok=True,
            result={"ok": True, "result": {"average": number}},
        ))
    checkpoint = build_checkpoint(
        task=store.get_task(task.id), executions=store.executions(task.id), previous=None, reason="threshold",
        tools=["calculate_average"], model={"model_id": "m.gguf", "n_ctx": 8192, "template_sha256": "t" * 64},
        max_rounds=25, max_tool_calls=20, resolve=no_artifacts,
    )
    return store, task, checkpoint


def test_checkpoint_is_derived_from_records_and_validates():
    store, task, checkpoint = checkpoint_fixture()

    parsed, warnings = validate_checkpoint(checkpoint.model_dump(mode="json"), store, task_id=task.id,
                                           resolve=no_artifacts)
    assert warnings == []
    assert parsed.source == "deterministic"
    assert [s.step_id for s in parsed.steps.completed] == ["round-1", "round-2"]
    assert parsed.steps.active.step_id == "round-3"
    assert parsed.budgets.rounds_used == 2 and parsed.budgets.max_tool_calls == 20
    state = render_state(parsed)
    assert task.id in state and "calculate_average({}) [done]" in state and "average" in state


@pytest.mark.parametrize("tamper, problem", [
    (lambda body: body["task"].update(goal="Something else"), "integrity"),
    (lambda body: body.update(task_id=str(uuid.uuid4())), "task"),
    (lambda body: body["executions"].pop(), "ledger"),
    (lambda body: body["executions"][0].update(status="failed"), "ledger"),
    (lambda body: body.update(sequence=0), "schema"),
    (lambda body: body.update(parent_checkpoint_id=str(uuid.uuid4())), "lineage"),
])
def test_checkpoint_problems_are_detected(tamper, problem):
    store, task, checkpoint = checkpoint_fixture()
    body = checkpoint.model_dump(mode="json")
    tamper(body)
    if problem != "integrity":
        body["integrity"]["body_sha256"] = body_digest(body)

    with pytest.raises(CheckpointInvalid) as raised:
        validate_checkpoint(body, store, task_id=task.id, resolve=no_artifacts)
    assert any(item.startswith(problem) for item in raised.value.problems), raised.value.problems


def test_checkpoint_schema_is_strict_and_versioned():
    store, task, checkpoint = checkpoint_fixture()
    body = checkpoint.model_dump(mode="json")
    with pytest.raises(CheckpointInvalid, match="unsupported checkpoint version"):
        validate_checkpoint({**body, "checkpoint_version": 3}, store, task_id=task.id, resolve=no_artifacts)
    with pytest.raises(CheckpointInvalid, match="schema"):
        validate_checkpoint({**body, "hidden_reasoning": "x"}, store, task_id=task.id, resolve=no_artifacts)


def test_checkpoint_with_a_secret_is_refused_and_goal_secrets_are_redacted():
    store, task, checkpoint = checkpoint_fixture()
    store.update_task(task.id, goal="Use token=ghp_abcdefghijklmnopqrstuvwxyz0123 for the report")
    clean = build_checkpoint(
        task=store.get_task(task.id), executions=store.executions(task.id), previous=None, reason="threshold",
        tools=[], model={"model_id": "m", "n_ctx": 1, "template_sha256": "t"}, max_rounds=1, max_tool_calls=1,
        resolve=no_artifacts,
    )
    assert "ghp_" not in json.dumps(clean.model_dump(mode="json"))

    body = checkpoint.model_dump(mode="json")
    body["conversation"]["summary"] = "the key is sk-ant-abcdefghijklmnopqrstuvwx"
    body["integrity"]["body_sha256"] = body_digest(body)
    with pytest.raises(CheckpointInvalid, match="secrets"):
        validate_checkpoint(body, store, task_id=task.id, resolve=no_artifacts)


def test_missing_artifact_is_a_warning_not_a_silent_reset():
    store, task, _ = checkpoint_fixture(0)
    workbook = str(uuid.uuid4())
    store.begin_execution(ExecutionRecord(
        id="e1", task_id=task.id, call_id="c1", round=1, tool="create_excel_workbook", arguments_sha256="a" * 64,
        arguments_preview="{}", idempotent=False, status="completed", ok=True,
        result={"ok": True, "result": {"workbook_id": workbook}},
    ))
    present = {f"workbook:{workbook}": ("f" * 64, 1234)}
    checkpoint = build_checkpoint(
        task=store.get_task(task.id), executions=store.executions(task.id), previous=None, reason="threshold",
        tools=[], model={"model_id": "m", "n_ctx": 1, "template_sha256": "t"}, max_rounds=1, max_tool_calls=1,
        resolve=present.get,
    )
    assert checkpoint.artifacts[0].ref == f"workbook:{workbook}" and checkpoint.artifacts[0].size_bytes == 1234
    assert "/" not in checkpoint.artifacts[0].ref  # references only, never paths

    _, warnings = validate_checkpoint(checkpoint.model_dump(mode="json"), store, task_id=task.id,
                                      resolve=no_artifacts)
    assert warnings and "missing" in warnings[0]


def test_model_summary_is_untrusted():
    known = {"11111111-1111-1111-1111-111111111111"}
    result = sanitize(json.dumps({
        "summary": "Used 11111111-1111-1111-1111-111111111111 and 22222222-2222-2222-2222-222222222222; "
                   "password=hunter2",
        "key_facts": ["fact about 22222222-2222-2222-2222-222222222222", "a real fact"],
        "open_questions": [],
    }), known)
    assert "11111111-1111-1111-1111-111111111111" in result["summary"]
    assert "[unknown id]" in result["summary"] and "hunter2" not in result["summary"]
    assert result["key_facts"] == ["a real fact"]
    assert sanitize("not json", known) is None
    assert sanitize({"key_facts": []}, known) is None


# ================================================================== handoff (end to end with fakes)

def test_long_task_crosses_the_context_boundary_and_continues():
    manager = make_manager(limit=6000)
    script = [*averages(10), reply("All averages done.")]

    result = run(manager, script)

    compacted = [e for e in result.events if isinstance(e, ContextCompacted)]
    assert len(compacted) >= 1
    assert isinstance(result.events[-1], AgentFinished) and result.events[-1].text.endswith("All averages done.")
    result.fake.assert_finished()

    usable = manager.budget().usable
    counter = manager.counter
    for request in result.fake.requests:
        prompt = counter.count_prompt(request.messages, manager.tools)
        assert prompt <= usable
        assert request.kwargs["max_tokens"] == min(6000 - prompt - 256, 4096)  # per-turn cap (5.10)
        assert request.kwargs["extra_body"] == {"chat_template_kwargs": {"enable_thinking": False}}

    after = result.fake.requests[compacted[0].round]  # the first turn in the new context
    system = after.messages[0]["content"]
    assert system.startswith(SYSTEM) and "TASK STATE (authoritative" in system and result.task.task_id in system
    request = after.messages[1]
    assert request["role"] == "user" and request["content"].startswith("Do the task\n\n")  # the request survives
    assert "[SOLOMON progress note, not written by the user]" in request["content"]
    assert "calculate_average" in request["content"]
    assert after.messages[2]["role"] == "assistant"  # the newest round is kept: the task is visibly under way

    task = result.store.get_task(result.task.task_id)
    assert task.status == "completed" and task.rounds_used == 11 and task.tool_calls_used == 10
    checkpoints = result.store.checkpoints(task.id)
    assert [c.status for c in checkpoints][-1] == "active" and task.active_checkpoint_id == checkpoints[-1].id
    sessions = result.store.sessions(task.id)
    assert len(sessions) == 1 + len(compacted) and all(s["status"] == "retired" for s in sessions)
    assert len(result.store.executions(task.id)) == 10


def test_handoff_does_not_repeat_a_side_effect_the_model_asks_for_again():
    manager = make_manager(limit=6000)
    create = tool_turn(call("create_thing", {"name": "report"}, id="create1"))
    again = tool_turn(call("create_thing", {"name": "report"}, id="create2"))
    script = [create, *averages(8), again, reply("Done.")]

    result = run(manager, script)

    assert any(isinstance(e, ContextCompacted) for e in result.events)
    assert manager.world.created == ["report"]
    last_tool = [m for m in result.fake.requests[-1].messages if m.get("role") == "tool"][-1]
    assert json.loads(last_tool["content"])["note"] == DEDUPLICATED_NOTE


def test_checkpoint_failure_keeps_the_current_context_while_it_fits():
    store = InMemoryContextStore()
    manager = make_manager(limit=6000, store=store)
    store.fail_next["insert_checkpoint"] = RuntimeError("database down")

    result = run(manager, [*averages(10), reply("Done.")])

    assert manager.stats.checkpoint_failures == 1
    assert isinstance(result.events[-1], AgentFinished)
    assert result.store.get_task(result.task.task_id).status == "completed"


def test_restore_failure_is_reported_and_never_resets_silently(monkeypatch):
    from context import manager as manager_module

    manager = make_manager(limit=6000)

    def failing_checks(self, *args):
        raise CheckpointInvalid(["completed steps differ from the ledger"])

    monkeypatch.setattr(manager_module.TaskContext, "_restoration_checks", failing_checks)
    result = run(manager, [*averages(10), reply("Done.")])

    assert manager.stats.restore_failures >= 1
    task_id = result.task.task_id
    assert all(c.status == "invalid" for c in result.store.checkpoints(task_id))
    assert not any(isinstance(e, ContextCompacted) for e in result.events)
    assert [s["status"] for s in result.store.sessions(task_id)].count("failed") >= 1


def test_restore_failure_when_the_old_context_no_longer_fits_stops_the_task(monkeypatch):
    from context import manager as manager_module

    manager = make_manager(limit=6000)
    monkeypatch.setattr(manager_module.TaskContext, "_restoration_checks",
                        lambda self, *a: (_ for _ in ()).throw(CheckpointInvalid(["x"])))
    big = averages(30, size=60)

    with pytest.raises(LLMError) as raised:
        run(manager, [*big, reply("never")])
    assert raised.value.code in (ErrorCode.CONTEXT_RESTORE_FAILED, ErrorCode.CONTEXT_OVERFLOW)
    assert manager.store.checkpoints  # nothing was deleted


def test_retention_keeps_the_newest_checkpoints():
    manager = make_manager(limit=6000, checkpoint_retention=1, context_compact_percent=40)
    result = run(manager, [*averages(14), reply("Done.")])

    compactions = sum(isinstance(e, ContextCompacted) for e in result.events)
    assert compactions >= 2
    checkpoints = result.store.checkpoints(result.task.task_id)
    assert len(checkpoints) == 1 and checkpoints[0].status == "active"
    # A handoff that would not shrink the context is skipped but keeps its checkpoint.
    assert checkpoints[0].sequence >= compactions


def test_token_counter_failure_is_model_unavailable():
    manager = make_manager(counter=FakeTokenCounter(fail=LLMError(ErrorCode.MODEL_UNAVAILABLE)))
    with pytest.raises(LLMError) as raised:
        run(manager, [reply("unused")])
    assert raised.value.code is ErrorCode.MODEL_UNAVAILABLE


def test_model_summary_is_used_only_after_validation():
    class Summarizer:
        calls = 0

        def summarize(self, messages, known_ids):
            Summarizer.calls += 1
            return {"summary": "The user wants averages.", "key_facts": ["ten lists"], "open_questions": []}

    manager = make_manager(limit=6000, summarizer=Summarizer())
    result = run(manager, [*averages(10), reply("Done.")],
                 history=[{"role": "user", "content": "earlier"}, {"role": "assistant", "content": "ok"}])

    assert Summarizer.calls >= 1
    checkpoint = result.store.checkpoints(result.task.task_id)[-1]
    assert checkpoint.source == "deterministic+model_summary"
    after = [r for r in result.fake.requests if "EARLIER CONVERSATION" in r.messages[0]["content"]]
    assert after and "may be incomplete" in after[0].messages[0]["content"]


# ================================================================== recovery

def test_interrupted_task_is_recovered_and_reported_once():
    store = InMemoryContextStore()
    manager = make_manager(store=store)
    task = TaskRecord(id=str(uuid.uuid4()), conversation_id=9, goal="Create the report", rounds_used=1,
                      tool_calls_used=1)
    store.create_task(task)
    store.begin_execution(ExecutionRecord(
        id="e1", task_id=task.id, call_id="c1", round=1, tool="create_thing", arguments_sha256="a" * 64,
        arguments_preview="{}", idempotent=False,
    ))

    assert manager.recover() == [task.id]

    recovered = store.get_task(task.id)
    assert recovered.status == "interrupted" and recovered.active_checkpoint_id
    checkpoint = store.get_checkpoint(recovered.active_checkpoint_id)
    assert checkpoint.reason == "recovery" and checkpoint.body["recovery"]["unknown_outcome"] == ["e1"]

    first = run(manager, [reply("I was interrupted.")], conversation_id=9)
    system = first.fake.requests[0].messages[0]["content"]
    assert "WAS INTERRUPTED" in system and "OUTCOME UNKNOWN" in system and task.id in system
    assert store.get_task(task.id).status == "failed"

    second = run(manager, [reply("Hello.")], conversation_id=9)
    assert "WAS INTERRUPTED" not in second.fake.requests[0].messages[0]["content"]


def test_temporary_tasks_leave_nothing_behind():
    store = InMemoryContextStore()
    manager = make_manager(store=store)
    manager.temporary = True
    result = run(manager, [tool_turn(call("calculate_area", {"width": 2, "height": 3})), reply("6")])
    assert store.get_task(result.task.task_id) is None and store.executions(result.task.task_id) == []


# ================================================================== llama-server token counter

class FakeServer:
    def __init__(self, props=None, status=200):
        self.requests = []
        self.props = props or {"default_generation_settings": {"n_ctx": 32768}, "total_slots": 1,
                               "model_path": "/models/Qwen3.5-4B-Q4_K_M.gguf", "chat_template": "{{x}}"}
        self.status = status

    def __call__(self, request, timeout):
        import io
        import urllib.error

        body = json.loads(request.data) if request.data else None
        self.requests.append((request.full_url, dict(request.header_items()), body))
        if self.status != 200:
            raise urllib.error.HTTPError(request.full_url, self.status, "x", {}, io.BytesIO(b"{}"))
        path = request.full_url.rsplit("/", 1)[-1]
        answer = {"props": self.props,
                  "apply-template": {"prompt": "<|im_start|>" + json.dumps(body and body.get("messages"))},
                  "tokenize": {"tokens": list(range(len((body or {}).get("content", "")) // 3))}}[path]

        class Response(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        return Response(json.dumps(answer).encode())


def test_counter_uses_the_server_template_tokenizer_and_key():
    from context import LlamaServerTokenCounter

    server = FakeServer()
    counter = LlamaServerTokenCounter("http://127.0.0.1:8080/v1", api_key=lambda: "k3y",
                                      template_kwargs={"enable_thinking": False}, opener=server)

    info = counter.context_info()
    assert (info.n_ctx, info.slots, info.model_id) == (32768, 1, "Qwen3.5-4B-Q4_K_M.gguf")
    tools = [{"type": "function", "function": {"name": "f", "parameters": {}}}]
    count = counter.count_prompt([{"role": "user", "content": "hi"}], tools)

    (props_url, props_headers, _), (template_url, _, template_body), (token_url, _, token_body) = server.requests
    assert props_url == "http://127.0.0.1:8080/props"  # endpoints live at the root, not under /v1
    assert props_headers["Authorization"] == "Bearer k3y"
    assert template_url.endswith("/apply-template")
    assert template_body == {"messages": [{"role": "user", "content": "hi"}], "tools": tools,
                             "chat_template_kwargs": {"enable_thinking": False}}
    assert token_url.endswith("/tokenize") and token_body["add_special"] and token_body["parse_special"]
    assert count == len(token_body["content"]) // 3

    assert counter.count_text("abcdef") == 2
    assert counter.count_text("abcdef") == 2 and len(server.requests) == 4  # cached


def test_counter_errors_are_typed():
    from context import LlamaServerTokenCounter

    unavailable = LlamaServerTokenCounter("http://127.0.0.1:1", opener=FakeServer(status=503))
    with pytest.raises(LLMError) as raised:
        unavailable.context_info()
    assert raised.value.code is ErrorCode.MODEL_UNAVAILABLE

    refused = LlamaServerTokenCounter("http://127.0.0.1:1", opener=FakeServer(status=401))
    with pytest.raises(LLMError) as raised:
        refused.count_text("x")
    assert raised.value.code is ErrorCode.MODEL_ERROR

    broken = LlamaServerTokenCounter("http://127.0.0.1:1", opener=FakeServer(props={"x": 1}))
    with pytest.raises(LLMError) as raised:
        broken.context_info()
    assert raised.value.code is ErrorCode.MODEL_ERROR and "n_ctx" in raised.value.cause


def test_secret_scan_ignores_solomons_own_identifiers():
    from context.checkpoint import secret_findings

    # Digit-only UUID groups joined by hyphens look like a Luhn-valid card number.
    card_like = "45390156-0000-0000-0000-000000000000"
    assert __import__("security.redaction", fromlist=["x"]).redact_text(card_like) != card_like
    assert secret_findings({"executions": [{"execution_id": card_like, "sha256": "1" * 64,
                                            "at": "2026-12-18T06:55:13.078431+00:00"}]}) == []
    assert secret_findings({"summary": "card 4111 1111 1111 1111"})  # a real card number is still found


def test_state_block_says_what_was_not_done_and_keeps_the_link():
    store, task, _ = checkpoint_fixture(0)
    store.update_task(task.id, goal="Create it with create_excel_workbook, then validate_excel_workbook it")
    workbook = str(uuid.uuid4())
    store.begin_execution(ExecutionRecord(
        id="e1", task_id=task.id, call_id="c1", round=1, tool="create_excel_workbook", arguments_sha256="a" * 64,
        arguments_preview="{}", idempotent=False, status="completed", ok=True,
        result={"ok": True, "result": {"layout_note": "n" * 900, "workbook_id": workbook,
                                       "download_url": f"http://127.0.0.1:8001/generated-files/excel/{workbook}"}},
    ))
    checkpoint = build_checkpoint(
        task=store.get_task(task.id), executions=store.executions(task.id), previous=None, reason="threshold",
        tools=[], model={"model_id": "m", "n_ctx": 1, "template_sha256": "t"}, max_rounds=1, max_tool_calls=1,
        resolve=lambda ref: ("f" * 64, 10),
    )
    state = render_state(checkpoint, request_follows=True,
                         tool_names=["create_excel_workbook", "validate_excel_workbook", "calculate_area"])

    assert "Goal: the user's request below" in state
    assert "Not called yet in this task (named in the request): validate_excel_workbook." in state
    assert f"download_url http://127.0.0.1:8001/generated-files/excel/{workbook}" in state
    assert "has NOT been done" in state
    assert workbook in checkpoint.executions[0].result_summary  # short fields first survive the cut


def test_the_model_summarises_only_the_earlier_conversation():
    seen = []

    class Summarizer:
        def summarize(self, messages, known_ids):
            seen.append(messages)
            return None

    manager = make_manager(limit=6000, summarizer=Summarizer())
    run(manager, [*averages(10), reply("Done.")])
    assert seen == []  # no earlier conversation: nothing for the model to summarise

    history = [{"role": "user", "content": "earlier"}, {"role": "assistant", "content": "ok"}]
    run(manager, [*averages(10), reply("Done.")], history=history)
    assert seen and all(messages == history for messages in seen)


def test_no_repeated_handoff_when_the_floor_is_above_the_threshold():
    # 30 % of the budget is below system + tools + request + task state, so every
    # round is "above the threshold"; a handoff is only worth it once the run grew.
    manager = make_manager(limit=6000, context_compact_percent=30)
    result = run(manager, [*averages(12), reply("Done.")])

    compactions = [e for e in result.events if isinstance(e, ContextCompacted)]
    assert 1 <= len(compactions) <= 4
    rounds = [e.round for e in compactions]
    assert all(b - a >= 2 for a, b in zip(rounds, rounds[1:]))
    assert isinstance(result.events[-1], AgentFinished)


def test_state_lines_show_which_call_gave_which_result():
    store, task, _ = checkpoint_fixture(0)
    store.begin_execution(ExecutionRecord(
        id="e1", task_id=task.id, call_id="c1", round=1, tool="calculate_average", arguments_sha256="a" * 64,
        arguments_preview='{\n  "values": [\n    90,\n    80\n  ]\n}', idempotent=True, status="completed", ok=True,
        result={"ok": True, "result": {"average": 85.0, "count": 2}},
    ))
    checkpoint = build_checkpoint(
        task=store.get_task(task.id), executions=store.executions(task.id), previous=None, reason="threshold",
        tools=[], model={"model_id": "m", "n_ctx": 1, "template_sha256": "t"}, max_rounds=1, max_tool_calls=1,
        resolve=no_artifacts,
    )
    assert 'calculate_average({"values":[90,80]}) [done]' in render_state(checkpoint)


def test_broken_call_arguments_are_replaced_before_counting():
    composer = ContextComposer(FakeTokenCounter(), keep_tool_rounds=2, elide_tool_tokens=300)
    broken = {"role": "assistant", "content": "", "tool_calls": [
        {"id": "c1", "type": "function", "function": {"name": "create_thing", "arguments": '{"name": "unterminated'}},
        {"id": "c2", "type": "function", "function": {"name": "create_thing", "arguments": '{"name": "ok"}'}},
    ]}
    sections = Sections(system=SYSTEM, tools=[], request="r", transcript=[broken])

    transcript, _ = composer.elide(sections)

    first, second = transcript[0]["tool_calls"]
    assert json.loads(first["function"]["arguments"]) == {"_invalid_arguments": '{"name": "unterminated'}
    assert second["function"]["arguments"] == '{"name": "ok"}'
    assert broken["tool_calls"][0]["function"]["arguments"] == '{"name": "unterminated'  # input untouched


def test_checkpoint_names_the_tasks_agents_and_refuses_a_different_one():
    store, task, _ = checkpoint_fixture()
    store.update_task(task.id, selected_agent="calculator",
                      routing={"outcome": "single", "tools": ["calculate_average"]})
    checkpoint = build_checkpoint(
        task=store.get_task(task.id), executions=store.executions(task.id), previous=None, reason="threshold",
        tools=["calculate_average"], model={"model_id": "m.gguf", "n_ctx": 8192, "template_sha256": "t" * 64},
        max_rounds=25, max_tool_calls=20, resolve=no_artifacts,
    )
    assert checkpoint.agent.agent_id == "calculator"
    validate_checkpoint(checkpoint.model_dump(mode="json"), store, task_id=task.id, resolve=no_artifacts)

    store.update_task(task.id, selected_agent="calculator+spreadsheet")
    with pytest.raises(CheckpointInvalid, match="agent: checkpoint names calculator"):
        validate_checkpoint(checkpoint.model_dump(mode="json"), store, task_id=task.id, resolve=no_artifacts)
    store.update_task(task.id, selected_agent="calculator", routing={"outcome": "single", "tools": []})
    with pytest.raises(CheckpointInvalid, match="tools the task's agents were not given"):
        validate_checkpoint(checkpoint.model_dump(mode="json"), store, task_id=task.id, resolve=no_artifacts)
