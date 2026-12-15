"""
database.py
============

PostgreSQL access layer for the BYOD metadata repository.

This module absorbs all `engine.connect()` / `connection.commit()` /
cursor-management boilerplate so that `metadata.py`, `metadata_populate.py`,
and friends never touch SQLAlchemy connection objects directly. Everything
above this layer just calls `fetch_one`, `fetch_all`, `execute`, or
`execute_many` with a SQL string and a params dict.

Design notes
------------
- One process-wide Engine, created lazily and cached (`get_engine`).
- All statements are executed through SQLAlchemy's `text()` construct with
  named (`:param`) bind parameters -- never raw string interpolation, to
  keep every caller safe from SQL injection by construction.
- `execute` / `execute_many` run inside an explicit transaction and commit
  on success, rolling back automatically if an exception is raised.
- `get_session()` is exposed as a context manager for the rare case where a
  caller needs multiple statements in a single transaction (e.g. writing
  table_metadata + column_metadata + snapshot atomically).
"""

from __future__ import annotations

import logging
import sys
from contextlib import contextmanager
from functools import lru_cache
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence

from sqlalchemy import create_engine, text
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import OperationalError, SQLAlchemyError

from config import Config, load_config

logger = logging.getLogger("byod.database")


# ---------------------------------------------------------------------------
# (.4): an unreachable METADATA database in one plain sentence
# ---------------------------------------------------------------------------
_UNREACHABLE_REASONS = {
    "host_unknown": "the name could not be looked up (is Docker Desktop running? is the host name right?)",
    "no_answer": "nothing answered on that port (is PostgreSQL running and listening there?)",
    "timed_out": "it did not answer in time (is PostgreSQL running? a firewall?)",
    "login_refused": "the user name or password was refused (check BYOD_DB_USER / BYOD_DB_PASSWORD in .env)",
    "database_not_found": "the server has no database of that name (check BYOD_DB_NAME)",
    "failed": "the connection failed (details in the log)",
}


class MetadataDatabaseUnreachable(SQLAlchemyError):
    """The metadata database could not be reached at all -- not a query error. Still a SQLAlchemyError, so every
    caller that handled database errors before handles this one; `reason` is a short code, str() the sentence."""

    def __init__(self, sentence: str, reason: str):
        super().__init__(sentence)
        self.sentence, self.reason = sentence, reason

    def __str__(self) -> str:
        return self.sentence


def _reason(exc: BaseException) -> str:
    text_ = str(exc).lower()
    if any(k in text_ for k in ("could not translate host name", "name or service not known",
                                "temporary failure in name resolution", "nodename nor servname")):
        return "host_unknown"
    if "connection refused" in text_ or "no route to host" in text_ or "network is unreachable" in text_:
        return "no_answer"
    if "timeout expired" in text_ or "timed out" in text_:
        return "timed_out"
    if "password authentication failed" in text_ or "no pg_hba.conf entry" in text_ or (
            "role \"" in text_ and "does not exist" in text_):
        return "login_refused"
    if "database \"" in text_ and "does not exist" in text_:
        return "database_not_found"
    return "failed"


def _open(engine: Engine) -> Connection:
    """engine.connect(), with a failure to CONNECT turned into MetadataDatabaseUnreachable (one sentence)."""
    try:
        return engine.connect()
    except OperationalError as exc:
        reason = _reason(exc)
        url = engine.url
        where = f"{url.host}:{url.port or 5432}/{url.database}"
        sentence = f"Cannot reach the metadata database at {where}: {_UNREACHABLE_REASONS[reason]}."
        logger.info("%s [%s]", sentence, str(exc).strip().splitlines()[0][:200])   # the sentence alone on screen
        raise MetadataDatabaseUnreachable(sentence, reason) from exc


def _plain_excepthook(exc_type, exc, tb, _previous=sys.excepthook):
    """A command that ends on an unreachable metadata database prints the sentence, not tracebacks; every other
    error keeps its traceback. Looks through `raise X from e` chains."""
    e, seen = exc, 0
    while e is not None and seen < 8:
        if isinstance(e, MetadataDatabaseUnreachable):
            print(e.sentence, file=sys.stderr)
            return
        e, seen = e.__cause__ or e.__context__, seen + 1
    _previous(exc_type, exc, tb)


sys.excepthook = _plain_excepthook


# ---------------------------------------------------------------------------
# Engine management
# ---------------------------------------------------------------------------
@lru_cache(maxsize=1)
def get_engine(config: Optional[Config] = None) -> Engine:
    """
    Return the process-wide SQLAlchemy Engine for the BYOD metadata repository.

    Cached so repeated calls (from any module) reuse the same connection
    pool instead of opening a new one per call. Pass an explicit `config`
    only in tests; production/local code should call `get_engine()` with no
    arguments and let it pull from `config.load_config()`.
    """
    cfg = config or load_config()
    logger.info(
        "Creating BYOD metadata engine -> %s:%s/%s",
        cfg.BYOD_DB_HOST,
        cfg.BYOD_DB_PORT,
        cfg.BYOD_DB_NAME,
    )
    return create_engine(
        cfg.database_url(),
        pool_size=cfg.BYOD_DB_POOL_SIZE,
        max_overflow=cfg.BYOD_DB_MAX_OVERFLOW,
        pool_timeout=cfg.BYOD_DB_POOL_TIMEOUT,
        pool_pre_ping=True,
        future=True,
    )


def reset_engine() -> None:
    """Dispose of and clear the cached engine (mainly for tests)."""
    try:
        get_engine.cache_clear()
    except Exception:  # pragma: no cover
        pass


@contextmanager
def get_session() -> Iterator[Connection]:
    """
    Context manager yielding a live Connection wrapped in a transaction.

    Commits on clean exit, rolls back and re-raises on exception. Use this
    when several statements must succeed or fail together; for a single
    statement, prefer `execute`/`fetch_one`/`fetch_all` instead.

    Example
    -------
    >>> with get_session() as conn:
    ...     conn.execute(text("INSERT INTO ..."), {...})
    ...     conn.execute(text("INSERT INTO ..."), {...})
    """
    engine = get_engine()
    conn = _open(engine)
    trans = conn.begin()
    try:
        yield conn
        trans.commit()
    except Exception:
        trans.rollback()
        raise
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Generic query helpers
# ---------------------------------------------------------------------------
def fetch_one(query: str, params: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    """
    Execute a SELECT and return the first row as a dict, or None if empty.

    Parameters
    ----------
    query : str
        SQL with named bind parameters, e.g. "SELECT * FROM t WHERE id = :id".
    params : dict, optional
        Bind parameter values.
    """
    engine = get_engine()
    try:
        with _open(engine) as conn:
            result = conn.execute(text(query), params or {})
            row = result.mappings().first()
            return dict(row) if row is not None else None
    except MetadataDatabaseUnreachable:
        raise
    except SQLAlchemyError:
        logger.exception("fetch_one failed for query: %s", query)
        raise


def fetch_all(query: str, params: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    """Execute a SELECT and return all rows as a list of dicts."""
    engine = get_engine()
    try:
        with _open(engine) as conn:
            result = conn.execute(text(query), params or {})
            return [dict(row) for row in result.mappings().all()]
    except MetadataDatabaseUnreachable:
        raise
    except SQLAlchemyError:
        logger.exception("fetch_all failed for query: %s", query)
        raise


def execute(query: str, params: Optional[Dict[str, Any]] = None) -> int:
    """
    Execute a single INSERT/UPDATE/DELETE/DDL statement in its own transaction.

    Returns the number of rows affected (when the driver reports it; -1 for
    statements such as DDL where rowcount is not meaningful).
    """
    engine = get_engine()
    try:
        with _open(engine) as conn, conn.begin():
            result = conn.execute(text(query), params or {})
            return result.rowcount if result.rowcount is not None else -1
    except MetadataDatabaseUnreachable:
        raise
    except SQLAlchemyError:
        logger.exception("execute failed for query: %s", query)
        raise


def execute_many(query: str, rows: Sequence[Dict[str, Any]]) -> int:
    """
    Execute the same parameterized statement once per row, in one transaction.

    This is the workhorse for bulk metadata writes (e.g. inserting one
    column_metadata row per discovered column, or one schema_audit_log row
    per detected drift). All rows succeed or none do.

    Returns the number of rows attempted (`len(rows)`); returns 0 immediately
    without opening a connection if `rows` is empty.
    """
    if not rows:
        return 0
    engine = get_engine()
    try:
        with _open(engine) as conn, conn.begin():
            conn.execute(text(query), list(rows))
        return len(rows)
    except MetadataDatabaseUnreachable:
        raise
    except SQLAlchemyError:
        logger.exception("execute_many failed for query: %s (rows=%d)", query, len(rows))
        raise


def table_exists(table_name: str, schema: str = "public") -> bool:
    """Convenience check used by setup scripts / health checks."""
    row = fetch_one(
        """
        SELECT 1 AS present
        FROM information_schema.tables
        WHERE table_schema = :schema AND table_name = :table_name
        """,
        {"schema": schema, "table_name": table_name},
    )
    return row is not None


def ping() -> bool:
    """Lightweight connectivity check for health endpoints / CLI diagnostics."""
    try:
        fetch_one("SELECT 1 AS ok")
        return True
    except SQLAlchemyError:
        return False


if __name__ == "__main__":  # pragma: no cover
    logging.basicConfig(level=logging.INFO)
    print("BYOD metadata DB reachable:", ping())
