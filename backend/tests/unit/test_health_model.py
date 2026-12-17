"""Tests for the loaded-model name reported by GET /health."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

import api

pytestmark = pytest.mark.unit


class FakeModels:
    def __init__(self, ids=None, error=None):
        self._ids = ids or []
        self._error = error

    def list(self):
        if self._error:
            raise self._error
        return SimpleNamespace(data=[SimpleNamespace(id=model_id) for model_id in self._ids])


class FakeClient:
    def __init__(self, models):
        self.models = models
        self.options = None

    def with_options(self, **options):
        self.options = options
        return self


def use_models(monkeypatch, **kwargs):
    fake = FakeClient(FakeModels(**kwargs))
    monkeypatch.setattr(api, "client", fake)
    return fake


@pytest.mark.parametrize(
    ("model_id", "expected"),
    [
        ("/home/user/SOLOMON/models/gpt-oss-20b-MXFP4.gguf", "gpt-oss-20b-MXFP4"),
        ("gpt-oss-20b-MXFP4.GGUF", "gpt-oss-20b-MXFP4"),
        ("C:\\models\\Qwen3-8B-Q4_K_M.gguf", "Qwen3-8B-Q4_K_M"),
        ("local-model", "local-model"),
    ],
)
def test_reports_the_model_file_name(monkeypatch, model_id, expected):
    fake = use_models(monkeypatch, ids=[model_id])

    assert api.loaded_model() == expected
    assert fake.options == {"timeout": 3.0, "max_retries": 0}


def test_none_when_the_model_server_is_down(monkeypatch, caplog):
    use_models(monkeypatch, error=ConnectionError("refused"))

    assert api.loaded_model() is None
    assert any("Could not read the loaded model" in message for message in caplog.messages)


@pytest.mark.parametrize("ids", [[], [""]])
def test_none_when_no_model_is_listed(monkeypatch, ids):
    use_models(monkeypatch, ids=ids)

    assert api.loaded_model() is None
