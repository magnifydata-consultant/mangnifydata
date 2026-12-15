"""
evidence_roles.py -- (phase 3a): the EVIDENCE STEP. Gathers what the workspace already holds
about each column, asks the pure judge (`column_evidence.classify`) for its type, role and aggregation, STORES
the verdict with its labelled evidence (`column_evidence`), and updates the SUGGESTED type / role / aggregation in
`semantic_column_metadata`. No model, no reads of the customer's data -- only what discovery, profiling, join
measurement and source evidence already stored.

What it reads, per column:
  declared  -- data type, primary key, a single-column unique key, declared references (either side), the source's
               comment, allowed values (enum types) and check constraints (parsed by code: allowed values or a range);
  measured  -- the LATEST profile: rows, distinct, empty, min, max, average text length;
  name      -- relationships suggested from names; the column name itself (read by the judge).
Word lists and thresholds are SETTINGS DATA: `semantic_word_list` and `semantic_evidence_setting`, platform
rows (tenant_id NULL) plus the workspace's own rows (a workspace word ADDS to a list; a workspace setting REPLACES
the platform value). The few-distinct-values threshold is the existing low-cardinality cascade.

Never changes a REVIEWED row (a person's correction wins, as everywhere in semantic.py). Re-running with nothing
changed changes nothing. Discovery keeps the stored verdict (`semantic.populate_semantic_defaults` reads it).

Runs in the pipeline's `consultant_understand` step, right after `source_evidence.py collect` and before the
consultant -- so the consultant's dossier, the descriptions and everything embedded later see evidence-based roles.

    python evidence_roles.py apply --tenant-id T [--connection-id C]
    python evidence_roles.py show  --tenant-id T --table-id TB
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
from collections import defaultdict
from typing import Any, Dict, List, Optional

import column_evidence as ce
import database
import metadata

logger = logging.getLogger("byod.evidence_roles")

DEFAULT_LOW_CARDINALITY = 20   # profiling.LOW_CARDINALITY_THRESHOLD -- the cascade's final fallback; a test keeps them equal


# --------------------------------------------------------------------------------------------------------------
# settings data
# --------------------------------------------------------------------------------------------------------------
def word_lists(tenant_id: str) -> Dict[str, List[str]]:
    rows = database.fetch_all(
        "SELECT list_name, word FROM semantic_word_list WHERE active_flag = TRUE AND (tenant_id IS NULL OR tenant_id = :t) "
        "ORDER BY list_name, (tenant_id IS NULL) DESC, word", {"t": tenant_id})
    out: Dict[str, List[str]] = {k: [] for k in ce.WORD_LISTS}
    for r in rows:
        w = (r["word"] or "").strip().lower()
        if w and w not in out.setdefault(r["list_name"], []):
            out[r["list_name"]].append(w)
    return out


def settings(tenant_id: str) -> Dict[str, Any]:
    rows = database.fetch_all(
        "SELECT setting_name, setting_value, tenant_id FROM semantic_evidence_setting "
        "WHERE tenant_id IS NULL OR tenant_id = :t ORDER BY (tenant_id IS NULL) DESC", {"t": tenant_id})
    out: Dict[str, Any] = {}
    for r in rows:                                   # platform first, then the workspace's own row replaces it
        out[r["setting_name"]] = float(r["setting_value"]) if r["setting_value"] is not None else None
    return out


# --------------------------------------------------------------------------------------------------------------
# gathering (one table at a time; every query is the workspace's own metadata)
# --------------------------------------------------------------------------------------------------------------
def _latest_profile(table_id: str) -> Dict[str, Dict[str, Any]]:
    run = database.fetch_one("SELECT run_id FROM profiling_results WHERE table_id = :t ORDER BY profiled_at DESC LIMIT 1",
                             {"t": table_id})
    if not run:
        return {}
    out: Dict[str, Dict[str, Any]] = defaultdict(dict)
    for r in database.fetch_all("SELECT column_name, attribute_id, attribute_value FROM profiling_results "
                                "WHERE table_id = :t AND run_id = :r", {"t": table_id, "r": run["run_id"]}):
        out[r["column_name"]][r["attribute_id"]] = r["attribute_value"]
    return out


def gather_table(tenant_id: str, table: Dict[str, Any], connection: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The judge's input for every column of one table."""
    tid = table["table_id"]
    cols = database.fetch_all(
        "SELECT c.column_name, c.data_type, c.is_primary_key, c.source_comment, s.low_cardinality_threshold "
        "FROM column_metadata c LEFT JOIN semantic_column_metadata s ON s.table_id = c.table_id AND s.column_name = c.column_name "
        "WHERE c.table_id = :t ORDER BY c.ordinal_position", {"t": tid})
    names = [c["column_name"] for c in cols]
    rels = database.fetch_all(
        "SELECT source_table_id, source_column, target_table_id, target_column, relationship_type FROM table_relationship_metadata "
        "WHERE active_flag = TRUE AND (source_table_id = :t OR target_table_id = :t)", {"t": tid})
    fk_out, ref_in, name_ref = set(), set(), set()
    for r in rels:
        declared = (r["relationship_type"] or "").lower() == "foreign key"
        if r["source_table_id"] == tid:
            (fk_out if declared else name_ref).add(r["source_column"])
        if r["target_table_id"] == tid and declared:
            ref_in.add(r["target_column"])
    unique, allowed, ranges = set(), {}, {}
    for e in database.fetch_all(
            "SELECT kind, column_name, content FROM source_evidence WHERE tenant_id = :tn AND connection_id = :c "
            "AND table_name = :tb AND kind IN ('unique_key', 'check_constraint', 'allowed_values')",
            {"tn": tenant_id, "c": table["connection_id"], "tb": table["table_name"]}):
        if e["kind"] == "allowed_values" and e["column_name"]:
            allowed[e["column_name"]] = [v.strip() for v in (e["content"] or "").split(",") if v.strip()]
        elif e["kind"] == "unique_key":
            inner = (e["content"] or "").rsplit("(", 1)[-1].rstrip(") ")
            parts = [p.strip().strip('`"[]') for p in inner.split(",") if p.strip()]
            if len(parts) == 1:
                unique.add(parts[0])
        else:
            for col, found in ce.parse_check_constraint(e["content"], names).items():
                if "allowed_values" in found:
                    allowed.setdefault(col, found["allowed_values"])
                elif "declared_range" in found:
                    ranges[col] = found["declared_range"]
    profile = _latest_profile(tid)
    out = []
    for c in cols:
        name, p = c["column_name"], profile.get(c["column_name"], {})
        threshold = metadata.get_effective_low_cardinality_threshold(
            column_row={"low_cardinality_threshold": c.get("low_cardinality_threshold")},
            table_row=table, connection_row=connection) or DEFAULT_LOW_CARDINALITY
        out.append({
            "column_name": name, "data_type": c["data_type"], "is_primary_key": bool(c["is_primary_key"]),
            "is_unique": name in unique, "fk_out": name in fk_out, "referenced_by": name in ref_in,
            "name_reference": name in name_ref, "comment": c.get("source_comment"),
            "allowed_values": allowed.get(name), "declared_range": ranges.get(name),
            "row_count": p.get("row_count"), "distinct_count": p.get("distinct_count"), "null_count": p.get("null_count"),
            "min_value": p.get("min_value"), "max_value": p.get("max_value"), "avg_length": p.get("avg_length"),
            "_low_cardinality": threshold,
        })
    return out


# --------------------------------------------------------------------------------------------------------------
# storing
# --------------------------------------------------------------------------------------------------------------
def _store(tenant_id: str, table_id: str, column_name: str, v: Dict[str, Any]) -> None:
    database.execute(
        """
        INSERT INTO column_evidence (table_id, column_name, tenant_id, kind, semantic_type, data_role, aggregation_method,
                                     basis, evidence, rules_version, computed_at)
        VALUES (:tb, :c, :t, :k, :st, :r, :a, :b, CAST(:ev AS JSONB), :rv, now())
        ON CONFLICT (table_id, column_name) DO UPDATE SET
            kind = EXCLUDED.kind, semantic_type = EXCLUDED.semantic_type, data_role = EXCLUDED.data_role,
            aggregation_method = EXCLUDED.aggregation_method, basis = EXCLUDED.basis, evidence = EXCLUDED.evidence,
            rules_version = EXCLUDED.rules_version, computed_at = EXCLUDED.computed_at
        """,
        {"tb": table_id, "c": column_name, "t": tenant_id, "k": v["kind"], "st": v["semantic_type"], "r": v["data_role"],
         "a": v["aggregation_method"], "b": v["basis"], "ev": json.dumps(v["evidence"]), "rv": v["rules_version"]})


def _apply_to_semantic(table_id: str, column_name: str, v: Dict[str, Any]) -> bool:
    """Update the SUGGESTED type / role / aggregation; a reviewed row is never touched. True if it changed."""
    n = database.execute(
        "UPDATE semantic_column_metadata SET semantic_type = :st, data_role = :r, aggregation_method = :a, updated_at = now() "
        "WHERE table_id = :tb AND column_name = :c AND is_reviewed = FALSE "
        "AND (semantic_type IS DISTINCT FROM :st OR data_role IS DISTINCT FROM :r OR aggregation_method IS DISTINCT FROM :a)",
        {"tb": table_id, "c": column_name, "st": v["semantic_type"], "r": v["data_role"], "a": v["aggregation_method"]})
    return n > 0


def stored_verdicts(table_id: str) -> Dict[str, Dict[str, Any]]:
    """The stored verdict per column (what discovery keeps -- semantic.populate_semantic_defaults)."""
    return {r["column_name"]: r for r in database.fetch_all(
        "SELECT column_name, kind, semantic_type, data_role, aggregation_method, basis FROM column_evidence WHERE table_id = :t",
        {"t": table_id})}


def apply(tenant_id: str, connection_id: Optional[str] = None) -> Dict[str, Any]:
    import semantic
    words, base = word_lists(tenant_id), settings(tenant_id)
    tables = database.fetch_all(
        "SELECT t.* FROM table_metadata t JOIN connection_metadata c ON c.connection_id = t.connection_id "
        "WHERE t.tenant_id = :t AND t.active_flag = TRUE AND c.active_flag = TRUE AND (:c IS NULL OR t.connection_id = :c) "
        "ORDER BY t.table_name", {"t": tenant_id, "c": connection_id})
    connections = {r["connection_id"]: r for r in database.fetch_all(
        "SELECT * FROM connection_metadata WHERE tenant_id = :t", {"t": tenant_id})}
    n_cols = n_changed = 0
    by_kind: Dict[str, int] = defaultdict(int)
    by_basis: Dict[str, int] = defaultdict(int)
    for t in tables:
        changed_here = False
        for c in gather_table(tenant_id, t, connections.get(t["connection_id"], {})):
            v = ce.classify(c, words, {**base, "low_cardinality": c.pop("_low_cardinality")})
            _store(tenant_id, t["table_id"], c["column_name"], v)
            n_cols += 1
            by_kind[v["kind"]] += 1
            by_basis[v["basis"]] += 1
            if _apply_to_semantic(t["table_id"], c["column_name"], v):
                n_changed += 1
                changed_here = True
        if changed_here:
            semantic.refresh_ai_suggestions(t["table_id"])   # the template description follows the new aggregation
    logger.info("evidence roles for %s: %d column(s), %d changed", tenant_id, n_cols, n_changed)
    return {"tables": len(tables), "columns": n_cols, "changed": n_changed, "by_kind": dict(by_kind),
            "by_basis": dict(by_basis)}


# --------------------------------------------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------------------------------------------
def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="Column roles and aggregation from evidence (no model).")
    sub = p.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("apply")
    a.add_argument("--tenant-id", required=True)
    a.add_argument("--connection-id")
    s = sub.add_parser("show")
    s.add_argument("--tenant-id", required=True)
    s.add_argument("--table-id", required=True)
    args = p.parse_args(argv)
    if args.cmd == "apply":
        out = apply(args.tenant_id, args.connection_id)
        print(f"Evidence roles: {out['tables']} table(s), {out['columns']} column(s), {out['changed']} suggestion(s) changed.")
        print("  decided by: " + ", ".join(f"{k} {v}" for k, v in sorted(out["by_basis"].items())))
        print("  kinds: " + ", ".join(f"{k} {v}" for k, v in sorted(out["by_kind"].items())))
        return 0
    for r in database.fetch_all("SELECT column_name, kind, data_role, aggregation_method, basis, evidence FROM column_evidence "
                                "WHERE tenant_id = :t AND table_id = :tb ORDER BY column_name",
                                {"t": args.tenant_id, "tb": args.table_id}):
        ev = r["evidence"] if isinstance(r["evidence"], list) else json.loads(r["evidence"] or "[]")
        print(f"{r['column_name']}: {r['kind']} ({r['data_role']}, {r['aggregation_method']}) -- decided by {r['basis']}")
        for e in ev:
            print(f"    [{e['strength']}] {e['signal']}: {e['detail']}")
    return 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    sys.exit(main())
