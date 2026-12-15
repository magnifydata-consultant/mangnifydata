"""
explorer_service.py
======================

Data Explorer's single orchestration entry point (implementation plan
section 17): `execute_query()` is the only function the UI/routes should
call -- everything else (target resolution, SQL validation, engine
execution) is an internal collaborator, following the exact request flow
in section 12 of the implementation plan:

    tenant/user -> resolve asset -> resolve target -> validate SQL
    -> determine engine -> [security -- NOT YET WIRED, see below]
    -> execute -> limit/paginate -> return results + metadata

SECURITY INTEGRATION STATUS (read before using this anywhere near real
data): Milestone 5 (Security integration -- masking, access-policy
enforcement) is DELIBERATELY NOT WIRED IN YET. This module currently
returns UNMASKED data straight from the physical target -- this is a
known, explicit, temporary gap while Milestones 1-4 (shell, resolver,
DuckDB engine, SQL validation) are built and tested first. Every
QueryResult this module returns carries `security_status="unmasked"` for
exactly this reason -- callers (the UI) MUST surface that, not hide it.
Do NOT point this at any tenant with real sensitive data until Milestone 5
lands and this docstring (and the UI banner) are updated. See
for the full reasoning and the explicit user decision behind this
sequencing choice.
"""

from __future__ import annotations

import contextlib
import logging
import os
import time
from dataclasses import asdict
from typing import Any, Dict, List, Optional

from explorer_duckdb_engine import DEFAULT_MAX_ROWS, DEFAULT_TIMEOUT_SECONDS, QueryResult, execute_query as _engine_execute
from explorer_target_resolver import ResolvedTarget, TargetResolutionError, list_explorable_tables, resolve_target

logger = logging.getLogger("byod.explorer_service")

# Milestone 5 tripwire: flips to True only once Security integration is
# actually wired in below. Deliberately not a config flag a deployer could
# accidentally set -- this is a code-level fact about what this module
# does, not a runtime toggle.
_SECURITY_INTEGRATED = False


def run_query(table_id: str, tenant_id: str, sql: str, actor: str = None,
              max_rows: int = DEFAULT_MAX_ROWS, timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS) -> Dict[str, Any]:
    """
    Resolves `table_id` for `tenant_id`, validates and executes `sql`
    against it, and returns a plain dict ready for JSON/template
    rendering. Never raises for user-caused failures (bad table_id, bad
    SQL) -- those come back as {"status": "error", "error": "..."}.

    `actor` is logged (best-effort) for basic traceability -- Milestone 9
    (query history) will turn this into real persisted history; for now
    it's just a log line, matching this project's "acting as" identity
    pattern used everywhere else (see app.py's get_active_actor()).
    """
    if explorer_mode() == "source":
        logger.info("Explorer source query by actor=%s tenant=%s table_id=%s", actor or "unknown", tenant_id, table_id)
        return _run_on_source(table_id, tenant_id, sql, max_rows, timeout_seconds)
    try:
        target = resolve_target(table_id, tenant_id)
    except TargetResolutionError as exc:
        logger.info("Explorer target resolution failed for table_id=%s tenant=%s: %s", table_id, tenant_id, exc)
        msg = plain_message(str(exc), _table_name_for(table_id, tenant_id), [], log=False)
        return {"status": "error", "error": msg["error"], "hint": msg["hint"], "security_status": "unmasked"}

    logger.info("Explorer query by actor=%s tenant=%s table_id=%s (%s)", actor or "unknown", tenant_id, table_id, target.target_format)

    result: QueryResult = _engine_execute(sql, target, max_rows=max_rows, timeout_seconds=timeout_seconds)

    payload = asdict(result)
    if result.status != "success":   # plain words on the page, the engine's own text in the log
        msg = plain_message(result.error, target.table_name, _column_names(table_id))
        payload["error"], payload["hint"] = msg["error"], msg["hint"]
    payload["table_name"] = target.table_name
    payload["target_format"] = target.target_format
    # See module docstring -- this is load-bearing, not decoration. The UI
    # must show this, and no caller should treat this data as governed.
    payload["security_status"] = "unmasked" if not _SECURITY_INTEGRATED else "masked"
    return payload


def plain_message(raw: Optional[str], table_name: str, columns: List[str], log: bool = True) -> Dict[str, Optional[str]]:
    """the sentence (and hint) a person sees for a query that did not run; the original text goes
    to the server log only (closes)."""
    import explorer_messages
    if log:
        logger.info("Explorer query did not run (table=%s): %s", table_name, raw)
    return explorer_messages.plain(raw, table_name or "this table", columns)


def _column_names(table_id: str) -> List[str]:
    import database
    try:
        return [r["column_name"] for r in database.fetch_all(
            "SELECT column_name FROM column_metadata WHERE table_id = :id ORDER BY ordinal_position", {"id": table_id})]
    except Exception:  # noqa: BLE001 -- a suggestion is a nicety; never let it break the reply
        return []


def _table_name_for(table_id: str, tenant_id: str) -> str:
    import database
    try:
        row = database.fetch_one("SELECT table_name FROM table_metadata WHERE table_id = :id AND tenant_id = :t",
                                 {"id": table_id, "t": tenant_id})
        return row["table_name"] if row else "this table"
    except Exception:  # noqa: BLE001
        return "this table"


def explorer_tree(tenant_id: str) -> List[Dict[str, Any]]:
    """the workbench's database navigator -- connection > schema > table, ONLY for tables the
    Explorer can really query right now (list_explorable_tables -> resolve_target), for this workspace only.
    Each table carries its rows at the LATEST profile (None = never profiled -- unknown, not 0) and its column count;
    the columns themselves load when a table is opened (/explorer/schema). Read-only; touches no data file."""
    import database
    explorable = {t["table_id"]: t for t in (source_tables(tenant_id) if explorer_mode() == "source"
                                             else list_explorable_tables(tenant_id))}
    if not explorable:
        return []
    rows = database.fetch_all(
        """
        SELECT t.table_id, t.table_name, COALESCE(t.source_schema, '') AS source_schema,
               c.connection_id, COALESCE(c.connection_name, c.connection_id) AS connection_name, c.type,
               (SELECT p.row_count FROM table_profile p WHERE p.table_id = t.table_id
                 ORDER BY p.profiled_at DESC, p.profile_id DESC LIMIT 1) AS row_count,
               (SELECT count(*) FROM column_metadata m WHERE m.table_id = t.table_id) AS column_count
        FROM table_metadata t JOIN connection_metadata c ON c.connection_id = t.connection_id
        WHERE t.tenant_id = :tid AND c.tenant_id = :tid AND t.active_flag = TRUE AND t.table_id = ANY(:ids)
        """,
        {"tid": tenant_id, "ids": list(explorable)},
    )
    conns: Dict[str, Dict[str, Any]] = {}
    for r in rows:
        conn = conns.setdefault(r["connection_id"], {"connection_id": r["connection_id"], "name": r["connection_name"],
                                                     "type": r["type"], "schemas": {}})
        conn["schemas"].setdefault(r["source_schema"], []).append({
            "table_id": r["table_id"], "table_name": r["table_name"],
            "target_format": explorable[r["table_id"]].get("target_format"),
            "row_count": int(r["row_count"]) if r["row_count"] is not None else None,
            "column_count": int(r["column_count"] or 0)})
    out = []
    for conn in sorted(conns.values(), key=lambda c: (c["name"] or "").lower()):
        conn["schemas"] = [{"schema": name, "tables": sorted(tables, key=lambda t: t["table_name"].lower())}
                           for name, tables in sorted(conn["schemas"].items(), key=lambda kv: kv[0].lower())]
        out.append(conn)
    return out


_VALUES_HIDDEN_CLASSES = ("Confidential", "Restricted")


def explorer_details(tenant_id: str, table_id: str, column_name: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """what the Data Catalog already knows about one table or column, for the workbench's details
    pane. READ-ONLY, nothing invented: the written description or else the suggestion (labelled with the catalog's own
    Confirmed / Suggested / none rule, catalog_view.description_status), the classification, CONFIRMED glossary links
    only, and the LATEST profiling run (None when never profiled). For a Confidential / Restricted / personal-data
    column the profile's min and max VALUES are left out. None when the table is not this workspace's, or the column
    does not exist."""
    import database
    from catalog_view import description_status
    t = database.fetch_one(
        """
        SELECT t.table_id, t.table_name, COALESCE(t.source_schema, '') AS source_schema, t.classification,
               COALESCE(c.connection_name, c.connection_id) AS connection_name,
               st.business_name, st.business_description, st.ai_business_description, st.is_reviewed
        FROM table_metadata t JOIN connection_metadata c ON c.connection_id = t.connection_id
        LEFT JOIN semantic_table_metadata st ON st.table_id = t.table_id
        WHERE t.table_id = :id AND t.tenant_id = :tid AND c.tenant_id = :tid
        """, {"id": table_id, "tid": tenant_id})
    if not t:
        return None
    path = t["connection_name"] + (" \u203a " + t["source_schema"] if t["source_schema"] else "")
    catalog_url = "/catalog/" + table_id

    def _terms(col: Optional[str]) -> List[str]:
        rows = database.fetch_all(
            "SELECT DISTINCT g.term FROM glossary_term_mapping m JOIN business_glossary g ON g.glossary_id = m.glossary_id "
            "WHERE m.table_id = :id AND m.tenant_id = :tid AND m.status = 'confirmed' AND g.active_flag "
            "AND (CAST(:col AS TEXT) IS NULL OR m.column_name = :col) ORDER BY g.term",
            {"id": table_id, "tid": tenant_id, "col": col})
        return [r["term"] for r in rows]

    def _description(row: Dict[str, Any]):
        written = (row.get("business_description") or "").strip()
        text = written or (row.get("ai_business_description") or "").strip() or None
        return text, description_status(row.get("business_description"), row.get("is_reviewed"),
                                         row.get("ai_business_description"))["key"]

    if column_name is None:
        desc, status = _description(t)
        cols = database.fetch_all("SELECT column_name, COALESCE(is_primary_key, FALSE) AS pk FROM column_metadata "
                                  "WHERE table_id = :id ORDER BY ordinal_position", {"id": table_id})
        tp = database.fetch_one("SELECT row_count, profiled_at FROM table_profile WHERE table_id = :id "
                                "ORDER BY profiled_at DESC, profile_id DESC LIMIT 1", {"id": table_id})
        return {"kind": "table", "table_id": table_id, "table_name": t["table_name"], "path": path,
                "business_name": t["business_name"], "description": desc, "description_status": status,
                "classification": t["classification"], "terms": _terms(None),
                "row_count": int(tp["row_count"]) if tp and tp["row_count"] is not None else None,
                "profiled_at": tp["profiled_at"] if tp else None,
                "column_count": len(cols), "key_columns": [c["column_name"] for c in cols if c["pk"]],
                "catalog_url": catalog_url}

    col = database.fetch_one(
        """
        SELECT m.column_name, m.data_type, COALESCE(m.is_primary_key, FALSE) AS is_primary_key,
               s.business_name, s.business_description, s.ai_business_description, s.is_reviewed,
               s.classification, s.pii_category
        FROM column_metadata m LEFT JOIN semantic_column_metadata s
          ON s.table_id = m.table_id AND s.column_name = m.column_name
        WHERE m.table_id = :id AND m.column_name = :col
        """, {"id": table_id, "col": column_name})
    if not col:
        return None
    desc, status = _description(col)
    personal = bool((col.get("pii_category") or "").strip())
    hide_values = personal or (col.get("classification") in _VALUES_HIDDEN_CLASSES)

    profile = None
    latest = database.fetch_one("SELECT run_id, profiled_at FROM profiling_results WHERE table_id = :id AND column_name = :col "
                                "ORDER BY profiled_at DESC LIMIT 1", {"id": table_id, "col": column_name})
    if latest:
        attrs = {r["attribute_id"]: r["attribute_value"] for r in database.fetch_all(
            "SELECT attribute_id, attribute_value FROM profiling_results WHERE table_id = :id AND column_name = :col "
            "AND run_id = :r", {"id": table_id, "col": column_name, "r": latest["run_id"]})}

        def _num(k):
            try:
                return int(float(attrs[k]))
            except (KeyError, TypeError, ValueError):
                return None
        rows, nulls = _num("row_count"), _num("null_count")
        profile = {"rows_profiled": rows, "distinct_count": _num("distinct_count"),
                   "empty_pct": round(100.0 * nulls / rows, 1) if rows and nulls is not None else None,
                   "sampled": str(attrs.get("sampled", "")).strip().lower() in ("true", "1", "yes"),
                   "profiled_at": latest["profiled_at"], "values_hidden": hide_values}
        if not hide_values:
            profile["min_value"] = attrs.get("min_value")
            profile["max_value"] = attrs.get("max_value")
    return {"kind": "column", "table_id": table_id, "table_name": t["table_name"], "column_name": col["column_name"],
            "data_type": col["data_type"], "is_primary_key": bool(col["is_primary_key"]),
            "path": path + " \u203a " + t["table_name"], "business_name": col["business_name"],
            "description": desc, "description_status": status, "classification": col["classification"],
            "personal_data": personal, "terms": _terms(column_name), "profile": profile, "catalog_url": catalog_url}


# =====================================================================================================================
# (C3) -- the Explorer on the SOURCE database. The open edition's mode (landing is full-version
# there); the main app keeps the landed copy unless BYOD_EXPLORER_MODE=source. The security review (proven by
# ui/tests/test_610_explorer_source.py against real PostgreSQL and MySQL with a login that CAN write):
#   - one SELECT on the chosen table only (explorer_validators.validate_select_sql, the allowlist, the table's own
#     schema enforced by layer5_execution.qualify_table_reference);
#   - underneath it, the DATABASE session is read-only and time-limited (live_sql_guard.session_guard_sql)
#   - only engine families whose session can be made read-only are offered (PostgreSQL, MySQL);
#   - at most the row limit comes back.
# =====================================================================================================================
SOURCE_FAMILIES = ("postgresql", "mysql")


def explorer_mode() -> str:
    """'source' or 'landed'. BYOD_EXPLORER_MODE wins; otherwise the open edition reads the source, the full one the
    landed copy (today's behaviour)."""
    chosen = (os.environ.get("BYOD_EXPLORER_MODE") or "").strip().lower()
    if chosen in ("source", "landed"):
        return chosen
    import editions
    return "source" if editions.IS_OPEN else "landed"


def _family(connection_type: Optional[str]) -> str:
    import live_sql_guard
    return live_sql_guard._family(connection_type or "")


def source_tables(tenant_id: str) -> List[Dict[str, Any]]:
    """The active tables of this workspace's active connections whose engine the Explorer can read safely."""
    import database
    rows = database.fetch_all(
        "SELECT t.table_id, t.table_name, c.type FROM table_metadata t "
        "JOIN connection_metadata c ON c.connection_id = t.connection_id AND c.active_flag = TRUE "
        "WHERE t.tenant_id = :t AND c.tenant_id = :t AND t.active_flag = TRUE ORDER BY t.table_name", {"t": tenant_id})
    return [{"table_id": r["table_id"], "table_name": r["table_name"], "target_format": "source"}
            for r in rows if _family(r["type"]) in SOURCE_FAMILIES]


def _source_target(table_id: str, tenant_id: str) -> Dict[str, Any]:
    import database
    row = database.fetch_one(
        "SELECT t.table_id, t.table_name, t.source_schema, c.* FROM table_metadata t "
        "JOIN connection_metadata c ON c.connection_id = t.connection_id AND c.active_flag = TRUE "
        "WHERE t.table_id = :id AND t.tenant_id = :t AND c.tenant_id = :t AND t.active_flag = TRUE",
        {"id": table_id, "t": tenant_id})
    if not row:
        raise TargetResolutionError(f"'{table_id}' was not found, is inactive, or does not belong to this tenant.")
    if _family(row["type"]) not in SOURCE_FAMILIES:
        raise TargetResolutionError("SOURCE_ENGINE_NOT_OFFERED")
    return dict(row)


@contextlib.contextmanager
def source_session(table_id: str, tenant_id: str, timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS):
    """A connection to the table's source database whose session is READ-ONLY and TIME-LIMITED by the database
    itself, before any SQL of the person runs (live_sql_guard). Closed and disposed on exit."""
    import live_sql_guard
    import source
    from sqlalchemy import text
    row = _source_target(table_id, tenant_id)
    engine = source.open_engine(source.build_source_connection(row), timeout_seconds=timeout_seconds)
    try:
        with engine.connect() as conn:
            guard = live_sql_guard.session_guard_sql(row["type"], timeout_seconds)
            if not guard:   # never run a person's SQL on a session we could not make read-only
                raise TargetResolutionError("SOURCE_ENGINE_NOT_OFFERED")
            for stmt in guard:
                conn.execute(text(stmt))
            yield conn
    finally:
        engine.dispose()


def _run_on_source(table_id: str, tenant_id: str, sql: str, max_rows: int, timeout_seconds: int) -> Dict[str, Any]:
    from explorer_validators import SqlValidationError, ensure_limit, validate_select_sql
    import layer5_execution
    from sqlalchemy import text
    started = time.monotonic()
    table_name = _table_name_for(table_id, tenant_id)

    def _fail(raw: str, log: bool = True) -> Dict[str, Any]:
        msg = plain_message(raw, table_name, _column_names(table_id), log=log)
        return {"status": "error", "error": msg["error"], "hint": msg["hint"], "columns": [], "rows": [], "row_count": 0,
                "truncated": False, "execution_time_seconds": time.monotonic() - started, "table_name": table_name,
                "target_format": "source", "security_status": "unmasked"}

    try:
        row = _source_target(table_id, tenant_id)
    except TargetResolutionError as exc:
        if str(exc) == "SOURCE_ENGINE_NOT_OFFERED":
            r = _fail("", log=False)
            r["error"] = (f"This kind of database is not offered in the Explorer yet: only PostgreSQL and MySQL sessions can "
                          f"be made read-only by the database itself.")
            r["hint"] = None
            return r
        logger.info("Explorer source resolution failed for table_id=%s tenant=%s: %s", table_id, tenant_id, exc)
        return _fail(str(exc), log=False)
    try:
        parsed = validate_select_sql(sql, expected_table_name=row["table_name"])
        dialect = layer5_execution._to_sqlglot_dialect(row["type"])
        final_sql = ensure_limit(parsed, max_rows).sql(dialect=dialect)
        if row.get("source_schema"):
            final_sql = layer5_execution.qualify_table_reference(final_sql, row["table_name"], row["source_schema"],
                                                                 row["type"])
    except SqlValidationError as exc:
        return _fail(str(exc))
    except layer5_execution.Layer5Error as exc:   # the same table name in ANOTHER schema
        r = _fail("", log=False)
        r["error"] = f"This tab queries {row['source_schema']}.{row['table_name']}; the SQL names another schema's table."
        r["hint"] = "Only the table chosen for the tab can be read. " + str(exc).split(". A table")[0] + "."
        logger.info("Explorer refused another schema (table=%s): %s", table_id, exc)
        return r
    try:
        with source_session(table_id, tenant_id, timeout_seconds=timeout_seconds) as conn:
            result = conn.execute(text(final_sql))
            columns = list(result.keys())
            records = result.fetchmany(max_rows)
    except TargetResolutionError as exc:
        return _fail(str(exc))
    except Exception as exc:  # noqa: BLE001 -- the database's own words go to the log; the page gets plain ones
        return _fail(f"Query failed: {exc}")
    rows = [dict(zip(columns, rec)) for rec in records]
    return {"status": "success", "error": None, "hint": None, "columns": columns, "rows": rows, "row_count": len(rows),
            "truncated": len(rows) >= max_rows, "execution_time_seconds": time.monotonic() - started,
            "table_name": row["table_name"], "target_format": "source", "security_status": "unmasked"}
