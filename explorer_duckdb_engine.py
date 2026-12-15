"""
explorer_duckdb_engine.py
============================

Data Explorer Milestone 3 (implementation plan section 18): executes
validated SQL against a resolved local CSV/Parquet target via DuckDB.

TWO INDEPENDENT SECURITY LAYERS, verified for real in this session --
neither is assumed sufficient on its own:

1. The target file is read SERVER-SIDE into a pandas DataFrame (trusted
   code, not user SQL) and registered as an in-memory DuckDB table. User
   SQL never contains a file path or a file-reading function call --
   "the physical path must remain a server-side implementation detail"
   (implementation plan section 10) is enforced structurally, not just by
   convention.

2. The DuckDB connection used to run the user's SQL is created with
   `enable_external_access=False`. Verified in this session: even though
   registering a table does NOT by itself disable DuckDB's built-in
   file-reading functions (confirmed -- read_csv_auto() still worked
   against a connection with only one registered table), this config flag
   is a real, hard, connection-level lockout (confirmed -- it raises a
   Permission Error naming the exact file, not a silent no-op). So even a
   query that somehow slipped past explorer_validators.py's AST checks
   (layer one) still cannot touch the filesystem from inside DuckDB.

Row limits and execution time are enforced here, not left to the caller.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List

import duckdb
import pandas as pd

import iceberg_target
from explorer_target_resolver import ResolvedTarget
from explorer_validators import SqlValidationError, ensure_limit, validate_select_sql

logger = logging.getLogger("byod.explorer_duckdb_engine")

DEFAULT_MAX_ROWS = 1000
DEFAULT_TIMEOUT_SECONDS = 30


class QueryExecutionError(ValueError):
    """Raised on any execution failure -- message is user-facing (implementation plan section 24: friendly errors, not stack traces)."""


@dataclass
class QueryResult:
    status: str  # 'success' | 'error'
    columns: List[str] = field(default_factory=list)
    rows: List[Dict[str, Any]] = field(default_factory=list)
    row_count: int = 0
    truncated: bool = False
    execution_time_seconds: float = 0.0
    error: str = None


def _read_target(target: ResolvedTarget) -> pd.DataFrame:
    if target.target_format == "csv":
        return pd.read_csv(target.file_path)
    if target.target_format == "parquet":
        return pd.read_parquet(target.file_path)
    if target.target_format == "iceberg":
        # Deliberately NOT DuckDB's own iceberg extension -- see
        # Reads via our own, already-verified
        # iceberg_target.read_iceberg_table() and hands the resulting
        # DataFrame to the exact same locked-down DuckDB registration/
        # execution path CSV/Parquet already use below -- no new security
        # surface, no extension-download dependency at runtime.
        return iceberg_target.read_iceberg_table({"tenant_id": target.tenant_id, "table_id": target.table_id})
    raise QueryExecutionError(f"Unsupported target format '{target.target_format}' reached the engine -- this should have been caught by the resolver.")


def execute_query(sql: str, target: ResolvedTarget, max_rows: int = DEFAULT_MAX_ROWS, timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS) -> QueryResult:
    """
    Validates `sql` against `target`, executes it, and returns a
    QueryResult -- never raises for a user-caused failure (bad SQL,
    validation rejection, execution error); those all come back as
    status='error' with a friendly message. Only truly unexpected internal
    errors propagate as exceptions.
    """
    started = time.monotonic()

    try:
        parsed = validate_select_sql(sql, expected_table_name=target.table_name)
    except SqlValidationError as exc:
        return QueryResult(status="error", error=str(exc), execution_time_seconds=time.monotonic() - started)

    limited = ensure_limit(parsed, max_rows)
    final_sql = limited.sql(dialect="duckdb")

    try:
        df = _read_target(target)
    except Exception as exc:
        logger.exception("Failed to read target file for table_id=%s", target.table_id)
        return QueryResult(status="error", error=f"Could not read the underlying data file: {exc}", execution_time_seconds=time.monotonic() - started)

    con = duckdb.connect(":memory:", config={"enable_external_access": False})
    timed_out = threading.Event()

    def _cancel_after_timeout():
        if not stop_event.wait(timeout_seconds):
            timed_out.set()
            con.interrupt()

    stop_event = threading.Event()
    canceller = threading.Thread(target=_cancel_after_timeout, daemon=True)
    canceller.start()
    try:
        con.register(target.table_name, df)
        cur = con.execute(final_sql)
        # read the result as plain Python values, NOT back through a DataFrame -- pandas turns a
        # NULL number into NaN and a NULL time into NaT, which the browser cannot read ("Unexpected token 'N'").
        # Here a NULL is None; a value really stored as NaN / Infinity stays a float (the JSON reply spells it out).
        columns = [d[0] for d in (cur.description or [])]
        records = cur.fetchall()
    except Exception as exc:
        if timed_out.is_set():
            logger.info("Explorer query timed out after %ss for table_id=%s", timeout_seconds, target.table_id)
            return QueryResult(status="error", error=f"Query timed out after {timeout_seconds}s.", execution_time_seconds=time.monotonic() - started)
        logger.info("Explorer query failed for table_id=%s: %s", target.table_id, exc)
        return QueryResult(status="error", error=f"Query failed: {exc}", execution_time_seconds=time.monotonic() - started)
    finally:
        stop_event.set()
        con.close()

    elapsed = time.monotonic() - started
    truncated = len(records) >= max_rows
    rows = [dict(zip(columns, rec)) for rec in records]

    return QueryResult(
        status="success",
        columns=columns,
        rows=rows,
        row_count=len(rows),
        truncated=truncated,
        execution_time_seconds=round(elapsed, 3),
    )
