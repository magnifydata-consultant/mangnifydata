"""(Phase 3 S1, S6): the guards for SQL that runs on a customer's LIVE source.

Two independent things:
  * session_guard_sql(family, seconds): the statements to run on a fresh connection BEFORE a read-only query so the
    DATABASE itself caps the running time and refuses writes -- so a query the SQL validator accepts cannot still run
    for minutes or change data (Ask).
  * check_select_only(sql): raise unless `sql` is exactly one read-only SELECT -- for a transformation's free SQL,
    which is wrapped in CREATE TABLE ... AS and would otherwise run anything the author typed.

Unknown engines get an empty guard list rather than a wrong guess (never a crash); the connect timeout stays as the
outer bound for those.
"""
from __future__ import annotations

from typing import List

import sqlglot
from sqlglot import exp


class LiveSqlError(ValueError):
    """A live-source SQL body that is not a single read-only SELECT."""


# family (engines/registry.py Engine.family) -> how that database limits a statement's time and makes the
# transaction read-only, as plain statements run before the query. Milliseconds unless noted.
def _family(engine_type: str) -> str:
    """The engine FAMILY for a stored connection type (so Fabric -> sqlserver, any alias/case). Unknown -> ''."""
    try:
        import engines.registry as _reg
        return (_reg.resolve(engine_type).family or "").lower()
    except Exception:  # noqa: BLE001 -- an unknown type gets the empty (no-op) guard, never a crash
        return ""


def session_guard_sql(engine_type: str, seconds: int) -> List[str]:
    ms = int(seconds) * 1000
    fam = _family(engine_type)
    if fam == "postgresql":
        # read-only first; the timeout applies to the next statement
        return [f"SET statement_timeout = {ms}", "SET transaction_read_only = on"]
    if fam == "mysql":
        return ["SET SESSION TRANSACTION READ ONLY", f"SET SESSION max_execution_time = {ms}"]
    if fam == "sqlserver":
        # SQL Server has no per-statement time cap in T-SQL; LOCK_TIMEOUT bounds blocking, and the connect/command
        # timeout (set by the driver) bounds the rest. No session-level read-only, so SELECT-only is the guard there.
        return [f"SET LOCK_TIMEOUT {ms}"]
    if fam == "oracle":
        return ["SET TRANSACTION READ ONLY"]
    # duckdb (the Explorer already runs read-only), snowflake, databricks, fabric and anything unknown:
    # no portable session statement here -- rely on the connect timeout and, for transformations, SELECT-only.
    return []


def check_select_only(sql: str) -> None:
    """Raise LiveSqlError unless `sql` is exactly one read-only SELECT (CTEs allowed, but no DML inside them, no
    FOR UPDATE / locking). Used for a transformation's author-supplied SQL before it is wrapped and run."""
    if not sql or not sql.strip():
        raise LiveSqlError("The SQL is empty.")
    try:
        statements = [s for s in sqlglot.parse(sql) if s is not None]
    except Exception as exc:  # noqa: BLE001
        raise LiveSqlError(f"Could not read the SQL: {exc}") from exc
    if len(statements) == 0:
        raise LiveSqlError("The SQL is empty.")
    if len(statements) > 1:
        raise LiveSqlError("Only a single SELECT statement is allowed -- remove anything after the first.")
    stmt = statements[0]
    if not isinstance(stmt, exp.Select):
        raise LiveSqlError(f"Only a SELECT is allowed here (got {type(stmt).__name__}). A transformation reads with a "
                           "SELECT; MagnifyData writes the result for you.")
    # DML hidden anywhere (e.g. inside a CTE: WITH x AS (DELETE ... RETURNING *) SELECT ...)
    for kind in (exp.Insert, exp.Update, exp.Delete, exp.Merge, exp.Create, exp.Drop, exp.Alter, exp.Command,
                 exp.TruncateTable):
        if list(stmt.find_all(kind)):
            raise LiveSqlError("The SELECT must only read -- it may not insert, update, delete, create, drop or alter.")
    # row locks (FOR UPDATE / FOR SHARE) take write locks on live rows
    if list(stmt.find_all(exp.Lock)):
        raise LiveSqlError("The SELECT may not lock rows (no FOR UPDATE / FOR SHARE).")
