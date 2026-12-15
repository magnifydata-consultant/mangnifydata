"""
rollback_connection_metadata.py -- run as:
    python rollback_connection_metadata.py <connection_id>                    # dry-run report only, deletes NOTHING
    python rollback_connection_metadata.py <connection_id> --table-name X     # scope to one table
    python rollback_connection_metadata.py <connection_id> --confirm         # actually delete, after reviewing the report

Hard-deletes table_metadata row(s) for a connection (optionally scoped to
one table), so a later metadata_populate.py run re-discovers them fresh --
new target_path, clean slate. Postgres's own ON DELETE CASCADE constraints
(see sql/schema.sql) handle the actual cascade to every dependent table
automatically; this script's job is to show you the blast radius FIRST,
in human terms, before anything is touched.

WHY THIS IS DESTRUCTIVE, NOT JUST A RESET:
Everything built during a working session for a table -- classification,
sensitivity category, AI/human descriptions, tags, business rules, DQ
rules and their ENTIRE pass/fail history, relationships, profiling
history, column snapshots -- lives in tables that CASCADE off
table_metadata.table_id. Deleting the table_metadata row deletes all of
it, permanently, with no undo. is_reviewed/approved status does NOT
protect anything here -- that flag only protects against being silently
overwritten by re-discovery (see semantic.py's suggest->review->freeze
pattern); it does nothing against an explicit DELETE.

governance_audit_log is the one exception worth knowing: it stores
table_id as plain text, not a foreign key, so audit history for a deleted
table is NOT cascaded away -- it becomes an orphaned but still-readable
record of what happened before the table was removed.

SAFE BY DEFAULT: without --confirm, this ALWAYS just prints the report
and exits without deleting anything, no matter what. You have to
explicitly pass --confirm, having already seen the report, to actually
delete.
"""
import sys

import database

_REPORT_QUERIES = [
    ("column_metadata", "SELECT COUNT(*) AS n FROM column_metadata WHERE table_id = ANY(:ids)"),
    ("semantic_table_metadata", "SELECT COUNT(*) AS n FROM semantic_table_metadata WHERE table_id = ANY(:ids)"),
    ("semantic_column_metadata", "SELECT COUNT(*) AS n FROM semantic_column_metadata WHERE table_id = ANY(:ids)"),
    ("profiling_results", "SELECT COUNT(*) AS n FROM profiling_results WHERE table_id = ANY(:ids)"),
    ("column_metadata_snapshot", "SELECT COUNT(*) AS n FROM column_metadata_snapshot WHERE table_id = ANY(:ids)"),
    ("table_relationship_metadata", "SELECT COUNT(*) AS n FROM table_relationship_metadata WHERE source_table_id = ANY(:ids) OR target_table_id = ANY(:ids)"),
    ("business_rule_metadata", "SELECT COUNT(*) AS n FROM business_rule_metadata WHERE table_id = ANY(:ids)"),
    ("dq_rule", "SELECT COUNT(*) AS n FROM dq_rule WHERE table_id = ANY(:ids)"),
    ("dq_rule_execution (via dq_rule)", "SELECT COUNT(*) AS n FROM dq_rule_execution WHERE rule_id IN (SELECT rule_id FROM dq_rule WHERE table_id = ANY(:ids))"),
    ("dq_issue (via dq_rule)", "SELECT COUNT(*) AS n FROM dq_issue WHERE rule_id IN (SELECT rule_id FROM dq_rule WHERE table_id = ANY(:ids))"),
]


def _parse_args(argv):
    if not argv:
        print("Usage: python rollback_connection_metadata.py <connection_id> [--table-name X] [--confirm]")
        sys.exit(1)
    connection_id = argv[0]
    table_name = None
    confirm = False
    i = 1
    while i < len(argv):
        if argv[i] == "--table-name" and i + 1 < len(argv):
            table_name = argv[i + 1]
            i += 2
        elif argv[i] == "--confirm":
            confirm = True
            i += 1
        else:
            print(f"Unrecognized argument: {argv[i]}")
            sys.exit(1)
    return connection_id, table_name, confirm


def main():
    connection_id, table_name, confirm = _parse_args(sys.argv[1:])

    if table_name:
        tables = database.fetch_all(
            "SELECT table_id, table_name FROM table_metadata WHERE connection_id = :cid AND table_name = :tn",
            {"cid": connection_id, "tn": table_name},
        )
    else:
        tables = database.fetch_all(
            "SELECT table_id, table_name FROM table_metadata WHERE connection_id = :cid",
            {"cid": connection_id},
        )

    if not tables:
        print(f"No matching table_metadata rows for connection_id='{connection_id}'" + (f", table_name='{table_name}'" if table_name else "") + ".")
        return

    table_ids = [t["table_id"] for t in tables]
    print(f"MATCHED {len(table_ids)} table(s):")
    for t in tables:
        print(f"  {t['table_id']:<40} {t['table_name']}")
    print()

    print("BLAST RADIUS (rows that would be permanently deleted, via ON DELETE CASCADE):")
    total = 0
    for label, query in _REPORT_QUERIES:
        result = database.fetch_one(query, {"ids": table_ids})
        n = result["n"] if result else 0
        total += n
        marker = "" if n == 0 else "  <-- has data"
        print(f"  {label:<40} {n}{marker}")
    print(f"\n  TOTAL dependent rows: {total}")
    print(
        "\n  NOTE: governance_audit_log entries for these tables are NOT cascaded "
        "(table_id is stored as plain text there, not a foreign key) -- audit history survives as an orphaned record."
    )

    if not confirm:
        print("\nDRY RUN -- nothing was deleted. Re-run with --confirm to actually delete these table(s) and everything above.")
        return

    print(f"\n--confirm passed -- deleting {len(table_ids)} table_metadata row(s) and all cascaded data...")
    for tid in table_ids:
        database.execute("DELETE FROM table_metadata WHERE table_id = :id", {"id": tid})
    print("Done. Re-run metadata_populate.py to rediscover these tables fresh.")


if __name__ == "__main__":
    main()
