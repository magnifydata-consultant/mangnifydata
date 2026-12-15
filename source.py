"""
source.py
=========

Represents the **source system** a tenant's `connection_metadata` row points
to -- NOT the BYOD metadata repository itself (that's `database.py`).

Responsibilities
-----------------
- Turn a `connection_metadata` row into something usable (THE one place a
  connection URL is built -- through the engine registry).
- Read a source's CATALOG -- tables, columns, primary and foreign keys --
  through its engine's QUERY PACK (pre-written SQL), one query per kind
  for the whole scope, over one connection. Engines without a pack yet (SQL
  Server, Oracle) fall back to SQLAlchemy's inspector, as before.
- Map source data types to BYOD target types.

replaced the inspector for PostgreSQL and MySQL. What discovery STORES is
unchanged: the same tables, the same columns and positions, the same type
labels (`engines/type_labels.py`), defaults, comments and keys -- proven
against the earlier code on rich fixtures and against the user's stored
workspace. `python source.py check-labels` compares a
workspace's stored labels with the new reading, read-only.

The Spark/JDBC path that used to live here was never called by anything and
was removed. Files and SaaS apps get their own transports later
downstream code keeps depending only on the same shapes.

Usage:
    python source.py test         --tenant-id <t> --connection-id <c>
    python source.py check-labels --tenant-id <t> [--connection-id <c>]
    python source.py catalog      --tenant-id <t> --connection-id <c>
"""

from __future__ import annotations

import os
import argparse
import editions
import json
import logging
import sys
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import bindparam, create_engine, inspect, text
from sqlalchemy.engine import URL, Engine

import credential_security
from engines import packs as _packs
from engines import registry as _registry
from engines import type_labels as _labels

logger = logging.getLogger("byod.source")


# ---------------------------------------------------------------------------
# Data structures
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class SourceConnection:
    """Everything needed to talk to a customer's source (or target) system.

    `dialect` is the engine id from the registry ("postgresql", "mysql", "sqlserver", "oracle") -- an alias in
    `connection_metadata.type` ("postgres", "mssql") resolves to it. The URL carries the password, so it is
    kept out of repr() (a logged SourceConnection never shows it)."""

    connection_id: str
    dialect: str
    sqlalchemy_url: str = field(repr=False)
    default_schema: Optional[str] = None
    # how to OPEN it, beyond the URL -- TLS and login-method driver arguments, built from the
    # registry's transport. open_engine() is the one place they are used.
    connect_args: Dict[str, Any] = field(default_factory=dict, repr=False, compare=False, hash=False)
    tls: Optional[str] = None            # the connection's TLS mode; None = not set (the driver's default)
    login_method: str = "password"
    # engines reached through their vendor's own driver -- (timeout) -> a DB-API connection
    dbapi_factory: Optional[Any] = field(default=None, repr=False, compare=False, hash=False)


@dataclass(frozen=True)
class ColumnInfo:
    """Normalized representation of a single discovered source column."""

    column_name: str
    ordinal_position: int
    data_type: str
    nullable: bool
    default_value: Optional[str] = None
    source_comment: Optional[str] = None
    is_primary_key: bool = False


# ---------------------------------------------------------------------------
# Type mapping
# ---------------------------------------------------------------------------
# Source data type -> BYOD target type. Deliberately conservative/coarse;
# unmapped types fall back to the original source type (never dropped).
SOURCE_TO_TARGET_TYPE_MAP = {
    # numeric
    "int": "int", "int2": "smallint", "int4": "int", "int8": "bigint",
    "integer": "int", "bigint": "bigint", "smallint": "smallint",
    "tinyint": "smallint", "numeric": "decimal", "decimal": "decimal",
    "float": "double", "float4": "float", "float8": "double",
    "double": "double", "double precision": "double", "real": "float",
    "money": "decimal",
    # text
    "varchar": "string", "character varying": "string", "text": "string",
    "char": "string", "character": "string", "nvarchar": "string",
    "clob": "string", "nchar": "string",
    # boolean
    "bool": "boolean", "boolean": "boolean", "bit": "boolean",
    # date/time
    "date": "date", "timestamp": "timestamp",
    "timestamp without time zone": "timestamp",
    "timestamp with time zone": "timestamp", "datetime": "timestamp",
    "datetime2": "timestamp", "time": "string",
    # binary / other
    "bytea": "binary", "blob": "binary", "json": "string", "jsonb": "string",
    "uuid": "string",
}


def map_data_type(source_type: str) -> str:
    """
    Map a source-system data type to its BYOD target type.

    Case-insensitive, whitespace-tolerant. Unknown types pass through
    unchanged so onboarding never silently loses type information -- an
    unmapped type is a signal for `metadata.py` to flag for review, not a
    reason to fail discovery.
    """
    if not source_type:
        return "string"
    key = source_type.strip().lower()
    # strip length/precision qualifiers, e.g. "varchar(255)" -> "varchar"
    base = key.split("(")[0].strip()
    return SOURCE_TO_TARGET_TYPE_MAP.get(base, base)




# ---------------------------------------------------------------------------
# Building the source connection
# ---------------------------------------------------------------------------
def build_source_connection(connection: Dict[str, Any]) -> SourceConnection:
    """
    Turn a `connection_metadata` row (dict) into a `SourceConnection`.

    Expects at minimum: connection_id, type, host, port, database, username,
    password (or secret_reference), schema (optional).

    The URL is built with SQLAlchemy's URL object, so a user name or password
    containing @ : / # % or spaces is escaped -- pasted into the string as it
    used to be, such a password broke the connection.
    """
    try:
        eng = _registry.resolve(connection.get("type"))
    except _registry.UnknownEngine:
        raise ValueError(
            f"Unsupported source type '{connection.get('type')}' for "
            f"connection_id={connection.get('connection_id')}"
        ) from None

    method = login_method_of(connection)
    if method not in eng.transport.login_methods:
        raise ValueError(f"The login method '{method}' is not offered for {eng.name} "
                         f"(offered: {', '.join(eng.transport.login_methods)}) -- connection_id="
                         f"{connection.get('connection_id')}")
    opts = connection_options(connection)
    tls = opts.get("tls")
    # (Phase 3): a direct database host may not be an internal address. Skipped for an SSH
    # tunnel (it legitimately resolves to localhost -- the tunnel's own SSH host is checked in files_remote) and when
    # there is no host (vendor drivers that use an account name, e.g. Snowflake). Allowlist: BYOD_ALLOW_INTERNAL_HOSTS.
    # OFF by default: a self-hosted install commonly has its database on the same machine or a private network, which
    # is legitimate. Turn on with BYOD_BLOCK_INTERNAL_DB_HOSTS=true to also refuse an internal DB host.
    _db_host = connection.get("host")
    if _db_host and not opts.get("ssh") and os.environ.get("BYOD_BLOCK_INTERNAL_DB_HOSTS", "false").strip().lower() == "true":
        import ssrf_guard
        ssrf_guard.check_host(_db_host)
    connect_args: Dict[str, Any] = {}
    if tls:
        if tls not in eng.transport.tls_modes:
            raise ValueError(f"TLS mode '{tls}' is not offered for {eng.name} (offered: "
                             f"{', '.join(eng.transport.tls_modes) or 'none yet'}) -- connection_id="
                             f"{connection.get('connection_id')}")
        connect_args.update(eng.transport.tls_args(tls, opts.get("tls_ca_file")))
    if eng.transport.dbapi is not None:   # a cloud data platform through its own driver
        method_, login = login_for(connection)
        row = dict(connection)
        dbapi = eng.transport.dbapi
        return SourceConnection(
            connection_id=connection["connection_id"], dialect=eng.id,
            sqlalchemy_url=f"{eng.transport.driver}://{connection.get('host') or opts.get('account') or ''}/"
                           f"{connection.get('database') or ''}",
            default_schema=eng.default_scope(connection), connect_args={}, tls=tls, login_method=method,
            dbapi_factory=lambda timeout=10: dbapi(row, opts, method_, login, timeout))
    port = connection.get("port")
    url_kw = dict(drivername=eng.transport.driver, username=connection.get("username") or None,
                  password=_resolve_credential(connection) or None, host=connection.get("host") or None,
                  port=int(port) if port not in (None, "") else None, database=connection.get("database") or None)
    if eng.transport.url_extra:          # the ODBC driver's name (SQL Server), the service name (Oracle)
        url_kw.update(eng.transport.url_extra(connection))
    if opts.get("ssh") and url_kw.get("host") and editions.enabled("ssh"):   # through an SSH jump host
        pass  # (full-version code removed in the open edition)
    url = URL.create(**url_kw)
    return SourceConnection(
        connection_id=connection["connection_id"],
        dialect=eng.id,
        sqlalchemy_url=url.render_as_string(hide_password=False),
        default_schema=eng.default_scope(connection),
        connect_args=connect_args,
        tls=tls,
        login_method=method,
    )


def login_for(connection: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
    """(method, every field of the login) -- decrypted only here, for opening the connection."""
    method = login_method_of(connection)
    login = dict((connection_options(connection).get("login") or {}))
    if connection.get("username"):
        login["username"] = connection["username"]
    if method == "password":
        login["password"] = _resolve_credential(connection)
    elif connection.get("credential_secret"):
        try:
            login.update(credential_security.decrypt_secret_fields(connection["credential_secret"]))
        except Exception as exc:  # noqa: BLE001
            logger.warning("The stored credential of '%s' could not be decrypted: %s", connection.get("connection_id"),
                           str(exc).splitlines()[0][:200])
            raise CredentialError(PLAIN_FAILURES["credential"]) from None
    return method, login


def login_method_of(connection: Dict[str, Any]) -> str:
    """The stored `authentication_type`, normalised; empty = password (every connection before)."""
    return (connection.get("authentication_type") or "password").strip().lower().replace(" ", "_")


def connection_options(connection: Dict[str, Any]) -> Dict[str, Any]:
    """`connection_metadata.options` as a dict. It is TEXT ("JSON preferred"); anything that is not a JSON
    object is logged and treated as no options -- never a reason to fail a connection."""
    raw = connection.get("options")
    if not raw:
        return {}
    if isinstance(raw, dict):
        return dict(raw)
    try:
        val = json.loads(raw)
    except (TypeError, ValueError):
        logger.warning("connection_metadata.options of '%s' is not JSON -- ignored", connection.get("connection_id"))
        return {}
    return val if isinstance(val, dict) else {}


class CredentialError(ValueError):
    """The stored credential cannot be read -- BYOD_CREDENTIAL_KEY missing, malformed, or not the key it was saved
    with. Its message is plain words; the cryptography detail goes to the log."""


def _resolve_credential(connection: Dict[str, Any]) -> Optional[str]:
    """
    Resolve the password to use for a connection.

    Prefers `secret_reference` when present (production pattern, tier 2 of
    Phase 1.5 -- still not wired to an actual secrets backend;
    this seam is unchanged by tier 1 below). Falls back to
    `connection_metadata.password`, which as tier 1
    may now be EITHER encrypted (`enc::` prefix) or legacy plaintext --
    `credential_security.decrypt_credential()` is the single place that
    distinction is handled, so this function (and everything downstream
    of it) never needs to know or care which kind a given row has.
    """
    secret_ref = connection.get("secret_reference")
    if secret_ref:
        logger.debug(
            "secret_reference '%s' present but no secret backend is configured; "
            "falling back to connection_metadata.password.",
            secret_ref,
        )
    try:
        return credential_security.decrypt_credential(connection.get("password"))
    except Exception as exc:  # noqa: BLE001
        logger.warning("The stored password of connection '%s' could not be decrypted: %s",
                       connection.get("connection_id"), str(exc).splitlines()[0][:200])
        raise CredentialError(PLAIN_FAILURES["credential"]) from None


def _engine_of(source: SourceConnection) -> Optional[_registry.Engine]:
    try:
        return _registry.resolve(source.dialect)
    except _registry.UnknownEngine:
        return None


def _scope_schema(source: SourceConnection) -> Optional[str]:
    if source.default_schema:
        eng = _engine_of(source)
        if eng and eng.dialect.identifier_case == "upper" and not source.default_schema.startswith('"'):
            return source.default_schema.upper()   # Snowflake: unquoted names are upper-case
        return source.default_schema
    return "public" if source.dialect == "postgresql" else "dbo"


# ---------------------------------------------------------------------------
# The catalog -- one reading of a source's tables, columns and keys
# ---------------------------------------------------------------------------
class Catalog:
    """What discovery reads from one source, for one scope (schema / database). Built once; every
    discover_* answer for every table comes from it."""

    def __init__(self, source: SourceConnection, schema: Optional[str], via: str):
        self.source = source
        self.schema = schema
        self.via = via                                  # "query pack <name>" | "inspector"
        self._tables: List[str] = []
        self._columns: Dict[str, List[ColumnInfo]] = {}
        self._pks: Dict[str, List[str]] = {}
        self._fks: Dict[str, List[Dict[str, Any]]] = {}

    def table_names(self) -> List[str]:
        return list(self._tables)

    def columns(self, table_name: str) -> List[ColumnInfo]:
        return list(self._columns.get(table_name, []))

    def primary_keys(self, table_name: str) -> List[str]:
        return list(self._pks.get(table_name, []))

    def foreign_keys(self, table_name: str) -> List[Dict[str, Any]]:
        return [dict(fk) for fk in self._fks.get(table_name, [])]


def _pack_catalog(source: SourceConnection, eng: _registry.Engine, schema: str) -> Catalog:
    pack = eng.dialect.pack
    cat = Catalog(source, schema, f"query pack {pack}")
    db = _sqlalchemy_engine(source)
    try:
        with db.connect() as c:
            res = _packs.run_many(pack, ("tables", "columns", "primary_keys", "foreign_keys", "comments", "enums"),
                                  c, schemas=[schema])
    finally:
        db.dispose()
    for name in ("tables", "columns"):
        if not res[name].supported:
            raise _packs.PackError(f"the {pack} pack cannot answer '{name}': {res[name].reason}")
    # an engine that cannot list key columns (Snowflake) -> no declared keys, said in the registry
    for name in ("primary_keys", "foreign_keys"):
        if not res[name].supported:
            res[name] = _packs.PackResult(name, True, rows=[])

    kinds = {r["table_name"]: r["table_kind"] for r in res["tables"].rows}
    cat._tables = sorted(set(kinds))
    for r in res["primary_keys"].rows:
        cat._pks.setdefault(r["table_name"], []).append(r["column_name"])
    for r in res["foreign_keys"].rows:
        fks = cat._fks.setdefault(r["table_name"], [])
        if not fks or fks[-1]["_name"] != r["constraint_name"]:
            fks.append({"_name": r["constraint_name"], "constrained_columns": [], "referred_table": r["referenced_table"],
                        "referred_columns": []})
        fks[-1]["constrained_columns"].append(r["column_name"])
        fks[-1]["referred_columns"].append(r["referenced_column"])
    for t, fks in cat._fks.items():
        cat._fks[t] = [{k: v for k, v in fk.items() if k != "_name"} for fk in fks]
    comments = {(r["table_name"], r["column_name"]): r["comment"]
                for r in (res["comments"].rows if res["comments"].supported else []) if r["column_name"] is not None}
    enum_labels = {(r["table_name"], r["column_name"]): [x for x in (r["allowed_values"] or "").split(", ")]
                   for r in (res["enums"].rows if res["enums"].supported else [])}

    position: Dict[str, int] = {}
    for r in res["columns"].rows:
        t = r["table_name"]
        if t not in kinds:
            continue
        position[t] = position.get(t, 0) + 1
        is_view = kinds[t] == "view"
        if eng.dialect.type_labels == "postgresql":
            label = _labels.postgresql_label(r, enum_labels.get((t, r["column_name"])))
            default = _labels.postgresql_default(r["column_default"], schema)
            nullable = bool(r["is_nullable"])
            comment = comments.get((t, r["column_name"]))
        elif eng.dialect.type_labels == "mysql":
            label = _labels.mysql_label(r, is_view=is_view)
            default = _labels.mysql_default(r["column_default"], r["data_type"], is_view)
            nullable = _labels.mysql_nullable(r["is_nullable"], is_view)
            comment = None if is_view else comments.get((t, r["column_name"]))
        else:  # a pack without a label rule: the engine's own type
            label, default, nullable = r["data_type"], r["column_default"], bool(r["is_nullable"])
            comment = comments.get((t, r["column_name"]))
        cat._columns.setdefault(t, []).append(ColumnInfo(
            column_name=r["column_name"], ordinal_position=position[t], data_type=label, nullable=nullable,
            default_value=default, source_comment=comment,
            is_primary_key=r["column_name"] in set(cat._pks.get(t, [])),
        ))
    return cat


def _inspector_catalog(source: SourceConnection, schema: str) -> Catalog:
    """The fallback for engines without a query pack yet -- what discovery did before."""
    cat = Catalog(source, schema, "inspector")
    db = _sqlalchemy_engine(source)
    try:
        inspector = inspect(db)
        tables = inspector.get_table_names(schema=schema)
        views: List[str] = []
        try:
            views = inspector.get_view_names(schema=schema)
        except NotImplementedError:  # pragma: no cover - dialect dependent
            pass
        cat._tables = sorted(set(tables) | set(views))
        for t in cat._tables:
            try:
                pk = inspector.get_pk_constraint(t, schema=schema)
                cat._pks[t] = list(pk.get("constrained_columns") or [])
            except Exception:  # noqa: BLE001
                logger.warning("Primary-key discovery failed for table '%s' on connection '%s'; defaulting to no "
                               "primary key.", t, source.connection_id, exc_info=True)
                cat._pks[t] = []
            try:
                cat._fks[t] = [{"constrained_columns": fk.get("constrained_columns") or [],
                                "referred_table": fk.get("referred_table"),
                                "referred_columns": fk.get("referred_columns") or []}
                               for fk in inspector.get_foreign_keys(t, schema=schema) if fk.get("referred_table")]
            except Exception:  # noqa: BLE001
                logger.warning("Foreign-key discovery failed for table '%s' on connection '%s'; defaulting to no "
                               "declared foreign keys.", t, source.connection_id, exc_info=True)
                cat._fks[t] = []
            pks = set(cat._pks[t])
            cat._columns[t] = [
                ColumnInfo(column_name=col["name"], ordinal_position=pos, data_type=str(col["type"]),
                           nullable=bool(col.get("nullable", True)),
                           default_value=(str(col["default"]) if col.get("default") is not None else None),
                           source_comment=col.get("comment"), is_primary_key=col["name"] in pks)
                for pos, col in enumerate(inspector.get_columns(t, schema=schema), start=1)
            ]
    finally:
        db.dispose()
    return cat


def read_catalog(source: SourceConnection) -> Catalog:
    """Read the source's tables, columns and keys for its scope -- through the engine's query pack (one query per
    kind, one connection), or the inspector for an engine without a pack yet."""
    eng = _engine_of(source)
    schema = _scope_schema(source)
    if eng and _packs.supports(eng.dialect.pack, "columns"):
        return _pack_catalog(source, eng, schema)
    return _inspector_catalog(source, schema)


# ---------------------------------------------------------------------------
# Discovery -- the per-table functions callers have always used
# ---------------------------------------------------------------------------
def discover_tables(source: SourceConnection, catalog: Optional[Catalog] = None) -> List[str]:
    """Table and view names available at the source (sorted)."""
    return (catalog or read_catalog(source)).table_names()


def discover_columns(source: SourceConnection, table_name: str, catalog: Optional[Catalog] = None) -> List[ColumnInfo]:
    """Column-level metadata for one source table. Pass `catalog` when looping over many tables."""
    return (catalog or read_catalog(source)).columns(table_name)


def discover_primary_keys(source: SourceConnection, table_name: str, catalog: Optional[Catalog] = None) -> List[str]:
    """The primary-key column(s) of a source table, in key order, where the source declares one."""
    return (catalog or read_catalog(source)).primary_keys(table_name)


def discover_foreign_keys(
    source: SourceConnection,
    table_name: str,
    catalog: Optional[Catalog] = None,
) -> List[Dict[str, Any]]:
    """
    Discover REAL foreign-key constraints declared on a source table, where
    the source database actually has them defined.

    Returns a list of dicts, one per FK constraint:
      {"constrained_columns": [...], "referred_table": str, "referred_columns": [...]}

    Note this only finds FKs the source database KNOWS about via actual
    constraints. Many real-world schemas have logical relationships
    (orders.customer_id -> customer.customer_id) without a declared FK
    constraint -- those require name-based inference instead, which is
    relationships.py's job, not this function's. This function is the
    high-confidence half of relationship discovery; naming heuristics are
    the lower-confidence half.
    """
    return (catalog or read_catalog(source)).foreign_keys(table_name)


# ---------------------------------------------------------------------------
# Reading data -- dialect-aware quoting and row limits
# ---------------------------------------------------------------------------
def quote_identifier(name: str, dialect: str) -> str:
    """
    Dialect-aware identifier quoting, from the engine registry. MySQL uses
    backticks (double-quoted identifiers are a syntax error under its
    default SQL mode); PostgreSQL, SQL Server and Oracle the ANSI double
    quote. A quote character inside the name is doubled, so a name such as
    quote"d stays one identifier. Unknown dialects (e.g. "duckdb") get the
    ANSI double quote.
    """
    try:
        d = _registry.resolve(dialect).dialect
        q_open, q_close = d.quote_open, d.quote_close
    except _registry.UnknownEngine:
        q_open = q_close = '"'
    return f"{q_open}{name.replace(q_close, q_close * 2)}{q_close}"


def qualified_table_name(source: SourceConnection, table_name: str) -> str:
    """Shared schema-qualification logic -- used anywhere a caller needs to build custom SQL against a source table."""
    schema = _scope_schema(source)
    if not schema:
        return quote_identifier(table_name, source.dialect)
    return f"{quote_identifier(schema, source.dialect)}.{quote_identifier(table_name, source.dialect)}"


def _limited_select_all(source: SourceConnection, qualified: str) -> str:
    eng = _engine_of(source)
    style = eng.dialect.limit_style if eng else "limit"
    if style == "top":
        return f"SELECT TOP (:limit) * FROM {qualified}"
    if style == "fetch_first":
        return f"SELECT * FROM {qualified} FETCH FIRST :limit ROWS ONLY"
    return f"SELECT * FROM {qualified} LIMIT :limit"


def _rows(conn, sql: str, params: Optional[Dict[str, Any]] = None,
          expanding: Optional[List[str]] = None) -> Tuple[List[str], List[tuple]]:
    """one way to run a statement on ANY open connection -- a SQLAlchemy connection, or a
    platform's own driver (engines/dbapi.py: Snowflake, Databricks, Fabric, DuckDB). Before the counts
    behind business rules and data-quality checks (and the data preview) only worked on SQLAlchemy connections."""
    if hasattr(conn, "run_pack_sql"):
        return conn.run_pack_sql(sql, dict(params or {}), list(expanding or []))
    stmt = text(sql)
    for name in expanding or []:
        stmt = stmt.bindparams(bindparam(name, expanding=True))
    res = conn.execute(stmt, params or {})
    return list(res.keys()), [tuple(r) for r in res.fetchall()]


def fetch_sample_rows(source: SourceConnection, table_name: str, limit: int = 10) -> List[Dict[str, Any]]:
    """
    Fetch up to `limit` sample rows from a source table -- for preview/demo
    purposes (e.g. a UI "preview data" feature paired with security.py's
    masking). Not intended for bulk data movement; see ingestion.py for that.
    Quoting and the row limit follow the engine (it used to write
    PostgreSQL's quotes for every engine, which MySQL refuses).
    """
    engine = _sqlalchemy_engine(source)
    try:
        sql = _limited_select_all(source, qualified_table_name(source, table_name))
        with engine.connect() as conn:
            cols, rows = _rows(conn, sql, {"limit": int(limit)})
            return [dict(zip(cols, r)) for r in rows]
    finally:
        engine.dispose()


def execute_scalar(
    source: SourceConnection,
    sql: str,
    params: Optional[Dict[str, Any]] = None,
    expanding_params: Optional[List[str]] = None,
) -> Any:
    """
    Generic parameterized scalar query executor against a live source
    connection. Used by data_quality.py, whose rule types need more varied
    queries (subqueries, aggregates, cross-table EXISTS checks) than
    count_rows()'s single WHERE-clause shape covers.

    SAME SAFETY CONTRACT AS count_rows(): `sql` may only contain column/
    table identifiers and bound-parameter placeholders -- never raw values
    spliced into the string. This function trusts its caller on that
    contract; see data_quality.py's rule compiler for where it's upheld.
    """
    engine = _sqlalchemy_engine(source)
    try:
        with engine.connect() as conn:
            _, rows = _rows(conn, sql, params, expanding_params)
            return rows[0][0] if rows else None
    finally:
        engine.dispose()


def count_rows(
    source: SourceConnection,
    table_name: str,
    where_sql: Optional[str] = None,
    params: Optional[Dict[str, Any]] = None,
    expanding_params: Optional[List[str]] = None,
) -> Dict[str, int]:
    """
    Returns {"total": N, "matched": M} -- total row count, and the count
    matching an optional WHERE-clause fragment. Used by business_rules.py to
    evaluate a rule's structured conditions against real source data.

    SAFETY CONTRACT: `where_sql` may only contain column identifiers and
    bound-parameter placeholders (:name) -- never raw values spliced into
    the string. All values must travel through `params` (bound, never
    interpolated), and any IN/NOT IN parameter name must be listed in
    `expanding_params` so SQLAlchemy binds it as a list correctly. This
    function trusts its caller on that contract; it does not itself
    validate identifiers or sanitize values -- see
    business_rules._compile_conditions, the only place that contract is
    upheld today, for how a condition becomes safe SQL in the first place.

    The table name is quoted for the engine. NOTE: the WHERE fragments
    business_rules.py writes are still PostgreSQL SQL (double quotes, ILIKE,
    make_interval) -- recorded, not changed here.
    """
    engine = _sqlalchemy_engine(source)
    try:
        qualified = qualified_table_name(source, table_name)
        with engine.connect() as conn:
            total = _rows(conn, f"SELECT COUNT(*) FROM {qualified}")[1][0][0]
            matched = total
            if where_sql:
                matched = _rows(conn, f"SELECT COUNT(*) FROM {qualified} WHERE {where_sql}", params,
                                expanding_params)[1][0][0]
        return {"total": int(total), "matched": int(matched)}
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# Engines
# ---------------------------------------------------------------------------
def open_engine(source: SourceConnection, timeout_seconds: int = 10) -> Engine:
    """
    THE ONE WAY any module opens a source or target
    connection. Everything about HOW it is opened -- the driver's TLS
    arguments, the login method's arguments, the connect timeout, and later
    an SSH tunnel or an installed agent -- travels inside the SourceConnection
    and is applied here, so nothing downstream knows (choke point). A
    guard test fails if any module opens a source connection another way.
    """
    if getattr(source, "dbapi_factory", None) is not None:
        from engines.dbapi import DbapiEngine
        e = _registry.get(source.dialect)
        return DbapiEngine(lambda: source.dbapi_factory(timeout_seconds), e.transport.paramstyle, e.id)
    args = dict(getattr(source, "connect_args", None) or {})
    eng = _registry.for_url(source.sqlalchemy_url)
    if eng and eng.transport.timeout_arg:
        args[eng.transport.timeout_arg] = timeout_seconds
    return create_engine(source.sqlalchemy_url, pool_pre_ping=True, future=True, connect_args=args)


def _sqlalchemy_engine(source: SourceConnection) -> Engine:
    """Create a short-lived engine against the *source* system (not BYOD's DB)."""
    return open_engine(source)


def create_engine_with_timeout(sqlalchemy_url: str, timeout_seconds: int = 10) -> Engine:
    """
    kept for a bare URL only. A connection's TLS and login arguments are NOT in its URL -- every module
    opens connections with open_engine(src) instead; this no longer has a caller outside the tests.

    THE single place any module builds a SQLAlchemy engine against an
    external connection (source or target) -- found necessary from a real
    user report: with no connect timeout anywhere, an unreachable/
    misconfigured host (wrong hostname inside a container, firewall
    silently dropping packets rather than refusing -- exactly the kind of
    thing Docker networking on Windows can produce) can hang a connection
    attempt indefinitely rather than failing fast. That left an ingestion
    run stuck at status='running' forever with zero etl_run_logs rows,
    because the process was still blocked, not crashed -- ingestion.py's
    own try/except (added the same day this was found) can't help a hang
    it never gets control back from.

    the timeout keyword now comes from the engine registry, so MySQL
    gets one too (PyMySQL's connect_timeout -- an unreachable MySQL host
    used to hang a run exactly as PostgreSQL did before). Engines whose
    driver keyword is not known (SQL Server, Oracle -- untested) still get
    no connect_args.
    """
    connect_args: Dict[str, Any] = {}
    eng = _registry.for_url(sqlalchemy_url)
    if eng and eng.transport.timeout_arg:
        connect_args[eng.transport.timeout_arg] = timeout_seconds
    return create_engine(sqlalchemy_url, pool_pre_ping=True, future=True, connect_args=connect_args)


# ---------------------------------------------------------------------------
# Testing a connection -- in plain words
# ---------------------------------------------------------------------------
# (code, what a person reads). Driver detail goes to the server log only, never to a page.
PLAIN_FAILURES = {
    "config": "The connection's settings are incomplete or not valid here.",
    "credential": "The stored credential could not be read: the server's BYOD_CREDENTIAL_KEY is missing, or it is "
                  "not the key the credential was saved with.",
    "driver_missing": "The driver for this server type is not installed in this installation.",
    "host_unknown": "The server address could not be found: check the host name.",
    "no_answer": "The server didn't answer: check the address, the port and any firewall.",
    "timed_out": "The server did not answer in time: check the address, the port and any firewall.",
    "login_refused": "The server refused the login: check the user name and password, and that this user may "
                     "connect from here.",
    "database_not_found": "The server has no database with that name (or this login may not see it).",
    "tls_unavailable": "The server does not offer an encrypted (TLS) connection, but this connection requires one.",
    "certificate": "The server's certificate could not be checked (certificate problem): check the certificate "
                   "authority file, or use 'require' instead of 'verify'.",
    "service_not_ready": "The server answered, but its database service is not ready (or the service name is "
                         "wrong): if the server was just started, wait a minute and try again; otherwise check the "
                         "service name.",
    "failed": "The connection failed. The details are in the server log.",
}


def classify_failure(exc: BaseException) -> str:
    """The plain-words code for a connection failure (PLAIN_FAILURES), from the exception chain."""
    chain, e = [], exc
    while e is not None and len(chain) < 6:
        chain.append(e)
        e = getattr(e, "orig", None) or e.__cause__ or e.__context__
    names = " ".join(type(x).__name__ for x in chain)
    text_ = " ".join(str(x) for x in chain).lower()
    codes = {x.args[0] for x in chain if getattr(x, "args", None) and isinstance(x.args[0], int)}
    if ("NoSuchModuleError" in names or "ModuleNotFoundError" in names or "can't load plugin" in text_
            or "can't open lib" in text_ or "data source name not found" in text_
            or "libodbc" in text_ or "cannot open shared object file" in text_):
        return "driver_missing"
    # an Oracle still starting (or a wrong service name): DPY-6001 / ORA-12514, ORA-01033, ORA-12528
    if any(k in text_ for k in ("is not registered with the listener", "ora-12514", "ora-01033", "ora-12528",
                                "initialization or shutdown in progress")):
        return "service_not_ready"
    if any(k in text_ for k in ("certificate verify failed", "certificate", "root certificate file")):
        return "certificate"
    if any(k in text_ for k in ("server does not support ssl", "ssl is not enabled", "ssl is required but",
                                "ssl connection is required")) or 2026 in codes:
        return "tls_unavailable"
    if any(k in text_ for k in ("incorrect username or password", "jwt token is invalid", "invalid access token",
                                "login failed for user", "aadsts", "250001", "390100", "390144")):
        return "login_refused"
    if any(k in text_ for k in ("password authentication failed", "access denied for user", "no pg_hba.conf entry",
                                "role \"", "authentication failed")) or 1045 in codes:
        return "login_refused"
    if ("database" in text_ and "does not exist" in text_) or "unknown database" in text_ or 1049 in codes:
        return "database_not_found"
    if "timeout expired" in text_ or "timed out" in text_:
        return "timed_out"
    if any(k in text_ for k in ("could not translate host name", "name or service not known", "getaddrinfo",
                                "nodename nor servname", "name resolution", "unknown host")):
        return "host_unknown"
    if any(k in text_ for k in ("connection refused", "can't connect to mysql server", "could not connect",
                                "no route to host", "network is unreachable")) or 2003 in codes:
        return "no_answer"
    return "failed"


def test_connection(connection: Dict[str, Any], timeout_seconds: int = 10) -> Dict[str, Any]:
    """READ-ONLY. Open the connection the one way (open_engine) and run its pack's `test`, `session_encrypted`,
    `can_write` and `list_scopes`. Returns, in plain words:
      ok, problem (a PLAIN_FAILURES code or None), message, encrypted (True / False / None = unknown),
      can_write, write_reason, scopes (what the login can use), warnings (a SOURCE login that can write; the
      connection's scope not among the usable ones; TLS not in use).
    Never raises for a connection problem; the driver's own message goes to the server log only."""
    out: Dict[str, Any] = {"ok": False, "problem": None, "message": None, "encrypted": None, "can_write": None,
                           "write_reason": None, "scopes": [], "warnings": [], "engine": None, "checked": False}
    cid = connection.get("connection_id")
    try:
        src = build_source_connection(connection)
        eng = _registry.get(src.dialect)
        out["engine"] = eng.name
    except CredentialError:
        out.update(problem="credential", message=PLAIN_FAILURES["credential"])
        return out
    except Exception as exc:  # noqa: BLE001
        pass  # (full-version code removed in the open edition)
        logger.warning("Connection '%s' could not be prepared: %s", cid, exc)
        out.update(problem="config", message=f"{PLAIN_FAILURES['config']} {exc}" if isinstance(exc, ValueError)
                   else PLAIN_FAILURES["config"])
        return out
    pack = eng.dialect.pack
    db = None
    try:
        db = open_engine(src, timeout_seconds=timeout_seconds)
        with db.connect() as c:
            if pack and _packs.supports(pack, "test"):
                _packs.run(pack, "test", c)
            else:
                c.execute(text("SELECT 1"))
            out["ok"] = True
            if not pack:   # (.8): the headline in words -- never a raw None
                out["message"] = (f"The connection works (login only: deeper checks are not available for "
                                  f"{eng.name} yet).")
                return out
            out["checked"] = True
            schema = _scope_schema(src)
            # (.7): each optional check on its own -- one that fails (e.g. a privilege a plain
            # reader lacks) is said in words and the others still run; never the whole catalog lost
            def _optional(label, fn):
                try:
                    fn()
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Connection test of '%s': %s could not be checked: %s", cid, label,
                                   str(exc).strip().splitlines()[0][:300] if str(exc).strip() else type(exc).__name__)
                    out["warnings"].append(f"{label[0].upper() + label[1:]} could not be checked (this login may "
                                           f"not be allowed to see it). The details are in the server log.")
                    try:
                        c.rollback()
                    except Exception:  # noqa: BLE001
                        pass

            def _enc():
                enc = _packs.run(pack, "session_encrypted", c)
                if enc.supported and enc.rows:
                    out["encrypted"] = bool(enc.rows[0]["encrypted"])

            def _write():
                cw = _packs.run(pack, "can_write", c, schemas=[schema])
                if cw.supported and cw.rows:
                    out["can_write"], out["write_reason"] = bool(cw.rows[0]["can_write"]), cw.rows[0]["reason"]

            def _scopes():
                sc = _packs.run(pack, "list_scopes", c)
                if sc.supported:
                    out["scopes"] = [r["scope_name"] for r in sc.rows]
                    if schema not in out["scopes"]:
                        out["warnings"].append(f"The scope '{schema}' was not found, or this login cannot use it.")
            _optional("encryption", _enc)
            _optional("write access", _write)
            _optional("the usable scopes", _scopes)
    except Exception as exc:  # noqa: BLE001
        code = classify_failure(exc)
        # one line in the log (the driver's own first line, for whoever reads the server log), the full
        # traceback only at debug level -- never on a page
        logger.warning("Connection test of '%s' failed (%s): %s", cid, code, str(exc).strip().splitlines()[0][:300])
        logger.debug("Connection test of '%s' -- full detail", cid, exc_info=True)
        if not out["ok"]:
            out.update(problem=code, message=PLAIN_FAILURES[code])
            return out
        out["warnings"].append("The login works, but reading the catalog failed. The details are in the server log.")
    finally:
        if db is not None:
            db.dispose()
    role = (connection.get("connection_role") or "SOURCE").upper()
    if role == "SOURCE" and out["can_write"]:
        out["warnings"].append(f"This login can change data ({out['write_reason']}). For a source, a read-only "
                               f"login is recommended.")
    if out["encrypted"] is False:
        out["warnings"].append("This connection is not encrypted (no TLS)." if src.tls in (None, "off", "prefer")
                               else "This connection should be encrypted but is not.")
    out["message"] = "The connection works."
    return out


# ---------------------------------------------------------------------------
# CLI -- read-only checks
# ---------------------------------------------------------------------------
def check_labels(tenant_id: str, connection_id: Optional[str] = None) -> Dict[str, Any]:
    """READ-ONLY. For every active SOURCE connection of the tenant whose engine has a query pack: read the
    catalog the new way and compare each column's type label with what `column_metadata` has stored -- the
    value schema-drift detection compares. Writes nothing."""
    import database
    sql = ("SELECT * FROM connection_metadata WHERE tenant_id = :t AND active_flag = TRUE "
           "AND COALESCE(connection_role, 'SOURCE') = 'SOURCE'")
    params: Dict[str, Any] = {"t": tenant_id}
    if connection_id:
        sql += " AND connection_id = :c"
        params["c"] = connection_id
    out: Dict[str, Any] = {"connections": [], "differences": 0}
    for conn in database.fetch_all(sql + " ORDER BY connection_id", params):
        rep: Dict[str, Any] = {"connection_id": conn["connection_id"], "compared": 0, "differences": [],
                               "not_found": 0, "problem": None, "via": None}
        try:
            src = build_source_connection(conn)
            eng = _engine_of(src)
            if not (eng and _packs.supports(eng.dialect.pack, "columns")):
                rep["problem"] = f"no query pack for engine '{src.dialect}' -- discovery is unchanged for it"
                out["connections"].append(rep)
                continue
            cat = read_catalog(src)
            rep["via"] = cat.via
        except Exception as exc:  # noqa: BLE001 -- reported, the other connections are still checked
            rep["problem"] = f"could not read the source: {str(exc).splitlines()[0][:200]}"
            out["connections"].append(rep)
            continue
        stored = database.fetch_all(
            "SELECT t.table_name, c.column_name, c.data_type FROM column_metadata c JOIN table_metadata t "
            "ON t.table_id = c.table_id WHERE t.connection_id = :c AND t.active_flag = TRUE",
            {"c": conn["connection_id"]})
        fresh = {(t, col.column_name): col.data_type for t in cat.table_names() for col in cat.columns(t)}
        for r in stored:
            key = (r["table_name"], r["column_name"])
            if key not in fresh:
                rep["not_found"] += 1
                continue
            rep["compared"] += 1
            if (r["data_type"] or "").strip().lower() != (fresh[key] or "").strip().lower():
                rep["differences"].append({"table": key[0], "column": key[1], "stored": r["data_type"],
                                           "new": fresh[key]})
        out["differences"] += len(rep["differences"])
        out["connections"].append(rep)
    return out


def test_report_lines(connection_id: str, r: Dict[str, Any]) -> List[str]:
    """(.8): the connection test as plain lines -- never a raw None. Pure."""
    lines = [f"{connection_id} ({r.get('engine') or 'unknown engine'}): {r.get('message') or 'No result.'}"]
    if not r.get("ok"):
        return lines
    if not r.get("checked"):
        lines.append(f"  encryption, write access and usable scopes: not checked (no query pack for "
                     f"{r.get('engine') or 'this engine'} yet)")
    else:
        word = {True: "yes", False: "no", None: "could not be checked"}
        write = word[r.get("can_write")]
        if r.get("can_write") is not None and r.get("write_reason"):
            write += f" ({r['write_reason']})"
        lines.append(f"  encrypted: {word[r.get('encrypted')]}; can write: {write}; "
                     f"usable scopes: {', '.join(r.get('scopes') or []) or 'none found'}")
    lines += [f"  WARNING: {w}" for w in r.get("warnings") or []]
    return lines


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(description="Source catalog tools (read-only).")
    sub = p.add_subparsers(dest="cmd", required=True)
    c1 = sub.add_parser("check-labels", help="compare stored type labels with a fresh reading -- writes nothing")
    c1.add_argument("--tenant-id", required=True)
    c1.add_argument("--connection-id")
    c3 = sub.add_parser("test", help="test one connection, in plain words -- writes nothing")
    c3.add_argument("--tenant-id", required=True)
    c3.add_argument("--connection-id", required=True)
    c2 = sub.add_parser("catalog", help="show what discovery reads for one connection -- writes nothing")
    c2.add_argument("--tenant-id", required=True)
    c2.add_argument("--connection-id", required=True)
    a = p.parse_args(argv)
    if a.cmd == "check-labels":
        r = check_labels(a.tenant_id, a.connection_id)
        for c in r["connections"]:
            if c["problem"]:
                print(f"{c['connection_id']}: {c['problem']}")
                continue
            print(f"{c['connection_id']} ({c['via']}): {c['compared']} column(s) compared, "
                  f"{len(c['differences'])} different, {c['not_found']} stored column(s) not found at the source")
            for d in c["differences"][:50]:
                print(f"    {d['table']}.{d['column']}: stored '{d['stored']}', new reading '{d['new']}'")
        print("RESULT: no differences -- discovery will see no type drift" if not r["differences"]
              else f"RESULT: {r['differences']} difference(s) -- do not run discovery; send this output")
        return 0 if not r["differences"] else 1
    if a.cmd == "test":
        import database
        conn = database.fetch_one("SELECT * FROM connection_metadata WHERE connection_id = :c AND tenant_id = :t",
                                  {"c": a.connection_id, "t": a.tenant_id})
        if not conn:
            print(f"{a.connection_id}: no such connection in tenant {a.tenant_id}")
            return 2
        if (conn.get("type") or "").lower() == "files":   # (.10): the right command, in words
            print(f"{a.connection_id}: this is a FILE connection -- this command tests databases. Test its location "
                  f"with: python files.py test-location --tenant-id {a.tenant_id} --connection-id {a.connection_id} "
                  f"--admin <your e-mail>")
            return 2
        r = test_connection(conn)
        r["engine"] = r.get("engine") or conn.get("type")
        for line in test_report_lines(a.connection_id, r):
            print(line)
        return 0 if r["ok"] else 1
    import governance
    try:   # an unknown or inactive connection in words, never a traceback
        conn = governance.require_active_connection(a.connection_id, a.tenant_id)
    except governance.ConnectionUnavailableError as exc:
        print(f"{a.connection_id}: this connection cannot be used here ({str(exc).split(': ', 1)[-1]}).")
        return 2
    try:
        cat = read_catalog(build_source_connection(conn))
    except Exception as exc:  # noqa: BLE001 -- (.8): one plain sentence, the driver's line to the log
        code = classify_failure(exc)
        logger.warning("Catalog of '%s' failed (%s): %s", a.connection_id, code,
                       str(exc).strip().splitlines()[0][:300] if str(exc).strip() else type(exc).__name__)
        print(f"{a.connection_id}: {PLAIN_FAILURES[code]}")
        return 1
    print(f"{a.connection_id}: {len(cat.table_names())} table(s)/view(s) in scope '{cat.schema}', read via {cat.via}")
    for t in cat.table_names():
        cols = cat.columns(t)
        print(f"  {t}: {len(cols)} column(s), primary key {cat.primary_keys(t) or '-'}, "
              f"{len(cat.foreign_keys(t))} foreign key(s)")
    return 0


if __name__ == "__main__":  # pragma: no cover
    logging.basicConfig(level=logging.WARNING)
    sys.exit(main())
