"""Formula function allowlist and external-reference ban (roadmap 3.7, TD-10)."""

from __future__ import annotations

import subprocess

import pytest
import xlsxwriter

from document_agent.excel import validator
from document_agent.excel.excel_engine import create_workbook_from_spec
from document_agent.excel.formula_policy import (
    ALLOWED_FUNCTIONS,
    DENIED_REASONS,
    FormulaPolicyError,
    check_formula,
    formula_problems,
    workbook_formula_problems,
)
from tools import ToolErrorCode

pytestmark = [pytest.mark.security, pytest.mark.unit]


# ------------------------------------------------------------ the policy

@pytest.mark.parametrize(
    "formula",
    [
        "=SUM(B5:B9)",
        "SUM(B5:B9)",
        "=sum(b5:b9)",
        "=_xlfn.STDEV.S(A1:A3)",
        "=_xlfn.XLOOKUP(A1,B1:B3,C1:C3)",
        "=IF(A1>\"a(b\",1,2)",
        "='My Sheet'!B2*2",
        "=Costs!B5+Costs!B6",
        "=(A1+B1)*-2",
        "=SUM(A1:A3)%",
        "=IFERROR(VLOOKUP(A5,Rates!A:B,2,FALSE),0)",
        "=PMT(5%/12,36,-10000)",
        "=TEXT(TODAY(),\"yyyy-mm-dd\")",
        "=\"=WEBSERVICE(1)\"",  # text, not a call
        "=INDEX(B5:B9,MATCH(MAX(B5:B9),B5:B9,0))",
    ],
)
def test_allowed_formulas_pass(formula):
    assert formula_problems(formula) == []
    check_formula(formula)


@pytest.mark.parametrize("name", sorted(DENIED_REASONS))
def test_denied_functions_name_the_reason(name):
    problems = formula_problems(f"={name}(\"x\")")

    assert problems == [f"function {name} is not allowed: {DENIED_REASONS[name]}"]


@pytest.mark.parametrize(
    "formula",
    [
        "=_xlfn.WEBSERVICE(\"http://127.0.0.1/\")",
        "=webservice(\"http://127.0.0.1/\")",
        "=_xlfn.FILTERXML(_xlfn.WEBSERVICE(\"http://x/\"),\"//v\")",
        "=SUM(1,INDIRECT(\"A1\"))",
        "=IF(TRUE,HYPERLINK(\"http://x\",\"y\"),0)",
    ],
)
def test_denied_functions_are_found_anywhere(formula):
    assert any("is not allowed" in problem for problem in formula_problems(formula))


def test_owner_decided_borderline_functions_are_denied():
    for name in ("HYPERLINK", "INDIRECT", "INFO", "CELL"):
        assert name not in ALLOWED_FUNCTIONS
        assert name in DENIED_REASONS
    assert not set(DENIED_REASONS) & ALLOWED_FUNCTIONS


@pytest.mark.parametrize("formula", ["=FOO(1)", "=LET(x,1,x)", "=LAMBDA(x,x)(1)", "=EVALUATE(\"1+1\")"])
def test_unknown_functions_are_rejected(formula):
    problems = formula_problems(formula)

    assert problems and "is not in the list of allowed functions" in problems[0]


@pytest.mark.parametrize(
    "formula",
    [
        "=[1]Sheet1!A1",
        "='[book.xlsx]Sheet1'!A1",
        "=SUM('C:\\data\\[b.xlsx]S'!A1:A3)",
        "=Table1[Amount]",
        "='\\\\server\\share\\[b.xlsx]S'!A1",
    ],
)
def test_external_references_are_rejected(formula):
    problems = formula_problems(formula)

    assert problems and "points outside this workbook" in problems[0]


@pytest.mark.parametrize(
    "formula",
    [
        "='file:///etc/passwd'#$Sheet1.A1",  # LibreOffice external reference
        "='http://127.0.0.1/x.xlsx'#$Sheet1.A1",
        "=DDE(\"soffice\";\"/etc/passwd\";\"A1\")",  # LibreOffice separators
    ],
)
def test_non_excel_syntax_is_rejected(formula):
    assert formula_problems(formula)


def test_check_formula_message_helps_the_model():
    with pytest.raises(FormulaPolicyError) as raised:
        check_formula("=WEBSERVICE(\"http://x\")+FOO(1)+WEBSERVICE(\"http://y\")", "Costs!C5")

    message = str(raised.value)
    assert "at Costs!C5" in message
    assert message.count("WEBSERVICE is not allowed") == 1
    assert "FOO is not in the list" in message
    assert "financial functions that refer only to cells in this workbook" in message
    assert isinstance(raised.value, ValueError)


def test_workbook_problems_are_capped():
    cells = [(f"S!A{i}", "=WEBSERVICE(\"x\")") for i in range(1, 50)]

    found = workbook_formula_problems(cells)

    assert len(found) == 20
    assert found[0].startswith("S!A1: =WEBSERVICE")


# ------------------------------------------------------------ the engine

def _spec(cell=None, **sheet):
    rows = [["Motors", 500], ["Sensors", 300]]
    if cell is not None:
        rows.append(["Total", cell])
    return {"sheets": [{"name": "Costs", "columns": [{"header": "Item"}, {"header": "Cost"}], "rows": rows, **sheet}]}


def test_engine_rejects_a_denied_formula_with_its_cell(tmp_path):
    with pytest.raises(FormulaPolicyError, match=r"at Costs!B7 is not allowed: function WEBSERVICE"):
        create_workbook_from_spec(
            _spec({"formula": "WEBSERVICE(\"http://127.0.0.1/\")"}), tmp_path / "w.xlsx"
        )


def test_engine_still_writes_allowed_formulas(tmp_path):
    result = create_workbook_from_spec(_spec({"formula": "=SUM(B5:B6)"}), tmp_path / "w.xlsx")

    assert result["sheet_names"] == ["Costs"]


@pytest.mark.parametrize(
    "chart",
    [
        {"title": "=WEBSERVICE(\"http://x\")", "series": []},
        {"title": "Costs", "series": [{"name": " =[1]Sheet1!A1", "column": 1, "first_row": 4, "last_row": 5}]},
    ],
)
def test_chart_text_cannot_be_a_formula(tmp_path, chart):
    with pytest.raises(FormulaPolicyError, match="must be plain text"):
        create_workbook_from_spec(_spec(charts=[chart]), tmp_path / "w.xlsx")


def test_tool_reports_the_rule_and_leaves_no_files(executor, excel_output_root):
    result = executor.execute(
        "create_excel_workbook",
        {"file_name": "Budget", "spec": _spec({"formula": "=[1]Sheet1!A1"})},
    )

    assert not result.ok
    assert result.error.code == ToolErrorCode.TOOL_ERROR
    assert "points outside this workbook" in result.error.message
    assert list(excel_output_root.iterdir()) == []


def test_tool_description_tells_the_model_the_rule(registry):
    description = registry.get("create_excel_workbook").description

    assert "WEBSERVICE" in description and "other workbooks" in description


# ---------------------------------------------------------- the validator

def _raw_workbook(path, formula):
    """A file written without the engine, e.g. edited outside SOLOMON."""

    workbook = xlsxwriter.Workbook(str(path))
    sheet = workbook.add_worksheet("Data")
    sheet.write_number("A1", 1)
    sheet.write_formula("A2", formula, None, 0)
    workbook.close()
    return path


def test_validation_reports_disallowed_formulas(tmp_path):
    path = _raw_workbook(tmp_path / "raw.xlsx", "=_xlfn.WEBSERVICE(\"http://127.0.0.1/\")")

    result = validator.validate_workbook(path, recalculate=False)

    assert result["status"] == "failed"
    assert any(
        error.startswith("Formula not allowed: Data!A2:") and "WEBSERVICE" in error
        for error in result["errors"]
    )


def test_recalculation_refuses_before_starting_libreoffice(tmp_path, monkeypatch):
    path = _raw_workbook(tmp_path / "raw.xlsx", "=INFO(\"osversion\")")
    before = path.read_bytes()
    monkeypatch.setattr(validator.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(validator, "_find_uno_python", lambda: "/usr/bin/python3")

    def no_process(*args, **kwargs):
        raise AssertionError("LibreOffice must not be started")

    monkeypatch.setattr(validator.subprocess, "Popen", no_process)

    result = validator.recalculate_with_libreoffice(path)

    assert result["status"] == "failed"
    assert result["message"].startswith("Workbook contains formulas that are not allowed")
    assert result["disallowed_formulas"][0].startswith("Data!A2: =INFO")
    assert path.read_bytes() == before


@pytest.mark.parametrize(
    ("which", "returncode", "expected"),
    [
        (None, 0, ()),
        ("/usr/bin/unshare", 1, ()),
        ("/usr/bin/unshare", 0, ("/usr/bin/unshare", "--user", "--map-current-user", "--net", "--")),
    ],
)
def test_network_isolation_prefix(monkeypatch, which, returncode, expected):
    monkeypatch.setattr(validator.shutil, "which", lambda name: which)
    monkeypatch.setattr(
        validator.subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess(a[0], returncode),
    )
    validator.network_isolation_prefix.cache_clear()
    try:
        assert validator.network_isolation_prefix() == expected
    finally:
        validator.network_isolation_prefix.cache_clear()
