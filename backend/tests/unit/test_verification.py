"""Verification from evidence (roadmap 5.9), on hand-made ledger records."""

from __future__ import annotations

from dataclasses import dataclass, field

import pytest

from orchestrator import verification as v
from orchestrator.plan import StepProgress

pytestmark = pytest.mark.unit

WB1 = "11111111-1111-4111-8111-111111111111"
WB2 = "22222222-2222-4222-8222-222222222222"


@dataclass
class Record:
    id: str
    tool: str
    ok: bool = True
    status: str = "completed"
    result: dict = field(default_factory=dict)
    arguments_preview: str = ""
    deduplicated_from: str | None = None


def created(eid, workbook):
    return Record(eid, "create_excel_workbook", result={"ok": True, "result": {"workbook_id": workbook}})


def validated(eid, workbook, status="passed", errors=()):
    return Record(eid, "validate_excel_workbook", arguments_preview=f'{{"workbook_id": "{workbook}"}}',
                  result={"ok": True, "result": {"workbook_id": workbook, "status": status, "errors": list(errors)}})


def step(status="completed", tool="calculate_average"):
    return StepProgress("s1", "t", tool, 1, done_calls=1 if status == "completed" else 0, status=status)


def test_nothing_to_check_is_unavailable_and_not_a_failure():
    report = v.verify(plan_steps=[], executions=[], answer="Hello!")
    assert report.verdict is v.Verdict.VERIFICATION_UNAVAILABLE and report.task_status == "completed"
    assert report.as_dict() == {"verdict": "verification_unavailable", "outcome": "completed", "checks": []}


def test_plan_steps_need_ledger_evidence():
    ok = v.verify(plan_steps=[step()], executions=[Record("e1", "calculate_average")], answer="2")
    assert ok.verdict is v.Verdict.VERIFIED and ok.checks[0].evidence == ["e1"]
    missing = v.verify(plan_steps=[step("pending")], executions=[], answer="2")
    assert missing.verdict is v.Verdict.VERIFICATION_FAILED and missing.task_status == "partially_completed"
    assert missing.checks[0].detail == "calculate_average: 0 of 1 planned calls done"


@pytest.mark.parametrize("status, errors, verdict", [
    ("passed", (), v.Verdict.VERIFIED),
    ("failed", ("Formula error in B7",), v.Verdict.VERIFICATION_FAILED),
])
def test_the_validation_result_not_the_call_status_decides(status, errors, verdict):
    report = v.verify(plan_steps=[], answer="Done.",
                      executions=[created("c1", WB1), validated("x1", WB1, status, errors)])
    assert report.verdict is verdict
    [check] = report.checks
    assert (check.kind, check.target, check.evidence) == ("spreadsheet", WB1, ["x1"])
    assert check.detail == "; ".join(errors)


def test_solomon_validates_itself_when_the_model_did_not():
    executions = [created("c1", WB1)]

    class Validate:
        calls = []

        def __call__(self, workbook):
            self.calls.append(workbook)
            executions.append(validated("own", workbook))

        def executions(self):
            return executions

    validate = Validate()
    report = v.verify(plan_steps=[], executions=list(executions), answer="Created.", validate=validate)
    assert validate.calls == [WB1] and report.verdict is v.Verdict.VERIFIED
    assert report.checks[0].evidence == ["own"]


def test_without_a_validator_the_check_is_unavailable_and_the_task_partial():
    report = v.verify(plan_steps=[step()], executions=[Record("e1", "calculate_average"), created("c1", WB1)],
                      answer="Created.")
    assert report.verdict is v.Verdict.PARTIALLY_VERIFIED and report.task_status == "partially_completed"


def test_the_workbook_that_counts_is_the_one_the_answer_names_else_the_last():
    executions = [created("c1", WB1), created("c2", WB2), validated("x1", WB1)]
    named = v.verify(plan_steps=[], executions=executions, answer=f"Your workbook: /files/{WB1}")
    assert [c.target for c in named.checks if c.kind == "spreadsheet"] == [WB1]
    assert named.verdict is v.Verdict.VERIFIED
    last = v.verify(plan_steps=[], executions=executions, answer="Done.")
    assert [(c.target, c.status) for c in last.checks] == [(WB2, "unavailable")]


def test_an_answer_naming_a_workbook_the_task_did_not_create_fails():
    report = v.verify(plan_steps=[], executions=[created("c1", WB1), validated("x1", WB1)],
                      answer=f"See {WB1} and {WB2}.")
    assert [(c.kind, c.target, c.status) for c in report.checks] == [
        ("spreadsheet", WB1, "passed"), ("answer_reference", WB2, "failed")]


def test_a_validation_claim_needs_a_passing_validation():
    failing = [created("c1", WB1), validated("x1", WB1, "failed", ("bad",))]
    claim = v.verify(plan_steps=[], executions=failing, answer="The workbook was validated successfully.")
    assert ("answer_claim", "failed") in [(c.kind, c.status) for c in claim.checks]
    honest = v.verify(plan_steps=[], executions=failing, answer="The workbook could not be validated.")
    assert "answer_claim" not in [c.kind for c in honest.checks]
    backed = v.verify(plan_steps=[], executions=[created("c1", WB1), validated("x1", WB1)],
                      answer="It passed validation.")
    assert [(c.kind, c.status, c.evidence) for c in backed.checks][-1] == ("answer_claim", "passed", ["x1"])


def test_a_validation_refused_before_running_is_unavailable():
    refused = Record("x1", "validate_excel_workbook", ok=False, status="failed",
                     arguments_preview=f'{{"workbook_id": "{WB1}"}}',
                     result={"ok": False, "error": "Approval required", "code": "APPROVAL_REQUIRED"})
    report = v.verify(plan_steps=[], executions=[created("c1", WB1), refused], answer="Done.")
    assert [(c.status, c.evidence) for c in report.checks] == [("unavailable", ["x1"])]


def test_every_master_prompt_kind_is_declared():
    assert {"file", "schema", "program_tests", "document", "spreadsheet", "browser", "visual"} <= set(v.VERIFIERS)


def averaged(eid, value):
    return Record(eid, "calculate_average", result={"ok": True, "result": {"average": value, "count": 3}})


FIELDS = {"calculate_average": frozenset({"average"})}.get


def fields_of(tool):
    return FIELDS(tool) or frozenset()


@pytest.mark.parametrize("cells, status, detail", [
    ([["Set", "Average"], ["A", 2.0], ["B", {"cached_value": 42.333333}]], "passed", "all 2 computed values"),
    ([["Set", "Average"], ["A", 2.0], ["B", 42.33]], "passed", "all 2"),  # rounded to two decimals is fine
    ([["Set", "Average"], ["A", 2.0], ["B", 41.0]], "failed", "1 of 2 computed values are not in the workbook: 42.3333"),
])
def test_computed_values_must_be_in_the_workbook(cells, status, detail):
    executions = [averaged("a1", 2.0), averaged("a2", 42.333333), created("c1", WB1), validated("x1", WB1)]
    report = v.verify(plan_steps=[], executions=executions, answer="Done.", fields_of=fields_of,
                      inspect=lambda workbook: (v.numbers_in(cells), "r1"))
    [values] = [c for c in report.checks if c.kind == "spreadsheet_values"]
    assert values.status == status and values.detail.startswith(detail) and values.evidence[0] == "r1"
    assert report.verdict is (v.Verdict.VERIFIED if status == "passed" else v.Verdict.VERIFICATION_FAILED)


def test_no_calculations_or_no_read_back():
    plain = v.verify(plan_steps=[], executions=[created("c1", WB1), validated("x1", WB1)], answer="",
                     fields_of=fields_of, inspect=lambda w: ([], "r1"))
    assert [c.kind for c in plain.checks] == ["spreadsheet"]
    unread = v.verify(plan_steps=[], executions=[averaged("a1", 2.0), created("c1", WB1), validated("x1", WB1)],
                      answer="", fields_of=fields_of, inspect=lambda w: None)
    assert [(c.kind, c.status) for c in unread.checks][-1] == ("spreadsheet_values", "unavailable")
    assert unread.verdict is v.Verdict.PARTIALLY_VERIFIED


def test_numbers_in_ignores_booleans_and_text():
    assert v.numbers_in([["x", True, 1, {"formula": "=A1", "cached_value": 2.5}, None]]) == [1.0, 2.5]
