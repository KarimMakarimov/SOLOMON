"""Verification of a task's result from evidence (roadmap 5.9).

The verifier never trusts the model's description of what it did. Every
check reads the execution ledger, or runs a read-only validation tool
itself, and names the execution records it relied on.

Checks:

| Kind | Evidence | Fails when |
|---|---|---|
| ``plan_step`` | completed executions of each planned tool step | a planned step has no completed call |
| ``spreadsheet`` | the latest ``validate_excel_workbook`` result for each workbook that counts; SOLOMON runs the validation itself when the model did not | LibreOffice recalculation or the structural checks report errors |
| ``spreadsheet_values`` | the values of that workbook, read back with ``read_excel_workbook``, against the results of the task's calculation tools (``ToolSpec.evidence_fields``) | a computed value is not in the workbook (±0.005) |
| ``answer_reference`` | workbook ids and download links in the answer | the answer points to a workbook this task did not create |
| ``answer_claim`` | the answer says the result was validated | no passing validation exists |

File, schema, program-test, document, browser and visual verifiers plug in
the same way (:data:`VERIFIERS`); until such tools exist, tasks that need
them get no check, which shows as ``verification_unavailable``.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Any, Callable, Iterable

VERIFIED = "verified"
PARTIALLY_VERIFIED = "partially_verified"
VERIFICATION_FAILED = "verification_failed"
VERIFICATION_UNAVAILABLE = "verification_unavailable"

PASSED, FAILED, UNAVAILABLE = "passed", "failed", "unavailable"

CREATE_WORKBOOK = "create_excel_workbook"
VALIDATE_WORKBOOK = "validate_excel_workbook"
_UUID = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.IGNORECASE)
_VALIDATION_CLAIM = re.compile(r"\b(validated|validation (passed|succeeded|was successful)|verified|"
                               r"passed (the )?validation)\b", re.IGNORECASE)
_NEGATED = re.compile(r"\b(not|n't|could not|couldn't|failed to|unable to)\b[^.]{0,40}$", re.IGNORECASE)
DETAIL_CHARS = 200
NOT_RUN_CODES = frozenset({"APPROVAL_REQUIRED", "PERMISSION_DENIED", "APPROVAL_DENIED", "APPROVAL_TIMEOUT",
                           "BUDGET_EXCEEDED", "UNKNOWN_TOOL"})


class Verdict(str, Enum):
    VERIFIED = VERIFIED
    PARTIALLY_VERIFIED = PARTIALLY_VERIFIED
    VERIFICATION_FAILED = VERIFICATION_FAILED
    VERIFICATION_UNAVAILABLE = VERIFICATION_UNAVAILABLE


@dataclass
class Check:
    kind: str
    target: str
    status: str  # passed | failed | unavailable
    evidence: list[str] = field(default_factory=list)  # execution ids
    detail: str = ""

    def as_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["detail"] = data["detail"][:DETAIL_CHARS]
        return data


@dataclass
class VerificationReport:
    verdict: Verdict
    checks: list[Check]

    @property
    def task_status(self) -> str:
        """``completed`` only on evidence; nothing to check (a plain answer) is not a failure."""

        if self.verdict is Verdict.VERIFIED or (self.verdict is Verdict.VERIFICATION_UNAVAILABLE and not self.checks):
            return "completed"
        return "partially_completed"

    def as_dict(self) -> dict[str, Any]:
        return {"verdict": self.verdict.value, "outcome": self.task_status,
                "checks": [check.as_dict() for check in self.checks]}


def verdict_of(checks: list[Check]) -> Verdict:
    if not checks:
        return Verdict.VERIFICATION_UNAVAILABLE
    statuses = {check.status for check in checks}
    if FAILED in statuses:
        return Verdict.VERIFICATION_FAILED
    if statuses == {PASSED}:
        return Verdict.VERIFIED
    if PASSED in statuses:
        return Verdict.PARTIALLY_VERIFIED
    return Verdict.VERIFICATION_UNAVAILABLE


# ---------------------------------------------------------------- helpers

def _payload(record: Any) -> dict[str, Any]:
    result = record.result if isinstance(record.result, dict) else {}
    inner = result.get("result")
    return inner if isinstance(inner, dict) else {}


def _argument_workbook(record: Any) -> str | None:
    """The workbook id in a call's recorded (redacted, bounded) arguments preview."""

    found = _UUID.search(getattr(record, "arguments_preview", "") or "")
    return found.group(0).lower() if found else None


def _workbook_id(value: Any) -> str | None:
    try:
        return str(uuid.UUID(str(value)))
    except (ValueError, TypeError, AttributeError):
        return None


def created_workbooks(executions: Iterable[Any]) -> list[tuple[str, str]]:
    """``(workbook_id, execution id)`` of each workbook this task created, oldest first."""

    found = []
    for record in executions:
        if record.tool == CREATE_WORKBOOK and record.status == "completed" and record.ok \
                and record.deduplicated_from is None:
            workbook = _workbook_id(_payload(record).get("workbook_id"))
            if workbook:
                found.append((workbook, record.id))
    return found


def _validation_of(result: dict[str, Any]) -> tuple[str, str]:
    status = result.get("status")
    errors = result.get("errors") or []
    if status == "passed":
        return PASSED, ""
    if status == "unavailable":
        return UNAVAILABLE, str(result.get("message", "validation unavailable"))
    return FAILED, "; ".join(str(e) for e in errors) or str(result.get("message", "validation failed"))


def latest_validations(executions: Iterable[Any]) -> dict[str, tuple[str, str, str]]:
    """workbook_id → (status, detail, execution id) of the last finished validation of it."""

    latest: dict[str, tuple[str, str, str]] = {}
    for record in executions:
        if record.tool != VALIDATE_WORKBOOK or record.status not in ("completed", "failed"):
            continue
        workbook = _workbook_id(_payload(record).get("workbook_id")) or _argument_workbook(record)
        if workbook is None:
            continue
        if record.ok:
            status, detail = _validation_of(_payload(record))
        else:
            stored = record.result if isinstance(record.result, dict) else {}
            # Refused before it ran (approval, policy, budget): nothing was learnt about the workbook.
            status = UNAVAILABLE if stored.get("code") in NOT_RUN_CODES else FAILED
            detail = str(stored.get("error") or "the validation call failed")
        latest[workbook] = (status, detail, record.id)
    return latest


# ---------------------------------------------------------------- checks

def check_plan(plan_steps: Iterable[Any], executions: list[Any]) -> list[Check]:
    checks = []
    for step in plan_steps:
        if not getattr(step, "tool", None):
            continue
        done = step.status == "completed"
        evidence = [r.id for r in executions if r.tool == step.tool and r.ok and r.status == "completed"][:10]
        checks.append(Check("plan_step", step.id, PASSED if done else FAILED, evidence,
                            "" if done else f"{step.tool}: {step.done_calls} of {step.calls} planned calls done"))
    return checks


def target_workbooks(executions: list[Any], answer: str) -> list[str]:
    """The workbooks that count: those the answer names, else the last one created."""

    ids = [workbook for workbook, _ in created_workbooks(executions)]
    named = [workbook for workbook in ids if workbook in answer.lower()]
    return list(dict.fromkeys(named)) or ids[-1:]


def check_spreadsheets(executions: list[Any], answer: str,
                       validate: Callable[[str], Any] | None) -> list[Check]:
    targets = target_workbooks(executions, answer)
    if not targets:
        return []
    validations = latest_validations(executions)
    checks = []
    for workbook in targets:
        if workbook not in validations and validate is not None:
            validate(workbook)  # SOLOMON validates itself; recorded in the ledger
            validations = latest_validations(validate.executions())  # type: ignore[attr-defined]
        if workbook in validations:
            status, detail, execution_id = validations[workbook]
            checks.append(Check("spreadsheet", workbook, status, [execution_id], detail))
        else:
            checks.append(Check("spreadsheet", workbook, UNAVAILABLE, [],
                                "no validation could be run for this workbook"))
    return checks


VALUE_TOLERANCE = 0.005  # two-decimal rounding of a computed value is still that value


def computed_values(executions: Iterable[Any], fields_of: Callable[[str], frozenset[str]]) -> list[tuple[float, str]]:
    """``(value, execution id)`` of every answer of a calculation tool in this task."""

    values = []
    for record in executions:
        fields = fields_of(record.tool)
        if not fields or not record.ok or record.status != "completed" or record.deduplicated_from is not None:
            continue
        payload = _payload(record)
        for name in sorted(fields):
            value = payload.get(name)
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                values.append((float(value), record.id))
    return values


def numbers_in(value: Any) -> list[float]:
    """Every number in a read-back workbook preview (cell values and formula results)."""

    if isinstance(value, bool):
        return []
    if isinstance(value, (int, float)):
        return [float(value)]
    if isinstance(value, dict):
        return [n for item in value.values() for n in numbers_in(item)]
    if isinstance(value, list):
        return [n for item in value for n in numbers_in(item)]
    return []


def check_values(executions: list[Any], targets: list[str], fields_of: Callable[[str], frozenset[str]] | None,
                 inspect: Callable[[str], tuple[list[float], str] | None] | None) -> list[Check]:
    if fields_of is None:
        return []
    computed = computed_values(executions, fields_of)
    if not computed:
        return []
    checks = []
    for workbook in targets:
        seen = inspect(workbook) if inspect is not None else None
        if seen is None:
            checks.append(Check("spreadsheet_values", workbook, UNAVAILABLE, [], "the workbook could not be read back"))
            continue
        numbers, read_id = seen
        missing = [(value, eid) for value, eid in computed
                   if not any(abs(value - number) <= VALUE_TOLERANCE for number in numbers)]
        evidence = [read_id, *dict.fromkeys(eid for _, eid in (missing or computed))][:12]
        if missing:
            shown = ", ".join(f"{value:g}" for value, _ in missing[:6])
            checks.append(Check("spreadsheet_values", workbook, FAILED, evidence,
                                f"{len(missing)} of {len(computed)} computed values are not in the workbook: {shown}"))
        else:
            checks.append(Check("spreadsheet_values", workbook, PASSED, evidence,
                                f"all {len(computed)} computed values are in the workbook"))
    return checks


def check_answer(executions: list[Any], answer: str, spreadsheet_checks: list[Check]) -> list[Check]:
    checks = []
    created = {workbook for workbook, _ in created_workbooks(executions)}
    for mentioned in dict.fromkeys(m.lower() for m in _UUID.findall(answer)):
        if created and mentioned not in created:
            checks.append(Check("answer_reference", mentioned, FAILED, [],
                                "the answer names a workbook this task did not create"))
    claim = _VALIDATION_CLAIM.search(answer)
    if claim and not _NEGATED.search(answer[max(0, claim.start() - 60):claim.start()]):
        passing = [c for c in spreadsheet_checks if c.status == PASSED]
        has_validation_tool = any(r.tool.startswith("validate_") for r in executions)
        if spreadsheet_checks or has_validation_tool:
            checks.append(Check("answer_claim", claim.group(0), PASSED if passing else FAILED,
                                [e for c in passing for e in c.evidence],
                                "" if passing else "the answer claims a validation that did not pass"))
    return checks


VERIFIERS: dict[str, str] = {
    "plan_step": "ledger evidence for each planned tool step",
    "spreadsheet": "validate_excel_workbook (LibreOffice recalculation and structure)",
    "spreadsheet_values": "read_excel_workbook: computed results are in the workbook",
    "answer_reference": "artifacts named in the answer exist in the ledger",
    "answer_claim": "validation claims in the answer are backed by a passing validation",
    "file": "unavailable: no file tools yet",
    "schema": "tool input and output schemas are enforced by the executor at every call",
    "program_tests": "unavailable: no code tools yet (Phase 7)",
    "document": "unavailable: generated documents other than workbooks do not exist yet",
    "browser": "unavailable: no browser tools yet (Phase 6)",
    "visual": "unavailable: no screen tools yet (Phase 6+)",
}


def verify(*, plan_steps: Iterable[Any], executions: list[Any], answer: str,
           validate: Callable[[str], Any] | None = None,
           fields_of: Callable[[str], frozenset[str]] | None = None,
           inspect: Callable[[str], tuple[list[float], str] | None] | None = None) -> VerificationReport:
    checks = check_plan(plan_steps, executions)
    spreadsheets = check_spreadsheets(executions, answer or "", validate)
    if validate is not None and spreadsheets:
        executions = validate.executions()  # type: ignore[attr-defined]
    checks += spreadsheets
    checks += check_values(executions, target_workbooks(executions, answer or ""), fields_of, inspect)
    checks += check_answer(executions, answer or "", spreadsheets)
    return VerificationReport(verdict_of(checks), checks)
