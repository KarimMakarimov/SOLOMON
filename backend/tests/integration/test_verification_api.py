"""Verification through the API (roadmap 5.9): SOLOMON checks the workbook itself."""

from __future__ import annotations

import dataclasses
import json

import pytest

import api
from tests.fakes.fake_llm import FakeChatClient, call, parse_sse, reply, tool_turn

pytestmark = pytest.mark.integration

REQUEST = "Make a small workbook with two rows."
HISTORY = [{"role": "user", "content": REQUEST}]
PLAN = {"objective": "o", "acceptance_criteria": ["a"], "assumptions": [], "constraints": [],
        "missing_information": [], "question": None,
        "steps": [{"id": "s1", "title": "create", "tool": "create_excel_workbook", "calls": 1, "depends_on": []}]}
SPEC = {"title": "T", "sheets": [{"name": "Data", "columns": [{"header": "Item"}, {"header": "Value"}],
                                  "rows": [["a", 1], ["b", 2]]}]}


@pytest.fixture(autouse=True)
def setup(monkeypatch, excel_output_root):
    monkeypatch.setattr(api, "SETTINGS", dataclasses.replace(api.SETTINGS, planner=True))
    monkeypatch.setattr(api, "save_exchange", lambda **values: None)


def fake_validation(monkeypatch, status, errors=()):
    """Replace LibreOffice: the validation tool reports ``status`` for any workbook."""

    lookup = api.TOOL_REGISTRY.get
    ran = []

    def handler(arguments):
        ran.append(arguments["workbook_id"])
        return {"workbook_id": arguments["workbook_id"], "status": status, "errors": list(errors), "warnings": []}

    spec = dataclasses.replace(lookup("validate_excel_workbook"), handler=handler)
    monkeypatch.setattr(api.TOOL_REGISTRY, "get",
                        lambda name: spec if name == "validate_excel_workbook" else lookup(name))
    return ran


def run(monkeypatch, conversation_id, answer):
    monkeypatch.setattr(api, "client", FakeChatClient([
        reply(json.dumps(PLAN)), tool_turn(call("create_excel_workbook", {"file_name": "T", "spec": SPEC})),
        reply(answer)]))
    events = parse_sse(list(api.stream_model_response(history=HISTORY, conversation_id=conversation_id,
                                                     user_content=REQUEST)))
    complete = next(e for e in events if e.get("status") == "complete")
    task_id = complete["task_id"]
    report = [e for e in api.CONTEXT_STORE.task_events(task_id) if e.kind == "verification"][0].details
    return complete, report, task_id


def test_an_unvalidated_workbook_is_validated_by_solomon_and_verified(monkeypatch):
    ran = fake_validation(monkeypatch, "passed")

    complete, report, task_id = run(monkeypatch, 81, "Your workbook is ready.")

    assert len(ran) == 1
    assert complete["task_status"] == "completed" and complete["completion"]["verification"] == "verified"
    assert report["verdict"] == "verified"
    assert [(c["kind"], c["status"]) for c in report["checks"]] == [("plan_step", "passed"), ("spreadsheet", "passed")]
    own = [r for r in api.CONTEXT_STORE.executions(task_id) if r.call_id.startswith("verify_")]
    assert [(r.tool, r.ok) for r in own] == [("validate_excel_workbook", True)]
    assert own[0].id in report["checks"][1]["evidence"]
    assert "verification_run" in [e.kind for e in api.CONTEXT_STORE.task_events(task_id)]


def test_a_failing_validation_and_a_false_claim_lower_the_final_state(monkeypatch):
    fake_validation(monkeypatch, "failed", ["Formula error in B3"])

    complete, report, _ = run(monkeypatch, 82, "Done, and the workbook was validated successfully.")

    assert complete["task_status"] == "partially_completed"
    assert report["verdict"] == "verification_failed"
    by_kind = {c["kind"]: c for c in report["checks"]}
    assert by_kind["spreadsheet"]["detail"] == "Formula error in B3"
    assert by_kind["answer_claim"]["status"] == "failed"


CALC_PLAN = {"objective": "o", "acceptance_criteria": ["a"], "assumptions": [], "constraints": [],
             "missing_information": [], "question": None,
             "steps": [{"id": "s1", "title": "avg", "tool": "calculate_average", "calls": 1, "depends_on": []},
                       {"id": "s2", "title": "create", "tool": "create_excel_workbook", "calls": 1,
                        "depends_on": ["s1"]}]}


@pytest.mark.parametrize("written, final, values_status", [(2, "completed", "passed"),
                                                           (3, "partially_completed", "failed")])
def test_a_workbook_must_carry_the_computed_results(monkeypatch, written, final, values_status):
    fake_validation(monkeypatch, "passed")
    spec = {"title": "T", "sheets": [{"name": "Data", "columns": [{"header": "Set"}, {"header": "Average"}],
                                      "rows": [["A", written]]}]}
    monkeypatch.setattr(api, "client", FakeChatClient([
        reply(json.dumps(CALC_PLAN)), tool_turn(call("calculate_average", {"values": [1, 2, 3]})),
        tool_turn(call("create_excel_workbook", {"file_name": "T", "spec": spec})), reply("Done.")]))

    events = parse_sse(list(api.stream_model_response(history=HISTORY, conversation_id=83, user_content=REQUEST)))

    complete = next(e for e in events if e.get("status") == "complete")
    assert complete["task_status"] == final
    report = [e for e in api.CONTEXT_STORE.task_events(complete["task_id"]) if e.kind == "verification"][0].details
    values = [c for c in report["checks"] if c["kind"] == "spreadsheet_values"][0]
    assert values["status"] == values_status
    reads = [r for r in api.CONTEXT_STORE.executions(complete["task_id"]) if r.tool == "read_excel_workbook"]
    assert len(reads) == 1 and reads[0].call_id.startswith("verify_") and reads[0].id == values["evidence"][0]
