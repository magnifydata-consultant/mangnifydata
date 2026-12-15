"""
migrate_classification.py
===========================

One-time (but safely re-runnable) migration for ROADMAP.md Phase 1 (see
DECISIONS.md #22): carries existing `sensitivity_class`/`pii_category`/
`data_access_policy` data forward into the new `classification`/
`sensitivity_category` model that `security.py` now actually enforces
against.

THREE DIFFERENT MAPPINGS, and the asymmetry between the first two is
DELIBERATE, not a bug -- read this before changing either:

1. COLUMN classification (semantic_column_metadata.sensitivity_class ->
   classification): 'PII' -> 'Confidential'. A column that was tagged PII
   under the old model becomes Confidential under the new one, matching
   ROADMAP.md's own example (customer.email = Confidential). Most
   individual PII fields aren't the most-restricted thing in a system.

2. POLICY ceiling (data_access_policy.policy_expression's max_sensitivity
   -> max_classification, for policy_type='table' rows): 'PII' ->
   'RESTRICTED', not 'Confidential'. A policy that granted a role
   max_sensitivity='PII' meant "give this role the HIGHEST level of
   access" (PII was rank 3, the old top tier). To preserve equivalent
   ACCESS BEHAVIOR after migration, that intent has to map to the NEW top
   tier (Restricted), not to Confidential (which is now only rank 2, one
   below the new top). Mapping it to Confidential would silently lock that
   role out of anything newly classified Restricted (Financial/Health/
   Credential columns) that it could see before -- a real access
   regression, not just a relabeling. This is why mapping #1 and mapping
   #2 differ even though both start from the string 'PII'.

3. TABLE-level classification (table_metadata.sensitivity_classification ->
   classification): same mapping as #1 (PII -> Confidential), since this
   field is a rollup of column-level values via the same logic
   semantic._propagate_table_classification() now uses going forward.

`sensitivity_category` is backfilled from the existing `pii_category` free
text where present, mapped onto the new fixed enum by best-effort keyword
match; if pii_category is unset but sensitivity_class was 'PII', category
is set to 'PII' as a reasonable fallback (the old system was confident
enough to say "this is PII," even without a specific label for what kind).

Only touches rows where classification (or the policy's max_classification
key) is not already set -- safe to re-run.

Usage:
    python migrate_classification.py --tenant-id <tenant> --dry-run
    python migrate_classification.py --tenant-id <tenant>
"""

from __future__ import annotations

import argparse
import json
import logging
import sys

import database

logger = logging.getLogger("byod.migrate_classification")

_COLUMN_CLASSIFICATION_MAP = {"Public": "Public", "Internal": "Internal", "Confidential": "Confidential", "PII": "Confidential"}
_POLICY_CLASSIFICATION_MAP = {"Public": "Public", "Internal": "Internal", "Confidential": "Confidential", "PII": "Restricted"}

# Best-effort mapping from legacy free-text pii_category labels (see
# semantic._PII_CATEGORY_LABELS) onto the new fixed sensitivity_category
# enum. Labels not in this map (e.g. "Password/Secret") fall through to
# their own reasonable category.
_PII_CATEGORY_TO_SENSITIVITY_CATEGORY = {
    "Email": "PII", "Phone": "PII", "SSN": "PII", "Name": "PII", "Address": "PII",
    "Date of Birth": "PII", "National ID": "PII",
    "Credit Card": "Financial",
    "Password/Secret": "Credential",
}


def _parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Migrate sensitivity_class/pii_category/policies to classification/sensitivity_category.")
    parser.add_argument("--tenant-id", required=True, help="tenant_id to migrate")
    parser.add_argument("--dry-run", action="store_true", help="Report what would change without writing")
    parser.add_argument("--log-level", default="INFO", help="Logging level (default: INFO)")
    return parser.parse_args(argv)


def migrate_columns(tenant_id: str, dry_run: bool = False) -> list:
    rows = database.fetch_all(
        "SELECT table_id, column_name, sensitivity_class, pii_category FROM semantic_column_metadata "
        "WHERE tenant_id = :tid AND classification IS NULL",
        {"tid": tenant_id},
    )
    results = []
    for row in rows:
        old_class = row["sensitivity_class"] or "Internal"
        new_classification = _COLUMN_CLASSIFICATION_MAP.get(old_class, "Internal")

        pii_cat = row["pii_category"]
        if pii_cat:
            new_category = _PII_CATEGORY_TO_SENSITIVITY_CATEGORY.get(pii_cat, "PII")
        elif old_class == "PII":
            new_category = "PII"
        else:
            new_category = None

        if not dry_run:
            database.execute(
                "UPDATE semantic_column_metadata SET classification = :c, sensitivity_category = :s "
                "WHERE table_id = :tid AND column_name = :col",
                {"c": new_classification, "s": new_category, "tid": row["table_id"], "col": row["column_name"]},
            )
        results.append({
            "table_id": row["table_id"], "column_name": row["column_name"],
            "old": old_class, "classification": new_classification, "sensitivity_category": new_category,
        })
    return results


def migrate_tables(tenant_id: str, dry_run: bool = False) -> list:
    rows = database.fetch_all(
        "SELECT table_id, sensitivity_classification FROM table_metadata WHERE tenant_id = :tid AND classification IS NULL",
        {"tid": tenant_id},
    )
    results = []
    for row in rows:
        old_class = row["sensitivity_classification"] or "Internal"
        new_classification = _COLUMN_CLASSIFICATION_MAP.get(old_class, "Internal")
        if not dry_run:
            database.execute(
                "UPDATE table_metadata SET classification = :c WHERE table_id = :tid",
                {"c": new_classification, "tid": row["table_id"]},
            )
        results.append({"table_id": row["table_id"], "old": old_class, "classification": new_classification})
    return results


def migrate_policies(tenant_id: str, dry_run: bool = False) -> list:
    rows = database.fetch_all(
        "SELECT policy_id, policy_type, policy_expression FROM data_access_policy WHERE tenant_id = :tid AND active_flag = TRUE",
        {"tid": tenant_id},
    )
    results = []
    for row in rows:
        if row["policy_type"] != "table":
            continue
        try:
            expr = json.loads(row["policy_expression"])
        except (TypeError, ValueError):
            continue
        if "max_classification" in expr:
            continue  # already migrated
        old_sensitivity = expr.get("max_sensitivity")
        if old_sensitivity is None:
            continue
        new_classification = _POLICY_CLASSIFICATION_MAP.get(old_sensitivity, "Internal")
        new_expr = {"role": expr.get("role"), "max_classification": new_classification}
        if not dry_run:
            database.execute(
                "UPDATE data_access_policy SET policy_expression = :expr WHERE policy_id = :id",
                {"expr": json.dumps(new_expr), "id": row["policy_id"]},
            )
        results.append({
            "policy_id": row["policy_id"], "role": expr.get("role"),
            "old_max_sensitivity": old_sensitivity, "new_max_classification": new_classification,
        })
    return results


def main(argv=None) -> int:
    args = _parse_args(argv)
    logging.basicConfig(level=args.log_level, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    column_results = migrate_columns(args.tenant_id, dry_run=args.dry_run)
    table_results = migrate_tables(args.tenant_id, dry_run=args.dry_run)
    policy_results = migrate_policies(args.tenant_id, dry_run=args.dry_run)

    mode = "DRY RUN -- " if args.dry_run else ""

    print(f"\n{mode}COLUMNS ({len(column_results)}):")
    print(f"{'TABLE_ID':<30} {'COLUMN':<20} {'OLD':<14} {'CLASSIFICATION':<15} CATEGORY")
    for r in column_results:
        print(f"{r['table_id']:<30} {r['column_name']:<20} {r['old']:<14} {r['classification']:<15} {r['sensitivity_category'] or ''}")

    print(f"\n{mode}TABLES ({len(table_results)}):")
    print(f"{'TABLE_ID':<30} {'OLD':<14} CLASSIFICATION")
    for r in table_results:
        print(f"{r['table_id']:<30} {r['old']:<14} {r['classification']}")

    print(f"\n{mode}POLICIES ({len(policy_results)}) -- note: 'PII' ceiling maps to 'Restricted', not 'Confidential' (see module docstring):")
    print(f"{'POLICY_ID':<25} {'ROLE':<20} {'OLD max_sensitivity':<22} NEW max_classification")
    for r in policy_results:
        print(f"{r['policy_id']:<25} {str(r['role']):<20} {str(r['old_max_sensitivity']):<22} {r['new_max_classification']}")

    total = len(column_results) + len(table_results) + len(policy_results)
    print(f"\n{mode}{total} row(s) touched total.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
