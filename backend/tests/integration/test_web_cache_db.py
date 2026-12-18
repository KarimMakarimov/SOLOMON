"""The PostgreSQL web cache (roadmap 6.5, migration 0007) in a temporary schema."""

from __future__ import annotations

import time
import uuid
from contextlib import contextmanager

import psycopg
import pytest

import database
import migrations
from internet.research import PostgresWebCache

pytestmark = [pytest.mark.integration, pytest.mark.requires_db]


@pytest.fixture
def cache():
    try:
        admin = database.connect_direct(autocommit=True)
    except (ValueError, psycopg.Error) as exc:
        pytest.skip(f"PostgreSQL not available: {exc}")
    schema = f"solomon_test_{uuid.uuid4().hex[:12]}"
    admin.execute(f'CREATE SCHEMA "{schema}"')
    migrations.apply(admin, schema=schema)

    @contextmanager
    def connect():
        with database.connect_direct(autocommit=True, options=f"-c search_path={schema}") as conn:
            yield conn

    yield PostgresWebCache(connect)
    admin.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
    admin.close()


def test_entries_are_stored_replaced_and_expire(cache):
    assert cache.get("page:a") is None
    cache.put("page:a", {"title": "A", "text": "é"}, 60)
    assert cache.get("page:a") == {"title": "A", "text": "é"}
    cache.put("page:a", {"title": "B"}, 60)
    assert cache.get("page:a") == {"title": "B"}
    cache.put("page:short", {"x": 1}, 0.5)
    time.sleep(1.0)
    assert cache.get("page:short") is None
    cache.put("page:off", {"x": 1}, 0)
    assert cache.get("page:off") is None
