"""Task representation and Planner (roadmap 5.2).

The planner's model is a scripted fake (no llama-server); storage is the
in-memory store (the PostgreSQL store runs the same contract in
``tests/integration/test_context_store.py``).
"""

from __future__ import annotations

import json
import re
from types import SimpleNamespace

import pytest

from context import CheckpointInvalid, InMemoryContextStore, build_checkpoint, validate_checkpoint
from context.checkpoint import body_digest, to_record
from context.store import ExecutionRecord, PlanRecord, TaskRecord
from orchestrator.plan import (
    PlanBody,
    PlanInvalid,
    derive,
    plan_digest,
    progress,
    render_plan_note,
    response_schema,
    validate_plan,
)
from orchestrator.planner import Planner
from tests.fakes.fake_llm import call, reply, tool_turn
from tests.unit.test_context_manager import averages, make_manager, no_artifacts, run
from tools import build_default_registry

pytestmark = pytest.mark.unit

REGISTRY = build_default_registry()
TOOLS = {spec.name: spec for spec in REGISTRY.specs()}


def never(spec):
    return False


def plan_json(mode="plan", steps=None, **extra):
    body = {
        "mode": mode, "objective": "Report of averages", "assumptions": [], "constraints": [],
        "missing_information": [], "question": None,
        "steps": steps if steps is not None else [
            {"id": "s1", "title": "Averages", "tool": "calculate_average", "calls": 2, "depends_on": [],
             "done_when": "two averages"},
            {"id": "s2", "title": "Workbook", "tool": "create_excel_workbook", "calls": 1, "depends_on": ["s1"],
             "done_when": "created"},
            {"id": "s3", "title": "Answer with the link", "tool": None, "calls": 1, "depends_on": ["s2"],
             "done_when": ""},
        ],
        "acceptance_criteria": ["the workbook exists"],
    }
    body.update(extra)
    return body


def validate(raw, **options):
    options = {"tools": TOOLS, "denied": never, "max_steps": 8, "max_tool_calls": 20, "clarify_allowed": True,
               **options}
    return validate_plan(raw, **options)


# ================================================================== validation

def test_a_valid_plan_is_accepted_and_derived_facts_come_from_the_registry():
    plan = validate(plan_json())
    derived = derive(plan, tools=TOOLS, asks=lambda spec: spec.name == "create_excel_workbook",
                     max_rounds=25, max_tool_calls=20)

    assert [step.id for step in plan.steps] == ["s1", "s2", "s3"]
    assert derived["required_tools"] == ["calculate_average", "create_excel_workbook"]
    assert derived["required_capabilities"] == ["calculation", "spreadsheet.create", "answer"]
    assert derived["risk_level"] == "low" and "agent" not in derived  # the router chooses (5.3)
    assert derived["approval_expected_for"] == ["create_excel_workbook"]
    assert derived["planned_tool_calls"] == 3


@pytest.mark.parametrize(("change", "problem"), [
    (lambda b: b["steps"].append({**b["steps"][0]}), "used twice"),
    (lambda b: b["steps"][0].update(depends_on=["s2"]), "not an earlier step"),
    (lambda b: b["steps"][1].update(depends_on=["s2"]), "depends on itself"),
    (lambda b: b["steps"][0].update(tool="delete_everything"), "unknown tool"),
    (lambda b: b["steps"][0].update(calls=20), "the limit per request is 20"),
    (lambda b: b.update(acceptance_criteria=[]), "acceptance criterion"),
    (lambda b: b.update(thoughts="hidden reasoning"), "Extra inputs"),
    (lambda b: b.update(question=7), "question"),
])
def test_invalid_plans_are_rejected(change, problem):
    body = plan_json()
    change(body)
    with pytest.raises(PlanInvalid) as raised:
        validate(body)
    assert any(problem in item for item in raised.value.problems), raised.value.problems


def test_too_many_steps_and_denied_tools_are_rejected():
    tools = ("calculate_average", "celsius_to_fahrenheit")  # alternating, so nothing is merged
    steps = [{"id": f"s{i}", "title": "x", "tool": tools[i % 2], "calls": 1, "depends_on": [], "done_when": ""}
             for i in range(1, 10)]
    with pytest.raises(PlanInvalid, match="at most 8 steps"):
        validate(plan_json(steps=steps))
    with pytest.raises(PlanInvalid, match="not allowed by the security policy"):
        validate(plan_json(), denied=lambda spec: spec.name == "create_excel_workbook")


def test_clarify_needs_a_question_and_is_refused_twice_in_a_row():
    ask = plan_json("clarify", steps=[], question="Which numbers?", missing_information=["the numbers"])

    assert validate(ask).question == "Which numbers?"
    with pytest.raises(PlanInvalid, match="already asked"):
        validate(ask, clarify_allowed=False)
    assert validate({**ask, "missing_information": []}).mode == "direct"  # a question with nothing missing
    assert validate({**ask, "question": None}).mode == "direct"  # nothing to ask, no tool: a direct answer


def test_direct_mode_drops_steps_and_text_is_redacted_and_bounded():
    plan = validate(plan_json("plan", steps=[], objective="Use key sk-abcdefghijklmnopqrstuvwxyz123456 " + "x" * 500))

    assert plan.mode == "direct" and plan.steps == []
    assert "sk-abc" not in plan.objective and len(plan.objective) <= 300
    with pytest.raises(PlanInvalid, match="not JSON"):
        validate("not json")


def test_the_mode_is_derived_from_the_content_not_taken_from_the_model():
    assert validate(plan_json("direct")).mode == "plan"  # tool steps make it a plan
    assert validate(plan_json("plan", steps=[], question="Which numbers?",
                              missing_information=["numbers"])).mode == "clarify"
    tool_less = [{"id": "s1", "title": "Say hello", "tool": None, "calls": 1, "depends_on": [], "done_when": ""}]
    assert validate(plan_json("plan", steps=tool_less)).mode == "direct"


def test_the_grammar_schema_only_offers_registered_tools():
    schema = response_schema(TOOLS, 8)
    tool = schema["properties"]["steps"]["items"]["properties"]["tool"]

    assert tool["anyOf"][0]["enum"] == sorted(TOOLS)
    assert schema["properties"]["steps"]["maxItems"] == 20  # merged and limited to 8 by validation
    assert "mode" not in schema["properties"] and list(schema["properties"])[:2] == ["objective", "steps"]


# ================================================================== progress

def execution(index, tool, *, ok=True, status="completed", replay=None):
    return SimpleNamespace(id=f"e{index}", tool=tool, ok=ok, status=status, deduplicated_from=replay)


def test_progress_comes_from_the_ledger_in_plan_order():
    plan = validate(plan_json())
    ledger = [execution(1, "calculate_average"), execution(2, "calculate_average", ok=False, status="failed"),
              execution(3, "calculate_average"), execution(4, "calculate_average", replay="e1"),
              execution(5, "celsius_to_fahrenheit"), execution(6, "create_excel_workbook")]

    steps, unplanned = progress(plan, ledger)

    assert [(s.id, s.status, s.done_calls, s.failed_calls) for s in steps] == [
        ("s1", "completed", 2, 1), ("s2", "completed", 1, 0), ("s3", "pending", 0, 0)]
    assert unplanned == ["e5"]
    assert progress(plan, ledger, finished=True)[0][2].status == "completed"


def test_the_plan_note_marks_the_next_step():
    plan = validate(plan_json())
    steps, _ = progress(plan, [execution(1, "calculate_average")])
    note = render_plan_note(plan, steps)

    assert note.startswith("[SOLOMON plan, not written by the user]")
    assert "[next, 1/2 done] s1. Averages — tool calculate_average, 2 separate call(s)" in note
    assert "[not started] s2." in note and "never write a tool's result yourself" in note
    assert "s2. Workbook — tool create_excel_workbook, 1 separate call(s) (after s1)" in render_plan_note(plan)


# ================================================================== planner (scripted model)

class PlannerClient:
    """Answers planner calls from a script: a dict (JSON), a string, an exception or ("length", text)."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.requests = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

    def with_options(self, **options):
        return self

    def create(self, **kwargs):
        self.requests.append(kwargs)
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        finish = "stop"
        if isinstance(answer, tuple):
            finish, answer = answer
        content = answer if isinstance(answer, str) else json.dumps(answer)
        return SimpleNamespace(choices=[SimpleNamespace(finish_reason=finish,
                                                        message=SimpleNamespace(content=content))],
                               usage=SimpleNamespace(prompt_tokens=400, completion_tokens=90))


class Gateway:
    def __init__(self):
        self.reserved = self.released = 0

    def reserve(self):
        gateway = self

        class Reservation:
            def wait(self):
                gateway.reserved += 1

            def release(self):
                gateway.released += 1
        return Reservation()


def make_planner(client, **options):
    return Planner(client=client, model="m", gateway=options.pop("gateway", Gateway()),
                   count_prompt=options.pop("count_prompt", lambda messages: 500),
                   specs=REGISTRY.specs(), denied=options.pop("denied", never), **options)


def test_planner_makes_one_constrained_call_through_the_gateway():
    client, gateway = PlannerClient(plan_json()), Gateway()
    result = make_planner(client, gateway=gateway).plan(request="Averages of [1,2] and [3,4] into Excel",
                                                        history=[{"role": "user", "content": "hi"}])

    assert result.outcome == "planned" and result.plan.mode == "plan"
    assert gateway.reserved == gateway.released == 1
    request = client.requests[0]
    assert request["response_format"]["type"] == "json_schema" and request["temperature"] == 0.2
    assert "calculate_average [calculation, low risk, read-only]" in request["messages"][1]["content"]
    assert "Latest request:\nAverages of [1,2]" in request["messages"][1]["content"]


def test_planner_repairs_once_then_gives_up():
    bad = plan_json()
    bad["steps"][0]["depends_on"] = ["s3"]
    repaired = make_planner(PlannerClient(bad, plan_json())).plan(request="r", history=[])
    assert repaired.outcome == "repaired" and len(repaired.attempts) == 2
    assert "not an earlier step" in repaired.attempts[0].errors[0]

    client = PlannerClient(bad, bad, plan_json())
    failed = make_planner(client).plan(request="r", history=[])
    assert failed.plan is None and failed.outcome == "invalid" and len(client.requests) == 2
    assert "This plan is invalid" in client.requests[1]["messages"][-1]["content"]


@pytest.mark.parametrize(("answer", "outcome"), [
    (TimeoutError("slow"), "failed:model call failed (TimeoutError)"),
    (("length", "{"), "failed:plan cut off at 1600 tokens"),
])
def test_planner_failures_return_no_plan(answer, outcome):
    result = make_planner(PlannerClient(answer)).plan(request="r", history=[])
    assert result.plan is None and result.outcome == outcome


def test_planner_skips_a_request_too_long_to_plan():
    client = PlannerClient()
    result = make_planner(client, count_prompt=lambda messages: 10_000).plan(request="r" * 9000, history=[])
    assert result.outcome == "skipped:request too long for planning" and client.requests == []


# ================================================================== task context integration

def planned_manager(*answers, **options):
    manager = make_manager(**options)
    manager.planner = Planner(
        client=PlannerClient(*answers), model="m", gateway=Gateway(), count_prompt=lambda messages: 500,
        specs=[manager.lookup(name) for name in ("calculate_average", "create_thing")], denied=never)
    return manager


def two_step_plan():
    return plan_json(steps=[
        {"id": "s1", "title": "Averages", "tool": "calculate_average", "calls": 10, "depends_on": [],
         "done_when": ""},
        {"id": "s2", "title": "Make the thing", "tool": "create_thing", "calls": 1, "depends_on": ["s1"],
         "done_when": ""},
    ])


def start(manager, request="Do the task", conversation_id=None, history=None):
    return manager.start_task(conversation_id=conversation_id, system="S", tools=manager.tools, request=request,
                              history=history or [], max_rounds=25, max_tool_calls=20)


def test_an_accepted_plan_is_stored_and_shown_after_the_request():
    manager = planned_manager(two_step_plan())
    task = start(manager)
    outcome = task.plan_request()

    stored = manager.store.get_task(task.task_id)
    plans = manager.store.plans(task.task_id)
    assert (stored.plan_mode, stored.active_plan_id, stored.planning_outcome) == ("plan", outcome.plan_id, "planned")
    assert [(p.status, p.source) for p in plans] == [("active", "model")]
    assert plans[0].body_sha256 == plan_digest(plans[0].body)
    assert plans[0].derived["required_tools"] == ["calculate_average", "create_thing"]
    user = task.initial_messages()[-1]["content"]
    assert user.startswith("Do the task\n\n[SOLOMON plan, not written by the user]")
    event = outcome.event()
    assert event["type"] == "plan" and [s["id"] for s in event["steps"]] == ["s1", "s2"]


def test_rejected_attempts_are_kept_for_audit_and_the_request_runs_unplanned():
    bad = two_step_plan()
    bad["steps"][1]["tool"] = "calculate_area"  # registered, but not offered to this planner
    manager = planned_manager(bad, bad)
    task = start(manager)
    outcome = task.plan_request()

    assert (outcome.mode, outcome.outcome) == ("unplanned", "invalid")
    assert [p.status for p in manager.store.plans(task.task_id)] == ["rejected", "rejected"]
    assert manager.store.get_task(task.task_id).active_plan_id is None
    assert "[SOLOMON plan" not in task.initial_messages()[-1]["content"]


def test_planner_off_records_unplanned():
    manager = make_manager()
    task = start(manager)
    assert task.plan_request().mode == "unplanned"
    assert manager.store.get_task(task.task_id).planning_outcome == "disabled"


def test_clarify_is_allowed_once_per_conversation():
    ask = plan_json("clarify", steps=[], question="Which numbers?", missing_information=["the numbers"])
    manager = planned_manager(ask, ask, two_step_plan())
    first = start(manager, conversation_id=7)
    assert first.plan_request().mode == "clarify"
    first.finish("completed")

    second = start(manager, conversation_id=7)
    assert second.clarify_allowed is False
    outcome = second.plan_request()  # the repeated clarify is rejected, the repair makes a plan
    assert (outcome.mode, outcome.outcome) == ("plan", "repaired")


def test_temporary_chat_counts_a_question_as_the_last_reply():
    manager = planned_manager()
    task = start(manager, history=[{"role": "user", "content": "x"}, {"role": "assistant", "content": "Which?"}])
    assert task.clarify_allowed is False


# ================================================================== checkpoint v2

def stored_plan(store, task_id, body=None):
    plan = validate(body or plan_json())
    data = plan.model_dump(mode="json")
    record = PlanRecord(id="11111111-1111-4111-8111-111111111111", task_id=task_id, version=1, mode="plan",
                        source="model", status="active", body=data, body_sha256=plan_digest(data))
    store.insert_plan(record)
    store.update_task(task_id, active_plan_id=record.id, plan_mode="plan")
    return record


def checkpoint_with_plan():
    store = InMemoryContextStore()
    task = TaskRecord(id="22222222-2222-4222-8222-222222222222", conversation_id=3, goal="Report")
    store.create_task(task)
    plan = stored_plan(store, task.id)
    store.begin_execution(ExecutionRecord(
        id="33333333-3333-4333-8333-333333333333", task_id=task.id, call_id="c1", round=1,
        tool="calculate_average", arguments_sha256="a" * 64, arguments_preview="{}", idempotent=True,
        status="completed", ok=True, result={"ok": True, "result": {"average": 2}},
    ))
    checkpoint = build_checkpoint(task=store.get_task(task.id), executions=store.executions(task.id), previous=None,
                                  reason="threshold", tools=[], model={"model_id": "m", "n_ctx": 1,
                                                                       "template_sha256": "t"},
                                  max_rounds=25, max_tool_calls=20, resolve=no_artifacts, plan=plan)
    return store, task, plan, checkpoint


def test_checkpoint_v2_carries_the_plan_and_validates_against_the_ledger():
    store, task, plan, checkpoint = checkpoint_with_plan()
    body = checkpoint.model_dump(mode="json")

    assert body["checkpoint_version"] == 2
    assert [(s["step_id"], s["status"], s["done_calls"]) for s in body["plan"]["steps"]] == [
        ("s1", "in_progress", 1), ("s2", "pending", 0), ("s3", "pending", 0)]
    assert body["task"]["acceptance_criteria"] == ["the workbook exists"]
    validate_checkpoint(body, store, task_id=task.id, resolve=no_artifacts)


def resign(body):
    body = json.loads(json.dumps(body))
    yield body
    body["integrity"]["body_sha256"] = body_digest(body)


def test_checkpoint_plan_tampering_is_found():
    store, task, plan, checkpoint = checkpoint_with_plan()
    body = checkpoint.model_dump(mode="json")

    faked = json.loads(json.dumps(body))
    faked["plan"]["steps"][0].update(status="completed", done_calls=2)
    faked["integrity"]["body_sha256"] = body_digest(faked)
    with pytest.raises(CheckpointInvalid, match="step progress differs from the ledger"):
        validate_checkpoint(faked, store, task_id=task.id, resolve=no_artifacts)

    dropped = json.loads(json.dumps(body))
    dropped["plan"] = None
    dropped["integrity"]["body_sha256"] = body_digest(dropped)
    with pytest.raises(CheckpointInvalid, match="does not reference it"):
        validate_checkpoint(dropped, store, task_id=task.id, resolve=no_artifacts)

    store.update_task(task.id, active_plan_id=None)
    with pytest.raises(CheckpointInvalid, match="not the task's active plan"):
        validate_checkpoint(body, store, task_id=task.id, resolve=no_artifacts)


def test_version_1_checkpoints_are_still_read():
    store, task, plan, checkpoint = checkpoint_with_plan()
    store.update_task(task.id, active_plan_id=None)
    body = checkpoint.model_dump(mode="json")
    body["checkpoint_version"] = 1
    del body["plan"]
    body["integrity"]["body_sha256"] = body_digest(body)
    parsed, _ = validate_checkpoint(body, store, task_id=task.id, resolve=no_artifacts)
    assert parsed.plan is None


def test_a_planned_task_keeps_its_plan_across_a_handoff():
    manager = planned_manager(two_step_plan(), limit=6000)
    script = [*averages(10), tool_turn(call("create_thing", {"name": "report"}), text="Making it."),
              reply("Done: 10 averages and the thing.")]
    fake_task = start(manager)
    fake_task.plan_request()

    from agent import ChatModel, ModelSettings, run_agent
    from llm.profiles import profile_for
    from tests.fakes.fake_llm import FakeChatClient

    fake = FakeChatClient(script)
    model = ChatModel(client=fake, settings=ModelSettings(model="m", tools=manager.tools,
                                                          extra_body=profile_for("Qwen3.5-4B").extra_body()),
                      stream=True)
    events = list(run_agent(fake_task.initial_messages(), model=model, execute_tool=None, max_rounds=25,
                            max_tool_calls=20, context=fake_task))
    fake_task.finish("completed")

    handoffs = [event for event in events if type(event).__name__ == "ContextCompacted"]
    assert handoffs, "the scripted task must cross the 6 000 token limit"
    active = [c for c in manager.store.checkpoints(fake_task.task_id) if c.status == "active"]
    assert active and active[0].body["plan"]["plan_id"] == fake_task.plan_record.id
    after = fake.requests[-1].messages
    user = next(m["content"] for m in after if m["role"] == "user")
    # The note was re-rendered at the handoff with the step status from the ledger.
    assert "[SOLOMON plan, not written by the user]" in user
    assert re.search(r"\[next, [1-9]/10 done\] s1\. Averages", user) and "[not started] s2." in user
    assert manager.world.created == ["report"]


def test_repeated_steps_of_one_tool_are_merged():
    steps = [{"id": f"s{i}", "title": f"Average of set {i}", "tool": "calculate_average", "calls": 1,
              "depends_on": [], "done_when": ""} for i in range(1, 9)]
    steps += [{"id": "s9", "title": "Workbook", "tool": "create_excel_workbook", "calls": 1,
               "depends_on": ["s1", "s8"], "done_when": ""},
              {"id": "s10", "title": "Check", "tool": "validate_excel_workbook", "calls": 1,
               "depends_on": ["s9"], "done_when": ""}]
    plan = validate(plan_json(steps=steps))  # 10 steps would exceed the limit of 8 before merging

    assert [(s.id, s.tool, s.calls, s.depends_on) for s in plan.steps] == [
        ("s1", "calculate_average", 8, []), ("s9", "create_excel_workbook", 1, ["s1"]),
        ("s10", "validate_excel_workbook", 1, ["s9"])]


def test_tools_named_in_the_request_must_be_planned():
    body = plan_json(steps=[{"id": "s1", "title": "Averages", "tool": "calculate_average", "calls": 2,
                             "depends_on": [], "done_when": ""}])
    with pytest.raises(PlanInvalid, match="names the tool validate_excel_workbook"):
        validate(body, request="Average them, then check with validate_excel_workbook.")
    validate(body, request="Average them.")


def test_a_step_that_needs_an_unknown_id_is_rejected():
    read = {"id": "s1", "title": "Read", "tool": "read_excel_workbook", "calls": 1, "depends_on": [],
            "done_when": ""}
    with pytest.raises(PlanInvalid, match="needs a workbook_id"):
        validate(plan_json(steps=[read]), request="What is my average grade?")
    validate(plan_json(steps=[read]), request="Read 3f1c2a9e-5b7d-4e21-9c3a-1d2e3f4a5b6c")
    validate(plan_json(steps=[read]), request="Read it", context_text="assistant: workbook "
                                                                       "3f1c2a9e-5b7d-4e21-9c3a-1d2e3f4a5b6c")
    created = {"id": "s1", "title": "Create", "tool": "create_excel_workbook", "calls": 1, "depends_on": [],
               "done_when": ""}
    validate(plan_json(steps=[created, {**read, "id": "s2", "depends_on": ["s1"]}]), request="Make one")


def test_empty_placeholders_do_not_make_a_clarification():
    plan = validate(plan_json("plan", steps=[], question="How are you?", missing_information=["null", "[]"]))
    assert plan.mode == "direct" and plan.missing_information == []


def test_the_completion_note_names_planned_steps_that_did_not_run():
    from orchestrator.plan import completion_note

    plan = validate(plan_json())
    done = [execution(1, "calculate_average"), execution(2, "calculate_average")]
    note = completion_note(plan, done, "Посчитай и создай книгу")
    assert "по плану не выполнено: s2 «Workbook» (create_excel_workbook: 0 из 1)" in note
    assert "s1" not in note and "s3" not in note  # done, and the answer step needs no tool
    assert "planned but not done" in completion_note(plan, done, "Compute and make a workbook")
    assert completion_note(plan, [*done, execution(3, "create_excel_workbook")], "x") == ""
