import shutil

import pytest

from tools import ToolExecutor, build_default_registry


@pytest.fixture
def registry():
    return build_default_registry()


@pytest.fixture
def executor(registry):
    return ToolExecutor(registry)


@pytest.fixture
def excel_output_root(tmp_path, monkeypatch):
    """Redirect generated workbooks to a temporary directory."""

    import document_agent.excel.tools as excel_tools

    root = tmp_path / "generated" / "excel"
    root.mkdir(parents=True)
    monkeypatch.setattr(excel_tools, "EXCEL_OUTPUT_ROOT", root)
    return root


def libreoffice_available() -> bool:
    from document_agent.excel.validator import _find_uno_python

    has_office = bool(shutil.which("libreoffice") or shutil.which("soffice"))
    return has_office and _find_uno_python() is not None


@pytest.fixture
def audit_records():
    """Capture audit records (already redacted) instead of logging them."""

    from security import audit

    sink = audit.MemorySink()
    previous = audit.configure(sink)
    yield sink
    audit.configure(previous)
