"""PostgreSQL schema migrations (roadmap 3.8, TD-11).

Owner decision: numbered SQL files and this small runner instead of Alembic
(no new dependency, raw SQL only). Files are named ``NNNN_<name>.sql``
(``0001_baseline.sql``, ``0002_...``) and live next to this module.

``apply()`` brings a schema up to date:

* the table ``schema_migrations`` records each applied version with the
  SHA-256 of its file; a recorded file that was edited afterwards, or a
  recorded version without a file (database newer than the code), stops
  the run with ``MigrationError``;
* each pending migration runs in its own transaction, in version order;
* a session advisory lock serialises concurrent runs;
* a schema that already holds tables but has no record (the database
  created by the old ``init_*.py`` scripts) is *adopted*: the baseline is
  built in a temporary schema inside a rolled-back transaction, the two
  catalog snapshots are compared, and only if they are equal is version 1
  recorded (``adopted = true``). Any difference stops the run.

The API applies pending migrations at start-up (owner decision). By hand:
``python -m migrations status`` / ``python -m migrations apply``.
"""

from __future__ import annotations

import hashlib
import re
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from psycopg import sql

MIGRATIONS_DIR = Path(__file__).resolve().parent
FILE_PATTERN = re.compile(r"^(\d{4})_([a-z0-9_]+)\.sql$")
LOCK_KEY = 0x534F4C4F4D4F4E  # "SOLOMON"
TABLE = "schema_migrations"
MAX_REPORTED_DIFFERENCES = 20


class MigrationError(RuntimeError):
    """The schema cannot be brought up to date safely."""


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    path: Path
    sql: str
    checksum: str


def discover(directory: Path = MIGRATIONS_DIR) -> list[Migration]:
    """Migration files in version order; versions must be 1, 2, 3, ..."""

    migrations = []
    for path in sorted(directory.glob("*.sql")):
        match = FILE_PATTERN.match(path.name)
        if not match:
            raise MigrationError(f"Migration file name {path.name!r} must look like 0001_name.sql.")
        data = path.read_bytes()
        migrations.append(Migration(
            version=int(match.group(1)),
            name=match.group(2),
            path=path,
            sql=data.decode("utf-8"),
            checksum=hashlib.sha256(data).hexdigest(),
        ))
    versions = [migration.version for migration in migrations]
    if versions != list(range(1, len(versions) + 1)):
        raise MigrationError(f"Migration versions must be 1..N without gaps or duplicates, got {versions}.")
    return migrations


# ------------------------------------------------------------------ catalog

def _set_search_path(connection, schema: str) -> None:
    connection.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(schema)))


def _strip(text: str | None, schema: str) -> str | None:
    if text is None:
        return None
    for prefix in (f'"{schema}".', f"{schema}."):
        text = text.replace(prefix, "")
    return text


def schema_snapshot(connection, schema: str) -> dict[str, Any]:
    """Comparable description of the tables in ``schema`` (without ``schema_migrations``).

    Columns (type, nullability, default), constraints, indexes and sequences,
    with the schema name removed so two schemas can be compared.
    """

    _set_search_path(connection, schema)
    columns = connection.execute(
        """
        SELECT c.relname, a.attname, format_type(a.atttypid, a.atttypmod), a.attnotnull,
               pg_get_expr(d.adbin, d.adrelid), a.attnum
        FROM pg_class c
        JOIN pg_namespace n ON n.oid = c.relnamespace
        JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped
        LEFT JOIN pg_attrdef d ON d.adrelid = c.oid AND d.adnum = a.attnum
        WHERE n.nspname = %s AND c.relkind = 'r' AND c.relname <> %s
        ORDER BY c.relname, a.attnum
        """,
        (schema, TABLE),
    ).fetchall()
    constraints = connection.execute(
        """
        SELECT c.relname, k.conname, k.contype, pg_get_constraintdef(k.oid)
        FROM pg_constraint k
        JOIN pg_class c ON c.oid = k.conrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = %s AND c.relname <> %s
        ORDER BY 1, 2
        """,
        (schema, TABLE),
    ).fetchall()
    indexes = connection.execute(
        "SELECT indexname, indexdef FROM pg_indexes WHERE schemaname = %s AND tablename <> %s ORDER BY 1",
        (schema, TABLE),
    ).fetchall()
    sequences = connection.execute(
        """
        SELECT s.sequencename, s.data_type::text, s.start_value, s.increment_by, s.min_value,
               s.max_value, s.cache_size, s.cycle, d.refobjid::regclass::text, a.attname
        FROM pg_sequences s
        JOIN pg_class c ON c.relname = s.sequencename
        JOIN pg_namespace n ON n.oid = c.relnamespace AND n.nspname = s.schemaname
        LEFT JOIN pg_depend d ON d.objid = c.oid AND d.deptype = 'a'
            AND d.classid = 'pg_class'::regclass
        LEFT JOIN pg_attribute a ON a.attrelid = d.refobjid AND a.attnum = d.refobjsubid
        WHERE s.schemaname = %s
        ORDER BY 1
        """,
        (schema,),
    ).fetchall()

    tables: dict[str, list[tuple]] = {}
    for table, column, type_, not_null, default, _ in columns:
        tables.setdefault(table, []).append((column, type_, not_null, _strip(default, schema)))
    return {
        "tables": tables,
        "constraints": {
            f"{table}.{name}": (kind, _strip(definition, schema))
            for table, name, kind, definition in constraints
        },
        "indexes": {name: _strip(definition, schema) for name, definition in indexes},
        "sequences": {
            row[0]: tuple(_strip(value, schema) if isinstance(value, str) else value for value in row[1:])
            for row in sequences
        },
    }


def snapshot_differences(expected: dict[str, Any], actual: dict[str, Any]) -> list[str]:
    """Readable differences between two snapshots (at most 20)."""

    found = []
    for section in ("tables", "constraints", "indexes", "sequences"):
        want, have = expected.get(section, {}), actual.get(section, {})
        for key in sorted(set(want) | set(have)):
            if key not in have:
                found.append(f"{section}: {key} is missing")
            elif key not in want:
                found.append(f"{section}: {key} is not in the migrations")
            elif want[key] != have[key]:
                found.append(f"{section}: {key} differs (expected {want[key]!r}, found {have[key]!r})")
    return found[:MAX_REPORTED_DIFFERENCES]


# ------------------------------------------------------------------ runner

def _ensure_table(connection) -> None:
    connection.execute(
        f"""
        CREATE TABLE IF NOT EXISTS {TABLE} (
            version INTEGER PRIMARY KEY,
            name TEXT NOT NULL,
            checksum CHAR(64) NOT NULL,
            adopted BOOLEAN NOT NULL DEFAULT FALSE,
            applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )


def _recorded(connection) -> dict[int, str]:
    rows = connection.execute(f"SELECT version, checksum FROM {TABLE} ORDER BY version").fetchall()
    return {version: checksum for version, checksum in rows}


def _other_tables(connection, schema: str) -> list[str]:
    rows = connection.execute(
        "SELECT tablename FROM pg_tables WHERE schemaname = %s AND tablename <> %s ORDER BY 1",
        (schema, TABLE),
    ).fetchall()
    return [row[0] for row in rows]


def _check_recorded(recorded: dict[int, str], migrations: list[Migration]) -> None:
    by_version = {migration.version: migration for migration in migrations}
    unknown = sorted(set(recorded) - set(by_version))
    if unknown:
        raise MigrationError(
            f"The database has migrations {unknown} that this code does not know; "
            "it was migrated by a newer version of SOLOMON."
        )
    for version, checksum in recorded.items():
        if by_version[version].checksum != checksum:
            raise MigrationError(
                f"Migration {by_version[version].path.name} was changed after it was applied; "
                "add a new migration instead of editing an applied one."
            )


def baseline_snapshot(connection, baseline: Migration) -> dict[str, Any]:
    """Snapshot of ``baseline`` built in a temporary schema; nothing is kept."""

    scratch = f"solomon_baseline_{uuid.uuid4().hex[:12]}"
    with connection.transaction(force_rollback=True):
        connection.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(scratch)))
        _set_search_path(connection, scratch)
        connection.execute(baseline.sql)
        return schema_snapshot(connection, scratch)


def _recorded_if_any(connection, schema: str) -> dict[int, str]:
    exists = connection.execute(
        "SELECT to_regclass(%s)", (f'"{schema}".{TABLE}',)
    ).fetchone()[0]
    if not exists:
        return {}
    _set_search_path(connection, schema)
    return _recorded(connection)


def status(connection, schema: str = "public", migrations: list[Migration] | None = None) -> dict[str, Any]:
    """Applied and pending versions; does not change anything."""

    migrations = discover() if migrations is None else migrations
    recorded = _recorded_if_any(connection, schema)
    return {
        "schema": schema,
        "current": max(recorded, default=0),
        "applied": sorted(recorded),
        "pending": [m.version for m in migrations if m.version not in recorded],
        "unmanaged_tables": [] if recorded else _other_tables(connection, schema),
    }


def apply(connection, schema: str = "public", migrations: list[Migration] | None = None) -> dict[str, Any]:
    """Apply pending migrations to ``schema``; ``connection`` must be in autocommit mode.

    Returns ``{"schema", "current", "applied": [versions run now], "adopted": bool}``.
    """

    if not connection.autocommit:
        raise MigrationError("apply() needs a connection in autocommit mode.")
    migrations = discover() if migrations is None else migrations
    if not migrations:
        raise MigrationError("No migration files found.")

    connection.execute("SELECT pg_advisory_lock(%s)", (LOCK_KEY,))
    try:
        recorded = _recorded_if_any(connection, schema)
        _check_recorded(recorded, migrations)

        # Check before creating anything, so a refused adoption leaves no trace.
        adopted = not recorded and bool(_other_tables(connection, schema))
        if adopted:
            expected = baseline_snapshot(connection, migrations[0])
            actual = schema_snapshot(connection, schema)
            differences = snapshot_differences(expected, actual)
            if differences:
                raise MigrationError(
                    f"Schema {schema!r} has tables but no migration record, and it does not match "
                    f"{migrations[0].path.name}: " + "; ".join(differences)
                )
        _set_search_path(connection, schema)
        _ensure_table(connection)
        if adopted:
            connection.execute(
                f"INSERT INTO {TABLE} (version, name, checksum, adopted) VALUES (%s, %s, %s, TRUE)",
                (migrations[0].version, migrations[0].name, migrations[0].checksum),
            )
            recorded = {migrations[0].version: migrations[0].checksum}

        applied = []
        for migration in migrations:
            if migration.version in recorded:
                continue
            with connection.transaction():
                _set_search_path(connection, schema)
                connection.execute(migration.sql)
                connection.execute(
                    f"INSERT INTO {TABLE} (version, name, checksum) VALUES (%s, %s, %s)",
                    (migration.version, migration.name, migration.checksum),
                )
            applied.append(migration.version)
        return {
            "schema": schema,
            "current": migrations[-1].version,
            "applied": applied,
            "adopted": adopted,
        }
    finally:
        connection.execute("SELECT pg_advisory_unlock(%s)", (LOCK_KEY,))
