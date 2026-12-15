"""
engines/cost_guard.py -- (batch 2 part 2): COST GUARDS for engines where a query costs money or
shared capacity (`Engine.cost_model` = per_query: Snowflake; shared_capacity: Databricks, Fabric). Agreed with the
user: SAMPLE ONLY + a HARD ROW CAP per query + a WARNING before a run that would scan a large table.

  * profiling reads a SAMPLE, never the whole table: every aggregate runs over
        (SELECT * FROM t SAMPLE (n ROWS))        Snowflake
        (SELECT * FROM t TABLESAMPLE (n ROWS))   Databricks
        (SELECT TOP (n) * FROM t)                Fabric / SQL Server
    -> n (BYOD_COST_SAMPLE_ROWS, default 100,000) is the hard cap on rows any profiling query reads;
  * the row count comes from the platform's own estimate (the `tables` query pack), not a full COUNT(*);
  * a table estimated above BYOD_COST_LARGE_ROWS (default 10,000,000) is REFUSED for checks that must read every row
    (business rules, data-quality checks) unless the run says `confirm_large=True` -- one plain sentence says why
    and how. Profiling a large table is allowed: it only ever reads the sample.
Engines with cost_model "none" are untouched.
"""
from __future__ import annotations

import os
from typing import Optional


class CostGuardRefused(ValueError):
    """A run that would scan a large table on a paid / shared platform, not confirmed -- in plain words."""


def sample_rows() -> int:
    return int(os.environ.get("BYOD_COST_SAMPLE_ROWS", "100000"))


def large_rows() -> int:
    return int(os.environ.get("BYOD_COST_LARGE_ROWS", "10000000"))


def guarded(engine_id: Optional[str]) -> bool:
    from engines import registry
    try:
        return registry.get(engine_id).cost_model in ("per_query", "shared_capacity")
    except Exception:  # noqa: BLE001
        return False


def sampled_from(engine_id: str, qualified: str, n: Optional[int] = None) -> str:
    """A FROM item reading at most n rows of the table (an alias included)."""
    n = int(n or sample_rows())
    fam = {"snowflake": "snowflake", "databricks": "databricks"}.get(engine_id, "tsql" if engine_id in ("fabric", "sqlserver") else None)
    if fam == "snowflake":
        return f"(SELECT * FROM {qualified} SAMPLE ({n} ROWS)) AS sampled"
    if fam == "databricks":
        return f"(SELECT * FROM {qualified} TABLESAMPLE ({n} ROWS)) AS sampled"
    if fam == "tsql":
        return f"(SELECT TOP ({n}) * FROM {qualified}) AS sampled"
    return f"(SELECT * FROM {qualified} LIMIT {n}) AS sampled"


def estimated_rows(src, table_name: str) -> Optional[int]:
    """The platform's own row estimate for one table (no scan); None when it does not say."""
    import source
    from engines import packs
    eng = source._engine_of(src)
    if not eng or not eng.dialect.pack or not packs.supports(eng.dialect.pack, "tables"):
        return None
    db = source.open_engine(src)
    try:
        with db.connect() as c:
            res = packs.run(eng.dialect.pack, "tables", c, schemas=[source._scope_schema(src)])
    finally:
        db.dispose()
    for r in res.rows if res.supported else []:
        if str(r["table_name"]).lower() == table_name.lower():
            return int(r["estimated_rows"]) if r["estimated_rows"] is not None else None
    return None


def check_full_scan(src, table_name: str, confirm_large: bool = False, what: str = "This check") -> Optional[int]:
    """Before a check that reads EVERY row: on a guarded engine, refuse a table estimated above the limit unless
    confirmed. Returns the estimate (or None)."""
    if not guarded(src.dialect):
        return None
    est = estimated_rows(src, table_name)
    if est is not None and est > large_rows() and not confirm_large:
        raise CostGuardRefused(
            f"{what} would read all of '{table_name}' (about {est:,} rows) on {src.dialect}, where every query costs "
            f"money or shared capacity -- not run. Run it again with confirmation (confirm_large) if that is intended, "
            f"or check a smaller table / a filtered view.")
    return est
