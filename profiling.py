"""
profiling.py
==============

Data quality profiling: actually samples source data and computes real
metrics (null counts, distinct counts, min/max/mean, string lengths) per
column, writing results to `profiling_results`.

This is the first module in this project that looks at REAL DATA VALUES,
not just schema metadata or column names. Everything before this
(semantic.py, relationships.py) worked from structure only; profiling
crosses that line deliberately, which is why it runs as a separate,
explicit step rather than being wired into metadata_populate.py
automatically (it's heavier and touches actual row data in the source).

Design
-------
- Reads active `profiling_attributes` to know which metrics to compute
  (the same 10 metrics seeded by schema.sql, but the table is extensible).
- Fetches sample data via `source.fetch_sample_rows()` for small tables
  or direct SQL aggregation for larger ones.
- Writes one `profiling_results` row per (table, column, metric) per run.
- Append-only: every profiling run produces a full set of new rows, never
  overwrites previous runs, so quality trends over time are preserved.

Usage
------
    python profiling.py --connection-id <connection>
    python profiling.py --connection-id <connection> --table customer

    # or programmatically:
    from profiling import profile_connection
    run_id = profile_connection("<connection_id>")
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence

import pandas as pd
from sqlalchemy import create_engine, text

import database
import governance
import metadata
import source

logger = logging.getLogger("byod.profiling")

# distinct-value capture for low-cardinality
# columns (Layer 4's locked design needs real WHERE-clause values, not
# just a count -- own words: "distinct values for
# low-cardinality filter columns, so the LLM isn't guessing at WHERE
# clause contents"). Deliberately gated -- unlike every OTHER metric
# this module has ever computed (null/row/distinct COUNT, min/max/mean/
# median/stddev, string lengths), which have never been gated at all,
# including min_value/max_value despite those already being real
# literal values. distinct_values is materially more sensitive than a
# single boundary scalar -- for a genuinely low-cardinality column it's
# close to a full enumeration of the column's value space, not one
# aggregate number.
#
# Gated by governance.sample_data_allowed() -- a tenant-level consent
# flag genuinely separate from llm_mode (corrects own
# original mistake here: this function makes NO LLM call whatsoever,
# yet originally checked llm_call_allowed(requires_samples=True), a
# gate whose own docstring says it's specifically for cloud LLM calls).
# The per-column half of the two-gate pattern established still
# applies at USE time, not here -- Layer 4 gets that for free, since it
# only ever touches columns Layer 3 already selected (already
# ai_eligible=TRUE, meaning already nl2sql-approved).
# NOT retroactively applied to min/max/etc -- a real, named, pre-existing
# gap, left alone here rather than silently expanded in scope.
#
# this constant is now the FINAL fallback in a real
# column -> table -> connection -> tenant cascade
# (metadata.get_effective_low_cardinality_threshold()), not the only
# possible value anymore -- a tenant/connection/table/column can each
# override it, capped at metadata.MAX_LOW_CARDINALITY_THRESHOLD (50) no
# matter which tier sets it. This constant itself stays 20 -- it's the
# value used when nobody has overridden anything, same role
# config.LOCAL_TARGET_FILE_FORMAT plays for get_effective_storage_format().
LOW_CARDINALITY_THRESHOLD = 20


# ---------------------------------------------------------------------------
# Load active profiling metrics
# ---------------------------------------------------------------------------
def get_active_attributes() -> List[Dict[str, Any]]:
    return database.fetch_all(
        "SELECT * FROM profiling_attributes WHERE is_active = TRUE ORDER BY attribute_id"
    )


# ---------------------------------------------------------------------------
# Core profiling logic
# ---------------------------------------------------------------------------
def _fetch_full_table(src: source.SourceConnection, table_name: str) -> pd.DataFrame:
    """Fetch entire table into a DataFrame for profiling. For large tables
    this should eventually be replaced with SQL-level aggregation, but for
    local/dev-scale data this is simpler and covers all metric types
    uniformly."""
    engine = source.open_engine(src)
    schema = src.default_schema or "public"
    qualified = f'"{schema}"."{table_name}"' if schema else f'"{table_name}"'
    try:
        return pd.read_sql(text(f"SELECT * FROM {qualified}"), engine)
    finally:
        engine.dispose()


def _profile_column(series: pd.Series, col_name: str, attributes: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Compute every active profiling metric for a single column (pd.Series)."""
    results = []
    for attr in attributes:
        aid = attr["attribute_id"]
        atype = attr.get("attribute_type", "numeric")
        value = None

        try:
            if aid == "null_count":
                value = str(int(series.isna().sum()))
            elif aid == "row_count":
                value = str(len(series))
            elif aid == "distinct_count":
                value = str(int(series.nunique()))
            elif aid == "mean_value":
                if pd.api.types.is_numeric_dtype(series):
                    val = series.mean()
                    value = str(round(float(val), 4)) if pd.notna(val) else None
            elif aid == "median_value":
                if pd.api.types.is_numeric_dtype(series):
                    val = series.median()
                    value = str(round(float(val), 4)) if pd.notna(val) else None
            elif aid == "min_value":
                if pd.api.types.is_numeric_dtype(series):
                    val = series.min()
                    value = str(val) if pd.notna(val) else None
            elif aid == "max_value":
                if pd.api.types.is_numeric_dtype(series):
                    val = series.max()
                    value = str(val) if pd.notna(val) else None
            elif aid == "stddev_value":
                if pd.api.types.is_numeric_dtype(series):
                    val = series.std()
                    value = str(round(float(val), 4)) if pd.notna(val) else None
            elif aid == "min_length":
                if not pd.api.types.is_numeric_dtype(series):
                    lengths = series.dropna().astype(str).str.len()
                    value = str(int(lengths.min())) if len(lengths) > 0 else None
            elif aid == "max_length":
                if not pd.api.types.is_numeric_dtype(series):
                    lengths = series.dropna().astype(str).str.len()
                    value = str(int(lengths.max())) if len(lengths) > 0 else None
            elif aid == "avg_length":
                if not pd.api.types.is_numeric_dtype(series):
                    lengths = series.dropna().astype(str).str.len()
                    value = str(round(float(lengths.mean()), 2)) if len(lengths) > 0 else None
        except Exception:
            logger.debug("Metric '%s' failed on column '%s', skipping", aid, col_name, exc_info=True)
            continue

        if value is not None:
            results.append({"attribute_id": aid, "attribute_value": value})

    return results


def profile_table(
    connection: Dict[str, Any],
    table_row: Dict[str, Any],
    src: source.SourceConnection,
    run_id: str,
    attributes: Sequence[Dict[str, Any]],
    shared_conn=None,
    consistency: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Profile every column in a single table and write results to
    profiling_results.

    REWRITTEN to push aggregate computation down to SQL against
    the live source connection directly -- same fix, same reasoning as
    profile_table_id() below, applied here because this is what
    profile_connection() actually calls for a SOURCE connection, and
    profile_connection() is what the /profiling page's "Run profiling"
    button uses. Found only by testing this specific code path directly
    (a hand-built test scenario exposed it) -- the fix for
    profile_table_id() alone would NOT have protected a person manually
    profiling a live source table through the UI; this was a second,
    separate unbounded-read site doing the exact same full-materialization
    _fetch_full_table() ever did, its own docstring admitting as much
    ("should eventually be replaced with SQL-level aggregation").
    """
    table_id = table_row["table_id"]
    table_name = table_row["table_name"]
    now = datetime.now(timezone.utc)
    active_ids = {a["attribute_id"] for a in attributes}

    try:
        columns = database.fetch_all(
            "SELECT column_name, data_type FROM column_metadata WHERE table_id = :id ORDER BY ordinal_position",
            {"id": table_id},
        )
        if not columns:
            logger.info("Table '%s' has no columns in column_metadata, skipping profiling", table_name)
            return {"table_id": table_id, "status": "skipped", "reason": "no columns"}

        qualified = source.qualified_table_name(src, table_name)
        from engines import cost_guard
        if cost_guard.guarded(src.dialect):   # a paid / shared platform -- a SAMPLE only
            outcome = _profile_sampled(connection, table_row, src, run_id, columns, active_ids, qualified)
            if outcome.get("skipped"):
                return {"table_id": table_id, "status": "skipped", "reason": outcome["skipped"]}
            # row_count stays the rows PROFILED (it turns null_count into a percentage); every
            # column is MARKED as profiled from a sample (value = the platform's estimate of the whole table, or
            # empty) -- so nothing downstream (the facts layer) reads a sample as the table. And row_count is set
            # here: left it unset on this path, so every platform table was logged "failed" after its results
            # were saved.
            row_count = outcome.get("sampled_rows") or 0
            est = outcome.get("estimated_rows")
            col_results = list(outcome["col_results"]) + [
                {"column_name": c["column_name"], "attribute_id": SAMPLED_ATTRIBUTE_ID,
                 "attribute_value": "" if est is None else str(est)} for c in columns]
            _store_table_profile(table_row, connection, run_id, row_count, {}, consistency,
                                 ["Duplicate and change checks not run: profiled from a sample on a paid platform."])
        else:
            engine = source.open_engine(src) if shared_conn is None else None
            try:
                with (engine.connect() if engine is not None else _Borrowed(shared_conn)) as conn:
                    with conn.begin_nested():   # inside a shared snapshot, a failure costs only this
                        row_count = conn.execute(text(f"SELECT COUNT(*) FROM {qualified}")).scalar()
                    if not row_count:
                        logger.info("Table '%s' is empty, skipping profiling", table_name)
                        _record_empty(table_id, connection.get("tenant_id"), run_id, columns)
                        _store_table_profile(table_row, connection, run_id, 0, {}, consistency, [])
                        return {"table_id": table_id, "status": "skipped", "reason": "empty"}

                    # each statement in its own SAVEPOINT -- a failed query costs only that
                    # metric; without it, Postgres aborts the transaction and every LATER column fails silently.
                    def execute_one(sql, _conn=conn, _q=qualified):
                        with _conn.begin_nested():
                            return _conn.execute(text(sql.format(table=_q))).mappings().first()

                    def execute_many(sql, _conn=conn, _q=qualified):
                        with _conn.begin_nested():
                            return _conn.execute(text(sql.format(table=_q))).mappings().all()

                    col_results = _profile_columns_via_sql(
                        execute_one, columns, active_ids, dialect=src.dialect,
                        tenant_id=connection.get("tenant_id"), execute_many=execute_many,
                        table_row=table_row, connection_row=connection,
                    )
                    # (phase 3b): duplicates, identical-except-key, content fingerprint
                    _run_row_checks(conn, src, table_row, connection, columns, qualified, row_count, run_id,
                                    consistency)
            finally:
                if engine is not None:
                    engine.dispose()

        all_results = [
            {
                "run_id": run_id, "tenant_id": connection.get("tenant_id"), "table_id": table_id,
                "column_name": r["column_name"], "attribute_id": r["attribute_id"],
                "attribute_value": r["attribute_value"], "profiled_at": now,
            }
            for r in col_results
        ]

        if all_results:
            database.execute_many(
                """
                INSERT INTO profiling_results (
                    run_id, tenant_id, table_id, column_name,
                    attribute_id, attribute_value, profiled_at
                ) VALUES (
                    :run_id, :tenant_id, :table_id, :column_name,
                    :attribute_id, :attribute_value, :profiled_at
                )
                """,
                all_results,
            )

        logger.info(
            "Profiled '%s': %d column(s), %d row(s), %d metric(s) recorded (SQL pushdown, no full-table read)",
            table_name, len(columns), row_count, len(all_results),
        )
        return {
            "table_id": table_id, "status": "success",
            "columns": len(columns), "rows": row_count, "metrics": len(all_results),
        }

    except Exception as exc:
        logger.exception("Profiling failed for table '%s'", table_name)
        return {"table_id": table_id, "status": "failed", "error": str(exc)}


class _Borrowed:
    """A shared connection used in a `with` block without closing it (the run that opened it closes it)."""
    def __init__(self, conn):
        self.conn = conn

    def __enter__(self):
        return self.conn

    def __exit__(self, *exc):
        return False


def _key_info(table_row: Dict[str, Any], connection: Dict[str, Any]):
    """the table's key columns -- declared (primary key, a single-column unique key) and those the
    evidence step judged keys -- whether a key is DECLARED (then exact duplicates are impossible), and whether
    the primary key has several columns."""
    tid = table_row["table_id"]
    declared = {r["column_name"] for r in database.fetch_all(
        "SELECT column_name FROM column_metadata WHERE table_id = :t AND is_primary_key = TRUE", {"t": tid})}
    for e in database.fetch_all(
            "SELECT content FROM source_evidence WHERE tenant_id = :tn AND connection_id = :c AND table_name = :n "
            "AND kind = 'unique_key'", {"tn": connection.get("tenant_id"), "c": table_row["connection_id"],
                                        "n": table_row["table_name"]}):
        inner = (e["content"] or "").rsplit("(", 1)[-1].rstrip(") ")
        parts = [x.strip().strip('`"[]') for x in inner.split(",") if x.strip()]
        if len(parts) == 1:
            declared.add(parts[0])
    pk = [r for r in database.fetch_all(
        "SELECT column_name FROM column_metadata WHERE table_id = :t AND is_primary_key = TRUE", {"t": tid})]
    keys = set(declared) | {r["column_name"] for r in database.fetch_all(
        "SELECT column_name FROM column_evidence WHERE table_id = :t AND kind = 'key'", {"t": tid})}
    return keys, bool(declared), len(pk) > 1


def _store_table_profile(table_row, connection, run_id, row_count, result, consistency, notes) -> None:
    c = consistency or {"consistent": False, "note": None}
    all_notes = ([c["note"]] if c.get("note") else []) + list(notes or [])
    database.execute(
        """
        INSERT INTO table_profile (run_id, tenant_id, table_id, row_count, duplicate_rows, duplicate_rows_except_key,
                                   key_columns, fingerprint, changed, row_delta, consistent, notes)
        VALUES (:r, :t, :tb, :rows, :d, :dk, :k, :fp, :ch, :delta, :cons, :notes)
        """,
        {"r": run_id, "t": connection.get("tenant_id"), "tb": table_row["table_id"], "rows": row_count,
         "d": result.get("duplicate_rows"), "dk": result.get("duplicate_rows_except_key"), "k": result.get("key_used"),
         "fp": result.get("fingerprint"), "ch": result.get("changed"), "delta": result.get("row_delta"),
         "cons": bool(c.get("consistent")), "notes": " ".join(all_notes) or None})


def _run_row_checks(conn, src, table_row, connection, columns, qualified, row_count, run_id, consistency) -> None:
    """plan (pure, row_checks.py), run each query in its own savepoint on the SAME connection the
    profile used (so inside the run's snapshot when there is one), store one `table_profile` row. Never fails the
    table's profile -- a check that cannot run is said in the notes."""
    import evidence_roles
    import row_checks
    from engines import sql_ops
    notes: List[str] = []
    result: Dict[str, Any] = {}
    try:
        keys, declared, multi = _key_info(table_row, connection)
        max_rows = evidence_roles.settings(connection.get("tenant_id")).get("row_checks_max_rows")
        cols = [{"name": c["column_name"], "quoted": source.quote_identifier(c["column_name"], src.dialect),
                 "data_type": c.get("data_type")} for c in columns]
        plan = row_checks.plan_checks(sql_ops.family(src.dialect), qualified, cols, keys, declared, row_count, max_rows,
                                      multi_column_key=multi)
        notes = list(plan["notes"])
        answers: Dict[str, Any] = {}
        for name, sql in plan["queries"].items():
            if not sql:
                continue
            try:
                with conn.begin_nested():
                    row = conn.execute(text(sql)).mappings().first()
                answers[name] = dict(row) if name == "fingerprint" else row["n"]
            except Exception:  # noqa: BLE001 -- one check failing never stops the others
                logger.warning("row check %s failed on %s", name, table_row["table_name"], exc_info=True)
                notes.append({"distinct_all": "Duplicate rows could not be counted",
                              "distinct_except_key": "Rows identical except their key could not be counted",
                              "fingerprint": "The content fingerprint could not be computed"}[name]
                             + " on this table (the details are in the server log).")
        prev = database.fetch_one(
            "SELECT fingerprint, row_count FROM table_profile WHERE table_id = :t AND run_id <> :r "
            "ORDER BY profiled_at DESC LIMIT 1", {"t": table_row["table_id"], "r": run_id})
        result = row_checks.interpret(row_count, answers, prev, exact_duplicates=plan["exact_duplicates"])
        result["key_used"] = plan["key_used"]
    except Exception:  # noqa: BLE001
        logger.warning("row checks could not be planned for %s", table_row["table_name"], exc_info=True)
        notes.append("Duplicate and change checks could not run on this table (the details are in the server log).")
    _store_table_profile(table_row, connection, run_id, row_count, result, consistency, notes)


def get_table_profile(table_id: str) -> Optional[Dict[str, Any]]:
    """the latest table-level profile (rows, duplicates, fingerprint, change, consistency)."""
    return database.fetch_one("SELECT * FROM table_profile WHERE table_id = :t ORDER BY profiled_at DESC LIMIT 1",
                              {"t": table_id})


# on a paid platform the results come from a SAMPLE -- marked per column (value = the platform's
# estimate of the whole table's rows, or empty when it does not say).
SAMPLED_ATTRIBUTE_ID = "sampled"

# + "number" -- Snowflake's and Oracle's numeric type (NUMBER(10,2)); before, their numeric
# columns were profiled as text (lengths, never min / max)
_NUMERIC_TYPE_HINTS = ("int", "numeric", "float", "double", "decimal", "real", "serial", "money", "number")


def _profile_sampled(connection, table_row, src, run_id, columns, active_ids, qualified) -> Dict[str, Any]:
    """profiling on a platform where every query costs (Snowflake, Databricks, Fabric): the
    platform's row ESTIMATE instead of COUNT(*), and every aggregate over a SAMPLE of at most BYOD_COST_SAMPLE_ROWS
    rows (the hard cap) -- run through source._rows, which works on the platforms' own drivers. One metric failing
    costs only that metric."""
    from engines import cost_guard
    table_name = table_row["table_name"]
    n = cost_guard.sample_rows()
    sampled = cost_guard.sampled_from(src.dialect, qualified, n)
    est = cost_guard.estimated_rows(src, table_name)
    engine = source.open_engine(src)
    try:
        with engine.connect() as conn:
            def _one(sql, _c=conn):
                try:
                    cols, rows = source._rows(_c, sql.format(table=sampled))
                    return dict(zip([str(k).lower() for k in cols], rows[0])) if rows else None
                except Exception:  # noqa: BLE001
                    logger.warning("profiling metric failed on %s", table_name, exc_info=True)
                    return None

            def _many(sql, _c=conn):
                try:
                    cols, rows = source._rows(_c, sql.format(table=sampled))
                    return [dict(zip([str(k).lower() for k in cols], r)) for r in rows]
                except Exception:  # noqa: BLE001
                    logger.warning("profiling metric failed on %s", table_name, exc_info=True)
                    return []
            probe = _one("SELECT COUNT(*) AS n FROM {table}")
            seen = list(probe.values())[0] if probe else 0
            if not seen:
                _record_empty(table_row["table_id"], connection.get("tenant_id"), run_id, columns)
                return {"skipped": "empty"}
            col_results = _profile_columns_via_sql(
                _one, columns, active_ids, dialect=src.dialect, tenant_id=connection.get("tenant_id"),
                execute_many=_many, table_row=table_row, connection_row=connection)
    finally:
        engine.dispose()
    logger.info("profiled %s from a sample of %s row(s) (estimated %s)", table_name, seen, est)
    return {"col_results": col_results, "sampled_rows": seen, "estimated_rows": est}


def _is_numeric_sql_type(data_type: Optional[str]) -> bool:
    """Same numeric-vs-text distinction _profile_column() made via
    pd.api.types.is_numeric_dtype(series) -- here from the SQL type
    string in column_metadata instead, since there's no pandas Series to
    ask anymore. Matches the ORIGINAL behavior exactly: mean/median/min/
    max/stddev only for numeric columns, min/max/avg length only for
    everything else -- not a scope change, just computed via SQL now."""
    if not data_type:
        return False
    dt = data_type.lower()
    return any(hint in dt for hint in _NUMERIC_TYPE_HINTS)


def _build_column_aggregate_sql(col: str, is_numeric: bool, active_ids: set, dialect: str) -> Optional[str]:
    """
    One SELECT computing every applicable metric for a single column in a
    single round-trip -- no row data ever leaves the database/DuckDB
    engine.

    Genuinely dialect-aware across three cases, verified directly against
    real servers, not assumed:
    - Column quoting: source.quote_identifier() -- MySQL needs backticks,
      not the ANSI double-quotes Postgres/DuckDB use (found via the SAME
      real-MySQL testing that surfaced the qualified-table-name bug).
    - Numeric casts: Postgres/DuckDB use `::double precision`; MySQL has
      no `::` cast syntax at all and needs `CAST(col AS DOUBLE)`.
    - median_value: DuckDB has a plain MEDIAN(); Postgres needs
      PERCENTILE_CONT(0.5) WITHIN GROUP; MySQL has NO built-in equivalent
      in simple aggregate form at all -- median_value is skipped entirely
      for MySQL, a genuine, honest, documented gap (not silently wrong --
      the metric just never gets computed/stored for a MySQL source,
      same "known limitation, stated plainly" pattern as this session's
      other dialect gaps).
    """
    quote_col = lambda name: _quote_col(name, dialect)  # noqa: E731

    def cast_numeric(expr: str) -> str:
        if dialect == "mysql":
            return f"CAST({expr} AS DOUBLE)"
        if dialect == "postgresql":
            # via numeric -- Postgres has no direct cast from MONEY to double precision
            # ("cannot cast type money to double precision"); numeric accepts every numeric type incl. money.
            return f"{expr}::numeric::double precision"
        return f"{expr}::double precision"

    def cast_text(expr: str) -> str:
        return f"CAST({expr} AS CHAR)" if dialect == "mysql" else f"{expr}::text"

    c = quote_col(col)
    parts = []
    if "null_count" in active_ids:
        parts.append(f"(COUNT(*) - COUNT({c})) AS null_count")
    if "row_count" in active_ids:
        parts.append("COUNT(*) AS row_count")
    if "distinct_count" in active_ids:
        parts.append(f"COUNT(DISTINCT {c}) AS distinct_count")
    if is_numeric:
        if "mean_value" in active_ids:
            parts.append(f"AVG({cast_numeric(c)}) AS mean_value")
        if "median_value" in active_ids and dialect != "mysql":
            # the median orders by the CAST value too (Postgres: no percentile over MONEY)
            median_expr = (f"MEDIAN({c})" if dialect == "duckdb"
                           else f"PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY {cast_numeric(c)})")
            parts.append(f"{median_expr} AS median_value")
        # Postgres min/max via numeric -- a MONEY column otherwise comes back as text
        # ('$99.25') that no reader can use as a number; integers and decimals keep their form ('1', '1.5').
        mm = (lambda e: f"{e}::numeric") if dialect == "postgresql" else (lambda e: e)
        if "min_value" in active_ids:
            parts.append(f"MIN({mm(c)}) AS min_value")
        if "max_value" in active_ids:
            parts.append(f"MAX({mm(c)}) AS max_value")
        if "stddev_value" in active_ids:
            parts.append(f"STDDEV({cast_numeric(c)}) AS stddev_value")
    else:
        if "min_length" in active_ids:
            parts.append(f"MIN(LENGTH({cast_text(c)})) AS min_length")
        if "max_length" in active_ids:
            parts.append(f"MAX(LENGTH({cast_text(c)})) AS max_length")
        if "avg_length" in active_ids:
            parts.append(f"AVG({cast_numeric(f'LENGTH({cast_text(c)})')}) AS avg_length")
    if not parts:
        return None
    return f'SELECT {", ".join(parts)} FROM {{table}}'


def _record_empty(table_id: str, tenant_id: Optional[str], run_id: str, columns: List[Dict[str, Any]]) -> None:
    """an EMPTY table is evidence too -- record row_count 0 for its columns, so readers
    (the consultant's dossier, descriptions) see "0 rows" instead of no profiling at all ("? rows")."""
    now = datetime.now(timezone.utc)
    rows = [{"run_id": run_id, "tenant_id": tenant_id, "table_id": table_id, "column_name": c["column_name"],
             "attribute_id": "row_count", "attribute_value": "0", "profiled_at": now} for c in columns]
    if rows:
        database.execute_many(
            "INSERT INTO profiling_results (run_id, tenant_id, table_id, column_name, attribute_id, attribute_value, "
            "profiled_at) VALUES (:run_id, :tenant_id, :table_id, :column_name, :attribute_id, :attribute_value, "
            ":profiled_at)", rows)


def _quote_col(name: str, dialect: str) -> str:
    """the ONE way a column name enters profiling SQL (per dialect)."""
    return source.quote_identifier(name, dialect if dialect != "duckdb" else "postgresql")


def _build_distinct_values_sql(col: str, limit: int) -> str:
    """separate query from the main aggregate one
    can't know whether a column qualifies (distinct_count <= threshold)
    until AFTER the aggregate query already answered that, so this is
    necessarily a second pass, not folded into
    _build_column_aggregate_sql()'s single combined SELECT. Same
    SQL-pushdown discipline as everything else in this module since then
    LIMIT keeps this bounded, never a full-table read, and since this is
    only ever called when distinct_count already proved <= the SAME
    `limit` (the column's actual effective threshold, -- no longer
    always the module-wide constant), the LIMIT is a safety net, not
    expected to actually truncate."""
    # `col` must arrive QUOTED (_quote_col). It used to arrive raw, so a column named
    # `group`, `primary` or `Name.First` produced invalid SQL -- and on Postgres that one failure aborted the
    # connection's transaction, silently losing every later column of the table (90 of 708 on real data).
    return f"SELECT DISTINCT {col} AS v FROM {{table}} WHERE {col} IS NOT NULL LIMIT {limit}"


def _profile_columns_via_sql(execute_one, columns: List[Dict[str, Any]], active_ids: set, dialect: str,
                              tenant_id: Optional[str] = None, execute_many=None,
                              table_row: Optional[Dict[str, Any]] = None,
                              connection_row: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    """
    Runs one aggregate query PER COLUMN (not one combined query for the
    whole table) -- deliberately, so one column's query failing (e.g. an
    aggregate that doesn't apply cleanly to a JSON/array/boolean column)
    doesn't take down every other column's results, matching
    _profile_column()'s original per-metric try/except-and-skip
    resilience. `execute_one(sql)` is a callback so this same function
    works for both a real SQL connection and a DuckDB connection without
    duplicating the loop.

    `tenant_id`/`execute_many` are both optional and
    default to None/skip -- an existing caller that doesn't pass them
    keeps working exactly as before (no distinct-value capture), rather
    than this becoming a required, backward-incompatible change.

    `table_row`/`connection_row` are likewise optional
    -- when given, the low-cardinality threshold is resolved PER COLUMN
    via the real column/table/connection/tenant cascade
    (metadata.get_effective_low_cardinality_threshold()) instead of the
    flat LOW_CARDINALITY_THRESHOLD constant; when omitted, behavior is
    unchanged from before (module constant for every column).
    semantic_column_metadata.low_cardinality_threshold is fetched ONCE
    for the whole table here, not per column, to keep this SQL-pushdown
    loop from adding N extra round-trips for N columns.
    """
    samples_allowed = tenant_id is not None and execute_many is not None and governance.sample_data_allowed(tenant_id)

    column_thresholds: Dict[str, Optional[int]] = {}
    if samples_allowed and table_row is not None:
        threshold_rows = database.fetch_all(
            "SELECT column_name, low_cardinality_threshold FROM semantic_column_metadata WHERE table_id = :id",
            {"id": table_row["table_id"]},
        )
        column_thresholds = {r["column_name"]: r["low_cardinality_threshold"] for r in threshold_rows}

    results = []
    failed_columns: List[str] = []  # reported, never silently skipped
    for col in columns:
        col_name = col["column_name"]
        is_numeric = _is_numeric_sql_type(col.get("data_type"))
        sql = _build_column_aggregate_sql(col_name, is_numeric, active_ids, dialect)
        if sql is None:
            continue
        try:
            row = execute_one(sql)
        except Exception as exc:
            logger.debug("Aggregate profiling failed for column '%s', skipping", col_name, exc_info=True)
            failed_columns.append(f"{col_name} ({str(exc).splitlines()[0][:120]})")
            continue
        if row is None:
            continue
        row_dict = dict(row)
        for key, value in row_dict.items():
            if value is None:
                continue
            if key in ("mean_value", "median_value", "stddev_value", "avg_length"):
                value = round(float(value), 4 if key != "avg_length" else 2)
            results.append({"column_name": col_name, "attribute_id": key, "attribute_value": str(value)})

        # distinct-value capture, gated -- see the
        # module-level constant's comment for the full two-gate reasoning,
        # and metadata.get_effective_low_cardinality_threshold() for the
        # cascade that can override the threshold per column/table/
        # connection/tenant.
        if samples_allowed and "distinct_count" in row_dict and row_dict["distinct_count"] is not None:
            try:
                distinct_count = int(row_dict["distinct_count"])
            except (TypeError, ValueError):
                distinct_count = None

            effective_threshold = LOW_CARDINALITY_THRESHOLD
            if table_row is not None and connection_row is not None:
                resolved = metadata.get_effective_low_cardinality_threshold(
                    column_row={"low_cardinality_threshold": column_thresholds.get(col_name)},
                    table_row=table_row, connection_row=connection_row,
                )
                if resolved is not None:
                    effective_threshold = resolved

            if distinct_count is not None and 0 < distinct_count <= effective_threshold:
                try:
                    value_rows = execute_many(_build_distinct_values_sql(_quote_col(col_name, dialect), effective_threshold))
                    values = sorted({str(r["v"]) for r in value_rows if r.get("v") is not None})
                    if values:
                        results.append({
                            "column_name": col_name, "attribute_id": "distinct_values",
                            "attribute_value": json.dumps(values),
                        })
                except Exception as exc:
                    logger.debug("Distinct-value capture failed for column '%s', skipping", col_name, exc_info=True)
                    failed_columns.append(f"{col_name} [values] ({str(exc).splitlines()[0][:120]})")
    if failed_columns:
        where = (table_row or {}).get("table_name") or "?"
        logger.warning("Profiling: %d column(s) of table '%s' could not be (fully) profiled: %s",
                       len(failed_columns), where, "; ".join(failed_columns))
    return results


def profile_table_id(table_id: str, run_id: Optional[str] = None) -> str:
    """
    profile a single table by table_id, resolving
    its ACTUAL data location via metadata.resolve_table_read_target()
    rather than assuming table_row["connection_id"] is a live,
    connectable database.

    REWRITTEN to push aggregate computation down to SQL/DuckDB
    directly, NEVER materializing full table data in Python -- the
    original version called metadata.fetch_table_dataframe() (a full
    read) purely to compute aggregates, which is exactly the unbounded-
    memory bug fixed for ingestion, never fixed here until a real
    production-scale stress test measured 824MB peak RSS profiling a
    single 3-million-row table alone. For the actual 27-million-row
    tables seen in real production use, that would very likely OOM again
    -- especially now that asset_building.py's SOURCE branch
    auto-triggers profiling after every ingestion run.

    profile_connection() below still exists unchanged for its own,
    separate SOURCE-connection-scoped use.
    """
    table_row = database.fetch_one("SELECT * FROM table_metadata WHERE table_id = :id", {"id": table_id})
    if not table_row:
        raise ValueError(f"Table '{table_id}' not found in table_metadata.")
    # needed for the low_cardinality_threshold cascade's
    # connection tier -- table_row alone used to be enough for this
    # function's needs (resolve_table_read_target only needs table_row).
    # active_flag = TRUE added -- an inactive
    # connection's cascade override shouldn't apply; degrades to {} (no
    # connection-tier override, cascade falls through to tenant/default)
    # rather than hard-failing, since the actual read engine is resolved
    # separately by resolve_table_read_target() via the already-gated
    # get_connection(), not from this row.
    connection_row = database.fetch_one(
        "SELECT * FROM connection_metadata WHERE connection_id = :id AND active_flag = TRUE", {"id": table_row["connection_id"]}
    ) or {}

    run_id = run_id or metadata.new_run_id()
    attributes = get_active_attributes()
    if not attributes:
        raise ValueError("No active profiling_attributes found — run apply_schema.py to seed them")
    active_ids = {a["attribute_id"] for a in attributes}

    columns = database.fetch_all(
        "SELECT column_name, data_type FROM column_metadata WHERE table_id = :id ORDER BY ordinal_position",
        {"id": table_id},
    )
    if not columns:
        logger.info("Table '%s' has no columns in column_metadata, skipping profiling", table_id)
        return run_id

    read_target = metadata.resolve_table_read_target(table_row)
    now = datetime.now(timezone.utc)

    if read_target["kind"] == "sql":
        engine = read_target["engine"]
        physical = read_target["physical_name"]
        from sqlalchemy import text as sqltext
        try:
            with engine.connect() as conn:
                # same savepoint isolation as profile_table()
                def execute_one(sql, _conn=conn, _physical=physical):
                    with _conn.begin_nested():
                        return _conn.execute(sqltext(sql.format(table=_physical))).mappings().first()

                def execute_many(sql, _conn=conn, _physical=physical):
                    with _conn.begin_nested():
                        return _conn.execute(sqltext(sql.format(table=_physical))).mappings().all()

                col_results = _profile_columns_via_sql(
                    execute_one, columns, active_ids, dialect=read_target.get("dialect", "postgresql"),
                    tenant_id=table_row.get("tenant_id"), execute_many=execute_many,
                    table_row=table_row, connection_row=connection_row,
                )
        finally:
            engine.dispose()

    elif read_target["kind"] == "duckdb_file":
        import duckdb
        path = read_target["path"]
        reader = f"read_parquet('{path}')" if read_target["format"] != "csv" else f"read_csv_auto('{path}')"
        # Deliberately NOT enable_external_access=False here, unlike
        # transformation.py's _execute_via_duckdb(): that function never
        # asks DuckDB to touch the filesystem itself (data is already a
        # loaded DataFrame handed to con.register()), but this genuinely
        # needs DuckDB's own read_parquet()/read_csv_auto() to query the
        # file directly WITHOUT a full pandas load first -- that's the
        # entire point of this rewrite. Verified directly: external_access
        # disabled fully blocks read_parquet() with a PermissionException,
        # not a partial/scoped restriction as first assumed.
        con = duckdb.connect(database=":memory:")
        try:
            def execute_one(sql, _con=con, _reader=reader):
                _con.execute(sql.format(table=_reader))
                row = _con.fetchone()
                if row is None:
                    return None
                col_names = [d[0] for d in _con.description]
                return dict(zip(col_names, row))

            def execute_many(sql, _con=con, _reader=reader):
                _con.execute(sql.format(table=_reader))
                rows = _con.fetchall()
                col_names = [d[0] for d in _con.description]
                return [dict(zip(col_names, r)) for r in rows]

            col_results = _profile_columns_via_sql(
                execute_one, columns, active_ids, dialect="duckdb",
                tenant_id=table_row.get("tenant_id"), execute_many=execute_many,
                table_row=table_row, connection_row=connection_row,
            )
        finally:
            con.close()

    else:  # iceberg -- known, deliberate limitation, stated plainly
        logger.warning(
            "profile_table_id(%s): Iceberg targets still use the full-DataFrame-read path "
            "(metadata.fetch_table_dataframe) -- not yet converted to SQL/DuckDB pushdown. "
            "Real memory risk for a large Iceberg table; flagged in DECISIONS.md #47, not fixed here.",
            table_id,
        )
        df = metadata.fetch_table_dataframe(table_row)
        if df.empty:
            logger.info("Table '%s' is empty, skipping profiling", table_id)
            _record_empty(table_id, table_row.get("tenant_id"), run_id, columns)
            return run_id
        col_results = []
        for col_name in df.columns:
            for r in _profile_column(df[col_name], col_name, attributes):
                col_results.append({"column_name": col_name, **r})

    all_results = [
        {
            "run_id": run_id, "tenant_id": table_row.get("tenant_id"), "table_id": table_id,
            "column_name": r["column_name"], "attribute_id": r["attribute_id"],
            "attribute_value": r["attribute_value"], "profiled_at": now,
        }
        for r in col_results
    ]

    if all_results:
        database.execute_many(
            """
            INSERT INTO profiling_results (run_id, tenant_id, table_id, column_name, attribute_id, attribute_value, profiled_at)
            VALUES (:run_id, :tenant_id, :table_id, :column_name, :attribute_id, :attribute_value, :profiled_at)
            """,
            all_results,
        )
    logger.info("Profiled table_id=%s: %d column(s), %d metric(s) (SQL/DuckDB pushdown, no full-table read)", table_id, len(columns), len(all_results))
    return run_id


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------
def _open_snapshot(connection: Dict[str, Any], src: source.SourceConnection):
    """(shared connection or None, engine or None, transaction or None, consistency note)."""
    import row_checks
    from engines import cost_guard, sql_ops
    if cost_guard.guarded(src.dialect):
        return None, None, None, {"consistent": False, "note": "Not read in one snapshot: profiled from a sample."}
    if source.connection_options(connection).get("consistent_reads", True) is False:
        return None, None, None, {"consistent": False,
                                  "note": "Not read in one snapshot: consistent reads are off for this connection."}
    plan = row_checks.snapshot_plan(sql_ops.family(src.dialect))
    if plan is None:
        return None, None, None, {"consistent": False, "note": "Not read in one snapshot: this database type does "
                                                               "not offer one here; each table was read on its own."}
    engine = source.open_engine(src)
    try:
        conn = engine.connect().execution_options(isolation_level=plan["isolation"])
        trans = conn.begin()
        for stmt in plan["statements"]:
            conn.execute(text(stmt))
        return conn, engine, trans, {"consistent": True, "note": None}
    except Exception:  # noqa: BLE001 -- e.g. a MySQL table engine without snapshots: fall back, said plainly
        logger.warning("could not start one read-only snapshot for %s", connection.get("connection_id"), exc_info=True)
        engine.dispose()
        return None, None, None, {"consistent": False, "note": "Not read in one snapshot: the database refused it "
                                                               "(the details are in the server log)."}


def _close_snapshot(conn, engine, trans) -> None:
    for step in (lambda: trans and trans.rollback(), lambda: conn and conn.close(), lambda: engine and engine.dispose()):
        try:
            step()
        except Exception:  # noqa: BLE001
            logger.debug("closing the snapshot", exc_info=True)


def profile_connection(
    connection_id: str,
    table_name: Optional[str] = None,
    run_id: Optional[str] = None,
) -> str:
    """
    Profile all active tables for a connection (or just one if table_name
    is given). Returns the run_id used.
    """
    connection = metadata.get_connection(connection_id)
    if connection is None:
        raise ValueError(f"Connection '{connection_id}' not found in connection_metadata (or inactive)")

    run_id = run_id or metadata.new_run_id()
    logger.info("Starting profiling run_id=%s connection_id=%s", run_id, connection_id)

    attributes = get_active_attributes()
    if not attributes:
        raise ValueError("No active profiling_attributes found — run apply_schema.py to seed them")

    src = source.build_source_connection(connection)

    if table_name:
        rows = database.fetch_all(
            "SELECT * FROM table_metadata WHERE connection_id = :cid AND table_name = :tname AND active_flag = TRUE",
            {"cid": connection_id, "tname": table_name},
        )
    else:
        rows = database.fetch_all(
            "SELECT * FROM table_metadata WHERE connection_id = :cid AND active_flag = TRUE",
            {"cid": connection_id},
        )

    if not rows:
        raise ValueError(f"No active tables found for connection '{connection_id}'")

    # (phase 3b): every table of this run read at the SAME moment -- one read-only snapshot on the
    # engines that offer it, unless the connection has it switched off; otherwise each table as before, said plainly.
    rows = sorted(rows, key=lambda r: (r.get("table_name") or ""))
    shared, engine, trans, consistency = _open_snapshot(connection, src)
    try:
        results = [profile_table(connection, t, src, run_id, attributes, shared_conn=shared, consistency=consistency)
                   for t in rows]
    finally:
        _close_snapshot(shared, engine, trans)

    succeeded = sum(1 for r in results if r["status"] == "success")
    failed = sum(1 for r in results if r["status"] == "failed")
    logger.info(
        "Profiling run_id=%s complete: %d succeeded, %d failed, %d skipped",
        run_id, succeeded, failed, len(results) - succeeded - failed,
    )
    return run_id


# ---------------------------------------------------------------------------
# Read helpers (for UI / reports)
# ---------------------------------------------------------------------------
def get_latest_profile(table_id: str) -> List[Dict[str, Any]]:
    """Get the most recent profiling results for a table (latest run only)."""
    latest_run = database.fetch_one(
        """
        SELECT run_id FROM profiling_results
        WHERE table_id = :tid
        ORDER BY profiled_at DESC LIMIT 1
        """,
        {"tid": table_id},
    )
    if not latest_run:
        return []
    return database.fetch_all(
        """
        SELECT pr.column_name, pa.attribute_name, pr.attribute_value, pr.profiled_at
        FROM profiling_results pr
        JOIN profiling_attributes pa ON pa.attribute_id = pr.attribute_id
        WHERE pr.table_id = :tid AND pr.run_id = :rid
        ORDER BY pr.column_name, pa.attribute_name
        """,
        {"tid": table_id, "rid": latest_run["run_id"]},
    )


def get_column_completeness(table_id: str, column_name: str) -> Optional[float]:
    """
    Real completeness percentage for one column: 100 * (1 - null_count/row_count),
    using the actual sampled row_count rather than assuming/estimating it.
    Returns None if no profiling data exists yet for this column.
    """
    profile = get_latest_profile(table_id)
    metrics = {row["attribute_name"]: row["attribute_value"] for row in profile if row["column_name"] == column_name}
    if "null_count" not in metrics or "row_count" not in metrics:
        return None
    try:
        null_count = float(metrics["null_count"])
        row_count = float(metrics["row_count"])
        if row_count <= 0:
            return None
        return round(100 * (1 - null_count / row_count), 1)
    except (ValueError, ZeroDivisionError):
        return None


def get_quality_summary(table_id: str) -> Dict[str, Any]:
    """
    Compute a simple quality score for a table based on its latest profile:
    completeness (% non-null across all columns) and uniqueness (avg distinct
    ratio). Returns {} if no profiling data exists yet.
    """
    latest = get_latest_profile(table_id)
    if not latest:
        return {}

    null_counts = {}
    distinct_counts = {}
    row_count = None

    for r in latest:
        col = r["column_name"]
        name = r["attribute_name"]
        val = r["attribute_value"]
        if name == "null_count":
            null_counts[col] = int(val)
        elif name == "distinct_count":
            distinct_counts[col] = int(val)

    # Estimate row_count from the column with the highest (null_count + distinct_count)
    # since we don't store row_count as a profiling_result explicitly
    for col in null_counts:
        candidate = null_counts.get(col, 0) + distinct_counts.get(col, 0)
        if row_count is None or candidate > row_count:
            row_count = candidate

    if not row_count or row_count == 0:
        return {"completeness": None, "uniqueness": None}

    total_nulls = sum(null_counts.values())
    total_cells = row_count * len(null_counts) if null_counts else 1
    completeness = round((1 - total_nulls / total_cells) * 100, 1)

    uniqueness_ratios = [
        distinct_counts[col] / row_count * 100
        for col in distinct_counts if row_count > 0
    ]
    uniqueness = round(sum(uniqueness_ratios) / len(uniqueness_ratios), 1) if uniqueness_ratios else None

    return {"completeness": completeness, "uniqueness": uniqueness}


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def _parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Profile data quality for a BYOD connection.")
    parser.add_argument("--tenant-id", required=True)
    parser.add_argument("--connection-id", default=None,
                        help="Omit to run for every active SOURCE connection under --tenant-id (DECISIONS.md #161's own sweep pattern).")
    parser.add_argument("--table", default=None, help="Profile only this table (default: all active tables). Only meaningful with --connection-id.")
    parser.add_argument("--run-id", default=None, help="Optional run_id; a UUID is generated if omitted. Only meaningful with --connection-id.")
    parser.add_argument("--log-level", default="INFO", help="Logging level (default: INFO)")
    return parser.parse_args(argv)


def run_summary(run_id: str) -> str:
    """one line about the run's row checks, for the command's output."""
    rows = database.fetch_all("SELECT duplicate_rows, duplicate_rows_except_key, changed, consistent FROM table_profile "
                              "WHERE run_id = :r", {"r": run_id})
    if not rows:
        return "Row checks: none recorded."
    dup = sum(1 for r in rows if r["duplicate_rows"])
    dk = sum(1 for r in rows if r["duplicate_rows_except_key"])
    ch = sum(1 for r in rows if r["changed"])
    cons = all(r["consistent"] for r in rows)
    return (f"Row checks: {len(rows)} table(s); {dup} with duplicate rows, {dk} with rows identical except their key, "
            f"{ch} changed since the last profile; " + ("read in one snapshot." if cons else "NOT read in one snapshot "
                                                       "(see the table notes)."))


def main(argv=None) -> int:
    args = _parse_args(argv)
    logging.basicConfig(level=args.log_level, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    if args.connection_id:
        # same shared choke point every other multi-connection
        # tool in this codebase uses before touching a connection.
        import governance
        try:
            governance.require_active_connection(args.connection_id, args.tenant_id)
        except governance.ConnectionUnavailableError as exc:
            print(f"connection_id '{exc.connection_id}' {exc.reason} -- reactivate it first (Connections page, or the CLI).")
            return 1
        try:
            run_id = profile_connection(args.connection_id, table_name=args.table, run_id=args.run_id)
            print(run_summary(run_id))
        except Exception:
            logger.exception("Profiling failed for connection_id=%s", args.connection_id)
            return 1
        print(f"run_id={run_id}")
        return 0

    # no --connection-id given -- sweep every active SOURCE
    # connection for this tenant, same pattern as update_ai_layer.py's own
    # sweep. This is also what implementation_runner.py's
    # facts_deterministic step now calls -- profiling never had a tenant-wide
    # entry point before, which is exactly why it was never wired into the
    # automated pipeline (there was nothing to call without a specific
    # connection_id in hand).
    import governance
    connections = governance.list_active_source_connections(args.tenant_id)
    if not connections:
        print(f"Tenant '{args.tenant_id}' has no active SOURCE connections.")
        return 0
    print(f"No --connection-id given -- profiling all {len(connections)} active SOURCE connection(s): "
         f"{', '.join(c['connection_name'] for c in connections)}")
    failures = []
    for c in connections:
        print(f"\n{'#' * 60}\n# Connection: {c['connection_name']} ({c['connection_id']})\n{'#' * 60}")
        try:
            run_id = profile_connection(c["connection_id"])
            print(f"run_id={run_id}")
            print(run_summary(run_id))
        except Exception as exc:  # noqa: BLE001 -- one connection's failure never blocks the sweep
            logger.exception("Profiling failed for connection_id=%s", c["connection_id"])
            failures.append(c["connection_name"])
    print(f"\nSwept {len(connections)} connection(s), {len(failures)} failed"
         + (f" ({', '.join(failures)})" if failures else "") + ".")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
