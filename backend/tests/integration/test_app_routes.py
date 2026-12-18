"""Routes moved out of api.py (roadmap 5.11) are still served with the same paths."""

from __future__ import annotations

import pytest

import api
from tests.api_client import api_client

pytestmark = pytest.mark.integration

MOVED = {("get", "/chats"), ("post", "/chats"), ("patch", "/chats/{conversation_id}"),
         ("delete", "/chats/{conversation_id}"), ("get", "/chats/{conversation_id}/messages"),
         ("get", "/generated-files/excel/{workbook_id}")}


def test_the_moved_routes_are_registered():
    paths = api.app.openapi()["paths"]
    assert {(method, path) for path, ops in paths.items() for method in ops} >= MOVED


def test_the_download_route_answers_from_its_router():
    response = api_client().get("/generated-files/excel/not-a-uuid")
    assert response.status_code == 400
