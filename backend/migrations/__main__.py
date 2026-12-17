"""Command line: ``python -m migrations status`` or ``python -m migrations apply``.

Run from ``backend/`` with the virtual environment; uses ``backend/.env``.
The API applies pending migrations at start-up, so this is only needed to
look at the state or to migrate without starting the API.
"""

from __future__ import annotations

import argparse
import json
import sys

import psycopg

from database import connect_direct
from migrations import MigrationError, apply, status


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m migrations", description=__doc__.splitlines()[0])
    parser.add_argument("command", choices=("status", "apply"))
    parser.add_argument("--schema", default="public")
    args = parser.parse_args(argv)

    try:
        with connect_direct(autocommit=True) as connection:
            result = (status if args.command == "status" else apply)(connection, schema=args.schema)
    except MigrationError as error:
        print(f"Migration error: {error}", file=sys.stderr)
        return 1
    except (ValueError, psycopg.Error) as error:
        # Connection problems: one line for people and for the Runtime Manager.
        message = " ".join(str(error).split()) or type(error).__name__
        print(f"Database connection failed: {message}", file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
