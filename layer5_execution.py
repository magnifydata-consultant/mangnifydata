"""
layer5_execution.py. Governed Context Layer 5:
Execution + Logging. Takes Layer 4's assembled prompt, generates SQL via
the customer-paid SQL Agent credential, validates and bounds
it, executes it directly against the table's real connection, masks the
result, and logs to ai_query_log -- the first thing to ever populate
generated_sql/executed_sql there.

DOES NOT go through Data Explorer's explorer_service.py/
explorer_duckdb_engine.py -- a real course-correction made directly in
this session: that engine solves a DIFFERENT problem (safe ad-hoc
querying of an already-ingested local snapshot, without direct DB
access). The tables Layer 3/4 work with are SOURCE tables whose data
already lives in a real, live connection right now -- no ingestion
prerequisite, no local-file detour. This module executes directly
against that connection, the same pattern profiling.py already uses
(source.build_source_connection() + source.open_engine()).

What IS reused, deliberately, because it's genuinely storage-agnostic:
- explorer_validators.py's validate_select_sql()/ensure_limit() -- AST-
  based SQL safety, works on the SQL text regardless of what executes it.
- security.py's is_column_visible()/mask_rows() -- governance,
  independent of where the data physically lives.

V1 SCOPE, stated plainly rather than silently limited:
- Only metric_bypass and single_table Layer 3/4 output is executable.
  explorer_validators.validate_select_sql() rejects any SQL referencing
  more than one table by design (V1, no joins) -- multi_table mode is
  explicitly declined here with a clear reason, not silently mishandled
  or forced through.
- Only local-landing-style direct source/target connections are
  supported -- i.e. whatever connection resolve_table_connection()
  already resolves to (the SAME resolution/layer4_assembly.py
  already uses). A table configured to land on a downstream TARGET
  database is handled identically -- same code path, since execution
  here is just "run this SQL against whatever connection this table's
  data lives in," not tied to a source/target distinction at all.
- "Prompt-injection detection" is scoped to concrete, checkable
  structural properties, not a semantic classifier that judges intent
  in the question text: (1) the generated SQL may only reference the
  ONE table Layer 4 was assembled for (validator enforces this), (2)
  every referenced column must be among the columns Layer 4 actually
  offered as context (catches both hallucination and a class of
  injection that tries to reach for an unoffered column), (3) each
  referenced column must independently pass security.is_column_visible()
  for the acting role (defense-in-depth on top of #2 -- a column Layer 4
  offered could still be governance-restricted for THIS role). Stated
  honestly as a real, narrower scope than "detects injection attempts,"
  not oversold.
"""
from __future__ import annotations

import argparse
import datetime
import json
import logging
import sys
import time
import uuid
from decimal import Decimal
from typing import Any, Dict, List, Optional

import sqlglot
from sqlglot import exp

import chat_llm
import database
import answer_shape
import explorer_validators
import layer3_retrieval
import layer4_assembly
import public_errors

logger = logging.getLogger("byod.layer5")
import security
import source

MAX_ROWS = 100
EXECUTION_TIMEOUT_SECONDS = 30

# real bug found on the first live run -- this
# project's own connection-type vocabulary (source.py's DIALECT_URL_
# PREFIX/JDBC_DRIVER keys: "postgresql", "mysql", "sqlserver", "oracle")
# does NOT match sqlglot's own dialect identifiers ("postgres", "mysql",
# "tsql", "oracle") -- sqlglot raised ValueError: Unknown dialect
# 'postgresql'. Did you mean postgres. -- on the very first real
# sql_ast.sql(dialect=...) call. Checked sqlglot's actual installed
# Dialects enum directly rather than guessed the fix. Unmapped types
# fall through unchanged (not silently defaulted to postgres) --
# sqlglot will raise its own clear error for a genuinely unknown
# dialect, which is more honest than masking an unsupported connection
# type behind a wrong-but-successful translation.
SQLGLOT_DIALECT_MAP = {
    "postgresql": "postgres",
    "mysql": "mysql",
    "sqlserver": "tsql",
    "oracle": "oracle",
}


def _to_sqlglot_dialect(project_dialect: Optional[str]) -> Optional[str]:
    if not project_dialect:
        return None
    return SQLGLOT_DIALECT_MAP.get(project_dialect.lower(), project_dialect.lower())


class Layer5Error(ValueError):
    """Raised for any Layer 5 failure meant to be shown to the caller
    directly (SQL generation failure, validation rejection, safety
    check rejection, execution error) -- always a clear, specific
    message, mirroring explorer_validators.SqlValidationError's own
    "friendly error, not a stack trace" posture."""


# ---------------------------------------------------------------------------
# SQL generation (customer-paid)
# ---------------------------------------------------------------------------
_SQL_SYSTEM_PROMPT = (
    "You write a single, read-only SQL SELECT statement that answers the user's question, "
    "using ONLY the table and columns described below -- never invent a column or table not listed. "
    "Respond with ONLY the SQL statement, no prose, no markdown fence, no trailing semicolon-and-commentary. "
    "Use the exact column names given. Do not include a LIMIT clause -- one will be added automatically. "
    "If a Business Rule definition is given for a term used in the question, use that EXACT condition; "
    "do not derive your own definition for a term that already has one. "
    "Some columns are annotated with a semantic match score or 'exact glossary match' -- these are Layer 3's "
    "own signal for how well each column matches the question's intent, not a ranking to ignore. "
    "If the question asks for a specific concept (e.g. a price, a birth date, a status) and NO listed column actually "
    "represents that concept -- even if a column merely sounds adjacent or is in the same general subject area -- "
    "do not substitute the closest-sounding column. Respond with exactly the single word NO_CONFIDENT_COLUMN "
    "instead of writing SQL."
)


def generate_sql(tenant_id: str, assembled: Dict[str, Any]) -> Dict[str, Any]:
    """
    Calls the customer-paid SQL Agent credential (chat_llm.
    call_sql_agent_chat(), deliberately no fallback to the
    platform-paid Implementation config) with Layer 4's already-rendered
    prompt. Only meaningful for `metric_bypass`/`single_table` modes --
    callers should check assembled["mode"] before calling this (run()
    below does).
    """
    if not assembled.get("prompt"):
        raise Layer5Error(f"Nothing to generate SQL from -- Layer 4 mode was {assembled.get('mode')!r}.")
    result = chat_llm.call_sql_agent_chat(tenant_id, _SQL_SYSTEM_PROMPT, assembled["prompt"])
    sql_text = result["text"].strip()
    if sql_text.startswith("```"):
        sql_text = sql_text.strip("`")
        if sql_text.lower().startswith("sql"):
            sql_text = sql_text[3:].strip()
    return {"sql": sql_text, "tokens": result["tokens"], "cost": result["cost"], "model": result["model"]}


# ---------------------------------------------------------------------------
# Safety checks beyond explorer_validators' own (column-level)
# ---------------------------------------------------------------------------
def _referenced_columns(sql_ast: exp.Select) -> List[str]:
    """The TABLE columns a query reads.: an unqualified name in ORDER BY / GROUP BY
    HAVING that the query's own SELECT list defines (an alias, e.g. ORDER BY encounter_count) is not a table column --
    it used to make the column check refuse the whole query. A real column, in any clause, is still a column."""
    aliases = {e.alias.lower() for e in sql_ast.expressions if isinstance(e, exp.Alias) and e.alias}
    out = set()
    for c in sql_ast.find_all(exp.Column):
        if not c.name:
            continue
        if not c.table and c.name.lower() in aliases and c.find_ancestor(exp.Order, exp.Group, exp.Having) is not None:
            continue
        out.add(c.name)
    return sorted(out)


# (P-533.2): ONE repair attempt. A query the checks refuse, or the database cannot run, goes back to
# the model once with the reason; the rewrite passes every check again -- nothing is loosened.
_REPAIR_PROMPT = ("\n\nYOUR PREVIOUS QUERY WAS NOT USED.\nIt was:\n{sql}\nWhy: {reason}\n"
                  "Write ONE corrected query that uses only the tables, columns and joins listed above. If the question "
                  "cannot be answered with them, reply exactly NO_CONFIDENT_COLUMN.")


def _repair(tenant_id: str, assembled: Dict[str, Any], gen: Dict[str, Any], exc: Exception,
            extra_prompt: str = "") -> Optional[Dict[str, Any]]:
    """The model's second and last try; None when it cannot be asked (the refusal then stands)."""
    reason = str(exc).splitlines()[0][:400] if str(exc) else type(exc).__name__
    if getattr(exc, "_stage", "") == "execute":
        reason = "the database could not run it: " + reason
    try:
        nxt = generate_sql(tenant_id, {**assembled, "prompt": (assembled.get("prompt") or "") + extra_prompt
                                       + _REPAIR_PROMPT.format(sql=gen["sql"], reason=reason)})
    except Exception:  # noqa: BLE001 -- no second try: the first refusal stands
        return None
    nxt["cost"] = (nxt.get("cost") or 0) + (gen.get("cost") or 0)
    nxt["tokens"] = (nxt.get("tokens") or 0) + (gen.get("tokens") or 0)
    return nxt


def _plain_reason(exc: Exception) -> str:
    """the KIND of problem in plain words -- never the validator's text, SQL or column names."""
    m = str(exc).lower()
    if "not offered" in m:
        return "it used a column Ask may not use here (not approved for the AI, or classified)"
    if "restricted for role" in m:
        return "it used a column you are not approved to see"
    if "join" in m or "relationship" in m:
        return "it joined tables in a way no known relationship allows"
    if "parse" in m or "single statement" in m or "only select" in m or "must select" in m:
        return "it was not one read-only query"
    if getattr(exc, "_stage", "") == "execute":
        return "the database could not run it"
    return "it did not meet the safety rules"


def _refused(first: Optional[Dict[str, Any]], exc: Exception, head: str) -> str:
    tail = (f" A corrected query was tried once and was refused too ({_plain_reason(exc)})." if first else "")
    return f"{head}: {first['why'] if first else _plain_reason(exc)}.{tail}"


def _repair_fields(first: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    if not first:
        return {}
    return {"first_sql": first["sql"],
            "repair_note": f"The first query was not used ({first['why']}); a corrected query answered."}


def check_column_safety(sql_ast: exp.Select, table_id: str, known_columns: List[str], role: str, tenant_id: str) -> None:
    """
    two-part column check, both required:
    (1) every referenced column must be among what Layer 4 actually
        offered as context for this table -- catches hallucination AND
        a class of injection that reaches for something never offered.
    (2) each referenced column independently re-checked against
        security.is_column_visible() for the acting role -- defense-in-
        depth on top of (1); a column Layer 4 offered could still be
        governance-restricted for THIS specific role (Layer 4 doesn't
        know the acting role at assembly time, only what's ai_eligible
        tenant-wide).
    Raises Layer5Error with the specific offending column(s) named --
    never a vague "rejected."
    """
    known = set(known_columns)
    referenced = _referenced_columns(sql_ast)
    unknown = [c for c in referenced if c not in known]
    if unknown:
        raise Layer5Error(f"Generated SQL references column(s) not offered by Layer 4: {', '.join(unknown)}.")

    import classified_access
    cleared = classified_access.cleared_columns(table_id)
    hidden = [c for c in referenced if c not in cleared and not security.is_column_visible(role, table_id, c, tenant_id=tenant_id)]
    if hidden:
        raise Layer5Error(f"Generated SQL references column(s) restricted for role '{role}': {', '.join(hidden)}.")


# ---------------------------------------------------------------------------
# Execution -- directly against the table's real connection, no Data
# Explorer / ingestion / local-file detour (course-correction)
# ---------------------------------------------------------------------------
def resolve_execution_connection(table_id: str, tenant_id: str) -> Dict[str, Any]:
    """
    THE decision point for which connection Layer 5
    actually executes against -- direct request: "either we are keeping
    data or not, in case keeping data then connect SQL Agent to
    default_target_connection_id, in case not then existing
    functionality (connect to source)."

    tenant_metadata.sql_agent_requires_landed_copy = FALSE (the default,
    preserving already-verified-live behavior unchanged):
    returns table_metadata's own connection_id -- the SOURCE, exactly as
    every real test so far has used.

    = TRUE ("keeping data"): resolves via the EXISTING target_
    connection_id cascade (metadata.get_effective_target_connection_id()
    -- the SAME cascade ingestion.py/explorer_target_resolver.py already
    use, not a new parallel setting) and uses THAT connection instead.

    Deliberately NO silent fallback to source when the flag is TRUE but
    no target connection resolves (e.g. the table is configured for
    local-file landing, not a database target, which Layer 5 has no way
    to execute against at all -- course-correction was
    specifically about executing against a real live connection, never
    a local file). Silently falling back to source would defeat the
    tenant's explicit choice the same way SQL Agent config
    deliberately never falls back to the platform-paid Implementation
    config -- a real boundary, not a convenience to paper over.
    """
    # active_flag = TRUE added to this JOIN -- without
    # it, a table whose source connection had been explicitly deactivated
    # still resolved and executed against it, since nothing downstream in
    # this function checked active_flag either. Layer5Error here, naming
    # the table, rather than the connection silently resolving to None
    # and failing confusingly later.
    row = database.fetch_one(
        "SELECT t.*, c.connection_id AS source_connection_id FROM table_metadata t "
        "JOIN connection_metadata c ON c.connection_id = t.connection_id AND c.active_flag = TRUE "
        "WHERE t.table_id = :id",
        {"id": table_id},
    )
    if not row:
        raise Layer5Error(f"Could not resolve table_id={table_id!r} (table not found, or its source connection is inactive).")

    tenant_row = database.fetch_one(
        "SELECT sql_agent_requires_landed_copy FROM tenant_metadata WHERE tenant_id = :tid", {"tid": tenant_id}
    )
    requires_landed_copy = bool(tenant_row and tenant_row.get("sql_agent_requires_landed_copy"))

    if not requires_landed_copy:
        connection_id = row["source_connection_id"]
    else:
        import metadata as metadata_module  # local import: avoids a module-level cycle with metadata.py
        connection_row = database.fetch_one(
            "SELECT * FROM connection_metadata WHERE connection_id = :id AND active_flag = TRUE", {"id": row["source_connection_id"]}
        )
        target_connection_id = metadata_module.get_effective_target_connection_id(dict(row), dict(connection_row) if connection_row else {})
        if not target_connection_id:
            raise Layer5Error(
                f"tenant_metadata.sql_agent_requires_landed_copy=TRUE for tenant '{tenant_id}', but table "
                f"'{row['table_name']}' has no target database connection configured (it resolves to local-file "
                f"landing instead, which this module cannot execute against). Configure a target_connection_id "
                f"for this table/connection/tenant, or set sql_agent_requires_landed_copy=FALSE to use the source directly."
            )
        connection_id = target_connection_id

    # active_flag = TRUE added here too -- this is the
    # connection Layer 5 ACTUALLY executes generated SQL against, so this
    # was the most serious of the three gaps fixed in this entry: a
    # deactivated connection was still fully queryable through live
    # question-answering, not just discovery/profiling.
    conn_row = database.fetch_one(
        "SELECT * FROM connection_metadata WHERE connection_id = :id AND active_flag = TRUE", {"id": connection_id}
    )
    if not conn_row:
        raise Layer5Error(f"Resolved connection_id={connection_id!r} is inactive or has no matching connection_metadata row.")
    return {"connection_row": dict(conn_row), "table_row": dict(row), "used_landed_copy": requires_landed_copy}


def _json_safe(value: Any) -> Any:
    """real bug found before it could ship -- Postgres
    NUMERIC/DATE/TIMESTAMP columns come back from SQLAlchemy as
    `decimal.Decimal`/`datetime.date`/`datetime.datetime`, none of which
    Python's `json` module can serialize. Invisible as long as every
    caller rendered rows through Jinja (implicit `str()`) -- confirmed
    reproducing with `json.dumps({"x": Decimal(...)})` before fixing
    here, at the one place every row is built, rather than patched in
    whichever UI route happened to hit it first."""
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, (datetime.date, datetime.datetime)):
        return value.isoformat()
    if isinstance(value, (bytes, bytearray)):
        return value.decode("utf-8", errors="replace")
    if isinstance(value, uuid.UUID):   # PostgreSQL uuid (Synthea's ids) -- the page's JSON needs text
        return str(value)
    return value


# Engines where `schema.table` is real syntax we can safely generate. Anything
# else (a landed file copy, an unrecognized type) is left completely untouched.
_SCHEMA_QUALIFIABLE = {"postgresql", "postgres", "mysql", "sqlserver", "oracle"}


def qualify_table_reference(sql_text: str, table_name: str, source_schema: Optional[str],
                            connection_type: Optional[str]) -> str:
    """make the executed SQL name EXACTLY the selected
    table -- `source_schema.table_name` -- regardless of what the model wrote.

    Two real problems, one fix at the one place every execution shares
    (execute_validated_sql: the SQL agent AND Job 2's metric values):
    1., open since then: generated SQL was never schema-qualified,
       so on a source whose tables aren't in the connection's default
       schema the query failed at execution.
    2. A hole found while fixing it: explorer_validators.validate_select_sql()
       compares table NAMES only, so `<schema_a>.employee` passed validation when
       the selected table was `<schema_b>.employee` -- a DIFFERENT table
       that merely shares a name, possibly one nobody approved for AI use.
       The model was never trusted to pick the right schema; it is now not
       allowed to pick a wrong one either.

    Composed as a syntax-tree rewrite, not string surgery (same posture as
    facts_layer.build_metric_sql). No-ops, returning the SQL untouched, when
    the schema is unknown, the engine isn't one we qualify for, or the SQL
    doesn't parse (the validator already vetted it; inventing a rewrite of
    something we can't parse would be worse than leaving it alone)."""
    if not source_schema or (connection_type or "").lower() not in _SCHEMA_QUALIFIABLE:
        return sql_text
    import sqlglot
    from sqlglot import exp
    dialect = _to_sqlglot_dialect(connection_type)
    try:
        tree = sqlglot.parse_one(sql_text, read=dialect)
    except Exception:  # noqa: BLE001
        return sql_text
    changed = False
    for t in tree.find_all(exp.Table):
        if (t.name or "").lower() != table_name.lower():
            continue
        db = t.args.get("db")
        given = db.name if db is not None else ""
        if given and given.lower() != source_schema.lower():
            raise Layer5Error(
                f"SQL references '{given}.{table_name}', but the selected table lives in schema "
                f"'{source_schema}'. A table in another schema that merely shares the name "
                f"'{table_name}' is a different table and was not selected.")
        if not given:
            t.set("db", exp.to_identifier(source_schema))
            changed = True
    return tree.sql(dialect=dialect) if changed else sql_text


def execute_validated_sql(table_id: str, tenant_id: str, sql_text: str, max_rows: int = MAX_ROWS,
                          also_table_ids: Optional[List[str]] = None) -> Dict[str, Any]:
    """
    Runs already-validated, already-bounded SQL directly against
    whichever connection resolve_execution_connection() resolves to --
    the source (default) or a required landed copy, depending on
    the tenant's sql_agent_requires_landed_copy flag. Mirrors
    profiling.py's own live-connection execution pattern
    (source.build_source_connection() + source.open_engine())
    exactly -- not a new pattern invented for this module.
    """
    resolved = resolve_execution_connection(table_id, tenant_id)
    if not resolved["used_landed_copy"]:
        # a landed copy is a different physical database with its own naming, so
        # only a LIVE source query is qualified against the table's recorded source schema.
        # a joining query names several tables -- each is qualified with its own schema
        for tid in [table_id] + list(also_table_ids or []):
            trow = database.fetch_one("SELECT table_name, source_schema FROM table_metadata WHERE table_id = :id",
                                      {"id": tid})
            if trow and trow["source_schema"]:
                sql_text = qualify_table_reference(sql_text, trow["table_name"], trow["source_schema"],
                                                   resolved["connection_row"].get("type"))
    src = source.build_source_connection(resolved["connection_row"])
    engine = source.open_engine(src, timeout_seconds=EXECUTION_TIMEOUT_SECONDS)
    # (Phase 3): cap the running time ON THE DATABASE and make the transaction read-only, so a
    # query the validator accepts cannot still run for minutes or change anything. Keyed by the engine family; unknown
    # engines keep only the connect timeout.
    import live_sql_guard
    _guard = live_sql_guard.session_guard_sql((resolved["connection_row"].get("type") or ""), EXECUTION_TIMEOUT_SECONDS)
    start = time.time()
    try:
        with engine.connect() as conn:
            if _guard and not hasattr(conn, "run_pack_sql"):
                from sqlalchemy import text as _text
                for _stmt in _guard:
                    conn.execute(_text(_stmt))
            if hasattr(conn, "run_pack_sql"):
                # a platform's own driver (Snowflake, Databricks, Fabric) has no SQLAlchemy
                # execute -- before, every answer and metric value there failed with "no attribute 'execute'"
                columns, raw = source._rows(conn, sql_text)
                rows = [{c: _json_safe(v) for c, v in zip(columns, row)} for row in raw[:max_rows]]
            else:
                from sqlalchemy import text
                result = conn.execute(text(sql_text))
                columns = list(result.keys())
                rows = [{c: _json_safe(v) for c, v in zip(columns, row)} for row in result.fetchmany(max_rows)]
    except Exception as exc:  # noqa: BLE001
        raise Layer5Error(f"Execution failed: {exc}") from exc
    finally:
        engine.dispose()
    elapsed_ms = int((time.time() - start) * 1000)
    return {
        "columns": columns, "rows": rows, "row_count": len(rows), "execution_time_ms": elapsed_ms,
        "used_landed_copy": resolved["used_landed_copy"],
    }


# ---------------------------------------------------------------------------
# Logging (ai_query_log's first real writer of generated_sql/executed_sql)
# ---------------------------------------------------------------------------
def log_execution_to_audit(tenant_id: str, question: str, table_id: Optional[str], generated_sql: Optional[str],
                            executed_sql: Optional[str], model_name: Optional[str], status: str, execution_time_ms: int,
                            error_detail: Optional[str] = None) -> None:
    # error_detail keeps the TECHNICAL reason of a failure (driver text, SQL) for administrators
    # before, it existed only in the answer shown to the person; the answer now carries plain words instead.
    database.execute(
        """
        INSERT INTO ai_query_log
            (query_id, tenant_id, question, intent, generated_sql, executed_sql, tables_used, model_name, status,
             execution_time_ms, error_detail)
        VALUES
            (:query_id, :tenant_id, :question, 'sql_agent', :generated_sql, :executed_sql, :tables_used, :model_name, :status,
             :execution_time_ms, :error_detail)
        """,
        {
            "query_id": f"query_{uuid.uuid4().hex[:12]}", "tenant_id": tenant_id, "question": question,
            "generated_sql": generated_sql, "executed_sql": executed_sql, "tables_used": table_id,
            "model_name": model_name, "status": status, "execution_time_ms": execution_time_ms,
            "error_detail": public_errors.detail(error_detail) if error_detail is not None else None,
        },
    )


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------
def run(tenant_id: str, connection_id: Optional[str], question: str, role: str = "analyst",
        person: Optional[str] = None) -> Dict[str, Any]:
    """`person` -- who is asking (their email or user id); with `role`, it decides what classified
    data they may see (classified_access). Without a person, nothing classified is ever cleared."""
    import classified_access
    with classified_access.asking(tenant_id, person):
        return _run(tenant_id, connection_id, question, role)


def _run(tenant_id: str, connection_id: Optional[str], question: str, role: str = "analyst") -> Dict[str, Any]:
    """
    Full pipeline: Layer 3 retrieve -> Layer 4 assemble -> Layer 5
    generate -> validate -> column-safety check -> execute -> mask ->
    log. Every real failure mode returns a structured {"status": ...,
    "reason"/"error": ...} rather than raising -- mirrors explorer_
    service.run_query()'s own "never raise for a user-caused failure"
    posture. Logging happens for every real attempt, success or
    failure, same discipline layer3_retrieval.log_retrieval_to_audit()
    already established.

    connection_id is OPTIONAL -- pass None (or
    omit it) to search every ACTIVE connection under the tenant rather
    than requiring the caller to already know which database holds the
    answer. This ONLY changes what Layer 3 searches: execution itself
    was always resolved per-table via resolve_execution_connection()
    below, never from this outer parameter, so nothing else in this
    function changes.
    """
    start = time.time()
    # a CATALOG question ("what details do you have for employees?") asks what data exists
    # answered from the governed semantic layer, never with a fact (the baseline's one wrong answer).
    import catalog_answer
    if catalog_answer.is_catalog_question(question):
        result = catalog_answer.answer(tenant_id, connection_id, question)
        total_ms = int((time.time() - start) * 1000)
        log_execution_to_audit(tenant_id, question, None, None, None, None,
                               "success" if result["status"] == "success" else "blocked", total_ms)
        return {**result, "total_time_ms": total_ms}
    retrieval = layer3_retrieval.retrieve(tenant_id, connection_id, question)
    assembled = layer4_assembly.assemble(retrieval, tenant_id, question)

    if assembled["mode"] == "fact_bypass":
        # found while wiring a real Ask MagnifyData UI
        # -- run() only ever recognized metric_bypass/single_table, so a
        # real fact_bypass result would have fallen into the
        # generic "blocked" case below with a confusing "Layer 5 v1 only
        # executes metric_bypass/single_table" message, despite needing
        # NO execution at all. Unlike metric_bypass (which still needs a
        # live query to get the metric's current VALUE -- the definition
        # alone isn't an answer), a fact IS already a complete, directly-
        # answerable statement -- this is a genuine SUCCESS, not a
        # block, with no SQL generated or executed.
        total_ms = int((time.time() - start) * 1000)
        log_execution_to_audit(tenant_id, question, None, None, None, None, "success", total_ms)
        return {"status": "success", "mode": "fact_bypass", "fact": assembled["fact"], "total_time_ms": total_ms}

    if assembled["mode"] in ("declined", "no_confident_match"):
        # real, PRE-EXISTING gap found while wiring the new
        # facts_only decline path -- both these modes already passed straight
        # through Layer 4 with assembled["reason"] carrying the REAL reason
        # (llm_mode disabled, no confident column/table match, or now: "no
        # fact covers this question" with the closest facts). This branch
        # used to fall into the generic multi_table-flavored catch-all below,
        # discarding that reason and showing a confusing, wrong message
        # instead. Passes assembled's own reason through, same "blocked, not
        # failure -- a correct, honest non-answer" posture already
        # established for NO_CONFIDENT_COLUMN.
        total_ms = int((time.time() - start) * 1000)
        log_execution_to_audit(tenant_id, question, None, None, None, None, "blocked", total_ms)
        return {"status": "blocked", "reason": assembled.get("reason") or "No confident answer.",
                "mode": assembled["mode"], "closest_facts": assembled.get("closest_facts")}

    if assembled["mode"] == "multi_table":
        return _run_multi_table(tenant_id, question, assembled, role, start)

    if assembled["mode"] not in ("metric_bypass", "single_table"):
        total_ms = int((time.time() - start) * 1000)
        # plain words on the page; the internal mode name stays in the result's "mode" for callers
        reason = ("This question needs data from more than one table at once, which is not supported yet, "
                  "so there is no answer.")
        log_execution_to_audit(tenant_id, question, None, None, None, None, "blocked", total_ms,
                               error_detail=f"unsupported answering mode {assembled['mode']!r}")
        return {"status": "blocked", "reason": reason, "mode": assembled["mode"]}

    if assembled["mode"] == "metric_bypass":
        # (Job 2): the gap named -- a matched metric
        # used to return status "blocked" with only its DEFINITION, never a
        # value. Now reads the precomputed Metric-Value Fact, which
        # get_metric_value_fact() re-validates at answer time (metric still
        # confirmed, every input column still AI-eligible). Still no LLM SQL
        # generation here -- the value was computed from the human-confirmed
        # expression by facts_layer.py, not from anything the question said.
        import facts_layer  # local: facts_layer imports this module lazily too
        metric_id = assembled["metric"]["metric_id"]
        value_fact = facts_layer.get_metric_value_fact(tenant_id, metric_id)
        refreshed = False
        # answer-time staleness ceiling. A value past its
        # limit is recomputed LIVE through the exact same validated path the
        # batch job uses (facts_layer.refresh_metric_value), then re-read --
        # so the person gets a current number, not a silently old one. If the
        # recompute can't run (source down), the old value is NOT presented
        # as current: the answer is refused with the value and its age shown.
        if value_fact and facts_layer.is_stale("metric_value", value_fact["computed_at"], facts_layer.staleness_cutoffs(tenant_id)):
            outcome = facts_layer.refresh_metric_value(tenant_id, metric_id)
            if outcome["status"] == "refreshed":
                value_fact, refreshed = facts_layer.get_metric_value_fact(tenant_id, metric_id), True
            else:
                total_ms = int((time.time() - start) * 1000)
                # the refresh's own error (driver text, SQL) goes to the log, not into the answer
                problem = outcome.get("error") or outcome["status"]
                reason = public_errors.public_message(
                    f"The stored value is out of date ({facts_layer.describe_age(value_fact['computed_at'])}, older than this "
                    f"workspace's limit for metric values) and could not be refreshed just now. "
                    f"Last known: {value_fact['fact_text']}", problem)
                log_execution_to_audit(tenant_id, question, None, None, None, None, "blocked", total_ms,
                                       error_detail=problem)
                return {"status": "blocked", "reason": reason, "mode": "metric_bypass", "metric": assembled["metric"],
                        "stale_value_fact": value_fact}
        total_ms = int((time.time() - start) * 1000)
        if value_fact:
            log_execution_to_audit(tenant_id, question, None, None, (value_fact["fact_value"] or {}).get("executed_sql"), None, "success", total_ms)
            return {"status": "success", "mode": "metric_bypass", "metric": assembled["metric"],
                    "value_fact": value_fact, "refreshed_live": refreshed, "total_time_ms": total_ms}
        reason = ("Matched a confirmed metric, but it has no computed value yet (or its value is no longer valid). "
                  "Run Metric Values on the Facts page (facts_layer.py --job metric) to compute it.")
        log_execution_to_audit(tenant_id, question, None, None, None, None, "blocked", total_ms)
        return {"status": "blocked", "reason": reason, "mode": "metric_bypass", "metric": assembled["metric"]}

    table_ctx = assembled["table"]
    table_id = table_ctx["table_id"]
    known_columns = [c["column_name"] for c in table_ctx["columns"]]

    try:
        gen = generate_sql(tenant_id, assembled)
    except Exception as exc:  # noqa: BLE001
        total_ms = int((time.time() - start) * 1000)
        log_execution_to_audit(tenant_id, question, table_id, None, None, None, "failure", total_ms, error_detail=exc)
        return {"status": "failure",
                "error": public_errors.public_message("A query for this question could not be written, so there is no answer.", exc)}

    first = None                     # the first query, when it was refused and repaired once
    for attempt in (1, 2):
        # the SQL-generation LLM has an explicit way to say "nothing here answers this"
        if gen["sql"].strip().rstrip(".;").upper() == "NO_CONFIDENT_COLUMN":
            total_ms = int((time.time() - start) * 1000)
            reason = (
                f"No column in '{table_ctx['table_name']}' was a confident match for this question "
                f"(best semantic match: {table_ctx.get('best_column_similarity')!r}). Declined rather than "
                f"guessing -- the requested concept may live in a different, related table not yet reachable "
                f"from single-table retrieval.")
            log_execution_to_audit(tenant_id, question, table_id, gen["sql"], None, gen["model"], "blocked", total_ms)
            return {"status": "blocked", "reason": reason, "mode": "single_table", "table": table_ctx.get("table_name"),
                    **_repair_fields(first)}
        try:
            sql_ast = explorer_validators.validate_select_sql(gen["sql"], table_ctx["table_name"])
            # the MODEL's query is checked first -- the sort adds names the result column (an alias)
            check_column_safety(sql_ast, table_id, known_columns, role, tenant_id)
            # largest first when the query groups and sets no order; read more than is shown
            sql_ast, ordered_by_us = answer_shape.order_by_measure(sql_ast)
            sql_ast = explorer_validators.ensure_limit(sql_ast, answer_shape.FETCH_ROWS + 1)
            bounded_sql = sql_ast.sql(dialect=_to_sqlglot_dialect(table_ctx.get("dialect")) or "postgres")
        except (explorer_validators.SqlValidationError, Layer5Error) as exc:
            nxt = _repair(tenant_id, assembled, gen, exc) if attempt == 1 else None
            if nxt:
                first = {"sql": gen["sql"], "why": _plain_reason(exc)}
                logger.info("Layer 5 #548: query refused (%s) -- one repair attempt", exc)
                gen = nxt
                continue
            # the validator's own text goes to the log; the person reads why in plain words
            total_ms = int((time.time() - start) * 1000)
            log_execution_to_audit(tenant_id, question, table_id, gen["sql"], None, gen["model"], "blocked", total_ms,
                                   error_detail=exc)
            return {"status": "blocked", "generated_sql": gen["sql"], **_repair_fields(first),
                    "reason": public_errors.public_message(_refused(
                        first, exc, "The query written for this question did not pass the safety checks, so it was not run"), exc)}
        try:
            exec_result = execute_validated_sql(table_id, tenant_id, bounded_sql, max_rows=answer_shape.FETCH_ROWS + 1)
        except Layer5Error as exc:
            exc._stage = "execute"
            nxt = _repair(tenant_id, assembled, gen, exc) if attempt == 1 else None
            if nxt:
                first = {"sql": gen["sql"], "why": "the database could not run it"}
                logger.info("Layer 5 #548: the database could not run the query (%s) -- one repair attempt", exc)
                gen = nxt
                continue
            # (b): the driver's message and the SQL never reach the answer
            total_ms = int((time.time() - start) * 1000)
            log_execution_to_audit(tenant_id, question, table_id, gen["sql"], bounded_sql, gen["model"], "failure", total_ms,
                                   error_detail=exc)
            return {"status": "failure", "generated_sql": gen["sql"], "executed_sql": bounded_sql, **_repair_fields(first),
                    "error": public_errors.public_message(
                        "The query for this question could not be run, so there is no answer." +
                        (" A corrected query was tried once and could not be run either." if first else ""), exc)}
        break

    # Unconditional masking backstop -- runs regardless of the pre-
    # execution column check above, "defense-in-depth on top
    # of, not instead of" design.
    import classified_access
    masked_rows = security.mask_rows(exec_result["rows"], table_id, role, tenant_id=tenant_id,
                                     also_visible=classified_access.cleared_columns(table_id))
    classified = classified_access.used([(table_id, table_ctx.get("table_name") or "", c)
                                         for c in _referenced_columns(sql_ast)])
    if classified:
        classified_access.record(tenant_id, question, classified)

    # real naming-clarity bug found on the first live
    # run -- this used to be a single "execution_time_ms" that was
    # actually FULL pipeline latency (Layer 3 retrieval + Layer 4
    # assembly + Layer 5's own SQL-generation LLM call + validation +
    # execution), silently discarding execute_validated_sql()'s own,
    # narrower, genuinely DB-only timing. A person seeing "12082ms"
    # would reasonably read that as "the database is slow" when most of
    # it is very likely two separate LLM round-trips, not the query
    # itself. Both are now surfaced, correctly labeled, not conflated.
    # (part 4): a checked sentence for small results -- every number must come from the rows the
    # person sees (masked); otherwise none, and the table answers alone. Never raises.
    shaped = answer_shape.shape(exec_result["columns"], exec_result["rows"], masked_rows, sql_ast, ordered_by_us)
    import sql_answer_sentence
    sentence = sql_answer_sentence.phrase(tenant_id, question, exec_result["columns"], shaped["rows"],
                                          table_ctx.get("table_name") or "")
    total_ms = int((time.time() - start) * 1000)
    log_execution_to_audit(tenant_id, question, table_id, gen["sql"], bounded_sql, gen["model"], "success", total_ms)
    return {
        "answer": sentence["answer"], "answer_checked": sentence["checked"],
        "answer_note": sentence["reason"], "answer_cost_usd": sentence["cost"],
        "status": "success", "mode": "single_table", "generated_sql": gen["sql"], "executed_sql": bounded_sql,
        "classified_note": classified_access.note(classified),
        "columns": exec_result["columns"], **shaped,   # rows, counts, note, summary, what was hidden
        **_repair_fields(first),
        "generation_cost_usd": gen["cost"], "generation_tokens": gen["tokens"],
        "db_execution_time_ms": exec_result["execution_time_ms"], "total_time_ms": total_ms,
        "used_landed_copy": exec_result["used_landed_copy"],
        # which table/connection actually answered
        # previously absent from this payload entirely. Not needed when
        # the caller pre-selects a connection (made that optional),
        # but essential once they don't: this is how the person sees
        # what was searched, as provenance AFTER the fact, instead of
        # being asked to already know it before asking.
        "table_name": table_ctx.get("table_name"), "connection_name": table_ctx.get("connection_name"),
    }


# ---------------------------------------------------------------------------
# Joining questions
# ---------------------------------------------------------------------------
_JOIN_RULES = (
    " This question spans several tables: join them ONLY on the join paths listed, written as "
    "JOIN ... ON a.x = b.y (no comma joins, no CROSS/NATURAL/USING, nothing else inside ON -- filters go in WHERE). "
    "Give every table an alias and name every column with its alias (e.g. e.patient). A table marked as joining the "
    "others is there only for its join columns. "
    # (A2): reports need more than one SELECT -- allowed, every rule applies inside
    "For a report you may use WITH parts, subqueries and UNION (inside WITH or a subquery; the query itself is one "
    "SELECT): give each WITH part and subquery a name that is not a table's name, and name every column with its "
    "table's alias or that name (e.g. t.total). Patterns: percent of total = a part's figure divided by the total from "
    "another WITH part; top N per group = ROW_NUMBER() OVER (PARTITION BY ... ORDER BY ...) in a WITH part, then "
    "filter on it; period over period = one WITH part per period joined on the grouping column; a rate = two counts "
    "divided, with NULLIF(..., 0) below the line. Never SELECT *."
)


def _many_to_many(cardinality: Optional[str]) -> bool:
    c = (cardinality or "").upper().replace(" ", "")
    return c in ("N:M", "M:N", "N:N", "M:M", "MANY-TO-MANY", "MANYTOMANY")


def _connected(table_ids: List[str], joins: List[Dict[str, Any]]) -> bool:
    """True when every selected table is reachable from the first along the given joins."""
    if not table_ids:
        return False
    reach, frontier = {table_ids[0]}, [table_ids[0]]
    while frontier:
        t = frontier.pop()
        for j in joins:
            for a, b in ((j["source_table_id"], j["target_table_id"]), (j["target_table_id"], j["source_table_id"])):
                if a == t and b not in reach:
                    reach.add(b)
                    frontier.append(b)
    return set(table_ids) <= reach


def _run_multi_table(tenant_id: str, question: str, assembled: Dict[str, Any], role: str, start: float) -> Dict[str, Any]:
    """a question that needs several tables. Joins only along relationships a person CONFIRMED,
    every column checked against its own table's offer and approvals, all tables on one connection, many-to-many
    refused (totals would count rows more than once), every table's masking applied to the result. What cannot be
    answered is declined in plain words BEFORE a query is written (no model call paid for) whenever that is knowable."""
    def blocked(reason: str, sql: Optional[str] = None, model: Optional[str] = None, detail: Any = None) -> Dict[str, Any]:
        total_ms = int((time.time() - start) * 1000)
        log_execution_to_audit(tenant_id, question, None, sql, None, model, "blocked", total_ms, error_detail=detail)
        out = {"status": "blocked", "reason": reason, "mode": "multi_table"}
        if sql:
            out["generated_sql"] = sql
        return out

    tables: Dict[str, Dict[str, Any]] = {}
    for slot in assembled.get("slots") or []:
        ctx = slot.get("table") or {}
        if ctx.get("table_id"):
            tables[ctx["table_id"]] = ctx
    ids = list(tables)
    joins = [j for j in assembled.get("joins") or []
             if j.get("source_table_id") in tables and j.get("target_table_id") in tables]
    import layer4_assembly
    if layer4_assembly.ask_join_policy(tenant_id) == "confirmed_only":
        no_join = ("This question needs data from more than one table, but no relationship a person has confirmed "
                   "connects them, so there is no answer (this workspace joins on confirmed relationships only). "
                   "Confirm the relationship between these tables first.")
    else:
        no_join = ("This question needs data from more than one table, but no known relationship -- confirmed or "
                   "suggested -- connects them, so there is no answer.")
    if assembled.get("path_note") == "too_many":       # (A1)
        import layer4_assembly as _l4
        return blocked(f"This question needs more than {_l4.MAX_JOIN_TABLES} tables joined together, which is more "
                       "than one answer may combine; ask about fewer things at once.")
    if len(ids) < 2 or not joins:
        return blocked(no_join)
    if any(_many_to_many(j.get("cardinality")) for j in joins):
        return blocked("The relationship between these tables is many-to-many, so totals across them would count rows "
                       "more than once; this question is not answered.")
    if not _connected(ids, joins):
        return blocked(no_join)
    names = {tid: ctx["table_name"] for tid, ctx in tables.items()}
    if len({n.lower() for n in names.values()}) < len(names):
        return blocked("Two of the tables this question needs share a name, so a query could not tell them apart; "
                       "this question is not answered.")
    try:
        resolved = [resolve_execution_connection(tid, tenant_id) for tid in ids]
    except Layer5Error as exc:
        total_ms = int((time.time() - start) * 1000)
        log_execution_to_audit(tenant_id, question, None, None, None, None, "failure", total_ms, error_detail=exc)
        return {"status": "failure", "error": public_errors.public_message(
            "The data for this question could not be located, so there is no answer.", exc)}
    if len({r["connection_row"]["connection_id"] for r in resolved}) > 1 or len({r["used_landed_copy"] for r in resolved}) > 1:
        return blocked("The tables this question needs live in different databases, and one query cannot combine "
                       "them; this question is not answered.")

    try:
        gen = generate_sql(tenant_id, {**assembled, "prompt": (assembled.get("prompt") or "") + "\n" + _JOIN_RULES})
    except Exception as exc:  # noqa: BLE001
        total_ms = int((time.time() - start) * 1000)
        log_execution_to_audit(tenant_id, question, None, None, None, None, "failure", total_ms, error_detail=exc)
        return {"status": "failure",
                "error": public_errors.public_message("A query for this question could not be written, so there is no answer.", exc)}
    by_name = {n.lower(): tid for tid, n in names.items()}
    allowed = [((names[j["source_table_id"]], j["source_column"]), (names[j["target_table_id"]], j["target_column"]))
               for j in joins]
    import classified_access
    first = None                     # the first query, when it was refused and repaired once
    for attempt in (1, 2):
        if gen["sql"].strip().rstrip(".;").upper() == "NO_CONFIDENT_COLUMN":
            out = blocked("No column in these tables was a confident match for this question; declined rather than "
                          "guessing.", gen["sql"], gen["model"])
            return {**out, **_repair_fields(first)}
        try:
            read_pairs = []                                               # what the query read
            sql_ast, aliases, used = explorer_validators.validate_join_sql(gen["sql"], list(names.values()), allowed)
            sql_ast, ordered_by_us = answer_shape.order_by_measure(sql_ast)
            sql_ast = explorer_validators.ensure_limit(sql_ast, answer_shape.FETCH_ROWS + 1)
            for col in sql_ast.find_all(exp.Column):
                if not col.table:
                    continue   # a name the SELECT list itself defines (validate_join_sql allowed only those)
                if aliases.get(col.table.lower()) is None:
                    continue   # a WITH part's / subquery's own result -- its columns were checked inside
                tid = by_name[aliases[col.table.lower()]]
                known = {c["column_name"] for c in tables[tid]["columns"]}
                if col.name not in known:
                    raise Layer5Error(f"Generated SQL references a column not offered for {names[tid]}: {col.name}.")
                read_pairs.append((tid, names[tid], col.name))
                if col.name not in classified_access.cleared_columns(tid) and \
                        not security.is_column_visible(role, tid, col.name, tenant_id=tenant_id):
                    raise Layer5Error(f"Generated SQL references a column restricted for role '{role}' in {names[tid]}: {col.name}.")
            bounded_sql = sql_ast.sql(dialect=_to_sqlglot_dialect(tables[ids[0]].get("dialect")) or "postgres")
        except (explorer_validators.SqlValidationError, Layer5Error) as exc:
            nxt = _repair(tenant_id, assembled, gen, exc, "\n" + _JOIN_RULES) if attempt == 1 else None
            if nxt:
                first = {"sql": gen["sql"], "why": _plain_reason(exc)}
                logger.info("Layer 5 #548: joining query refused (%s) -- one repair attempt", exc)
                gen = nxt
                continue
            out = blocked(public_errors.public_message(_refused(
                first, exc, "The query written for this question did not pass the safety checks, so it was not run"), exc),
                gen["sql"], gen["model"], exc)
            return {**out, **_repair_fields(first)}
        try:
            exec_result = execute_validated_sql(ids[0], tenant_id, bounded_sql, max_rows=answer_shape.FETCH_ROWS + 1,
                                                also_table_ids=ids[1:])
        except Layer5Error as exc:
            exc._stage = "execute"
            nxt = _repair(tenant_id, assembled, gen, exc, "\n" + _JOIN_RULES) if attempt == 1 else None
            if nxt:
                first = {"sql": gen["sql"], "why": "the database could not run it"}
                logger.info("Layer 5 #548: the database could not run the joining query (%s) -- one repair attempt", exc)
                gen = nxt
                continue
            total_ms = int((time.time() - start) * 1000)
            log_execution_to_audit(tenant_id, question, None, gen["sql"], bounded_sql, gen["model"], "failure", total_ms,
                                   error_detail=exc)
            return {"status": "failure", "generated_sql": gen["sql"], "executed_sql": bounded_sql, **_repair_fields(first),
                    "error": public_errors.public_message(
                        "The query for this question could not be run, so there is no answer." +
                        (" A corrected query was tried once and could not be run either." if first else ""), exc)}
        break

    # an answer that joined on a SUGGESTED relationship says so
    suggested_used = []
    for j in joins:
        side_a = (names[j["source_table_id"]].lower(), j["source_column"].lower())
        side_b = (names[j["target_table_id"]].lower(), j["target_column"].lower())
        if j.get("status") == "suggested" and frozenset((side_a, side_b)) in used:
            suggested_used.append(f"{names[j['source_table_id']]} and {names[j['target_table_id']]} "
                                  f"({names[j['source_table_id']]}.{j['source_column']} = "
                                  f"{names[j['target_table_id']]}.{j['target_column']})")
    join_note = (("Joined " + "; ".join(suggested_used) + " on a relationship MagnifyData suggested; no one has confirmed "
                  "it yet." if len(suggested_used) == 1 else
                  "Joined on relationships MagnifyData suggested that no one has confirmed yet: " + "; ".join(suggested_used) + ".")
                 if suggested_used else None)

    rows = exec_result["rows"]
    for tid in ids:   # every joined table's masking, in turn -- a name restricted in any of them is masked
        rows = security.mask_rows(rows, tid, role, tenant_id=tenant_id,
                                  also_visible=classified_access.cleared_columns(tid))
    classified = classified_access.used(read_pairs)
    if classified:
        classified_access.record(tenant_id, question, classified)
    shaped = answer_shape.shape(exec_result["columns"], exec_result["rows"], rows, sql_ast, ordered_by_us)
    # name the tables the query READ -- not every table retrieval offered it
    used_tables = [n for n in (names[t] for t in ids) if n.lower() in answer_shape.tables_in(sql_ast)]
    label = ", ".join(used_tables or [names[t] for t in ids])
    import sql_answer_sentence
    sentence = sql_answer_sentence.phrase(tenant_id, question, exec_result["columns"], shaped["rows"], label)
    total_ms = int((time.time() - start) * 1000)
    log_execution_to_audit(tenant_id, question, ids[0], gen["sql"], bounded_sql, gen["model"], "success", total_ms)
    return {
        "answer": sentence["answer"], "answer_checked": sentence["checked"], "answer_note": sentence["reason"],
        "answer_cost_usd": sentence["cost"], "status": "success", "mode": "multi_table",
        "generated_sql": gen["sql"], "executed_sql": bounded_sql, "columns": exec_result["columns"],
        **shaped, "generation_cost_usd": gen["cost"],
        "generation_tokens": gen["tokens"], "db_execution_time_ms": exec_result["execution_time_ms"],
        "total_time_ms": total_ms, "used_landed_copy": exec_result["used_landed_copy"],
        "table_name": label, "connection_name": tables[ids[0]].get("connection_name"),
        "join_note": join_note,
        # the tables that only connected the others (a bridge), named so the path can be checked
        "bridge_note": ("Also joined through " + ", ".join(names[b] for b in assembled.get("bridges") or [] if b in names)
                        + " to connect these tables.") if [b for b in assembled.get("bridges") or [] if b in names]
                       else None,
        "classified_note": classified_access.note(classified),
        **_repair_fields(first),
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def _parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run Governed Context Layer 5 (generate, validate, execute, log) for one question.")
    parser.add_argument("--tenant-id", required=True)
    parser.add_argument("--connection-id", default=None, help="Omit to search every ACTIVE connection under the tenant (DECISIONS.md #180).")
    parser.add_argument("--question", required=True)
    parser.add_argument("--role", default="analyst", help="Acting role for governance/masking checks (default: analyst).")
    parser.add_argument("--allow-blocked", action="store_true",
                        help="Exit 0 for 'blocked' as well as 'success' (a governed decline is a correct outcome); "
                             "only 'failure' exits 1. For smoke tests (DECISIONS.md #193).")
    return parser.parse_args(argv)


def main(argv=None) -> int:
    args = _parse_args(argv)
    result = run(args.tenant_id, args.connection_id, args.question, role=args.role)
    print(json.dumps(result, indent=2, default=str))
    # by default only "success" exits 0. A smoke test
    # (implementation_runner.py / run_implementation.ps1) deliberately asks
    # questions whose CORRECT outcome is a decline -- "salary" and,
    # under the facts_only default, anything no fact covers. Treating
    # those as failures made the smoke step fail (and auto-retry) on correct
    # behaviour. --allow-blocked keeps "failure" (a real error) as exit 1.
    ok = ("success", "blocked") if args.allow_blocked else ("success",)
    return 0 if result.get("status") in ok else 1


if __name__ == "__main__":
    sys.exit(main())
