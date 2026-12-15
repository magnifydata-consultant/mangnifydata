"""
backfill_ai_descriptions.py
============================

One-time (but safely re-runnable) backfill for the AI/human split added in
populates `ai_business_description`/`ai_tags` for every
existing table and column via `semantic.refresh_ai_suggestions()`.

Why this is needed at all: `refresh_ai_suggestions()` is normally called by
`semantic.populate_semantic_defaults()`, which only runs when discovery/
semantic enrichment runs (`metadata_populate.py`). Every table that was
discovered BEFORE this session has ai_business_description/ai_tags sitting
NULL -- this script catches those up without requiring a full
re-discovery pass (which would be wasteful; the columns already exist,
only the two new AI fields need populating).

Does NOT touch business_description/tags (the human-owned fields) at all --
those stay exactly as a human left them (or NULL if nobody's written one
yet). This script is purely additive to the AI-owned columns.

Usage:
    python backfill_ai_descriptions.py --tenant-id <tenant>
    python backfill_ai_descriptions.py --tenant-id <tenant> --connection-id <connection>
    python backfill_ai_descriptions.py --tenant-id <tenant> --dry-run
"""

from __future__ import annotations

import argparse
import logging
import sys

import database
import metadata
from semantic import refresh_ai_suggestions

logger = logging.getLogger("byod.backfill_ai_descriptions")


def _parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Backfill ai_business_description/ai_tags for existing tables/columns."
    )
    parser.add_argument("--tenant-id", required=True, help="tenant_id to backfill")
    parser.add_argument("--connection-id", default=None, help="Limit to one connection (default: every connection in the tenant)")
    parser.add_argument("--dry-run", action="store_true", help="List tables that would be processed, without writing")
    parser.add_argument("--log-level", default="INFO", help="Logging level (default: INFO)")
    return parser.parse_args(argv)


def backfill_ai_descriptions(tenant_id: str, connection_id: str = None, dry_run: bool = False) -> list:
    """Returns a list of {table_id, table_name, status} dicts, one per table processed."""
    tables = metadata.list_tables(tenant_id)
    if connection_id:
        tables = [t for t in tables if t.get("connection_id") == connection_id]

    results = []
    for t in tables:
        if dry_run:
            results.append({"table_id": t["table_id"], "table_name": t["table_name"], "status": "would_process"})
            continue
        try:
            refresh_ai_suggestions(t["table_id"])
            results.append({"table_id": t["table_id"], "table_name": t["table_name"], "status": "processed"})
        except Exception as exc:
            logger.exception("Failed to refresh AI suggestions for %s", t["table_id"])
            results.append({"table_id": t["table_id"], "table_name": t["table_name"], "status": f"error: {exc}"})

    return results


def main(argv=None) -> int:
    args = _parse_args(argv)
    logging.basicConfig(level=args.log_level, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    results = backfill_ai_descriptions(args.tenant_id, connection_id=args.connection_id, dry_run=args.dry_run)

    if not results:
        print("No tables found for this tenant/connection -- nothing to backfill.")
        return 0

    print(f"{'TABLE_ID':<40} {'TABLE_NAME':<30} STATUS")
    any_failed = False
    for r in results:
        if r["status"].startswith("error"):
            any_failed = True
        print(f"{r['table_id']:<40} {r['table_name']:<30} {r['status']}")

    mode = "DRY RUN -- " if args.dry_run else ""
    print(f"\n{mode}{len(results)} table(s) processed.")

    if any_failed:
        print("\nOne or more tables FAILED -- see STATUS column above.")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
