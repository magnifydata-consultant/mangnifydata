"""
apply_schema.py
=================

Applies sql/schema.sql against the BYOD metadata database using the same
database.py connection this whole project already relies on -- no psql
client install required, on Windows or anywhere else. Safe to re-run: every
statement in schema.sql is idempotent (CREATE TABLE IF NOT EXISTS, ADD
COLUMN IF NOT EXISTS, etc. -- see the header comment in schema.sql itself).

Usage
-----
    python apply_schema.py
    python apply_schema.py --path sql/schema.sql   # (default path shown)
"""

from __future__ import annotations

import argparse
import sys

import database


def apply_schema(path: str = "sql/schema.sql") -> None:
    with open(path, encoding="utf-8") as f:
        sql = f.read()
    database.execute(sql)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Apply schema.sql to the BYOD metadata database.")
    parser.add_argument("--path", default="sql/schema.sql", help="Path to schema.sql (default: sql/schema.sql)")
    args = parser.parse_args(argv)

    try:
        apply_schema(args.path)
    except Exception as exc:
        print(f"Failed to apply schema: {exc}", file=sys.stderr)
        return 1

    print(f"Schema applied successfully from {args.path}")
    # the Platform Knowledge Base's built-in rows, replaced from knowledge_base/*.csv on every
    # install / upgrade (overrides and verification results are kept). A failure is loud: the schema is applied,
    # but the app would otherwise run on stale or missing knowledge without saying so.
    try:
        import platform_types
        loaded = platform_types.load_builtin()
    except Exception as exc:
        print(f"Schema applied, but the Knowledge Base could not be loaded: {exc}", file=sys.stderr)
        return 1
    print(f"Knowledge Base {loaded['kb_version']} loaded: " +
          ", ".join(f"{t} {n}" for t, n in loaded["rows"].items()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
