"""Create the ``approvals`` table (roadmap 3.4). Safe to run repeatedly.

Run from backend/:  env -u PYTHONPATH .venv/bin/python init_approvals_db.py
Only adds a table and an index; existing tables and data are not touched.
"""

from database import get_connection


SCHEMA = """
CREATE TABLE IF NOT EXISTS approvals (
    id UUID PRIMARY KEY,
    call_id TEXT NOT NULL,
    tool TEXT NOT NULL,
    risk_level TEXT NOT NULL,
    policy_rule TEXT NOT NULL,
    arguments_preview TEXT NOT NULL,
    arguments_sha256 CHAR(64) NOT NULL,
    conversation_id BIGINT REFERENCES conversations(id) ON DELETE SET NULL,
    status TEXT NOT NULL
        CHECK (status IN ('pending', 'approved', 'denied', 'expired', 'cancelled')),
    created_at TIMESTAMPTZ NOT NULL,
    expires_at TIMESTAMPTZ NOT NULL,
    decided_at TIMESTAMPTZ
);
"""

INDEX = """
CREATE INDEX IF NOT EXISTS idx_approvals_status
ON approvals(status, created_at);
"""


def create_tables() -> None:
    with get_connection() as connection:
        connection.execute(SCHEMA)
        connection.execute(INDEX)
    print("approvals table is ready.")


if __name__ == "__main__":
    create_tables()
