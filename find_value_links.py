"""
find_value_links.py -- (phase 3c, the user's option B): find relationships by MATCHING VALUES inside
one connection and store each as a PROPOSAL for a person to confirm.

What it does, per active source connection:
  1. Gathers what the workspace already holds -- columns and their types, declared primary / unique keys, the latest
     profile (rows, distinct, empty, text length) and every relationship already known in any state.
  2. Asks the pure rules (`value_links.py`) which column pairs are worth counting (the guards), then runs ONE
     counting statement in the source -- so every table is counted at the same moment -- returning COUNTS ONLY.
     No value leaves the database (like join measurement), so no sample-data consent is needed.
  3. Stores each proposal in `table_relationship_metadata` as relationship_type 'value match', ACTIVE but not
     reviewed -- a SUGGESTION that every reader of relationships uses at once (ranking, facts, the consultant, the
     vocabulary, the table pages), until a person REJECTS it (the user's option A, replacing
     option B "inactive until confirmed" -- after an implementation run the workspace had no relationships to work
     with). Confirming freezes it as reviewed. A rejected proposal is never proposed again; a declared or
     name-suggested relationship is never touched.

Limits, said plainly in the result's notes: a cost-guarded platform is not read; a table above the row limit
(`row_checks_max_rows`) is left out; a database type without counting SQL here is said; the statement stops after
`value_link_timeout_seconds`.

    python find_value_links.py find    --tenant-id T [--connection-id C]
    python find_value_links.py list    --tenant-id T [--connection-id C]
    python find_value_links.py confirm --tenant-id T --relationship-id R --actor you@example.com
    python find_value_links.py reject  --tenant-id T --relationship-id R --actor you@example.com
"""
from __future__ import annotations

import argparse
import hashlib
import logging
import sys
import uuid
from collections import defaultdict
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from sqlalchemy import text

import database
import evidence_roles
import governance
import relationships
import source
import value_links

logger = logging.getLogger("byod.find_value_links")

TYPE = "value match"


def _switch_on_suggestions(tenant_id: str, connection_id: str) -> int:
    """(option A): a value-match suggestion nobody has confirmed or rejected is ACTIVE. Turns on
    any of this connection's that are still off (stored option B). A rejected one (reviewed) stays off."""
    n = database.execute(       # execute: its own committed transaction (fetch_all would roll an UPDATE back)
        f"UPDATE table_relationship_metadata r SET active_flag = TRUE, updated_at = now() FROM table_metadata s "
        f"WHERE s.table_id = r.source_table_id AND s.connection_id = :c AND r.tenant_id = :t "
        f"AND r.relationship_type = '{TYPE}' AND r.active_flag = FALSE AND r.is_reviewed IS NOT TRUE",
        {"t": tenant_id, "c": connection_id})
    return max(n or 0, 0)


def _known(tenant_id: str):
    rows = database.fetch_all(
        "SELECT source_table_id, source_column, target_table_id, target_column, active_flag, relationship_type, "
        "is_reviewed FROM table_relationship_metadata WHERE tenant_id = :t", {"t": tenant_id})
    every = {(r["source_table_id"], r["source_column"], r["target_table_id"], r["target_column"]) for r in rows}
    active = [(r["source_table_id"], r["source_column"], r["target_table_id"], r["target_column"]) for r in rows
              if r["active_flag"]]
    return every, active


def _gather(tenant_id: str, conn_row: Dict[str, Any], src, max_rows: Optional[float]):
    tables = database.fetch_all("SELECT * FROM table_metadata WHERE connection_id = :c AND active_flag = TRUE "
                                "ORDER BY table_name", {"c": conn_row["connection_id"]})
    views = {r["table_name"] for r in database.fetch_all(
        "SELECT DISTINCT table_name FROM source_evidence WHERE tenant_id = :t AND connection_id = :c "
        "AND kind = 'view_definition'", {"t": tenant_id, "c": conn_row["connection_id"]})}
    notes: List[str] = []
    if views & {t["table_name"] for t in tables}:
        notes.append(f"{len(views & {t['table_name'] for t in tables})} view(s) left out: their values come from the "
                     f"tables they read.")
    columns: List[Dict[str, Any]] = []
    for t in tables:
        tid = t["table_id"]
        run = database.fetch_one("SELECT run_id FROM profiling_results WHERE table_id = :t ORDER BY profiled_at DESC "
                                 "LIMIT 1", {"t": tid})
        prof: Dict[str, Dict[str, Any]] = defaultdict(dict)
        if run:
            for r in database.fetch_all("SELECT column_name, attribute_id, attribute_value FROM profiling_results "
                                        "WHERE table_id = :t AND run_id = :r", {"t": tid, "r": run["run_id"]}):
                prof[r["column_name"]][r["attribute_id"]] = r["attribute_value"]
        if not prof:
            notes.append(f"{t['table_name']}: not profiled yet, so not compared.")
            continue
        rows = next((value_links._num(p.get("row_count")) for p in prof.values() if p.get("row_count")), 0.0)
        if max_rows is not None and rows > max_rows:
            notes.append(f"{t['table_name']}: {int(rows):,} rows, above the limit of {int(max_rows):,} "
                         f"(the row_checks_max_rows setting), so not compared.")
            continue
        cols = database.fetch_all("SELECT column_name, data_type, is_primary_key FROM column_metadata WHERE table_id = :t "
                                  "ORDER BY ordinal_position", {"t": tid})
        pk = [c["column_name"] for c in cols if c["is_primary_key"]]
        unique = set()
        for e in database.fetch_all("SELECT content FROM source_evidence WHERE tenant_id = :tn AND connection_id = :c AND "
                                    "table_name = :n AND kind = 'unique_key'",
                                    {"tn": tenant_id, "c": conn_row["connection_id"], "n": t["table_name"]}):
            inner = (e["content"] or "").rsplit("(", 1)[-1].rstrip(") ")
            parts = [x.strip().strip('`"[]') for x in inner.split(",") if x.strip()]
            if len(parts) == 1:
                unique.add(parts[0])
        qualified = source.qualified_table_name(src, t["table_name"])
        for c in cols:
            p = prof.get(c["column_name"], {})
            r, d, n = (value_links._num(p.get(k)) for k in ("row_count", "distinct_count", "null_count"))
            own = len(pk) == 1 and c["column_name"] == pk[0]
            measured = r >= 2 and d >= r and n == 0
            columns.append({
                "i": len(columns), "table_id": tid, "table_name": t["table_name"], "name": c["column_name"],
                "data_type": c["data_type"], "rows": r, "distinct": d, "nulls": n,
                "avg_length": p.get("avg_length"), "own_key": own, "is_view": t["table_name"] in views,
                "declared_key": own or c["column_name"] in unique,
                "is_key": own or c["column_name"] in unique or measured,
                "qualified": qualified, "quoted": source.quote_identifier(c["column_name"], src.dialect)})
    return tables, columns, notes


def _store(tenant_id: str, proposals: List[Dict[str, Any]]) -> int:
    """Insert new proposals, refresh the evidence of ones still proposed; never touches any other row."""
    new = 0
    now = datetime.now(timezone.utc)
    for p in proposals:
        key = relationships._relationship_key(p["source_table_id"], p["source_column"], p["target_table_id"],
                                               p["target_column"])
        existing = database.fetch_one("SELECT relationship_id, relationship_type, active_flag, is_reviewed FROM "
                                      "table_relationship_metadata WHERE relationship_key = :k", {"k": key})
        vals = {"k": key, "t": tenant_id, "st": p["source_table_id"], "sc": p["source_column"],
                "tt": p["target_table_id"], "tc": p["target_column"], "card": p["cardinality"],
                "conf": round(p["distinct_share"], 4), "mr": round(p["row_share"], 4), "desc": p["evidence"],
                "now": now}
        if existing is None:
            vals["id"] = "rel_vm_" + hashlib.sha1(key.encode(), usedforsecurity=False).hexdigest()[:16]
            database.execute(
                "INSERT INTO table_relationship_metadata (relationship_id, relationship_key, tenant_id, source_table_id, "
                "source_column, target_table_id, target_column, relationship_type, cardinality, confidence_score, "
                "match_rate, measured_cardinality, description, active_flag, is_reviewed, created_at, updated_at) "
                f"VALUES (:id, :k, :t, :st, :sc, :tt, :tc, '{TYPE}', :card, :conf, :mr, :card, :desc, TRUE, FALSE, "
                ":now, :now)", vals)
            new += 1
        elif existing["relationship_type"] == TYPE and not existing["is_reviewed"]:
            # still a suggestion (never confirmed or rejected): refresh its evidence -- and switch it ON (a
            # proposal stored inactive option B becomes a working suggestion on the next run)
            database.execute("UPDATE table_relationship_metadata SET cardinality = :card, measured_cardinality = :card, "
                             "confidence_score = :conf, match_rate = :mr, description = :desc, active_flag = TRUE, "
                             "updated_at = :now WHERE relationship_key = :k", vals)
    return new


def find(tenant_id: str, connection_id: str) -> Dict[str, Any]:
    from engines import cost_guard, sql_ops
    conn_row = database.fetch_one("SELECT * FROM connection_metadata WHERE connection_id = :c AND tenant_id = :t",
                                  {"c": connection_id, "t": tenant_id})
    if not conn_row:
        raise ValueError(f"No connection '{connection_id}' in this workspace.")
    src = source.build_source_connection(conn_row)
    out: Dict[str, Any] = {"tables": 0, "columns": 0, "pairs": 0, "new": 0, "proposed": 0, "notes": [],
                           "consistent": False}
    family = sql_ops.family(src.dialect)
    if cost_guard.guarded(src.dialect):
        out["notes"].append("Not compared: a paid platform is never read in full for this.")
        return _finish(tenant_id, connection_id, out)
    settings = evidence_roles.settings(tenant_id)
    suffixes = evidence_roles.word_lists(tenant_id).get("identifier_suffix") or []
    tables, columns, notes = _gather(tenant_id, conn_row, src, settings.get("row_checks_max_rows"))
    out["notes"].extend(notes)
    out["tables"], out["columns"] = len(tables), len(columns)
    # switch ON every suggestion of this connection nobody has confirmed or rejected. meant to do
    # it in _store's refresh, but a pair already known (in any state) is never compared again (value_links: "what is
    # already known wins"), so the proposals had stored inactive never reached _store -- found on the user's
    # machine: "45 proposal(s) waiting", "0 measured", the Relationships page empty.
    out["switched_on"] = _switch_on_suggestions(tenant_id, connection_id)
    every, active = _known(tenant_id)
    pairs = value_links.candidate_pairs(columns, every, settings, suffixes)
    out["pairs"] = len(pairs)
    sql = value_links.counting_sql(family, columns, pairs)
    if pairs and sql is None:
        out["notes"].append("Not compared: matching values is not available yet for this database type.")
    if sql:
        engine = source.open_engine(src)
        try:
            with engine.connect() as conn:
                with conn.begin():
                    for stmt in value_links.timeout_statements(family, settings.get("value_link_timeout_seconds")):
                        conn.execute(text(stmt))
                    counts = [dict(r) for r in conn.execute(text(sql)).mappings().all()]
            out["consistent"] = True        # one statement: every table counted at the same moment
            proposals = value_links.evaluate(columns, pairs, counts, settings, suffixes, known=active)
            out["new"] = _store(tenant_id, proposals)
        except Exception:  # noqa: BLE001 -- never stops the pipeline; said plainly
            logger.warning("value matching failed on %s", connection_id, exc_info=True)
            out["notes"].append("Matching values could not run on this connection (the details are in the server log).")
        finally:
            engine.dispose()
    return _finish(tenant_id, connection_id, out)


def _finish(tenant_id: str, connection_id: str, out: Dict[str, Any]) -> Dict[str, Any]:
    out["proposed"] = len(proposals(tenant_id, connection_id=connection_id))
    if out["new"]:
        import engagement
        engagement.record(tenant_id, "note", f"{out['new']} new relationship(s) proposed from matching values -- "
                                             f"each waits for a person to confirm it.",
                          source_key=f"value_links:{connection_id}:{uuid.uuid4().hex[:8]}", connection_id=connection_id)
    return out


def proposals(tenant_id: str, connection_id: Optional[str] = None, table_id: Optional[str] = None) -> List[Dict[str, Any]]:
    """Open proposals -- suggestions nobody has confirmed or rejected yet (they are ACTIVE), with the tables'
    names."""
    return database.fetch_all(
        f"""
        SELECT r.*, s.table_name AS source_table, g.table_name AS target_table
        FROM table_relationship_metadata r
        JOIN table_metadata s ON s.table_id = r.source_table_id
        JOIN table_metadata g ON g.table_id = r.target_table_id
        WHERE r.tenant_id = :t AND r.relationship_type = '{TYPE}' AND r.is_reviewed = FALSE
          AND (:c IS NULL OR s.connection_id = :c)
          AND (:tb IS NULL OR r.source_table_id = :tb OR r.target_table_id = :tb)
        ORDER BY r.confidence_score DESC, s.table_name, r.source_column
        """, {"t": tenant_id, "c": connection_id, "tb": table_id})


def _proposal(tenant_id: str, relationship_id: str) -> Dict[str, Any]:
    row = database.fetch_one("SELECT relationship_id FROM table_relationship_metadata WHERE relationship_id = :r AND "
                             f"tenant_id = :t AND relationship_type = '{TYPE}'", {"r": relationship_id, "t": tenant_id})
    if not row:
        raise ValueError(f"No value-match relationship '{relationship_id}' in this workspace.")
    return row


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="Relationships found by matching values -- proposals a person confirms.")
    p.add_argument("cmd", choices=["find", "list", "confirm", "reject"])
    p.add_argument("--tenant-id", required=True)
    p.add_argument("--connection-id")
    p.add_argument("--relationship-id")
    p.add_argument("--actor", help="confirm / reject: who decides (recorded)")
    a = p.parse_args(argv)
    try:
        if a.cmd == "find":
            cids = [a.connection_id] if a.connection_id else [
                c["connection_id"] for c in governance.list_active_source_connections(a.tenant_id)]
            for cid in cids:
                r = find(a.tenant_id, cid)
                print(f"{cid}: {r['pairs']} column pair(s) compared, {r['new']} new, {r['proposed']} suggestion(s) in "
                      f"use that nobody has checked" + (f" ({r['switched_on']} switched on now)" if r.get("switched_on")
                                                         else "") + ".")   #  wording
                for n in r["notes"]:
                    print(f"  {n}")
            return 0
        if a.cmd == "list":
            rows = proposals(a.tenant_id, connection_id=a.connection_id)
            if not rows:
                print("No proposals waiting.")
            for r in rows:
                print(f"{r['relationship_id']}: {r['source_table']}.{r['source_column']} -> "
                      f"{r['target_table']}.{r['target_column']} ({r['cardinality']}) -- {r['description']}")
            return 0
        if not a.relationship_id or not a.actor:
            p.error("--relationship-id and --actor are required")
        _proposal(a.tenant_id, a.relationship_id)
        if a.cmd == "confirm":
            relationships.confirm_relationship(a.relationship_id, reviewed_by=a.actor)
            print("Confirmed -- the relationship is now used like any confirmed one.")
        else:
            relationships.reject_relationship(a.relationship_id, reviewed_by=a.actor)
            print("Rejected -- it will not be proposed again.")
        return 0
    except ValueError as exc:
        print(f"NOT DONE: {exc}")
        return 2


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    sys.exit(main())
