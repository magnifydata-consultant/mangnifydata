"""
metadata_populate.py
=====================

Orchestrates metadata discovery and population for a single BYOD connection.
This is the local-Python replacement for the `metadata_auto_populate.ipynb`
notebook described in BYOD_Metadata_Population_Design.md.

It does not discover or store anything itself -- it calls:
  - `source.py`   to talk to the customer's source system and discover
                    tables/columns
  - `metadata.py` to store/compare/audit that discovery against the BYOD
                    PostgreSQL metadata repository

Usage
-----
    python metadata_populate.py --connection-id <connection>

    # or programmatically:
    from metadata_populate import populate_metadata
    run_id = populate_metadata("<connection_id>")
"""

from __future__ import annotations

import argparse
import editions
import logging
import sys
from typing import Optional

import database
import metadata
import relationships
import semantic
import source

logger = logging.getLogger("byod.metadata_populate")


def populate_metadata(
    connection_id: str,
    run_id: Optional[str] = None,
    enrich_semantic: bool = True,
    discover_relationships: bool = True,
    expected_tenant_id: Optional[str] = None,
) -> str:
    """
    Run one full metadata-discovery pass for a single connection.

    Stages (mirroring BYOD_Metadata_Population_Design.md section 10):
      1. Load connection
      2. Generate run_id
      3. Build source connection
      4. Discover tables -> byod_table_catalog
      5. For each table: build/save table_metadata, discover columns,
         build/save column_metadata, snapshot, compare schema, audit,
         apply changes per table policy, then auto-suggest semantic
         metadata (business names, PII sensitivity) via semantic.py.
      6. Once all tables are processed: discover table relationships
         (real foreign keys + name-based inference) across the whole
         connection via relationships.py -- this runs AFTER the per-table
         loop, not inside it, since relationships are inherently cross-table
         and need every table already discovered to check candidate targets.

    Semantic enrichment and relationship discovery are both enabled by
    default and both fail soft: a failure in either is logged as a warning
    and does not fail the overall run. Both preserve human corrections
    across re-runs (is_reviewed freezing; see semantic.py/relationships.py).

    Pass `expected_tenant_id` when the caller knows which tenant it's acting
    on behalf of -- same tenant-verification pattern as
    ingestion.run_ingestion(); raises PermissionError on a mismatch rather
    than quietly discovering another tenant's connection.

    Returns the run_id used for this pass (generated if not supplied), so
    callers can cross-reference `column_metadata_snapshot` /
    `schema_audit_log` rows for this specific run.
    """
    run_id = run_id or metadata.new_run_id()
    logger.info("Starting metadata population run_id=%s connection_id=%s", run_id, connection_id)

    # --- 1. Load connection --------------------------------------------------
    connection = metadata.get_connection(connection_id)
    if connection is None:
        raise ValueError(f"Connection '{connection_id}' not found in connection_metadata (or inactive)")

    if expected_tenant_id is not None and connection.get("tenant_id") != expected_tenant_id:
        raise PermissionError(
            f"Connection '{connection_id}' belongs to a different tenant than expected_tenant_id="
            f"'{expected_tenant_id}'; refusing to run discovery."
        )

    # a TARGET connection must never be discovered as
    # an ingestion source. Checked HERE, defensively, regardless of how this
    # function was reached -- asset_building.py's own role-dispatch is the
    # happy path, not the only guard (same "don't trust the caller" posture
    # as the tenant check just above, and as assign_table_layer()'s
    # independent double-check).
    if connection.get("connection_role") == "TARGET":
        raise PermissionError(
            f"Connection '{connection_id}' is a TARGET connection and must never be used as a "
            f"discovery/ingestion source."
        )

    # --- 2. Build source connection -------------------------------------------
    src = source.build_source_connection(connection)

    # --- 3. Discover tables -----------------------------------------------------
    # ONE catalog reading (the engine's query pack: one query per kind for the whole scope,
    # one connection) serves every table below -- no longer an inspector round trip per table and per kind.
    catalog = source.read_catalog(src)
    table_names = source.discover_tables(src, catalog=catalog)
    logger.info("Discovered %d table(s) at source via %s: %s", len(table_names), catalog.via, table_names)

    catalog_rows = metadata.build_catalog_rows(connection, table_names, onboarded_table_names=table_names)
    metadata.save_table_catalog(catalog_rows)

    # --- 4. Process each table ----------------------------------------------------
    for table_name in table_names:
        logger.info("Processing table '%s'", table_name)

        # Build + save table_metadata. save_table_metadata is an
        # ON-CONFLICT-DO-NOTHING upsert, so if the table was already
        # onboarded, its hand-tuned config (write_mode, policies, ...) is
        # preserved. Re-fetch afterward so the rest of this loop always
        # works off the *actual* stored row, not the freshly-built default.
        new_table_row = metadata.build_table_metadata(connection, table_name)
        metadata.save_table_metadata([new_table_row])
        table_row = database.fetch_one(
            "SELECT * FROM table_metadata WHERE table_id = :table_id",
            {"table_id": new_table_row["table_id"]},
        )

        # Discover + save columns.
        columns = source.discover_columns(src, table_name, catalog=catalog)
        column_rows = metadata.build_column_metadata(table_row, columns)

        metadata.save_column_snapshot(column_rows, run_id)

        existing_columns = metadata.get_existing_columns(connection_id, table_row["table_id"])
        drift = metadata.compare_schema(existing_columns, column_rows)

        if any(drift.values()):
            logger.info(
                "Drift on '%s': %d new, %d removed, %d type-changed",
                table_name,
                len(drift["new"]),
                len(drift["removed"]),
                len(drift["type_changed"]),
            )
        metadata.save_schema_audit(drift, run_id=run_id, tenant_id=connection.get("tenant_id"))
        if drift.get("removed") or drift.get("type_changed"):
            # IMPACT BEFORE CHANGE -- hold what uses a removed / retyped column, BEFORE the metadata
            # changes (the lineage still has the old column). A failure here is logged, never stops discovery.
            pass  # (full-version code removed in the open edition)
        metadata.apply_schema_changes(table_row, column_rows, drift)

        if enrich_semantic:
            try:
                sem_result = semantic.populate_semantic_defaults(table_row["table_id"])
                logger.info(
                    "Semantic enrichment for '%s': %d column(s), %d flagged PII",
                    table_name, sem_result["columns"], sem_result["pii_columns"],
                )
            except Exception:
                logger.warning(
                    "Semantic enrichment failed for '%s' -- schema discovery still succeeded, "
                    "continuing without semantic metadata for this table.",
                    table_name, exc_info=True,
                )

    logger.info("Metadata population run_id=%s complete", run_id)

    if discover_relationships:
        try:
            rel_result = relationships.populate_relationships_for_connection(connection_id)
            logger.info(
                "Relationship discovery for connection '%s': %d table(s), %d relationship(s)",
                connection_id, rel_result["tables"], rel_result["relationships"],
            )
        except Exception:
            logger.warning(
                "Relationship discovery failed for connection '%s' -- schema/semantic discovery "
                "still succeeded, continuing without relationship metadata.",
                connection_id, exc_info=True,
            )

    return run_id


def _parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Discover and populate BYOD metadata for a connection.")
    parser.add_argument("--connection-id", required=True, help="connection_id from connection_metadata")
    parser.add_argument("--run-id", default=None, help="Optional run_id; a UUID is generated if omitted")
    parser.add_argument("--log-level", default="INFO", help="Logging level (default: INFO)")
    parser.add_argument(
        "--skip-semantic", action="store_true",
        help="Skip semantic enrichment (business names/PII suggestions) -- schema discovery only",
    )
    parser.add_argument(
        "--skip-relationships", action="store_true",
        help="Skip relationship discovery (foreign keys/inferred joins)",
    )
    return parser.parse_args(argv)


def main(argv=None) -> int:
    args = _parse_args(argv)
    logging.basicConfig(level=args.log_level, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        run_id = populate_metadata(
            args.connection_id, run_id=args.run_id,
            enrich_semantic=not args.skip_semantic,
            discover_relationships=not args.skip_relationships,
        )
    except Exception:
        logger.exception("Metadata population failed for connection_id=%s", args.connection_id)
        return 1
    print(f"run_id={run_id}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
