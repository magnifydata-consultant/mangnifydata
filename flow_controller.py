"""
flow_controller.py
====================

Phase 3.5 "Asset Building" sequencer.
Manually invoked, per-tenant. Scheduling is explicitly a separate, later
module -- this file does not attempt to trigger itself.

Default sequence (scope='both'):
  1. Every SOURCE connection for the tenant -> asset_building.build_source_connection()
  2. Every active transformation for the tenant -> transformation.run_transformation()
  3. The tenant's TARGET sweep -> asset_building.build_target_connection()

scope='sources'         -> step 1 only.
scope='transformations' -> steps 2+3 together, ALWAYS coupled (confirmed
                            explicitly -- running transformations always
                            implies sweeping what they land, never
                            execution alone). Step 1 skipped entirely --
                            assumes sources are already discovered/ingested
                            from a prior run.
scope='both'/'all'       -> all three steps, the full sequence (default).

A specific connection_id may be supplied instead of scope -- looked up via
asset_building.build(), which dispatches on connection_role:
  SOURCE -> discovery/ingestion for just that connection (steps 1 only,
            for that one connection).
  TARGET -> behaves identically to scope='transformations' for that
            connection's tenant (confirmed: given the single-TARGET-per-
            tenant constraint, supplying the one TARGET
            connection directly is functionally indistinguishable from
            running scope='transformations' for that tenant -- NOT a
            sweep-alone shortcut).

Failure handling throughout: log and continue, never abort the whole run
-- confirmed explicitly, and matches
transformation.run_transformation()'s own existing behavior (it already
catches failures and returns a result rather than raising).
"""

from __future__ import annotations

import argparse
import editions
import json
import logging
import sys
from typing import Any, Dict, List, Optional

import asset_building
import database
import metadata

logger = logging.getLogger("byod.flow_controller")


def source_status(build_result: Dict[str, Any]) -> str:
    """a source connection is a "success" only when its landing (if it ran) landed every
    table; otherwise it carries the landing run's own word -- "partial" (some tables failed) or "failed" (all did).
    No landing this run (skipped, or nothing active to land) leaves it a success."""
    landing = build_result.get("ingestion_status")
    if landing in (None, "successful"):
        return "success"
    return "partial" if landing == "partial" else "failed"


def _not_fully_succeeded(result: Dict[str, Any]) -> List[str]:
    """the connections of a run() result that did not fully succeed, as plain lines."""
    lines = []
    for s in result.get("sources") or []:
        if s.get("status") != "success":
            failed = [t["table_id"] for t in s.get("tables") or [] if t.get("ingestion") == "failed"]
            lines.append(f"{s['connection_id']}: {s.get('status')}"
                         + (f" -- landing failed for {len(failed)} table(s): {', '.join(failed)}" if failed else "")
                         + (f" -- {s['error']}" if s.get("error") else ""))
    single = result.get("result") if result.get("mode") == "connection_id" and result.get("role") == "SOURCE" else None
    if single is not None and source_status(single) != "success":
        failed = [t["table_id"] for t in single.get("tables") or [] if t.get("ingestion") == "failed"]
        lines.append(f"{result['connection_id']}: {source_status(single)} -- landing failed for {len(failed)} "
                     f"table(s): {', '.join(failed)}")
    return lines


def _run_sources(tenant_id: str, trigger_type: str, phases: Dict[str, bool]) -> List[Dict[str, Any]]:
    connections = database.fetch_all(
        "SELECT connection_id FROM connection_metadata WHERE tenant_id = :tid AND connection_role = 'SOURCE' AND active_flag = TRUE "
        "AND COALESCE(type, '') NOT IN ('files', 'odata')",  # files are reached through their landed connection
        {"tid": tenant_id},
    )
    results = []
    for c in connections:
        cid = c["connection_id"]
        try:
            r = asset_building.build_source_connection(cid, expected_tenant_id=tenant_id, **phases)
            results.append({"connection_id": cid, "status": source_status(r), **r})
        except Exception as exc:  # noqa: BLE001 -- log and continue
            logger.warning("Source build failed for connection_id=%s (tenant_id=%s)", cid, tenant_id, exc_info=True)
            results.append({"connection_id": cid, "status": "failed", "error": str(exc)})
    return results


def _run_transformations_and_sweep(tenant_id: str, trigger_type: str, sweep_phases: Dict[str, bool]) -> Dict[str, Any]:
    transformation = None  # the default survives the open release
    pass  # (full-version code removed in the open edition)
    transformations = []   # no transformations (nor their table) in the open edition
    pass  # (full-version code removed in the open edition)
    xform_results = []
    for t in transformations:
        tid = t["transformation_id"]
        try:
            # No "is this due" logic here -- every
            # active transformation runs unconditionally; mode/watermark
            # filtering inside the transformation's own SQL determines
            # what data actually moves. Mode defaults to 'incremental' if
            # a watermark_column is configured, else 'full' -- run_transformation()
            # itself already catches failures and never raises for
            # expected execution errors, so this loop's try/except is a
            # second layer for anything that slips past that (e.g. the
            # transformation_id not belonging to this tenant somehow).
            xform = transformation.get_transformation(tid, tenant_id)
            mode = "incremental" if xform and xform.get("watermark_column") else "full"
            result = transformation.run_transformation(tid, tenant_id, mode=mode, trigger_type=trigger_type)
            xform_results.append({"transformation_id": tid, **result})
        except Exception as exc:  # noqa: BLE001
            logger.warning("Transformation run failed outright for transformation_id=%s (tenant_id=%s)", tid, tenant_id, exc_info=True)
            xform_results.append({"transformation_id": tid, "status": "failed", "error": str(exc)})

    # multiple TARGET connections per tenant are now
    # legitimate (one per layer, or shared) -- no longer "sweep the one
    # synthetic anchor" (earlier behavior, when only one target per tenant
    # was possible). Sweep every DISTINCT connection this tenant's active
    # TRANSFORMED tables actually resolved to, whatever that set is.
    target_connections = database.fetch_all(
        "SELECT DISTINCT connection_id FROM table_metadata WHERE tenant_id = :tid AND active_flag = TRUE AND asset_type = 'TRANSFORMED'",
        {"tid": tenant_id},
    )
    sweep_results = []
    for row in target_connections:
        cid = row["connection_id"]
        try:
            sweep_results.append(asset_building.build_target_connection(cid, expected_tenant_id=tenant_id, **sweep_phases))
        except Exception as exc:  # noqa: BLE001
            logger.warning("Target sweep failed for tenant_id=%s connection_id=%s", tenant_id, cid, exc_info=True)
            sweep_results.append({"connection_id": cid, "status": "failed", "error": str(exc)})

    return {"transformations": xform_results, "sweeps": sweep_results}


def run(
    tenant_id: Optional[str] = None, scope: str = "both",
    connection_id: Optional[str] = None, trigger_type: str = "manual",
    discover_relationships: bool = True, run_ingestion: bool = True,
    run_profiling: bool = True, run_dq: bool = True, run_context_compile: bool = True,
    catalog_only: bool = False,
) -> Dict[str, Any]:
    """
    Manually invoked. Either supply `connection_id` (bypasses `scope`
    entirely, acts on just that one connection), or supply `tenant_id`
    with a `scope` of 'sources' | 'transformations' | 'both'/'all'.

    `discover_relationships`/`run_ingestion`
    `run_profiling`/`run_dq`/`catalog_only` are phase toggles applying to
    every SOURCE connection touched by this run (and `run_profiling`/
    `run_dq`/`catalog_only` to every TARGET sweep too) -- all default to
    True/False respectively, so calling `run()` with no new arguments is
    byte-for-byte the same behavior as before this decision. Catalog
    discovery (table_metadata/column_metadata) is NEVER toggled off by
    any of these -- it's the one phase asset_building.py always runs
    regardless, since every other phase depends on it. `catalog_only=True`
    is the shorthand for "just that, nothing else," overriding the other
    flags regardless of what else was passed.

    `run_context_compile` follows the exact same
    pattern -- compiles/refreshes governed_context_table/
    governed_context_column rows (Phase 12 Layers 1+6) for
    every table touched, on both SOURCE and TARGET sides equally.
    """
    phases = {
        "discover_relationships": discover_relationships, "run_ingestion": run_ingestion,
        "run_profiling": run_profiling, "run_dq": run_dq, "run_context_compile": run_context_compile,
        "catalog_only": catalog_only,
    }
    sweep_phases = {"run_profiling": run_profiling, "run_dq": run_dq,
                    "run_context_compile": run_context_compile, "catalog_only": catalog_only}

    if connection_id:
        connection = metadata.get_connection(connection_id)
        if connection is None:
            raise ValueError(f"Connection '{connection_id}' not found.")
        if connection.get("connection_role") == "SOURCE":
            built = asset_building.build_source_connection(connection_id, **phases)
            return {"mode": "connection_id", "connection_id": connection_id, "role": "SOURCE",
                    "status": source_status(built), "result": built}
        if connection.get("connection_role") == "TARGET":
            # Confirmed: behaves identically to scope='transformations' for
            # that connection's tenant, not a sweep-alone shortcut.
            return {"mode": "connection_id", "connection_id": connection_id, "role": "TARGET",
                    "result": _run_transformations_and_sweep(connection["tenant_id"], trigger_type, sweep_phases)}
        raise ValueError(f"Connection '{connection_id}' has an unrecognized connection_role.")

    if not tenant_id:
        raise ValueError("Either tenant_id or connection_id must be supplied.")

    if scope == "sources":
        return {"mode": "scope", "scope": scope, "tenant_id": tenant_id,
                "sources": _run_sources(tenant_id, trigger_type, phases)}
    if scope == "transformations":
        return {"mode": "scope", "scope": scope, "tenant_id": tenant_id,
                **_run_transformations_and_sweep(tenant_id, trigger_type, sweep_phases)}
    if scope in ("both", "all"):
        sources_result = _run_sources(tenant_id, trigger_type, phases)
        rest = _run_transformations_and_sweep(tenant_id, trigger_type, sweep_phases)
        return {"mode": "scope", "scope": scope, "tenant_id": tenant_id, "sources": sources_result, **rest}

    raise ValueError(f"Unknown scope '{scope}' -- must be 'sources', 'transformations', 'both', or 'all'.")


def _parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="ROADMAP.md Phase 3.5 'Asset Building' sequencer. Manually invoked only -- "
                    "scheduling is a separate, later module."
    )
    parser.add_argument("--tenant-id", default=None, help="Required unless --connection-id is given")
    parser.add_argument("--scope", default="both", choices=["sources", "transformations", "both", "all"],
                        help="What to run for --tenant-id (default: both)")
    parser.add_argument("--connection-id", default=None,
                        help="Run just this one connection instead of a tenant-wide scope -- "
                             "SOURCE runs discovery/ingestion for it alone; TARGET behaves like "
                             "--scope transformations for its tenant (DECISIONS.md #35/#36)")
    parser.add_argument("--trigger-type", default="manual", help="Recorded on each run row (default: manual)")
    parser.add_argument("--log-level", default="INFO", help="Logging level (default: INFO)")

    # phase toggles. All default to running (matches
    # earlier behavior with no flags passed); each --skip-* flag turns
    # exactly one phase off. --catalog-only is a shorthand overriding all
    # of them at once, for "just refresh table_metadata/column_metadata
    # fast" without needing to remember every individual flag.
    parser.add_argument("--skip-relationships", action="store_true", help="Skip relationship discovery (SOURCE only)")
    parser.add_argument("--skip-ingestion", action="store_true", help="Skip data ingestion -- often the slowest phase (SOURCE only)")
    parser.add_argument("--skip-profiling", action="store_true", help="Skip profiling (also skips standard-DQ auto-suggestion, which reads the latest profiling run)")
    parser.add_argument("--skip-dq", action="store_true", help="Skip DQ: no standard-rule auto-suggestion/activation, no evaluation of existing active rules")
    parser.add_argument("--skip-context-compile", action="store_true",
                        help="Skip Governed Context compilation (ROADMAP.md Phase 12 Layers 1+6, DECISIONS.md #67)")
    parser.add_argument("--catalog-only", action="store_true",
                        help="Shorthand: run ONLY catalog discovery (table_metadata/column_metadata) -- "
                             "overrides all --skip-* flags, forces relationships/ingestion/profiling/dq off")
    return parser.parse_args(argv)


def main(argv=None) -> int:
    args = _parse_args(argv)
    logging.basicConfig(level=args.log_level, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        result = run(
            tenant_id=args.tenant_id, scope=args.scope,
            connection_id=args.connection_id, trigger_type=args.trigger_type,
            discover_relationships=not args.skip_relationships, run_ingestion=not args.skip_ingestion,
            run_profiling=not args.skip_profiling, run_dq=not args.skip_dq,
            run_context_compile=not args.skip_context_compile, catalog_only=args.catalog_only,
        )
    except Exception:
        logger.exception("flow_controller run failed")
        return 1
    print(json.dumps(result, indent=2, default=str))
    # a run in which a connection did not fully succeed is not a success -- say so and
    # exit 2 (ran, but not everything worked), so neither a person nor a script reads it as done.
    problems = _not_fully_succeeded(result)
    if problems:
        print("The run did not fully succeed:\n  " + "\n  ".join(problems), file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
