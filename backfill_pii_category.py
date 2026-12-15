"""
backfill_pii_category.py
=========================

One-time migration script for the Classification/Sensitivity split: fills in
the new `semantic_column_metadata.pii_category` column for rows that predate
it (i.e. every row that existed before this change -- the column is brand
new and starts NULL everywhere).

Why this is a separate script rather than just re-running
`semantic.populate_semantic_defaults()`:

- That function's upsert (`save_semantic_columns`) is deliberately frozen
  by `WHERE is_reviewed = FALSE` (see) -- it will not touch
  an already-reviewed row at all, on any field. Since `pii_category` is a
  brand-new column, EVERY existing row (reviewed or not) currently has it
  NULL, and a reviewed row is exactly the row most likely to already have a
  human-confirmed `business_name` worth inferring from. Skipping reviewed
  rows here would leave most of the real signal on the table.
- This script therefore does NOT go through the frozen upsert path. It only
  ever writes to `pii_category` -- it never touches `sensitivity_class`,
  `is_reviewed`, `reviewed_by`, or any other field, so it cannot undo or
  weaken anything the review/freeze pattern already protects (see
  and CLAUDE.md rule #4). It is purely additive: filling in
  a column that has no prior value for anyone to have reviewed yet.
- Per the migration decision made with the user: infer from existing
  `business_name`/`column_name` heuristics rather than leaving every row
  blank. Tries `column_name` first (semantic.detect_pii_category's normal
  input), then falls back to `business_name` if the raw column name didn't
  match anything but the (possibly human-corrected) business name does.

Safe to re-run: only rows where `pii_category IS NULL` are considered, so a
second run is a no-op for anything already categorized (by this script or
by hand since).

Usage:
    python backfill_pii_category.py                    # all tenants
    python backfill_pii_category.py --tenant-id t_demo  # one tenant
    python backfill_pii_category.py --dry-run           # preview only, no writes
"""

from __future__ import annotations

import argparse
import logging
import sys
from datetime import datetime, timezone

import database
from semantic import detect_pii_category

logger = logging.getLogger("byod.backfill_pii_category")


def _parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Backfill semantic_column_metadata.pii_category for pre-existing rows."
    )
    parser.add_argument("--tenant-id", default=None, help="Limit to one tenant (default: all tenants)")
    parser.add_argument("--dry-run", action="store_true", help="Report what would change without writing")
    parser.add_argument("--log-level", default="INFO", help="Logging level (default: INFO)")
    return parser.parse_args(argv)


def backfill_pii_category(tenant_id: str = None, dry_run: bool = False) -> list:
    """
    Returns a list of per-row result dicts: {table_id, column_name, category,
    status} where status is one of "categorized", "no_match", or "error".
    """
    where = "pii_category IS NULL"
    params = {}
    if tenant_id:
        where += " AND tenant_id = :tenant_id"
        params["tenant_id"] = tenant_id

    rows = database.fetch_all(
        f"SELECT table_id, column_name, business_name FROM semantic_column_metadata WHERE {where} "
        f"ORDER BY table_id, column_name",
        params,
    )

    results = []
    for row in rows:
        table_id = row["table_id"]
        column_name = row["column_name"]
        category = detect_pii_category(column_name) or (
            detect_pii_category(row["business_name"]) if row.get("business_name") else None
        )

        if category is None:
            results.append({"table_id": table_id, "column_name": column_name, "category": None, "status": "no_match"})
            continue

        if dry_run:
            results.append({"table_id": table_id, "column_name": column_name, "category": category, "status": "categorized"})
            continue

        try:
            database.execute(
                "UPDATE semantic_column_metadata SET pii_category = :cat, updated_at = :now "
                "WHERE table_id = :tid AND column_name = :col",
                {"cat": category, "now": datetime.now(timezone.utc), "tid": table_id, "col": column_name},
            )
            results.append({"table_id": table_id, "column_name": column_name, "category": category, "status": "categorized"})
        except Exception as exc:
            logger.exception("Failed to update pii_category for %s.%s", table_id, column_name)
            results.append({"table_id": table_id, "column_name": column_name, "category": None, "status": f"error: {exc}"})

    return results


def main(argv=None) -> int:
    args = _parse_args(argv)
    logging.basicConfig(level=args.log_level, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    results = backfill_pii_category(tenant_id=args.tenant_id, dry_run=args.dry_run)

    if not results:
        print("No rows with pii_category IS NULL found -- nothing to backfill.")
        return 0

    print(f"{'TABLE_ID':<40} {'COLUMN':<25} {'STATUS':<14} CATEGORY")
    any_failed = False
    categorized = 0
    no_match = 0
    for r in results:
        if r["status"] == "categorized":
            categorized += 1
        elif r["status"] == "no_match":
            no_match += 1
        else:
            any_failed = True
        print(f"{r['table_id']:<40} {r['column_name']:<25} {r['status']:<14} {r['category'] or ''}")

    mode = "DRY RUN -- " if args.dry_run else ""
    print(f"\n{mode}{categorized} categorized, {no_match} no match, {len(results)} total.")

    if any_failed:
        print("\nOne or more rows FAILED to update -- see the STATUS column above.")
        return 1

    return 0


if __name__ == "__main__":
    sys.exit(main())
