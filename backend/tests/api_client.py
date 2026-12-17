"""HTTP test client for ``api.app`` that passes the access checks of task 3.6."""

from __future__ import annotations

from fastapi.testclient import TestClient

TEST_TOKEN = "test-token-" + "x" * 32
BASE_URL = "http://127.0.0.1:8001"


def api_client(token: str | None = TEST_TOKEN, **kwargs) -> TestClient:
    """Client with a loopback ``Host`` and the bearer token.

    Sets ``api.API_ACCESS.token`` to ``TEST_TOKEN`` unless a server
    lifespan has already issued one.
    """

    import api

    if api.API_ACCESS.token is None:
        api.API_ACCESS.token = TEST_TOKEN
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    return TestClient(api.app, base_url=BASE_URL, headers=headers, **kwargs)
