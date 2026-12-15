"""
engines/sql_ops.py: the SQL pieces business rules and data-quality checks need, written for
EACH engine (they used to be PostgreSQL-only: ILIKE, make_interval, ::text, !~, double quotes everywhere).

One function per construct; the engine comes from the connection (`SourceConnection.dialect`, an engine id of the
registry). An engine that genuinely cannot express a construct raises `NotSupported` with one plain sentence --
never SQL that runs and answers something else.
"""
from __future__ import annotations

from typing import Optional


class NotSupported(ValueError):
    """This check cannot be expressed on this engine -- said in plain words."""


_MYSQL = {"mysql", "mariadb", "tidb", "singlestore", "planetscale", "oceanbase"}
_PG = {"postgresql", "cockroachdb", "yugabytedb", "timescaledb", "citus", "greenplum", "opengauss"}
_TSQL = {"sqlserver", "fabric"}
_NATIVE_ILIKE = _PG | {"snowflake", "databricks", "duckdb"}
_UNITS = {"days": "DAY", "hours": "HOUR", "weeks": "WEEK", "months": "MONTH", "years": "YEAR", "minutes": "MINUTE"}


def family(engine: Optional[str]) -> str:
    e = (engine or "postgresql").lower()
    if e in _MYSQL:
        return "mysql"
    if e in _PG:
        return "postgresql"
    if e in _TSQL:
        return "tsql"
    return e   # oracle, snowflake, databricks, duckdb ...


def q(name: str, engine: Optional[str]) -> str:
    """The column / table name quoted for the engine (an embedded quote character doubled)."""
    import source
    return source.quote_identifier(name, engine or "postgresql")


def ci_like(col_sql: str, param: str, engine: Optional[str]) -> str:
    """col matches the LIKE pattern :param, ignoring case."""
    if (engine or "postgresql") in _NATIVE_ILIKE:
        return f"{col_sql} ILIKE :{param}"
    return f"LOWER({col_sql}) LIKE LOWER(:{param})"


def ago(unit: str, param: str, engine: Optional[str]) -> str:
    """The moment :param <unit> before now (unit: minutes, hours, days, weeks, months, years)."""
    u = _UNITS.get(unit)
    if u is None:
        raise NotSupported(f"'{unit}' is not a time unit here.")
    f = family(engine)
    if f == "postgresql":
        return f"(NOW() - make_interval({unit} => :{param}))"
    if f == "mysql":
        return f"(NOW() - INTERVAL :{param} {u})"
    if f == "tsql":
        return f"DATEADD({u.lower()}, -:{param}, SYSDATETIME())"
    if f == "oracle":
        if u in ("MONTH", "YEAR"):
            return f"ADD_MONTHS(SYSTIMESTAMP, -:{param}{' * 12' if u == 'YEAR' else ''})"
        if u == "WEEK":
            return f"(SYSTIMESTAMP - NUMTODSINTERVAL(:{param} * 7, 'DAY'))"
        return f"(SYSTIMESTAMP - NUMTODSINTERVAL(:{param}, '{u}'))"
    if f == "snowflake":
        return f"DATEADD({u.lower()}, -:{param}, CURRENT_TIMESTAMP())"
    if f == "databricks":
        return f"TIMESTAMPADD({u}, -:{param}, CURRENT_TIMESTAMP())"
    if f == "duckdb":
        return f"(NOW() - to_{unit}(CAST(:{param} AS INTEGER)))"
    if f == "sqlite":
        if u == "WEEK":
            return f"datetime('now', '-' || (:{param} * 7) || ' days')"
        return f"datetime('now', '-' || :{param} || ' {unit}')"
    raise NotSupported(f"Time windows are not supported on {engine} yet.")


def as_date(param: str, engine: Optional[str]) -> str:
    """:param ('YYYY-MM-DD') as a date."""
    if family(engine) == "sqlite":
        return f"date(:{param})"
    if family(engine) == "oracle":
        return f"TO_DATE(:{param}, 'YYYY-MM-DD')"
    return f"CAST(:{param} AS DATE)"


def regex_mismatch(col_sql: str, param: str, engine: Optional[str]) -> str:
    """col (as text) does NOT match the regular expression :param."""
    f = family(engine)
    if f == "postgresql":
        return f"{col_sql}::text !~ :{param}"   # exactly as before
    if f == "mysql":
        return f"CAST({col_sql} AS CHAR) NOT REGEXP :{param}"
    if f == "oracle":
        return f"NOT REGEXP_LIKE(TO_CHAR({col_sql}), :{param})"
    if f == "snowflake":
        return f"NOT REGEXP_LIKE(TO_VARCHAR({col_sql}), :{param})"
    if f == "databricks":
        return f"NOT (CAST({col_sql} AS STRING) RLIKE :{param})"
    if f == "duckdb":
        return f"NOT regexp_matches(CAST({col_sql} AS VARCHAR), :{param})"
    if f == "sqlite":
        raise NotSupported("SQLite has no regular expressions -- this format check cannot run there "
                           "(an allowed-values or range check can).")
    if f == "tsql":
        raise NotSupported("SQL Server and Fabric have no regular expressions -- this format check cannot run there "
                           "(an allowed-values or range check can).")
    raise NotSupported(f"Format (regular-expression) checks are not supported on {engine} yet.")
