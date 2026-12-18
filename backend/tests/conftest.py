import os
import shutil

import pytest

# Host applications must not change what the API offers in tests: the Blender
# connector is tested on its own (tests/integration/test_blender_connector.py).
os.environ.setdefault("SOLOMON_BLENDER", "off")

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


@pytest.fixture(autouse=True)
def instant_recovery_waits(monkeypatch):
    """Error-recovery waits (5.7) are recorded instead of slept."""

    from context import manager

    waits: list[float] = []
    monkeypatch.setattr(manager, "_recovery_sleep", waits.append)
    return waits


@pytest.fixture(autouse=True)
def context_without_servers(monkeypatch):
    """Tests that use ``api`` count tokens with a fake, keep tasks in memory, plan nothing.

    Production counts come from llama-server (``/apply-template`` +
    ``/tokenize``) and tasks live in PostgreSQL; neither runs in unit and
    integration tests. Tests of those paths install their own collaborators.
    """

    import dataclasses
    import sys

    api = sys.modules.get("api")
    if api is None:
        yield None
        return
    from context import InMemoryContextStore
    from tests.fakes.fake_tokens import FakeTokenCounter

    counter = FakeTokenCounter()
    store = InMemoryContextStore()
    monkeypatch.setattr(api, "TOKEN_COUNTER", counter)
    monkeypatch.setattr(api, "CONTEXT_STORE", store)
    monkeypatch.setattr(api, "TEMPORARY_CONTEXT_STORE", InMemoryContextStore())
    # The planner (5.2) is a second model call per request; tests of the agent
    # endpoints script only the agent's turns. Planner tests turn it on.
    # Automatic model-turn retries (5.7) would repeat scripted failures; their own tests turn them on.
    monkeypatch.setattr(api, "SETTINGS", dataclasses.replace(api.SETTINGS, planner=False, model_retries=0))
    yield {"counter": counter, "store": store}
