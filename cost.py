"""
cost.py -- (step 2): the COST of running pipelines (item 7), with the scope the user accepted:

- On PostgreSQL targets (the only ones step 2 runs layers on) a run's cost is TIME on the customer's own server, not a
  price. Every layer query run and entity match is RECORDED in `layer_run_log` (`record`, called by
  layer_queries.run / entity_matching.run): when, person or schedule (and which schedule run), full or incremental,
  how long, the inputs' size, rows written / quarantined, the table's size on disk after; a failed run too (a refusal
  -- on hold, not approved -- is not a run).
- The MODEL SPEND is summed by purpose and month from the calls already logged (`ai_prompt_log`).
- An ESTIMATE before a full rebuild (`estimate`) from the query's OWN history: the last full runs' time per input row
  x the inputs' current size (PostgreSQL's row estimate); "no estimate yet" without history.
- A SUMMARY (`summary`): per layer and per schedule, the slowest and the largest tables, the model spend.
- PRICED estimates for paid targets (Snowflake credits, Databricks compute, Fabric capacity) wait until layers run on
  those targets -- they cannot be built or tested before.

    python cost.py summary  --tenant-id T [--month 2026-10]
    python cost.py estimate --tenant-id T --query-id Q
"""
from __future__ import annotations

import argparse
import editions
import sys
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from sqlalchemy import text

import database

NOTE = ("On PostgreSQL targets a run's cost is time on your own server. Priced estimates for paid targets (Snowflake, "
        "Databricks, Fabric) come when layers run there.")


def record(tenant_id: str, *, kind: str, table_label: str, layer_name: Optional[str], trigger: str,
           sched_run_id: Optional[str], status: str, duration_ms: int, query_id: Optional[str] = None,
           entity_id: Optional[str] = None, mode: Optional[str] = None, rows_in: Optional[int] = None,
           rows_written: Optional[int] = None, rows_quarantined: Optional[int] = None, size_bytes: Optional[int] = None,
           error: Optional[str] = None) -> None:
    """One row per run. Never raises -- a logging problem must not fail a run that already happened."""
    if not editions.enabled("transformations"):   # full-version (transformations)
        return None
    pass  # (full-version code removed in the open edition)


def relation_rows(conn, relation: str) -> int:
    """PostgreSQL's row estimate for a table (a COUNT only when it has never been analysed)."""
    n = conn.execute(text("SELECT reltuples FROM pg_class WHERE oid = to_regclass(:r)"), {"r": relation}).scalar()
    if n is None:
        return 0
    if n < 0:
        return int(conn.execute(text(f"SELECT COUNT(*) FROM {relation}")).scalar() or 0)
    return int(n)


def relation_bytes(conn, relation: str) -> int:
    return int(conn.execute(text("SELECT COALESCE(pg_total_relation_size(to_regclass(:r)), 0)"),
                            {"r": relation}).scalar() or 0)


def _quoted(rel: str) -> str:
    return ".".join('"' + p.replace('"', '""') + '"' for p in rel.split("."))


def input_rows(tenant_id: str, query_id: str) -> int:
    """The approved version's inputs, their rows now (estimates)."""
    import json
    if not editions.enabled("transformations"):   # the check survives the open release
        return 0   # no data layers in the open edition -- nothing to cost
    pass  # (full-version code removed in the open edition)
    return 0   # not reached in the full version


def runs(tenant_id: str, query_id: Optional[str] = None, entity_id: Optional[str] = None,
         limit: int = 50) -> List[Dict[str, Any]]:
    """The newest runs first."""
    if not editions.enabled("transformations"):   # full-version (transformations)
        return []
    pass  # (full-version code removed in the open edition)


def estimate(tenant_id: str, query_id: str) -> Dict[str, Any]:
    """How long a FULL rebuild should take -- from this query's own last full runs."""
    if not editions.enabled("transformations"):   # full-version (transformations)
        return {"seconds": None, "based_on": 0, "text": "no estimate -- data layers are part of the full version"}
    pass  # (full-version code removed in the open edition)


def _month(month: Optional[str]):
    now = datetime.now(timezone.utc)
    y, m = (int(x) for x in (month or now.strftime("%Y-%m")).split("-"))
    start = datetime(y, m, 1, tzinfo=timezone.utc)
    end = datetime(y + (m == 12), m % 12 + 1, 1, tzinfo=timezone.utc)
    return start, end


# the layer-run part of the summary (layer_run_log / sched_run are full-version tables)
pass  # (full-version code removed in the open edition)


def summary(tenant_id: str, month: Optional[str] = None) -> Dict[str, Any]:
    """This month: per layer, per schedule, the slowest and largest tables, the model spend."""
    start, end = _month(month)
    p = {"t": tenant_id, "a": start, "b": end}
    span = "tenant_id = :t AND started_at >= :a AND started_at < :b"
    by_layer, by_schedule, slowest, largest = [], [], [], []   # no layer runs in the open edition
    pass  # (full-version code removed in the open edition)
    spend = [{"purpose": r["purpose"], "calls": r["calls"], "tokens": int(r["tokens"] or 0),
              "cost_usd": float(r["cost_usd"] or 0)} for r in database.fetch_all(
        "SELECT purpose, count(*) AS calls, sum(tokens) AS tokens, sum(cost_usd) AS cost_usd FROM ai_prompt_log WHERE "
        "tenant_id = :t AND created_at >= :a AND created_at < :b GROUP BY 1 ORDER BY 4 DESC NULLS LAST, 1", p)]
    by_pm = [{"purpose": r["purpose"], "model": r["model"], "calls": r["calls"], "cost_usd": float(r["cost_usd"] or 0),
              "unknown_cost_calls": r["unknown"]} for r in database.fetch_all(
        "SELECT purpose, model, count(*) AS calls, sum(cost_usd) AS cost_usd, count(*) FILTER (WHERE cost_usd IS NULL) "
        "AS unknown FROM ai_prompt_log WHERE tenant_id = :t AND created_at >= :a AND created_at < :b GROUP BY 1, 2 "
        "ORDER BY 1, 2", p)]                             # judge a model choice by its results
    return {"month": start.strftime("%Y-%m"), "by_layer": by_layer, "by_purpose_model": by_pm, "by_schedule": by_schedule, "slowest": slowest,
            "largest": largest, "model_spend": spend, "model_total_usd": round(sum(s["cost_usd"] for s in spend), 6),
            "note": NOTE}


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(description="The cost of running pipelines (DECISIONS.md #388).")
    p.add_argument("cmd", choices=["summary", "estimate"])
    p.add_argument("--tenant-id", required=True)
    p.add_argument("--query-id")
    p.add_argument("--month")
    a = p.parse_args(argv)
    try:
        if a.cmd == "estimate":
            e = estimate(a.tenant_id, a.query_id or "")
            print(f"{e['text']} (based on {e['based_on']} run(s))")
            return 0
        s = summary(a.tenant_id, a.month)
        print(f"{s['month']}: {s['note']}")
        for r in s["by_layer"]:
            print(f"  layer {r['layer']}: {r['runs']} run(s), {r['seconds']} s, {r['rows_written']:,} rows written"
                  + (f", {r['failed']} failed" if r["failed"] else ""))
        for r in s["slowest"]:
            print(f"  slowest: {r['table']} -- {r['avg_seconds']} s on average ({r['runs']} run(s))")
        for r in s["largest"]:
            print(f"  largest: {r['table']} -- {r['bytes']:,} bytes")
        for r in s["model_spend"]:
            print(f"  model: {r['purpose']} -- {r['calls']} call(s), ${r['cost_usd']:.4f}")
        return 0
    except (ValueError, KeyError) as exc:
        print(f"NOT DONE: {exc}")
        return 2


if __name__ == "__main__":
    sys.exit(main())
