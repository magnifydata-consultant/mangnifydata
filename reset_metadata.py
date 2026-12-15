"""
reset_metadata.py -- run as:
    python reset_metadata.py --tenant-id T --connection-id C [--dry-run] [--yes]

--connection-id is now REQUIRED, no hardcoded default
-- the earlier "python reset_metadata.py" no-args shortcut silently
targeted <connection>, a real footgun once that connection
became inactive/stale in a real deployment (same class of gap
fixed everywhere else this landed).

Wipes all DISCOVERED/GENERATED metadata for one connection so
run_pipeline.ps1 (or metadata_populate.py + friends directly) can be run
again from a clean slate. Locked design, reset_metadata
entry:

KEPT (never touched by this script):
  - tenant_metadata, connection_metadata      -- your connections/credentials
  - data_layer                                -- Bronze/Silver/Gold tier
                                                  definitions are configuration,
                                                  not discovery output
  - business_glossary                         -- human-curated term
                                                  definitions. Only the
                                                  MAPPING from a term to a
                                                  specific table
                                                  (glossary_term_mapping) is
                                                  wiped, since that mapping is
                                                  keyed off table_id and a
                                                  fresh discovery run may not
                                                  reproduce the same table_id
                                                  -- pass --wipe-glossary-terms
                                                  to also delete the term
                                                  definitions themselves.
  - trust_score_config, auth_config, app_user -- deployment/tenant config,
                                                  not per-connection discovery
                                                  output

WIPED (everything discovery/profiling/semantic/governance/DQ/lineage/
context generates for this connection's tables):
  table_metadata and everything that CASCADEs from it (column_metadata,
  column_metadata_snapshot, schema_audit_log, profiling_results, dq_rule
  -> dq_rule_execution -> dq_result, dq_issue -> dq_remediation,
  semantic_table_metadata, semantic_column_metadata,
  table_relationship_metadata, governed_context_table,
  governed_context_column, glossary_term_mapping, business_rule_metadata
  -> business_rule_execution, data_access_policy, transformation_metadata
  -> transformation_ddl / transformation_run, governance_audit_log,
  ingestion_schedule), plus byod_table_catalog, run_metadata (which
  CASCADEs etl_run_logs), and any metric_metadata row whose base_table_id
  pointed at one of this connection's tables.

DELIBERATELY NOT using TRUNCATE CASCADE on the whole database -- this is
scoped by connection_id/tenant_id specifically so it's safe to run
against a real byod_manager that might have other tenants/connections in
it later, and so it can never touch tenant_metadata/connection_metadata
even by accident (those two are simply never named in a DELETE here).

Everything below `table_metadata` relies on the schema's own
`ON DELETE CASCADE` chain (see sql/schema.sql) rather than this script
manually listing every downstream table -- so this script's idea of
"what counts as this table's metadata" can never drift out of sync with
the schema's own FK graph.
"""
import argparse
import sys

import database
import editions


def _get_connection(connection_id: str):
    return database.fetch_one(
        "SELECT connection_id, tenant_id, connection_name FROM connection_metadata WHERE connection_id = :cid",
        {"cid": connection_id},
    )


def _counts(tenant_id: str, connection_id: str) -> dict:
    """Row counts that WILL be deleted, for the dry-run / confirmation preview."""
    table_ids = database.fetch_all(
        "SELECT table_id FROM table_metadata WHERE connection_id = :cid", {"cid": connection_id}
    )
    n_tables = len(table_ids)

    counts = {
        "table_metadata (and everything CASCADE-linked to it)": n_tables,
        "byod_table_catalog": database.fetch_one(
            "SELECT COUNT(*) AS c FROM byod_table_catalog WHERE connection_id = :cid", {"cid": connection_id}
        )["c"],
        "metric_metadata (base_table_id in this connection)": database.fetch_one(
            """
            SELECT COUNT(*) AS c FROM metric_metadata
            WHERE tenant_id = :tid
              AND base_table_id IN (SELECT table_id FROM table_metadata WHERE connection_id = :cid)
            """,
            {"tid": tenant_id, "cid": connection_id},
        )["c"],
        # intelligence_fact has NO cascade path from
        # table_metadata at all -- only intelligence_fact_source does
        # (table_id -> table_metadata ON DELETE CASCADE). Deleting
        # table_metadata correctly cascades away the SOURCE rows, but
        # the parent intelligence_fact row (fact_text, embedding_vector,
        # etc.) is left ORPHANED -- nothing references intelligence_
        # fact.fact_id with a cascade FROM the table side, only the
        # reverse (intelligence_fact -> intelligence_fact_source).
        # Found by tracing the real FK chain, not assumed covered by
        # the "everything else CASCADEs" comment below. Explicit DELETE
        # added in reset() below, must run BEFORE table_metadata's
        # delete (needs intelligence_fact_source still intact to know
        # which facts belong to this connection).
        "intelligence_fact (via intelligence_fact_source for this connection -- NOT cascade-covered)": database.fetch_one(
            "SELECT COUNT(*) AS c FROM intelligence_fact WHERE fact_id IN "
            "(SELECT fact_id FROM intelligence_fact_source WHERE connection_id = :cid)",
            {"cid": connection_id},
        )["c"],
    }
    # (C2): landing runs are open; schedules stay full-version (scheduling)
    counts["run_metadata (cascades etl_run_logs)"] = database.fetch_one(
        "SELECT COUNT(*) AS c FROM run_metadata WHERE connection_id = :cid", {"cid": connection_id})["c"]
    pass  # (full-version code removed in the open edition)
    return counts


def _wipe_glossary_terms(tenant_id: str) -> int:
    return database.fetch_one(
        "SELECT COUNT(*) AS c FROM business_glossary WHERE tenant_id = :tid", {"tid": tenant_id}
    )["c"]


def reset(tenant_id: str, connection_id: str, dry_run: bool, wipe_glossary_terms: bool,
          confirmed: bool = False) -> None:
    conn_row = _get_connection(connection_id)
    if conn_row is None:
        print(f"connection_id '{connection_id}' not found in connection_metadata. Nothing to do.")
        sys.exit(1)
    if conn_row["tenant_id"] != tenant_id:
        print(
            f"connection_id '{connection_id}' belongs to tenant '{conn_row['tenant_id']}', "
            f"not '{tenant_id}' as passed. Refusing to proceed -- pass the matching --tenant-id."
        )
        sys.exit(1)

    counts = _counts(tenant_id, connection_id)
    print(f"About to wipe discovered/generated metadata for:")
    print(f"  tenant_id      = {tenant_id}")
    print(f"  connection_id  = {connection_id} ({conn_row['connection_name']})")
    print()
    for label, n in counts.items():
        print(f"  {label}: {n} row(s)")
    if wipe_glossary_terms:
        n_glossary = _wipe_glossary_terms(tenant_id)
        print(f"  business_glossary (--wipe-glossary-terms passed, ALL terms for this tenant): {n_glossary} row(s)")
    print()
    print("NOT touched: tenant_metadata, connection_metadata, data_layer, auth_config, app_user, trust_score_config"
          + (", business_glossary" if not wipe_glossary_terms else ""))

    if counts["table_metadata (and everything CASCADE-linked to it)"] == 0:
        print("\nNo table_metadata rows for this connection -- nothing to wipe. Exiting.")
        return

    if dry_run:
        print("\n--dry-run passed. Nothing was deleted.")
        return

    # a caller that already has the person's explicit go (restart_implementation --yes) passes
    # confirmed=True instead of monkeypatching input()
    confirm = "yes" if confirmed else input("\nType 'yes' to permanently delete the above: ")
    if confirm.strip().lower() != "yes":
        print("Aborted. Nothing was deleted.")
        return

    with database.get_session() as conn:
        from sqlalchemy import text

        conn.execute(text("DELETE FROM byod_table_catalog WHERE connection_id = :cid"), {"cid": connection_id})
        pass  # (full-version code removed in the open edition)
        conn.execute(text("DELETE FROM run_metadata WHERE connection_id = :cid"), {"cid": connection_id})  # open
        conn.execute(
            text(
                """
                DELETE FROM metric_metadata
                WHERE tenant_id = :tid
                  AND base_table_id IN (SELECT table_id FROM table_metadata WHERE connection_id = :cid)
                """
            ),
            {"tid": tenant_id, "cid": connection_id},
        )
        # MUST run before table_metadata's delete below
        # -- this query needs intelligence_fact_source (which cascades
        # away the moment table_metadata rows are deleted) still intact
        # to identify which facts belong to this connection. See the
        # count-preview comment above for the full cascade-gap reasoning.
        conn.execute(
            text(
                "DELETE FROM intelligence_fact WHERE fact_id IN "
                "(SELECT fact_id FROM intelligence_fact_source WHERE connection_id = :cid)"
            ),
            {"cid": connection_id},
        )
        # Everything else CASCADEs from this one delete -- see module docstring.
        conn.execute(text("DELETE FROM table_metadata WHERE connection_id = :cid"), {"cid": connection_id})
        if wipe_glossary_terms:
            conn.execute(text("DELETE FROM business_glossary WHERE tenant_id = :tid"), {"tid": tenant_id})

    print("\nDone. Metadata wiped. Re-run run_pipeline.ps1 (or metadata_populate.py directly) for a fresh discovery.")


def main():
    parser = argparse.ArgumentParser(description="Wipe discovered/generated metadata for one connection.")
    parser.add_argument("--tenant-id", required=True)
    parser.add_argument("--connection-id", required=True, help="connection_id from connection_metadata")
    parser.add_argument("--dry-run", action="store_true", help="Show what would be deleted; delete nothing.")
    parser.add_argument(
        "--wipe-glossary-terms",
        action="store_true",
        help="Also delete business_glossary term definitions for this tenant (default: keep them, only the "
        "table-link mapping is wiped).",
    )
    parser.add_argument("--yes", action="store_true", help="Skip the interactive 'yes' confirmation prompt.")
    args = parser.parse_args()

    if args.yes and not args.dry_run:
        # Monkeypatch input() so the confirmation in reset() auto-confirms --
        # kept as a single explicit opt-in rather than making --yes the
        # default anywhere, matching this project's no-silent-destructive-
        # ops convention.
        import builtins

        builtins.input = lambda _: "yes"

    reset(args.tenant_id, args.connection_id, args.dry_run, args.wipe_glossary_terms)


if __name__ == "__main__":
    main()
