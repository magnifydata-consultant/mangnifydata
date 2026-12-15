"""
join_measurement.py -- (step 2, chunk 1): SAFE-JOIN MEASUREMENT, as designed.

A join is SAFE when (a) it is CONFIRMED -- by the database (an enforced foreign key the data fully honours) or by a
person -- (b) its CARDINALITY is known, and (c) its MATCH RATE is measured. Before nothing measured (b) or (c):
every candidate was simply assumed "N:1".

For every active join candidate on a connection this runs deterministic SQL -- no model -- on the source:
  - the child side (the table holding the reference): rows, non-null keys, distinct keys;
  - the parent side: non-null keys, distinct keys;
  - the child rows whose key finds a parent (EXISTS).
Counts only: no value leaves the database, so no sample-data consent is involved.

From these: the match rate (matched / non-null child keys), the null rate, the cardinality SEEN in the data (a parent
key that is not unique -> "N:N": joining could multiply rows), whether the database ENFORCES the key (Snowflake /
Databricks / Fabric declare keys without enforcing them) -- and the EVIDENCE TIER that decides who must look
(item 3):
  - database  -- an enforced foreign key, every child row matched, a unique parent key: listed, no question;
  - proposed  -- ~100% matched (>= PROPOSED_MIN) and a clear cardinality: confirmed in bulk at the sign-off;
  - question  -- anything else (rows that would be lost, a parent key that is not unique, a person's cardinality the
                 data contradicts, a confirmed join whose match rate FELL): a real question, high impact;
  - cross_connection -- the two tables on different connections: always a person; measured only after landing.

Re-measured on every run; a CONFIRMED join whose match rate falls by a point or more is FLAGGED (match_flag) and
journalled as a problem -- like a stale fact. Every measurement is kept (relationship_measurement). A person's
cardinality is never overwritten: an unreviewed candidate takes the measured one, a reviewed one keeps its own and a
disagreement becomes a question. On a paid platform each table read passes the cost guard.

Usage:
    python join_measurement.py --tenant-id T [--connection-id C] [--admin E] [--confirm-large]
(no connection = every active source connection; no admin = the pipeline's run)
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

import connections
import database
import engagement
import governance
import source

logger = logging.getLogger("byod.join_measurement")

PROPOSED_MIN = 0.995          # "~100%": a few orphans in a million rows still proposes the join with evidence
FALL_MIN = 0.01               # a confirmed join losing a point or more of its match rate is flagged
TIER_DATABASE, TIER_PROPOSED, TIER_QUESTION, TIER_CROSS = "database", "proposed", "question", "cross_connection"
TIER_LABELS = {TIER_DATABASE: "Confirmed by the database", TIER_PROPOSED: "Proposed with evidence",
               TIER_QUESTION: "A question", TIER_CROSS: "Across connections -- a person confirms"}
_NOT_ENFORCING = ("snowflake", "databricks", "fabric")


def _pct(x: Optional[float]) -> str:
    return "--" if x is None else f"{x * 100:.0f}%"


def _enforces(dialect: str) -> bool:
    from engines import registry
    try:
        e = registry.get(dialect)
        return e.id not in _NOT_ENFORCING and e.family not in _NOT_ENFORCING
    except Exception:  # noqa: BLE001
        return True


def _candidates(tenant_id: str, connection_id: str) -> List[Dict[str, Any]]:
    """Active candidates whose CHILD table is on this connection (the parent may be elsewhere)."""
    return database.fetch_all(
        "SELECT r.*, s.table_name AS child_table, s.connection_id AS child_connection, t.table_name AS parent_table, "
        "t.connection_id AS parent_connection FROM table_relationship_metadata r "
        "JOIN table_metadata s ON s.table_id = r.source_table_id JOIN table_metadata t ON t.table_id = r.target_table_id "
        "WHERE r.tenant_id = :t AND s.connection_id = :c AND r.active_flag = TRUE ORDER BY s.table_name, r.source_column",
        {"t": tenant_id, "c": connection_id})


def _one(conn, sql: str) -> Dict[str, Any]:
    cols, rows = source._rows(conn, sql)
    return dict(zip([str(c).lower() for c in cols], rows[0])) if rows else {}


def _pairs(rel: Dict[str, Any]) -> List[List[str]]:
    """Every (child column, parent column) pair of the relationship -- more than one for a multi-column key."""
    raw = rel.get("column_pairs")
    if isinstance(raw, str):
        raw = json.loads(raw)
    return [list(p) for p in raw] if raw and len(raw) > 1 else [[rel["source_column"], rel["target_column"]]]


def _measure(conn, src, rel: Dict[str, Any]) -> Dict[str, Any]:
    q = lambda n: source.quote_identifier(n, src.dialect)  # noqa: E731
    child = source.qualified_table_name(src, rel["child_table"])
    parent = source.qualified_table_name(src, rel["parent_table"])
    pairs = _pairs(rel)
    if len(pairs) > 1:
        return _measure_tuple(conn, child, parent, [(q(a), q(b)) for a, b in pairs])
    cc, pc = q(rel["source_column"]), q(rel["target_column"])
    c = _one(conn, f"SELECT COUNT(*) AS n, COUNT({cc}) AS nn, COUNT(DISTINCT {cc}) AS d FROM {child}")
    p = _one(conn, f"SELECT COUNT(*) AS n, COUNT({pc}) AS nn, COUNT(DISTINCT {pc}) AS d FROM {parent}")
    m = _one(conn, f"SELECT COUNT(*) AS m FROM {child} c WHERE c.{cc} IS NOT NULL AND EXISTS "
                   f"(SELECT 1 FROM {parent} p WHERE p.{pc} = c.{cc})")
    n, nn, d = int(c.get("n") or 0), int(c.get("nn") or 0), int(c.get("d") or 0)
    pn, pnn, pd_ = int(p.get("n") or 0), int(p.get("nn") or 0), int(p.get("d") or 0)
    matched = int(m.get("m") or 0)
    parent_unique, child_unique = pd_ == pnn, d == nn
    card = ("1:1" if child_unique else "N:1") if parent_unique else "N:N"
    return {"child_rows": n, "child_non_null": nn, "child_distinct": d, "matched_rows": matched, "parent_rows": pn,
            "parent_distinct": pd_, "match_rate": (matched / nn) if nn else None,
            "null_rate": ((n - nn) / n) if n else None, "cardinality": card, "parent_unique": parent_unique}


def _measure_tuple(conn, child: str, parent: str, pairs: List[Tuple[str, str]]) -> Dict[str, Any]:
    """(.13): a multi-column key measured on ALL its columns together -- a row
    counts as having a value only when every key column has one; distinct and unique on the column tuple; a match
    needs every pair equal. Portable SQL (DISTINCT in a subquery, no tuple syntax)."""
    cc = ", ".join(c for c, _ in pairs)
    pc = ", ".join(p for _, p in pairs)
    c_all = " AND ".join(f"{c} IS NOT NULL" for c, _ in pairs)
    p_all = " AND ".join(f"{p} IS NOT NULL" for _, p in pairs)
    c = _one(conn, f"SELECT COUNT(*) AS n FROM {child}")
    cnn = _one(conn, f"SELECT COUNT(*) AS nn FROM {child} WHERE {c_all}")
    cd = _one(conn, f"SELECT COUNT(*) AS d FROM (SELECT DISTINCT {cc} FROM {child} WHERE {c_all}) x")
    p = _one(conn, f"SELECT COUNT(*) AS n FROM {parent}")
    pnn = _one(conn, f"SELECT COUNT(*) AS nn FROM {parent} WHERE {p_all}")
    pd_ = _one(conn, f"SELECT COUNT(*) AS d FROM (SELECT DISTINCT {pc} FROM {parent} WHERE {p_all}) x")
    on = " AND ".join(f"pp.{p_} = cc.{c_}" for c_, p_ in pairs)
    c_all_cc = " AND ".join(f"cc.{c_} IS NOT NULL" for c_, _ in pairs)
    m = _one(conn, f"SELECT COUNT(*) AS m FROM {child} cc WHERE {c_all_cc} AND EXISTS (SELECT 1 FROM {parent} pp "
                   f"WHERE {on})")
    n, nn, d = int(c.get("n") or 0), int(cnn.get("nn") or 0), int(cd.get("d") or 0)
    pn, pnn_, pd = int(p.get("n") or 0), int(pnn.get("nn") or 0), int(pd_.get("d") or 0)
    matched = int(m.get("m") or 0)
    parent_unique, child_unique = pd == pnn_, d == nn
    card = ("1:1" if child_unique else "N:1") if parent_unique else "N:N"
    return {"child_rows": n, "child_non_null": nn, "child_distinct": d, "matched_rows": matched, "parent_rows": pn,
            "parent_distinct": pd, "match_rate": (matched / nn) if nn else None,
            "null_rate": ((n - nn) / n) if n else None, "cardinality": card, "parent_unique": parent_unique,
            "columns": len(pairs)}


def _tier(rel: Dict[str, Any], m: Dict[str, Any], enforced: bool, prev_rate: Optional[float]):
    """(tier, reason, flag) for one measured candidate -- the order matters: the strongest reason to ask first."""
    pairs = _pairs(rel)
    name = (f"{rel['child_table']}.{rel['source_column']} -> {rel['parent_table']}.{rel['target_column']}"
            if len(pairs) == 1 else
            f"{rel['child_table']} ({', '.join(a for a, _ in pairs)}) -> {rel['parent_table']} "
            f"({', '.join(b for _, b in pairs)})")
    confirmed_before = (rel.get("is_reviewed") and rel.get("active_flag")) or rel.get("join_tier") == TIER_DATABASE
    rate = m["match_rate"]
    if confirmed_before and prev_rate is not None and rate is not None and prev_rate - rate >= FALL_MIN:
        return (TIER_QUESTION, f"{name}: the match rate fell from {_pct(prev_rate)} to {_pct(rate)} -- rows that "
                               f"used to find a match no longer do (a change at the source?).", "match_rate_fell")
    if not m["parent_unique"]:
        return (TIER_QUESTION, f"{name}: the key in {rel['parent_table']} is not unique, so a row can find more than "
                               f"one row there -- joining would multiply rows (counts and sums would be inflated).", None)
    if rate is None:
        return TIER_QUESTION, f"{name}: no row of {rel['child_table']} has a value in {rel['source_column']}.", None
    if rate < PROPOSED_MIN:
        nulls = f" ({_pct(m['null_rate'])} of rows have no value at all)" if m["null_rate"] else ""
        return (TIER_QUESTION, f"{name}: only {m['matched_rows']:,} of {m['child_non_null']:,} rows ({_pct(rate)}) "
                               f"find a match in {rel['parent_table']} -- an inner join would lose the rest{nulls}.", None)
    person = rel.get("cardinality") if rel.get("is_reviewed") else None
    if person and person != m["cardinality"]:
        return (TIER_QUESTION, f"{name}: a person set {person}, the data shows {m['cardinality']} -- which is right?",
                None)
    if enforced and rate == 1.0:
        return TIER_DATABASE, f"{name}: an enforced foreign key, every row matched ({m['cardinality']}).", None
    return (TIER_PROPOSED, f"{name}: {_pct(rate)} matched, {m['cardinality']}"
                           + (" -- declared but not enforced" if rel.get("relationship_type") == "foreign key" else "")
                           + ".", None)


def _actor(actor: Optional[str]) -> str:
    if actor is None:
        return "pipeline"
    return connections.require_admin(actor)["email"]


def measure_connection(tenant_id: str, connection_id: str, actor: Optional[str] = None,
                       confirm_large: bool = False) -> Dict[str, Any]:
    """Measure every active join candidate whose child table is on this connection. ADMIN ONLY when run by a person
    (actor None = the pipeline). Returns {measured, flagged, refused: [reasons], failed: [reasons], results: [...]}."""
    run_by = _actor(actor)
    from engines import cost_guard
    conn_row = database.fetch_one("SELECT * FROM connection_metadata WHERE connection_id = :c AND tenant_id = :t",
                                  {"c": connection_id, "t": tenant_id})
    if not conn_row:
        raise ValueError(f"No connection '{connection_id}' in this workspace.")
    src = source.build_source_connection(conn_row)
    enforced_here = _enforces(src.dialect)
    out: Dict[str, Any] = {"measured": 0, "flagged": 0, "refused": [], "failed": [], "results": []}
    now = datetime.now(timezone.utc)
    cands = _candidates(tenant_id, connection_id)
    engine = None
    # (phase 3b): every join of this run measured in ONE read-only snapshot where the engine offers
    # it (and the connection has not switched it off), so a child and its parent are counted at the same moment.
    import profiling
    shared = snap_engine = snap_trans = None
    out["consistent"], out["consistency_note"] = False, None
    if any(r["parent_connection"] == r["child_connection"] for r in cands):
        shared, snap_engine, snap_trans, consistency = profiling._open_snapshot(conn_row, src)
        out["consistent"], out["consistency_note"] = consistency["consistent"], consistency["note"]
    try:
        for rel in cands:
            if rel["parent_connection"] != rel["child_connection"]:
                reason = (f"{rel['child_table']}.{rel['source_column']} -> {rel['parent_table']}.{rel['target_column']}"
                          f": the parent table is on another connection -- a person confirms it; it is measured on "
                          f"hashed keys once both are landed (step 2).")
                _store(tenant_id, rel, None, None, TIER_CROSS, reason, None, now, run_by)
                out["results"].append({"relationship_id": rel["relationship_id"], "tier": TIER_CROSS})
                continue
            try:
                if cost_guard.guarded(src.dialect):
                    for t in (rel["child_table"], rel["parent_table"]):
                        cost_guard.check_full_scan(src, t, confirm_large, what=f"Measuring the join from "
                                                                              f"'{rel['child_table']}'")
                if shared is not None:
                    with shared.begin_nested():     # a failed measurement costs only itself inside the snapshot
                        m = _measure(shared, src, rel)
                else:
                    if engine is None:
                        engine = source.open_engine(src)
                    with engine.connect() as conn:
                        m = _measure(conn, src, rel)
            except cost_guard.CostGuardRefused as exc:
                out["refused"].append(str(exc))
                continue
            except Exception as exc:  # noqa: BLE001 -- one candidate failing never stops the others
                logger.warning("join %s could not be measured", rel["relationship_id"], exc_info=True)
                out["failed"].append(f"{rel['child_table']}.{rel['source_column']}: could not be measured "
                                     f"({type(exc).__name__}) -- the details are in the server log.")
                continue
            enforced = enforced_here and rel.get("relationship_type") == "foreign key"
            tier, reason, flag = _tier(rel, m, enforced, rel.get("match_rate"))
            _store(tenant_id, rel, m, enforced, tier, reason, flag, now, run_by)
            out["measured"] += 1
            if flag:
                out["flagged"] += 1
                engagement.record(tenant_id, "problem", reason, source_key=f"join:{rel['relationship_id']}:fell:"
                                  f"{uuid.uuid4().hex[:8]}", connection_id=connection_id, actor=run_by,
                                  details={"relationship_id": rel["relationship_id"], "was": rel.get("match_rate"),
                                           "now": m["match_rate"]})
            out["results"].append({"relationship_id": rel["relationship_id"], "tier": tier, "reason": reason,
                                   "child": f"{rel['child_table']}.{rel['source_column']}",
                                   "parent": f"{rel['parent_table']}.{rel['target_column']}",
                                   "match_rate": m["match_rate"], "cardinality": m["cardinality"]})
    finally:
        if engine is not None:
            engine.dispose()
        profiling._close_snapshot(shared, snap_engine, snap_trans)
    if cands:
        tiers = {}
        for r in out["results"]:
            tiers[r["tier"]] = tiers.get(r["tier"], 0) + 1
        engagement.record(tenant_id, "note", f"Joins measured on '{conn_row['connection_name']}': {out['measured']} "
                          + "(" + ", ".join(f"{n} {TIER_LABELS[t].lower()}" for t, n in sorted(tiers.items())) + ")"
                          + (f"; {len(out['refused'])} not read (cost)" if out["refused"] else "")
                          + (f"; {len(out['failed'])} failed" if out["failed"] else ""),
                          source_key=f"joins_measured:{connection_id}:{uuid.uuid4().hex[:8]}",
                          connection_id=connection_id, actor=run_by)
    return out


def _store(tenant_id, rel, m, enforced, tier, reason, flag, now, run_by) -> None:
    m = m or {}
    take_measured = m.get("cardinality") and not rel.get("is_reviewed")   # a person's cardinality is never overwritten
    database.execute(
        "UPDATE table_relationship_metadata SET match_rate = :mr, null_rate = :nr, measured_cardinality = :mc, "
        "enforced = :en, join_tier = :tier, join_tier_reason = :why, match_flag = :flag, measured_at = :at"
        + (", cardinality = :mc" if take_measured else "") + " WHERE relationship_id = :r",
        {"mr": m.get("match_rate"), "nr": m.get("null_rate"), "mc": m.get("cardinality"), "en": enforced, "tier": tier,
         "why": reason, "flag": flag, "at": now, "r": rel["relationship_id"]})
    database.execute(
        "INSERT INTO relationship_measurement (tenant_id, relationship_id, measured_at, child_rows, child_non_null, "
        "child_distinct, matched_rows, parent_rows, parent_distinct, match_rate, null_rate, cardinality, enforced, "
        "join_tier, reason, run_by) VALUES (:t, :r, :at, :cr, :cn, :cd, :mr_, :pr, :pd, :mr, :nr, :mc, :en, :tier, "
        ":why, :by)",
        {"t": tenant_id, "r": rel["relationship_id"], "at": now, "cr": m.get("child_rows"), "cn": m.get("child_non_null"),
         "cd": m.get("child_distinct"), "mr_": m.get("matched_rows"), "pr": m.get("parent_rows"),
         "pd": m.get("parent_distinct"), "mr": m.get("match_rate"), "nr": m.get("null_rate"),
         "mc": m.get("cardinality"), "en": enforced, "tier": tier, "why": reason, "by": run_by})


def safe_joins(tenant_id: str, connection_id: Optional[str] = None) -> List[Dict[str, Any]]:
    """SAFE joins: confirmed (by the database, or by a person), cardinality known, match measured and no
    question open (no fall, no contradiction, no lost rows)."""
    return database.fetch_all(
        "SELECT r.relationship_id, s.table_name AS child_table, r.source_column AS child_column, "
        "t.table_name AS parent_table, r.target_column AS parent_column, r.measured_cardinality AS cardinality, "
        "r.match_rate, r.join_tier FROM table_relationship_metadata r "
        "JOIN table_metadata s ON s.table_id = r.source_table_id JOIN table_metadata t ON t.table_id = r.target_table_id "
        "WHERE r.tenant_id = :t AND r.active_flag = TRUE AND r.match_flag IS NULL AND r.measured_cardinality IS NOT NULL "
        "AND (r.join_tier = :db OR (r.is_reviewed = TRUE AND r.join_tier = :pr)) "
        + ("AND s.connection_id = :c " if connection_id else "") + "ORDER BY 2, 3",
        {"t": tenant_id, "db": TIER_DATABASE, "pr": TIER_PROPOSED, "c": connection_id})


def confirm_proposed(tenant_id: str, relationship_ids: List[str], actor: str) -> Dict[str, Any]:
    """ADMIN ONLY (the sign-off's bulk confirm -- item 3): confirm the given joins that were measured as
    PROPOSED WITH EVIDENCE and are not reviewed yet. Anything else (a question, another workspace's, unknown) is
    skipped with the reason -- questions are answered one by one."""
    admin = connections.require_admin(actor)
    import relationships
    done, skipped = [], []
    for rid in relationship_ids:
        r = database.fetch_one("SELECT * FROM table_relationship_metadata WHERE relationship_id = :r AND tenant_id = :t",
                               {"r": rid, "t": tenant_id})
        if not r:
            skipped.append(f"{rid}: not a join of this workspace")
        elif r["join_tier"] != TIER_PROPOSED or r["match_flag"]:
            skipped.append(f"{rid}: not 'proposed with evidence' -- answered one by one")
        elif r["is_reviewed"]:
            skipped.append(f"{rid}: already reviewed")
        else:
            relationships.confirm_relationship(rid, reviewed_by=admin["email"])
            done.append(rid)
    if done:
        engagement.record(tenant_id, "decision", f"{len(done)} join(s) proposed with evidence confirmed in bulk by "
                                                 f"{admin['email']}.",
                          source_key=f"joins_confirmed:{uuid.uuid4().hex[:8]}", actor=admin["email"],
                          details={"relationship_ids": done})
    return {"confirmed": len(done), "skipped": skipped}


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(description="Measure every join candidate (DECISIONS.md #363): match rate, "
                                            "cardinality, nulls, enforced -- and who must look.")
    p.add_argument("--tenant-id", required=True)
    p.add_argument("--connection-id", help="omit = every active source connection")
    p.add_argument("--admin", help="the administrator running it (omit = the pipeline)")
    p.add_argument("--confirm-large", action="store_true",
                   help="on a paid platform, also read tables estimated above BYOD_COST_LARGE_ROWS")
    a = p.parse_args(argv)
    try:
        ids = [a.connection_id] if a.connection_id else [
            c["connection_id"] for c in governance.list_active_source_connections(a.tenant_id)]
        for cid in ids:
            r = measure_connection(a.tenant_id, cid, a.admin, confirm_large=a.confirm_large)
            print(f"{cid}: {r['measured']} measured" + (f", {r['flagged']} flagged" if r["flagged"] else ""))
            for x in r["results"]:
                if x["tier"] == TIER_CROSS:
                    print(f"  {TIER_LABELS[x['tier']]}: {x['relationship_id']}")
                    continue
                print(f"  {x['child']} -> {x['parent']}: {_pct(x['match_rate'])} matched, {x['cardinality']} -- "
                      f"{TIER_LABELS[x['tier']]}" + (f": {x['reason']}" if x["tier"] == TIER_QUESTION else ""))
            for why in r["refused"] + r["failed"]:
                print(f"  NOT MEASURED: {why}")
        return 0
    except (ValueError, connections.NotAdminError) as exc:
        print(f"NOT DONE: {exc}")
        return 2


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    sys.exit(main())
