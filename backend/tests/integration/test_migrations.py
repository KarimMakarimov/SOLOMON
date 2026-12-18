"""Schema migrations and the connection pool (roadmap 3.8, TD-11).

Database tests run in temporary schemas of the configured database and drop
them afterwards; the live ``public`` schema is only read.
"""

from __future__ import annotations

import shutil
import uuid
from pathlib import Path

import pytest

import database
import migrations
from migrations import MigrationError, Migration, discover, snapshot_differences
from settings import load_settings

BASELINE = migrations.MIGRATIONS_DIR / "0001_baseline.sql"


# ------------------------------------------------------------ no database

@pytest.mark.unit
def test_shipped_migrations_are_numbered_from_one():
    found = discover()

    assert [m.version for m in found] == list(range(1, len(found) + 1))
    assert found[0].name == "baseline"
    assert len(found[0].checksum) == 64


@pytest.mark.unit
@pytest.mark.parametrize(
    ("names", "message"),
    [
        (["0001_a.sql", "0003_c.sql"], "without gaps"),
        (["0002_b.sql"], "without gaps"),
        (["1_a.sql"], "must look like 0001_name.sql"),
        (["0001_Bad-Name.sql"], "must look like 0001_name.sql"),
    ],
)
def test_discover_rejects_bad_files(tmp_path, names, message):
    for name in names:
        (tmp_path / name).write_text("SELECT 1;")

    with pytest.raises(MigrationError, match=message):
        discover(tmp_path)


@pytest.mark.unit
def test_snapshot_differences_are_readable():
    expected = {"tables": {"a": [("id", "bigint", True, None)]}, "indexes": {"i": "CREATE INDEX i"}}
    actual = {"tables": {"a": [("id", "integer", True, None)], "extra": []}, "indexes": {}}

    assert snapshot_differences(expected, actual) == [
        "tables: a differs (expected [('id', 'bigint', True, None)], found [('id', 'integer', True, None)])",
        "tables: extra is not in the migrations",
        "indexes: i is missing",
    ]


@pytest.mark.unit
def test_pool_settings_are_validated():
    settings = load_settings({"SOLOMON_DB_POOL_MIN_SIZE": "4"})
    assert (settings.db_pool_min_size, settings.db_pool_max_size, settings.db_pool_timeout_s) == (4, 10, 10)
    assert load_settings({"SOLOMON_DB_POOL_MIN_SIZE": "20"}).db_pool_max_size == 20

    with pytest.raises(ValueError, match="SOLOMON_DB_POOL_MAX_SIZE \\(2\\) must be at least"):
        load_settings({"SOLOMON_DB_POOL_MIN_SIZE": "3", "SOLOMON_DB_POOL_MAX_SIZE": "2"})


@pytest.mark.unit
def test_start_migrates_before_opening_the_pool(monkeypatch):
    calls = []

    class FakeConnection:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(database, "connect_direct", lambda **kw: calls.append(("connect", kw)) or FakeConnection())
    monkeypatch.setattr(migrations, "apply", lambda c: calls.append("apply") or {"current": 1, "applied": [], "adopted": False})
    monkeypatch.setattr(database, "open_pool", lambda *a: calls.append(("pool", a)))

    state = database.start(load_settings({"SOLOMON_DB_POOL_MAX_SIZE": "3"}))

    assert calls == [("connect", {"autocommit": True}), "apply", ("pool", (1, 3, 10))]
    assert state == {"current": 1, "applied": [], "adopted": False, "pool_min_size": 1, "pool_max_size": 3}


# --------------------------------------------------------------- database

psycopg = pytest.importorskip("psycopg")


@pytest.fixture
def connection():
    try:
        connection = database.connect_direct(autocommit=True)
    except (ValueError, psycopg.Error) as exc:
        pytest.skip(f"PostgreSQL not available: {exc}")
    yield connection
    connection.close()


@pytest.fixture
def schema(connection):
    """An empty temporary schema, dropped afterwards."""

    name = f"solomon_test_{uuid.uuid4().hex[:12]}"
    connection.execute(f'CREATE SCHEMA "{name}"')
    yield name
    connection.execute(f'DROP SCHEMA IF EXISTS "{name}" CASCADE')


def _records(connection, schema):
    return connection.execute(
        f'SELECT version, name, adopted FROM "{schema}".schema_migrations ORDER BY version'
    ).fetchall()


def _copy_with(tmp_path, *extra: tuple[str, str]) -> list[Migration]:
    shutil.copy(BASELINE, tmp_path / BASELINE.name)
    for name, text in extra:
        (tmp_path / name).write_text(text)
    return discover(tmp_path)


requires_db = pytest.mark.requires_db


@requires_db
@pytest.mark.integration
def test_fresh_schema_from_migrations_equals_the_live_schema(connection, schema):
    # The live database is compared at its own version: the API applies newer
    # migrations at its next start (owner decision), not this test.
    live_version = migrations.status(connection, schema="public")["current"]
    assert live_version >= 1
    result = migrations.apply(connection, schema=schema, migrations=discover()[:live_version])

    assert result["current"] == live_version and result["applied"] == list(range(1, live_version + 1))
    fresh = migrations.schema_snapshot(connection, schema)
    live = migrations.schema_snapshot(connection, "public")
    assert snapshot_differences(fresh, live) == []


CONTEXT_TABLES = {"tasks", "tool_executions", "context_checkpoints", "context_sessions", "task_plans", "task_events"}


@requires_db
@pytest.mark.integration
def test_all_migrations_build_a_fresh_schema(connection, schema):
    result = migrations.apply(connection, schema=schema)

    assert result == {"schema": schema, "current": 7, "applied": [1, 2, 3, 4, 5, 6, 7], "adopted": False}
    assert _records(connection, schema) == [(1, "baseline", False), (2, "context_manager", False),
                                            (3, "task_plans", False), (4, "task_routing", False), (5, "task_state", False), (6, "task_budget", False), (7, "web_cache", False)]
    tables = set(migrations.schema_snapshot(connection, schema)["tables"])
    assert tables == {"approvals", "conversations", "documents", "memories", "messages", "web_cache", *CONTEXT_TABLES}


@requires_db
@pytest.mark.integration
def test_apply_is_idempotent(connection, schema):
    migrations.apply(connection, schema=schema)

    again = migrations.apply(connection, schema=schema)

    assert again["applied"] == [] and again["adopted"] is False
    assert migrations.status(connection, schema=schema)["pending"] == []


@requires_db
@pytest.mark.integration
def test_existing_schema_from_the_old_scripts_is_adopted(connection, schema):
    connection.execute(f'SET search_path TO "{schema}"')
    connection.execute(BASELINE.read_text())  # what init_*.py used to create
    before = migrations.status(connection, schema=schema)
    assert before["current"] == 0 and len(before["unmanaged_tables"]) == 5

    result = migrations.apply(connection, schema=schema)

    # The adopted baseline is recorded; later migrations then run as usual.
    later = discover()[1:]
    assert result["adopted"] is True and result["applied"] == [m.version for m in later]
    assert _records(connection, schema) == [(1, "baseline", True), *((m.version, m.name, False) for m in later)]


@requires_db
@pytest.mark.integration
def test_adoption_is_refused_when_the_schema_differs(connection, schema):
    connection.execute(f'SET search_path TO "{schema}"')
    connection.execute(BASELINE.read_text())
    connection.execute("ALTER TABLE messages ADD COLUMN extra TEXT")
    connection.execute("DROP INDEX idx_documents_sha256")

    with pytest.raises(MigrationError) as raised:
        migrations.apply(connection, schema=schema)

    message = str(raised.value)
    assert "does not match 0001_baseline.sql" in message
    assert "tables: messages differs" in message
    assert "indexes: idx_documents_sha256 is missing" in message
    exists = connection.execute("SELECT to_regclass(%s)", (f'"{schema}".schema_migrations',)).fetchone()[0]
    assert exists is None  # a refused adoption leaves no trace


@requires_db
@pytest.mark.integration
def test_baseline_check_leaves_no_temporary_schema(connection):
    before = connection.execute(
        "SELECT count(*) FROM pg_namespace WHERE nspname LIKE 'solomon_baseline_%'"
    ).fetchone()[0]

    snapshot = migrations.baseline_snapshot(connection, discover()[0])

    after = connection.execute(
        "SELECT count(*) FROM pg_namespace WHERE nspname LIKE 'solomon_baseline_%'"
    ).fetchone()[0]
    assert "conversations" in snapshot["tables"]
    assert after == before


@requires_db
@pytest.mark.integration
def test_next_migration_runs_in_order(connection, schema, tmp_path):
    found = _copy_with(tmp_path, ("0002_notes.sql", "CREATE TABLE notes (id BIGSERIAL PRIMARY KEY, body TEXT NOT NULL);"))

    result = migrations.apply(connection, schema=schema, migrations=found)

    assert result["applied"] == [1, 2] and result["current"] == 2
    assert "notes" in migrations.schema_snapshot(connection, schema)["tables"]


@requires_db
@pytest.mark.integration
def test_failing_migration_is_rolled_back(connection, schema, tmp_path):
    migrations.apply(connection, schema=schema, migrations=discover()[:1])
    found = _copy_with(
        tmp_path,
        ("0002_broken.sql", "CREATE TABLE half_done (id INT); SELECT * FROM no_such_table;"),
    )

    with pytest.raises(psycopg.errors.UndefinedTable):
        migrations.apply(connection, schema=schema, migrations=found)

    assert "half_done" not in migrations.schema_snapshot(connection, schema)["tables"]
    assert _records(connection, schema) == [(1, "baseline", False)]
    locked = connection.execute(
        "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND pid = pg_backend_pid()"
    ).fetchone()[0]
    assert locked == 0  # the advisory lock was released


@requires_db
@pytest.mark.integration
def test_edited_applied_migration_is_refused(connection, schema, tmp_path):
    migrations.apply(connection, schema=schema, migrations=discover()[:1])
    found = _copy_with(tmp_path)
    (tmp_path / BASELINE.name).write_text(BASELINE.read_text() + "\n-- edited\n")

    with pytest.raises(MigrationError, match="was changed after it was applied"):
        migrations.apply(connection, schema=schema, migrations=discover(tmp_path))
    assert found  # the unedited copy was valid


@requires_db
@pytest.mark.integration
def test_database_newer_than_the_code_is_refused(connection, schema, tmp_path):
    known = sorted(migrations.MIGRATIONS_DIR.glob("0*.sql"))[1:]
    unknown = len(known) + 2
    found = _copy_with(tmp_path, *((path.name, path.read_text()) for path in known),
                       (f"{unknown:04d}_x.sql", "SELECT 1;"))
    migrations.apply(connection, schema=schema, migrations=found)

    with pytest.raises(MigrationError, match=rf"migrations \[{unknown}\] that this code does not know"):
        migrations.apply(connection, schema=schema)


@requires_db
@pytest.mark.integration
def test_apply_needs_autocommit(schema):
    with database.connect_direct() as plain:
        with pytest.raises(MigrationError, match="autocommit"):
            migrations.apply(plain, schema=schema)


@requires_db
@pytest.mark.integration
def test_pool_serves_get_connection(connection):
    assert database.pool_stats() is None
    database.open_pool(1, 2, 5)
    try:
        with pytest.raises(RuntimeError, match="already open"):
            database.open_pool(1, 2, 5)
        with database.get_connection() as first, database.get_connection() as second:
            pids = {c.execute("SELECT pg_backend_pid()").fetchone()[0] for c in (first, second)}
        with database.get_connection() as again:
            reused = again.execute("SELECT pg_backend_pid()").fetchone()[0]
        stats = database.pool_stats()
    finally:
        database.close_pool()

    assert len(pids) == 2 and reused in pids  # connections are reused
    assert stats["pool_max"] == 2
    assert database.pool_stats() is None


@requires_db
@pytest.mark.integration
def test_pooled_connection_rolls_back_on_error(connection, schema):
    connection.execute(f'CREATE TABLE "{schema}".t (v INT)')
    database.open_pool(1, 1, 5)
    try:
        with pytest.raises(ZeroDivisionError):
            with database.get_connection() as pooled:
                pooled.execute(f'INSERT INTO "{schema}".t VALUES (1)')
                raise ZeroDivisionError
        with database.get_connection() as pooled:
            pooled.execute(f'INSERT INTO "{schema}".t VALUES (2)')
    finally:
        database.close_pool()

    assert connection.execute(f'SELECT v FROM "{schema}".t').fetchall() == [(2,)]
