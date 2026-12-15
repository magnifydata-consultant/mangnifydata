"""
asset_building.py
===================

Phase 3.5 "Asset Building" (see). Takes a
single connection_id, checks its connection_role, and dispatches to the
correct work -- a role-aware front door, NOT a replacement for the
defensive checks metadata_populate.py/ingestion.py already have (both
sides are kept, deliberately -- item 1).

SOURCE  -> discovery + ingestion (wraps metadata_populate.py + ingestion.py,
           unchanged).
TARGET  -> a profile/DQ/governance sweep over every TRANSFORMED table
           under that connection. This does the IDENTICAL three things
           SOURCE-side profiling/DQ already do today, verified directly
           against the actual code before building this
           resolution of item 5): profile every active table under
           the connection unconditionally (no per-table selection logic),
           evaluate whatever DQ rules already exist for those table_ids
           (never auto-creates rules), and never auto-trigger governance
           (stays entirely manual, same as for SOURCE tables). There was
           never a real asymmetry to design around here.

This module does NOT run transformations -- that is flow_controller.py's
job, confirmed explicitly: running transformations and
sweeping their target are coupled together in flow_controller.py, not
split across two files.
"""

from __future__ import annotations

import logging
import editions
from typing import Any, Dict, List, Optional

import data_quality
import database
import governed_context
import metadata
import metadata_populate
import profiling

logger = logging.getLogger("byod.asset_building")


class AssetBuildingError(ValueError):
    """User-facing error for asset_building.py -- e.g. connection not found."""


def build_source_connection(
    connection_id: str,
    expected_tenant_id: Optional[str] = None,
    discover_relationships: bool = True,
    run_ingestion: bool = True,
    run_profiling: bool = True,
    run_dq: bool = True,
    run_context_compile: bool = True,
    catalog_only: bool = False,
) -> Dict[str, Any]:
    """
    SOURCE branch: discovery + ingestion, wrapping metadata_populate.py +
    ingestion.py exactly as they work standalone -- no new logic here.
    Both of those functions ALSO independently check connection_role
    themselves (item 1: defense in depth, not
    replaced by this dispatch), so a connection somehow tagged TARGET
    reaching this branch would still be rejected downstream, not silently
    processed.

    catalog discovery (table_metadata/column_metadata)
    is the one thing that ALWAYS runs -- it's cheap and every other phase
    depends on it existing. Everything past that is now an independently
    toggleable phase, defaulting to True so existing callers (CLI,
    flow_controller.py with no flags passed) see zero behavior change:
      - `discover_relationships` -- passed straight through to
        metadata_populate.populate_metadata(), which already had this
        parameter; just newly exposed at this layer.
      - `run_ingestion` -- skips the (often by far the slowest) data-
        movement step entirely when False.
      - `run_profiling` -- skips profiling AND, since DQ evaluation reads
        the LATEST profiling run, effectively skips `run_dq`'s standard-
        rule auto-suggestion too (see below) when False, regardless of
        `run_dq`'s own value -- there is no profiling-derived signal to
        suggest FROM without a fresh run. Previously-active rules are
        still evaluated if `run_dq=True`, since evaluation reads the live
        SOURCE data directly, not the profiling snapshot.
      - `run_dq` -- when True, evaluates whatever DQ rules are ALREADY
        `active` for each table (unchanged, pre-existing behavior), AND
        (new) calls `data_quality.suggest_and_activate_standard_rules()`
        right after a successful profiling run so the 3 "standard" types
        (NOT_NULL/UNIQUE/ROW_COUNT) are suggested, auto-approved, and
        evaluated in the SAME sweep -- by explicit user decision, no
        human review gate for exactly these three types (see that
        function's docstring for the full reasoning and the
        `_AUTO_DQ_ACTOR` provenance trail this relies on).
      - `catalog_only=True` is a convenience shorthand that forces ALL
        five of the above to False regardless of what else was passed --
        for "just refresh the catalog fast" without a person needing to
        remember all five flags individually.
      - `run_context_compile` (Phase 12
        Layers 1+6): after profiling+DQ, compiles/refreshes this table's
        governed_context_table/governed_context_column rows via
        governed_context.compile_table_context() -- fuses the semantic
        layer, glossary, DQ results, and layer assignment into one
        retrievable object, ready for a future retrieval step (Layer 3,
        not built yet) to search over. Independent of run_dq's own
        value -- compilation reads whatever DQ results already exist,
        it doesn't require a fresh evaluation THIS run.

    Then profiles + evaluates DQ rules for every active table under this
    connection -- added for symmetry with build_target_connection() below,
    per a direct user question: the TARGET branch already did this
    automatically, but the SOURCE branch originally only did discovery +
    ingestion, leaving a SOURCE table's landed data profiled only if
    someone manually used /profiling. Uses the same profile_table_id()
    (not the older profile_connection()) so a SOURCE table's data is read
    from wherever it ACTUALLY landed -- its own live connection if no
    target is configured, or the resolved target otherwise -- via the
    same effective-location cascade (metadata.fetch_table_dataframe(),
    build_target_connection() already relies on. No
    auto-triggered GOVERNANCE here either, same as the TARGET branch --
    stays entirely manual (unaffected -- that change is scoped to
    the 3 standard DQ rule types only).

    Returns a summary dict: {"connection_id", "role", "discovery_run_id",
    "ingestion_run_id", "tables"} on success.
    """
    if catalog_only:
        discover_relationships = run_ingestion = run_profiling = run_dq = run_context_compile = False

    run_id = metadata_populate.populate_metadata(
        connection_id, expected_tenant_id=expected_tenant_id, discover_relationships=discover_relationships,
    )
    ingestion_run_id = None
    import ingestion   # (C2): landing to local files is open -- in both editions
    if run_ingestion and ingestion:
        try:
            ingestion_run_id = ingestion.run_ingestion(connection_id, expected_tenant_id=expected_tenant_id)
        except ValueError as exc:
            # run_ingestion raises ValueError if there are no active tables yet
            # (e.g. discovery just ran and nothing was onboarded/activated) --
            # not a failure of asset_building itself, just nothing to ingest yet.
            logger.info("No ingestion performed for connection_id=%s: %s", connection_id, exc)
    else:
        logger.info("run_ingestion=False for connection_id=%s -- skipping ingestion phase", connection_id)

    # the landing run already records its own outcome -- the run's status (successful
    # partial / failed) and each table's result with its error. They used to be dropped here, so a landing that failed
    # on every table still came back as a "success"; now they travel with the result.
    ingestion_status: Optional[str] = None
    landed: Dict[str, Dict[str, Any]] = {}
    if ingestion_run_id:     # (C2): landing runs are recorded in both editions
        run_row = database.fetch_one("SELECT status FROM run_metadata WHERE run_id = :r", {"r": ingestion_run_id})
        ingestion_status = run_row["status"] if run_row else None
        for r in database.fetch_all("SELECT table_id, status, error FROM etl_run_logs WHERE run_id = :r "
                                    "ORDER BY dateandtime", {"r": ingestion_run_id}):
            landed[r["table_id"]] = {"status": r["status"], "error": r["error"]}

    tables = database.fetch_all(
        "SELECT * FROM table_metadata WHERE connection_id = :cid AND active_flag = TRUE AND asset_type = 'SOURCE'",
        {"cid": connection_id},
    )
    connection_row = metadata.get_connection(connection_id) or {}
    table_results: List[Dict[str, Any]] = []
    for table in tables:
        table_id, tenant_id = table["table_id"], table["tenant_id"]
        entry: Dict[str, Any] = {
            "table_id": table_id, "profiling": None, "profiling_error": None,
            "dq": [], "dq_errors": [], "dq_auto_suggested": [], "data_purged": False,
            "ingestion": landed.get(table_id, {}).get("status"),          # None = not landed this run
            "ingestion_error": landed.get(table_id, {}).get("error"),
        }

        def _maybe_purge(profiled_this_run: bool) -> None:
            # a separate closure, called from EVERY
            # early-exit point below, not just the end of the loop --
            # real bug caught while wiring this in: retention_days>0
            # (day-based) must be checked independent of whether
            # profiling/DQ ran THIS run (a retention window can elapse on
            # a run that skips both phases entirely), but the loop's
            # existing early `continue`s for run_profiling=False/
            # run_dq=False would have skipped a purge check placed only
            # at the bottom, silently breaking day-based retention
            # whenever those toggles were off. Calling this at every exit
            # point closes that gap; should_purge_now() itself still
            # correctly requires profiled_this_run=True for the
            # retention_days==0 immediate case specifically.
            if ingestion and ingestion.should_purge_now(table, metadata.get_effective_retention_days(table, connection_row), profiled_this_run=profiled_this_run):
                try:
                    entry["data_purged"] = ingestion.purge_landed_data(table_id)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Purge failed for table_id=%s (connection_id=%s)", table_id, connection_id, exc_info=True)

        def _maybe_compile_context() -> None:
            # called from EVERY exit point, same
            # principle as _maybe_purge() above -- compile_table_context()
            # reads semantic/glossary/DQ/layer data directly from the DB,
            # not this run's in-memory profiling result, so it's genuinely
            # independent of whether run_profiling/run_dq were True THIS
            # run. Its own source_hash check makes repeated calls cheap
            # (a no-op) when nothing relevant has actually changed.
            if not run_context_compile:
                return
            try:
                governed_context.compile_table_context(table_id)
                # recompile any metric based on this table
                # right after the table itself compiles, so it picks up a
                # freshly-computed trust_score, not a stale one from last run.
                governed_context.compile_metrics_for_table(table_id)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Context compile failed for table_id=%s (connection_id=%s)", table_id, connection_id, exc_info=True)

        if not run_profiling:
            _maybe_purge(profiled_this_run=False)
            _maybe_compile_context()
            table_results.append(entry)
            continue

        try:
            entry["profiling"] = profiling.profile_table_id(table_id)
        except Exception as exc:  # noqa: BLE001 -- log and continue, per-table, not per-connection
            logger.warning("Profiling failed for table_id=%s (connection_id=%s)", table_id, connection_id, exc_info=True)
            entry["profiling_error"] = str(exc)

        if not run_dq:
            _maybe_purge(profiled_this_run=entry["profiling"] is not None)
            _maybe_compile_context()
            table_results.append(entry)
            continue

        if entry["profiling"] is not None:
            try:
                entry["dq_auto_suggested"] = data_quality.suggest_and_activate_standard_rules(table_id, tenant_id)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Standard DQ auto-suggestion failed for table_id=%s", table_id, exc_info=True)

        rules = database.fetch_all(
            "SELECT rule_id FROM dq_rule WHERE table_id = :tid AND active_flag = TRUE AND status = 'active'",
            {"tid": table_id},
        )
        for rule in rules:
            try:
                result = data_quality.evaluate_dq_rule(rule["rule_id"])
                entry["dq"].append({"rule_id": rule["rule_id"], "status": result["status"]})
            except Exception as exc:  # noqa: BLE001
                logger.warning("DQ rule evaluation failed for rule_id=%s (table_id=%s)", rule["rule_id"], table_id, exc_info=True)
                entry["dq_errors"].append({"rule_id": rule["rule_id"], "error": str(exc)})

        _maybe_compile_context()
        _maybe_purge(profiled_this_run=entry["profiling"] is not None)
        table_results.append(entry)

    return {"connection_id": connection_id, "role": "SOURCE", "discovery_run_id": run_id,
            "ingestion_run_id": ingestion_run_id, "ingestion_status": ingestion_status, "tables": table_results}


def build_target_connection(
    connection_id: str,
    expected_tenant_id: Optional[str] = None,
    run_profiling: bool = True,
    run_dq: bool = True,
    run_context_compile: bool = True,
    catalog_only: bool = False,
) -> Dict[str, Any]:
    """
    TARGET branch: profile + evaluate existing DQ rules for every active
    TRANSFORMED table at this specific connection. Mirrors SOURCE-side
    behavior exactly -- no new selection/decision logic.

    same `run_profiling`/`run_dq`/`catalog_only` toggles
    as build_source_connection() above -- no `discover_relationships`/
    `run_ingestion` here since discovery and ingestion are SOURCE-only
    concepts; a TARGET connection's tables only ever get here via
    Transformation execution (flow_controller.py), not this function.
    `catalog_only=True` here just means "sweep nothing" -- there's no
    separate catalog step to fall back to on the TARGET side, since
    TRANSFORMED tables are already catalogued at creation time by
    transformation.py itself.

    SIMPLIFIED: table_metadata.connection_id for a
    TRANSFORMED table now reflects wherever it ACTUALLY resolved to at
    creation/last layer change (its layer's target_connection_id, the
    tenant's default_transformation_connection_id, or the synthetic
    local-landing anchor for local landing) -- kept in sync by
    transformation.create_transformation()/update_transformation(), no
    longer unconditionally the synthetic anchor regardless of where data
    landed (that was the earlier behavior, since multiple TARGET
    connections per tenant weren't legitimate yet). This function now
    queries directly by whatever `connection_id` is supplied -- no
    internal redirect needed, exactly as simple as it looks.

    Returns a summary dict with per-table results, so a caller (e.g.
    flow_controller.py) can log failures per-table and continue rather
    than treating the whole sweep as one atomic unit.
    """
    connection = metadata.get_connection(connection_id)
    if connection is None:
        raise AssetBuildingError(f"Connection '{connection_id}' not found in connection_metadata (or inactive).")

    if expected_tenant_id is not None and connection.get("tenant_id") != expected_tenant_id:
        raise PermissionError(
            f"Connection '{connection_id}' belongs to a different tenant than expected_tenant_id="
            f"'{expected_tenant_id}'; refusing to sweep."
        )

    if connection.get("connection_role") != "TARGET":
        raise AssetBuildingError(
            f"Connection '{connection_id}' is not a TARGET connection (connection_role="
            f"'{connection.get('connection_role')}') -- use build_source_connection() instead."
        )

    if catalog_only:
        run_profiling = run_dq = run_context_compile = False

    tables = database.fetch_all(
        "SELECT * FROM table_metadata WHERE connection_id = :cid AND active_flag = TRUE AND asset_type = 'TRANSFORMED'",
        {"cid": connection_id},
    )

    table_results: List[Dict[str, Any]] = []
    for table in tables:
        table_id, tenant_id = table["table_id"], table["tenant_id"]
        entry: Dict[str, Any] = {
            "table_id": table_id, "profiling": None, "profiling_error": None,
            "dq": [], "dq_errors": [], "dq_auto_suggested": [],
        }

        def _maybe_compile_context() -> None:
            # same as the SOURCE branch's helper
            # independent of run_profiling/run_dq, cheap no-op via
            # source_hash when nothing changed.
            if not run_context_compile:
                return
            try:
                governed_context.compile_table_context(table_id)
                governed_context.compile_metrics_for_table(table_id)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Context compile failed for table_id=%s (connection_id=%s)", table_id, connection_id, exc_info=True)

        if not run_profiling:
            _maybe_compile_context()
            table_results.append(entry)
            continue

        try:
            entry["profiling"] = profiling.profile_table_id(table_id)
        except Exception as exc:  # noqa: BLE001 -- log and continue, per-table, not per-sweep
            logger.warning("Profiling failed for table_id=%s (connection_id=%s)", table_id, connection_id, exc_info=True)
            entry["profiling_error"] = str(exc)

        if not run_dq:
            _maybe_compile_context()
            table_results.append(entry)
            continue

        if entry["profiling"] is not None:
            try:
                entry["dq_auto_suggested"] = data_quality.suggest_and_activate_standard_rules(table_id, tenant_id)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Standard DQ auto-suggestion failed for table_id=%s", table_id, exc_info=True)

        rules = database.fetch_all(
            "SELECT rule_id FROM dq_rule WHERE table_id = :tid AND active_flag = TRUE AND status = 'active'",
            {"tid": table_id},
        )
        for rule in rules:
            try:
                result = data_quality.evaluate_dq_rule(rule["rule_id"])
                entry["dq"].append({"rule_id": rule["rule_id"], "status": result["status"]})
            except Exception as exc:  # noqa: BLE001
                logger.warning("DQ rule evaluation failed for rule_id=%s (table_id=%s)", rule["rule_id"], table_id, exc_info=True)
                entry["dq_errors"].append({"rule_id": rule["rule_id"], "error": str(exc)})

        _maybe_compile_context()

        # No auto-triggered governance -- deliberately, mirrors SOURCE
        # exactly: ownership/glossary/semantic review
        # remain entirely manual, person-driven actions via governance.py.

        table_results.append(entry)

    return {"connection_id": connection_id, "role": "TARGET", "tables": table_results}


def build(
    connection_id: str,
    expected_tenant_id: Optional[str] = None,
    discover_relationships: bool = True,
    run_ingestion: bool = True,
    run_profiling: bool = True,
    run_dq: bool = True,
    run_context_compile: bool = True,
    catalog_only: bool = False,
) -> Dict[str, Any]:
    """
    THE single entry point: looks up connection_role and dispatches.
    This is what flow_controller.py calls when a specific connection_id
    is supplied directly -- SOURCE and TARGET both
    reachable through this one function, caller doesn't need to know the
    role ahead of time.

    phase toggles passed straight through to whichever
    branch is dispatched to -- `discover_relationships`/`run_ingestion` are
    silently ignored by the TARGET branch (SOURCE-only concepts), not an
    error, since a caller looping over mixed-role connections with one
    consistent flag set shouldn't have to special-case TARGET rows.
    `run_context_compile` is honored by BOTH branches equally.
    """
    connection = metadata.get_connection(connection_id)
    if connection is None:
        raise AssetBuildingError(f"Connection '{connection_id}' not found in connection_metadata (or inactive).")

    role = connection.get("connection_role")
    if role == "SOURCE":
        return build_source_connection(
            connection_id, expected_tenant_id=expected_tenant_id,
            discover_relationships=discover_relationships, run_ingestion=run_ingestion,
            run_profiling=run_profiling, run_dq=run_dq, run_context_compile=run_context_compile,
            catalog_only=catalog_only,
        )
    if role == "TARGET":
        return build_target_connection(
            connection_id, expected_tenant_id=expected_tenant_id,
            run_profiling=run_profiling, run_dq=run_dq, run_context_compile=run_context_compile,
            catalog_only=catalog_only,
        )
    raise AssetBuildingError(f"Connection '{connection_id}' has an unrecognized connection_role '{role}'.")
