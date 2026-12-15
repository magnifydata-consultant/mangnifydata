"""
data_quality.py
================

DQ Engine (Phase 2): turns profiling from an observation
mechanism into a governed quality system.

    Profile -> DQ Rule -> Execution -> Result -> Issue -> Owner ->
    Remediation -> Verification

SAME SAFETY POSTURE AS business_rules.py (see): a rule's
`rule_definition` is structured JSON, never a raw SQL fragment -- each
rule_type has a fixed, small parameter shape (validated in `validate_rule`
below), and only `_evaluate_rule_query`/`_build_failing_predicate` ever
turn a rule into SQL, via a whitelisted per-rule-type compiler where every
VALUE is a bound parameter and every COLUMN/TABLE identifier is checked
against real `column_metadata`/`table_metadata` rows first. Rules run
against the LIVE SOURCE system, not `byod_manager` -- this is real
customer-database access, so that boundary matters here exactly as much as
it does for Business Rules.

LIFECYCLE IS A REAL STATE MACHINE (on un-deferring
this), not a free-text status column anyone can set to anything:

    suggested -> reviewed -> approved -> active
    (suggested | reviewed | approved) -> rejected
    active <-> inactive

`transition_rule_status()` is the only supported way to change `status`;
it validates the transition against `_VALID_TRANSITIONS` and raises on
anything not in that graph. Only `active` rules are evaluated by
`run_active_rules_for_table()` (the bulk/scheduled entry point) -- but
`evaluate_dq_rule()` itself will run a rule in any status on request (a
manual "test this rule" action), since testing before approval is useful
and doesn't compromise anything (evaluation is read-only against the
source).

V1 rule types (kept deliberately controlled -- no general rule language):
    NOT_NULL, UNIQUE, VALID_FORMAT, MIN, MAX, RANGE, ALLOWED_VALUES,
    REFERENCE_EXISTS, FRESHNESS, ROW_COUNT

`suggest_rules_from_profile()` auto-suggests rules from the LATEST
profiling run, but only for the two/three rule types the actually-collected
profiling stats (null_count, distinct_count, row_count) can honestly
support: NOT_NULL (column had zero nulls in the sample), UNIQUE
(distinct_count == row_count), and a baseline ROW_COUNT floor. It does NOT
fabricate VALID_FORMAT/RANGE/ALLOWED_VALUES/REFERENCE_EXISTS/FRESHNESS
suggestions -- profiling.py doesn't collect the signals (format validity,
categorical value sets, FK candidates, timestamp freshness) those would
need, and guessing from insufficient data would be worse than not
suggesting. Those seven remain available for manual authoring only.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import audit
import database
import editions
from engines import sql_ops as SQ
import metadata
import profiling
import source

logger = logging.getLogger("byod.data_quality")


class InvalidRuleDefinitionError(ValueError):
    """Raised when a rule's type/column/rule_definition fail validation."""


class InvalidStatusTransitionError(ValueError):
    """Raised by transition_rule_status() on any transition not in _VALID_TRANSITIONS."""


# ---------------------------------------------------------------------------
# Rule types
# ---------------------------------------------------------------------------
_COLUMN_REQUIRED_TYPES = {
    "NOT_NULL", "UNIQUE", "VALID_FORMAT", "MIN", "MAX", "RANGE",
    "ALLOWED_VALUES", "REFERENCE_EXISTS", "FRESHNESS",
}
_TABLE_ONLY_TYPES = {"ROW_COUNT"}
_ALL_RULE_TYPES = _COLUMN_REQUIRED_TYPES | _TABLE_ONLY_TYPES

_VALID_TRANSITIONS = {
    "suggested": {"reviewed", "rejected"},
    "reviewed": {"approved", "rejected"},
    "approved": {"active", "rejected"},
    "active": {"inactive"},
    "inactive": {"active"},
    "rejected": set(),
}


def _table_columns(table_id: str) -> Dict[str, str]:
    """Lowercase column_name -> real-cased column_name, for this table. Same pattern as business_rules.py."""
    rows = database.fetch_all("SELECT column_name FROM column_metadata WHERE table_id = :id", {"id": table_id})
    return {row["column_name"].lower(): row["column_name"] for row in rows}


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------
def validate_rule(
    table_id: str,
    rule_type: str,
    column_name: Optional[str],
    rule_definition: Dict[str, Any],
) -> None:
    """
    Raises InvalidRuleDefinitionError on anything not safe/sane to store or
    later compile to SQL. Nothing partially valid is ever accepted.
    """
    if rule_type not in _ALL_RULE_TYPES:
        raise InvalidRuleDefinitionError(f"Unsupported rule_type '{rule_type}'. Allowed: {sorted(_ALL_RULE_TYPES)}")

    if rule_type in _COLUMN_REQUIRED_TYPES:
        if not column_name:
            raise InvalidRuleDefinitionError(f"rule_type '{rule_type}' requires a column_name.")
        columns = _table_columns(table_id)
        if column_name.lower() not in columns:
            raise InvalidRuleDefinitionError(f"'{column_name}' is not a recognized column on this table.")
    else:
        if column_name:
            raise InvalidRuleDefinitionError(f"rule_type '{rule_type}' is table-level and must not specify a column_name.")

    if not isinstance(rule_definition, dict):
        raise InvalidRuleDefinitionError("rule_definition must be an object.")

    if rule_type == "VALID_FORMAT":
        if not rule_definition.get("pattern"):
            raise InvalidRuleDefinitionError("VALID_FORMAT requires a 'pattern' (a Postgres regex).")
    elif rule_type == "MIN":
        if "min" not in rule_definition:
            raise InvalidRuleDefinitionError("MIN requires 'min'.")
    elif rule_type == "MAX":
        if "max" not in rule_definition:
            raise InvalidRuleDefinitionError("MAX requires 'max'.")
    elif rule_type == "RANGE":
        if "min" not in rule_definition or "max" not in rule_definition:
            raise InvalidRuleDefinitionError("RANGE requires both 'min' and 'max'.")
    elif rule_type == "ALLOWED_VALUES":
        if not isinstance(rule_definition.get("values"), list) or not rule_definition["values"]:
            raise InvalidRuleDefinitionError("ALLOWED_VALUES requires a non-empty 'values' list.")
    elif rule_type == "REFERENCE_EXISTS":
        ref_table_id = rule_definition.get("reference_table_id")
        ref_column = rule_definition.get("reference_column")
        if not ref_table_id or not ref_column:
            raise InvalidRuleDefinitionError("REFERENCE_EXISTS requires 'reference_table_id' and 'reference_column'.")
        ref_table = database.fetch_one(
            "SELECT * FROM table_metadata WHERE table_id = :id AND active_flag = TRUE", {"id": ref_table_id}
        )
        if ref_table is None:
            raise InvalidRuleDefinitionError(f"reference_table_id '{ref_table_id}' not found (or inactive).")
        this_table = database.fetch_one("SELECT connection_id FROM table_metadata WHERE table_id = :id", {"id": table_id})
        if this_table and ref_table["connection_id"] != this_table["connection_id"]:
            raise InvalidRuleDefinitionError(
                "REFERENCE_EXISTS requires the reference table to be on the SAME connection -- "
                "cross-connection checks aren't supported yet (see ROADMAP.md Phase 6, Cross-Connection Mapping)."
            )
        ref_columns = _table_columns(ref_table_id)
        if ref_column.lower() not in ref_columns:
            raise InvalidRuleDefinitionError(f"'{ref_column}' is not a recognized column on the reference table.")
    elif rule_type == "FRESHNESS":
        if "max_age_hours" not in rule_definition:
            raise InvalidRuleDefinitionError("FRESHNESS requires 'max_age_hours'.")
    elif rule_type == "ROW_COUNT":
        if "min_rows" not in rule_definition and "max_rows" not in rule_definition:
            raise InvalidRuleDefinitionError("ROW_COUNT requires at least one of 'min_rows'/'max_rows'.")
    # NOT_NULL, UNIQUE: no extra parameters to validate.


def describe_rule(rule_type: str, column_name: Optional[str], rule_definition: Dict[str, Any]) -> str:
    """Human-readable one-liner for display. Not used for SQL."""
    d = rule_definition or {}
    if rule_type == "NOT_NULL":
        return f"{column_name} must not be null"
    if rule_type == "UNIQUE":
        return f"{column_name} must be unique"
    if rule_type == "VALID_FORMAT":
        return f"{column_name} must match pattern '{d.get('pattern')}'"
    if rule_type == "MIN":
        return f"{column_name} >= {d.get('min')}"
    if rule_type == "MAX":
        return f"{column_name} <= {d.get('max')}"
    if rule_type == "RANGE":
        return f"{column_name} between {d.get('min')} and {d.get('max')}"
    if rule_type == "ALLOWED_VALUES":
        return f"{column_name} in {d.get('values')}"
    if rule_type == "REFERENCE_EXISTS":
        return f"{column_name} must exist in {d.get('reference_table_id')}.{d.get('reference_column')}"
    if rule_type == "FRESHNESS":
        return f"{column_name} must be within {d.get('max_age_hours')}h of now"
    if rule_type == "ROW_COUNT":
        parts = []
        if "min_rows" in d:
            parts.append(f">= {d['min_rows']} rows")
        if "max_rows" in d:
            parts.append(f"<= {d['max_rows']} rows")
        return " and ".join(parts) if parts else "row count check"
    return f"{rule_type} on {column_name}"


# ---------------------------------------------------------------------------
# CRUD
# ---------------------------------------------------------------------------
def create_dq_rule(
    tenant_id: str,
    table_id: str,
    rule_name: str,
    rule_type: str,
    rule_definition: Dict[str, Any],
    column_name: Optional[str] = None,
    severity: str = "medium",
    owner: Optional[str] = None,
    steward: Optional[str] = None,
    status: str = "suggested",
    suggested_by: Optional[str] = None,
    actor: Optional[str] = None,
) -> str:
    validate_rule(table_id, rule_type, column_name, rule_definition)

    rule_id = f"dqr_{uuid.uuid4().hex[:12]}"
    now = datetime.now(timezone.utc)
    database.execute(
        """
        INSERT INTO dq_rule (
            rule_id, tenant_id, table_id, column_name, rule_name, rule_type, rule_definition,
            severity, owner, steward, status, suggested_by, is_reviewed, active_flag,
            created_by, created_at, updated_at
        ) VALUES (
            :rule_id, :tenant_id, :table_id, :column_name, :rule_name, :rule_type, :rule_definition,
            :severity, :owner, :steward, :status, :suggested_by, FALSE, TRUE,
            :created_by, :now, :now
        )
        """,
        {
            "rule_id": rule_id, "tenant_id": tenant_id, "table_id": table_id, "column_name": column_name,
            "rule_name": rule_name, "rule_type": rule_type, "rule_definition": json.dumps(rule_definition),
            "severity": severity, "owner": owner, "steward": steward, "status": status,
            "suggested_by": suggested_by, "created_by": actor, "now": now,
        },
    )
    audit.log_event(tenant_id, "dq_rule_created", actor or suggested_by or "unknown", table_id=table_id, column_name=column_name, details=rule_id)
    return rule_id


def update_dq_rule(
    rule_id: str,
    rule_name: Optional[str] = None,
    rule_definition: Optional[Dict[str, Any]] = None,
    severity: Optional[str] = None,
    owner: Optional[str] = None,
    steward: Optional[str] = None,
    actor: Optional[str] = None,
) -> None:
    row = database.fetch_one("SELECT tenant_id, table_id, column_name, rule_type FROM dq_rule WHERE rule_id = :id", {"id": rule_id})
    if row is None:
        raise ValueError(f"rule_id '{rule_id}' not found")

    fields, params = [], {"id": rule_id}
    if rule_name is not None:
        fields.append("rule_name = :rule_name")
        params["rule_name"] = rule_name
    if rule_definition is not None:
        validate_rule(row["table_id"], row["rule_type"], row["column_name"], rule_definition)
        fields.append("rule_definition = :rule_definition")
        params["rule_definition"] = json.dumps(rule_definition)
    if severity is not None:
        fields.append("severity = :severity")
        params["severity"] = severity
    if owner is not None:
        fields.append("owner = :owner")
        params["owner"] = owner
    if steward is not None:
        fields.append("steward = :steward")
        params["steward"] = steward

    if not fields:
        return

    database.execute(f"UPDATE dq_rule SET {', '.join(fields)} WHERE rule_id = :id", params)
    audit.log_event(row["tenant_id"], "dq_rule_updated", actor or "unknown", table_id=row["table_id"], column_name=row["column_name"], details=rule_id)


def get_dq_rule(rule_id: str) -> Optional[Dict[str, Any]]:
    row = database.fetch_one("SELECT * FROM dq_rule WHERE rule_id = :id", {"id": rule_id})
    if row:
        row["rule_definition"] = json.loads(row["rule_definition"])
    return row


def list_dq_rules(tenant_id: str, table_id: Optional[str] = None, status: Optional[str] = None) -> List[Dict[str, Any]]:
    where = ["r.tenant_id = :tid", "r.active_flag = TRUE"]
    params: Dict[str, Any] = {"tid": tenant_id}
    if table_id:
        where.append("r.table_id = :table_id")
        params["table_id"] = table_id
    if status:
        where.append("r.status = :status")
        params["status"] = status
    rows = database.fetch_all(
        f"""
        SELECT r.*, t.table_name FROM dq_rule r
        JOIN table_metadata t ON t.table_id = r.table_id
        WHERE {' AND '.join(where)}
        ORDER BY t.table_name, r.rule_name
        """,
        params,
    )
    for row in rows:
        row["rule_definition"] = json.loads(row["rule_definition"])
    return rows


# ---------------------------------------------------------------------------
# Lifecycle (state machine)
# ---------------------------------------------------------------------------
def transition_rule_status(rule_id: str, new_status: str, actor: Optional[str] = None) -> None:
    """
    The ONLY supported way to change a rule's status. Raises
    InvalidStatusTransitionError if `new_status` isn't reachable from the
    rule's current status per _VALID_TRANSITIONS.
    """
    row = database.fetch_one("SELECT tenant_id, table_id, column_name, status FROM dq_rule WHERE rule_id = :id", {"id": rule_id})
    if row is None:
        raise ValueError(f"rule_id '{rule_id}' not found")

    current = row["status"]
    allowed = _VALID_TRANSITIONS.get(current, set())
    if new_status not in allowed:
        raise InvalidStatusTransitionError(
            f"Cannot transition rule from '{current}' to '{new_status}'. "
            f"Valid next states from '{current}': {sorted(allowed) or 'none (terminal)'}"
        )

    now = datetime.now(timezone.utc)
    fields = {"status": new_status, "id": rule_id, "now": now}
    set_clause = "status = :status, updated_at = :now"
    if new_status == "reviewed":
        set_clause += ", is_reviewed = TRUE, reviewed_by = :actor, reviewed_at = :now"
        fields["actor"] = actor
    database.execute(f"UPDATE dq_rule SET {set_clause} WHERE rule_id = :id", fields)
    audit.log_event(
        row["tenant_id"], "dq_rule_status_changed", actor or "unknown",
        table_id=row["table_id"], column_name=row["column_name"], details=f"{rule_id}: {current} -> {new_status}",
    )


# ---------------------------------------------------------------------------
# Evaluation -- structured rule_definition -> parameterized SQL
# ---------------------------------------------------------------------------
def _build_failing_predicate(column_name: str, rule_type: str, d: Dict[str, Any], engine: Optional[str] = None):
    """Returns (predicate_sql, params, expanding_param_names) for the generic WHERE-clause-shaped rule types --
    written for `engine` (PostgreSQL when not given)."""
    c = SQ.q(column_name, engine)
    if rule_type == "NOT_NULL":
        return f'{c} IS NULL', {}, []
    if rule_type == "VALID_FORMAT":
        return f'{c} IS NOT NULL AND {SQ.regex_mismatch(c, "pattern", engine)}', {"pattern": d["pattern"]}, []
    if rule_type == "MIN":
        return f'{c} IS NOT NULL AND {c} < :minv', {"minv": d["min"]}, []
    if rule_type == "MAX":
        return f'{c} IS NOT NULL AND {c} > :maxv', {"maxv": d["max"]}, []
    if rule_type == "RANGE":
        return (f'{c} IS NOT NULL AND ({c} < :minv OR {c} > :maxv)', {"minv": d["min"], "maxv": d["max"]}, [])
    if rule_type == "ALLOWED_VALUES":
        return f'{c} IS NOT NULL AND {c} NOT IN :vals', {"vals": d["values"]}, ["vals"]
    raise ValueError(f"No generic predicate builder for rule_type '{rule_type}'")


def _evaluate_rule_query(src: source.SourceConnection, table: Dict[str, Any], rule: Dict[str, Any]):
    """Returns (total_records, failed_records) by running the rule's check against the live source table.

    `qualified` MUST be built from `target_table_name`
    when set, falling back to `table_name` only when it isn't -- NOT
    `table_name` alone. Every table gets a `target_table_name` computed
    at discovery time (metadata.py, from the connection's
    target_prefix/target_suffix), independent of whether anything has
    actually been ingested yet. `metadata.resolve_table_read_target()`
    (used correctly by profiling.py) already gets this right
    (`table_row.get("target_table_name") or table_row["table_name"]`);
    this function did not, and every DQ rule for every table failed with
    UndefinedTable as a direct result whenever a prefix/suffix is
    configured -- found via real Postgres testing, not a hypothetical.
    """
    physical_name = table.get("target_table_name") or table["table_name"]
    qualified = source.qualified_table_name(src, physical_name)
    rtype = rule["rule_type"]
    col = rule.get("column_name")
    d = rule["rule_definition"]

    if rtype == "ROW_COUNT":
        total = source.execute_scalar(src, f"SELECT COUNT(*) FROM {qualified}")
        ok = True
        if "min_rows" in d and total < d["min_rows"]:
            ok = False
        if "max_rows" in d and total > d["max_rows"]:
            ok = False
        return total, (0 if ok else total)

    if rtype == "FRESHNESS":
        total = source.execute_scalar(src, f"SELECT COUNT(*) FROM {qualified}")
        qc = SQ.q(col, src.dialect)
        stale = source.execute_scalar(
            src,
            f'SELECT CASE WHEN MAX({qc}) IS NULL OR MAX({qc}) < {SQ.ago("hours", "h", src.dialect)} '
            f'THEN 1 ELSE 0 END FROM {qualified}',
            {"h": d["max_age_hours"]},
        )
        return total, (total if stale else 0)

    if rtype == "UNIQUE":
        total = source.execute_scalar(src, f"SELECT COUNT(*) FROM {qualified}")
        qc = SQ.q(col, src.dialect)
        failed = source.execute_scalar(
            src,
            f'SELECT COUNT(*) FROM {qualified} WHERE {qc} IN '
            f'(SELECT {qc} FROM {qualified} WHERE {qc} IS NOT NULL GROUP BY {qc} HAVING COUNT(*) > 1)',
        )
        return total, failed

    if rtype == "REFERENCE_EXISTS":
        ref_table = database.fetch_one("SELECT table_name, target_table_name FROM table_metadata WHERE table_id = :id", {"id": d["reference_table_id"]})
        ref_physical_name = ref_table.get("target_table_name") or ref_table["table_name"]
        ref_qualified = source.qualified_table_name(src, ref_physical_name)
        ref_col = d["reference_column"]
        total = source.execute_scalar(src, f"SELECT COUNT(*) FROM {qualified}")
        failed = source.execute_scalar(
            src,
            f'SELECT COUNT(*) FROM {qualified} t WHERE t.{SQ.q(col, src.dialect)} IS NOT NULL AND NOT EXISTS '
            f'(SELECT 1 FROM {ref_qualified} r WHERE r.{SQ.q(ref_col, src.dialect)} = t.{SQ.q(col, src.dialect)})',
        )
        return total, failed

    # Generic WHERE-predicate rule types
    total = source.execute_scalar(src, f"SELECT COUNT(*) FROM {qualified}")
    predicate, params, expanding = _build_failing_predicate(col, rtype, d, src.dialect)
    failed = source.execute_scalar(src, f"SELECT COUNT(*) FROM {qualified} WHERE {predicate}", params, expanding)
    return total, failed


class UnsupportedRuleForLocalTargetError(ValueError):
    """Raised when a rule type that needs live-SQL-only features (FRESHNESS's
    interval arithmetic, REFERENCE_EXISTS's cross-table check) is evaluated
    against a table with no real connection (local/Iceberg landing) --
    DataFrame/DuckDB fallback and its honestly-scoped
    limitation."""


def _evaluate_rule_via_dataframe(table: Dict[str, Any], rule: Dict[str, Any]):
    """
    fix for DQ on a table with no live connection
    (TRANSFORMED tables resolving to local/Iceberg landing
    Reads the table via metadata.fetch_table_dataframe() (the same
    shared reader profiling.py's profile_table_id() and transformation.py
    both use), registers it in an in-memory DuckDB, and re-implements the
    SAME rule-type coverage as _build_failing_predicate() -- but using
    DuckDB's positional '?' parameter style, since DuckDB's Python API
    doesn't accept the ':name' style _evaluate_rule_query()/execute_scalar()
    use against a real SQLAlchemy connection.

    HONESTLY SCOPED, not a full reimplementation: ROW_COUNT, UNIQUE, and
    every generic WHERE-predicate rule type (NOT_NULL/VALID_FORMAT/MIN/MAX/
    RANGE/ALLOWED_VALUES) are supported. FRESHNESS (needs interval
    arithmetic not yet translated/tested for DuckDB) and REFERENCE_EXISTS
    (needs a second table also read+registered) are NOT supported here --
    raises UnsupportedRuleForLocalTargetError explicitly rather than
    silently producing a wrong result.
    """
    import duckdb

    df = metadata.fetch_table_dataframe(table)
    rtype = rule["rule_type"]
    col = rule.get("column_name")
    d = rule["rule_definition"]

    con = duckdb.connect(database=":memory:", config={"enable_external_access": False})
    try:
        con.register("t", df)

        if rtype == "ROW_COUNT":
            total = con.execute("SELECT COUNT(*) FROM t").fetchone()[0]
            ok = True
            if "min_rows" in d and total < d["min_rows"]:
                ok = False
            if "max_rows" in d and total > d["max_rows"]:
                ok = False
            return total, (0 if ok else total)

        if rtype == "FRESHNESS":
            raise UnsupportedRuleForLocalTargetError(
                "FRESHNESS rules are not yet supported for tables with no live connection "
                "(local/Iceberg-landed target) -- see DECISIONS.md #34."
            )

        if rtype == "REFERENCE_EXISTS":
            raise UnsupportedRuleForLocalTargetError(
                "REFERENCE_EXISTS rules are not yet supported for tables with no live connection "
                "(local/Iceberg-landed target) -- see DECISIONS.md #34."
            )

        total = con.execute("SELECT COUNT(*) FROM t").fetchone()[0]

        if rtype == "UNIQUE":
            failed = con.execute(
                f'SELECT COUNT(*) FROM t WHERE "{col}" IN '
                f'(SELECT "{col}" FROM t WHERE "{col}" IS NOT NULL GROUP BY "{col}" HAVING COUNT(*) > 1)'
            ).fetchone()[0]
            return total, failed

        predicate, params = _build_failing_predicate_duckdb(col, rtype, d)
        failed = con.execute(f"SELECT COUNT(*) FROM t WHERE {predicate}", params).fetchone()[0]
        return total, failed
    finally:
        con.close()


def _build_failing_predicate_duckdb(column_name: str, rule_type: str, d: Dict[str, Any]):
    """DuckDB-flavored twin of _build_failing_predicate() -- '?' positional
    params instead of SQLAlchemy's ':name' style, since these go straight
    through duckdb's own .execute(), not through execute_scalar()."""
    if rule_type == "NOT_NULL":
        return f'"{column_name}" IS NULL', []
    if rule_type == "VALID_FORMAT":
        return f'"{column_name}" IS NOT NULL AND NOT regexp_matches("{column_name}"::VARCHAR, ?)', [d["pattern"]]
    if rule_type == "MIN":
        return f'"{column_name}" IS NOT NULL AND "{column_name}" < ?', [d["min"]]
    if rule_type == "MAX":
        return f'"{column_name}" IS NOT NULL AND "{column_name}" > ?', [d["max"]]
    if rule_type == "RANGE":
        return f'"{column_name}" IS NOT NULL AND ("{column_name}" < ? OR "{column_name}" > ?)', [d["min"], d["max"]]
    if rule_type == "ALLOWED_VALUES":
        return f'"{column_name}" IS NOT NULL AND "{column_name}" NOT IN (SELECT UNNEST(?))', [d["values"]]
    raise ValueError(f"No generic predicate builder for rule_type '{rule_type}'")


def evaluate_dq_rule(rule_id: str, run_id: Optional[str] = None, confirm_large: bool = False) -> Dict[str, Any]:
    """
    Runs one rule against LIVE SOURCE data, records a dq_rule_execution +
    dq_result, and opens/resolves a dq_issue as appropriate. Can be called
    on a rule in any status (manual "test this rule" before approval is
    fine -- evaluation is read-only). Returns the result dict.
    """
    rule = get_dq_rule(rule_id)
    if rule is None:
        raise ValueError(f"rule_id '{rule_id}' not found")

    execution_id = f"dqe_{uuid.uuid4().hex[:12]}"
    database.execute(
        """
        INSERT INTO dq_rule_execution (execution_id, rule_id, tenant_id, run_id, status, started_at)
        VALUES (:execution_id, :rule_id, :tenant_id, :run_id, 'running', :now)
        """,
        {"execution_id": execution_id, "rule_id": rule_id, "tenant_id": rule["tenant_id"], "run_id": run_id, "now": datetime.now(timezone.utc)},
    )

    total = failed = None
    status = "success"
    error_message = None
    try:
        validate_rule(rule["table_id"], rule["rule_type"], rule.get("column_name"), rule["rule_definition"])
        table = database.fetch_one("SELECT * FROM table_metadata WHERE table_id = :id", {"id": rule["table_id"]})
        if table is None:
            raise ValueError(f"table_id '{rule['table_id']}' not found in table_metadata")

        # resolve the table's EFFECTIVE location via the
        # same cascade every other setting uses, rather than assuming
        # table["connection_id"] is always a live, connectable database --
        # true for a SOURCE table, FALSE for a TRANSFORMED one (whose
        # connection_id is the synthetic local-landing anchor).
        #
        # BOTH fetches below now filter active_flag =
        # TRUE -- previously neither did, so a connection a human had
        # explicitly deactivated was still fully usable here: DQ rules
        # would keep executing real queries against it. Raises a clear
        # error naming the inactive connection instead of silently using
        # it or falling through to a generic "not found."
        connection = database.fetch_one(
            "SELECT * FROM connection_metadata WHERE connection_id = :cid AND active_flag = TRUE", {"cid": table["connection_id"]}
        )
        if connection is None:
            raise ValueError(f"Connection '{table['connection_id']}' for table '{rule['table_id']}' is inactive or missing -- cannot evaluate DQ rule against it.")
        effective_connection_id = metadata.get_effective_target_connection_id(table, connection or {})

        if effective_connection_id:
            real_conn = database.fetch_one(
                "SELECT * FROM connection_metadata WHERE connection_id = :cid AND active_flag = TRUE", {"cid": effective_connection_id}
            )
            if real_conn is None:
                raise ValueError(f"Resolved connection '{effective_connection_id}' is inactive or not found")
            src = source.build_source_connection(real_conn)
            from engines import cost_guard   # a check reads every row -- refused on a large paid table
            cost_guard.check_full_scan(src, table.get("target_table_name") or table["table_name"], confirm_large,
                                       what=f"The data-quality check '{rule.get('rule_type')}' on '{rule.get('column_name') or table['table_name']}'")
            total, failed = _evaluate_rule_query(src, table, rule)
        else:
            total, failed = _evaluate_rule_via_dataframe(table, rule)
    except Exception as exc:
        logger.exception("DQ rule evaluation failed for rule_id=%s", rule_id)
        status = "error"
        error_message = str(exc)

    now = datetime.now(timezone.utc)
    database.execute(
        "UPDATE dq_rule_execution SET status = :status, error_message = :err, completed_at = :now WHERE execution_id = :id",
        {"status": status, "err": error_message, "now": now, "id": execution_id},
    )

    passed = pass_pct = None
    if status == "success" and total is not None:
        passed = total - failed
        pass_pct = round(100.0 * passed / total, 2) if total else 100.0

    database.execute(
        """
        INSERT INTO dq_result (execution_id, total_records, passed_records, failed_records, pass_percentage)
        VALUES (:eid, :total, :passed, :failed, :pct)
        """,
        {"eid": execution_id, "total": total, "passed": passed, "failed": failed, "pct": pass_pct},
    )

    _sync_issue_for_execution(rule, execution_id, status, failed, error_message)

    return {
        "execution_id": execution_id, "status": status, "error_message": error_message,
        "total_records": total, "passed_records": passed, "failed_records": failed, "pass_percentage": pass_pct,
    }


def _sync_issue_for_execution(rule: Dict[str, Any], execution_id: int, status: str, failed: Optional[int], error_message: Optional[str]) -> None:
    """A rule whose rows FAIL opens/refreshes an open dq_issue; a rule that passes auto-resolves its open issue, if any.
    a rule that could not RUN (status 'error' -- e.g. the landed copy it reads is missing)
    is not a data problem: it opens no issue and leaves any existing one as it is; its execution says 'error'."""
    if status == "error":
        return
    open_issue = database.fetch_one(
        "SELECT issue_id FROM dq_issue WHERE rule_id = :rid AND status NOT IN ('resolved', 'dismissed') "
        "ORDER BY created_at DESC LIMIT 1",
        {"rid": rule["rule_id"]},
    )
    rule_failed = failed is not None and failed > 0

    if rule_failed:
        description = error_message or f"{failed} row(s) failed: {describe_rule(rule['rule_type'], rule.get('column_name'), rule['rule_definition'])}"
        if open_issue:
            database.execute(
                "UPDATE dq_issue SET execution_id = :eid, description = :desc WHERE issue_id = :id",
                {"eid": execution_id, "desc": description, "id": open_issue["issue_id"]},
            )
        else:
            issue_id = f"dqi_{uuid.uuid4().hex[:12]}"
            database.execute(
                """
                INSERT INTO dq_issue (issue_id, tenant_id, rule_id, execution_id, severity, description, status, owner, created_at)
                VALUES (:issue_id, :tenant_id, :rule_id, :eid, :severity, :desc, 'open', :owner, :now)
                """,
                {
                    "issue_id": issue_id, "tenant_id": rule["tenant_id"], "rule_id": rule["rule_id"], "eid": execution_id,
                    "severity": rule.get("severity", "medium"), "desc": description, "owner": rule.get("owner"),
                    "now": datetime.now(timezone.utc),
                },
            )
    elif open_issue:
        database.execute(
            "UPDATE dq_issue SET status = 'resolved', resolved_at = :now WHERE issue_id = :id",
            {"now": datetime.now(timezone.utc), "id": open_issue["issue_id"]},
        )


def dismiss_unrun_issues(tenant_id: str) -> int:
    """before a rule that could not RUN opened an 'open' issue whose description was
    the internal error. Those are dismissed (kept, never deleted): an open issue whose execution errored."""
    rows = database.fetch_all(
        "SELECT i.issue_id FROM dq_issue i JOIN dq_rule_execution e ON e.execution_id = i.execution_id "
        "WHERE i.tenant_id = :t AND i.status NOT IN ('resolved', 'dismissed') AND e.status = 'error'", {"t": tenant_id})
    for r in rows:
        database.execute("UPDATE dq_issue SET status = 'dismissed', resolved_at = now(), description = "
                         "'Not a data problem: the rule could not run. ' || coalesce(description, '') WHERE issue_id = :i",
                         {"i": r["issue_id"]})
    if rows:
        database.execute("INSERT INTO governance_audit_log (tenant_id, action, actor, details) VALUES (:t, "
                         "'dq_unrun_issues_dismissed', 'data_quality.py', :d)",
                         {"t": tenant_id, "d": json.dumps({"issues": [r["issue_id"] for r in rows]})})
    return len(rows)


def run_active_rules_for_table(table_id: str, confirm_large: bool = False) -> List[Dict[str, Any]]:
    """Bulk entry point: evaluates every 'active' rule for a table. Returns one result dict per rule."""
    run_id = f"dqrun_{uuid.uuid4().hex[:12]}"
    rules = database.fetch_all(
        "SELECT rule_id FROM dq_rule WHERE table_id = :tid AND status = 'active' AND active_flag = TRUE", {"tid": table_id}
    )
    return [{"rule_id": r["rule_id"], **evaluate_dq_rule(r["rule_id"], run_id=run_id, confirm_large=confirm_large)} for r in rules]


def run_active_rules_for_tenant(tenant_id: str, table_id: Optional[str] = None, confirm_large: bool = False) -> List[Dict[str, Any]]:
    """
    Evaluates every 'active' rule across a tenant (optionally scoped to one
    table). Used by the CLI below -- the UI's per-rule "Run" button calls
    evaluate_dq_rule(, confirm_large=confirm_large) directly instead, since it only ever needs one rule
    at a time.
    """
    where = ["tenant_id = :tid", "status = 'active'", "active_flag = TRUE"]
    params: Dict[str, Any] = {"tid": tenant_id}
    if table_id:
        where.append("table_id = :table_id")
        params["table_id"] = table_id
    rule_ids = database.fetch_all(f"SELECT rule_id, table_id FROM dq_rule WHERE {' AND '.join(where)}", params)

    run_id = f"dqrun_{uuid.uuid4().hex[:12]}"
    results = []
    for row in rule_ids:
        rule = get_dq_rule(row["rule_id"])
        table = database.fetch_one("SELECT table_name FROM table_metadata WHERE table_id = :id", {"id": row["table_id"]})
        res = evaluate_dq_rule(row["rule_id"], run_id=run_id, confirm_large=confirm_large)
        results.append({
            "rule_id": row["rule_id"],
            "table_name": table["table_name"] if table else row["table_id"],
            "description": describe_rule(rule["rule_type"], rule.get("column_name"), rule["rule_definition"]),
            **res,
        })
    return results


def suggest_rules_for_tenant(tenant_id: str, table_id: Optional[str] = None, actor: Optional[str] = None) -> List[str]:
    """
    Runs suggest_rules_from_profile() across every table in a tenant
    (optionally scoped to one table). Used by the CLI below -- the UI's
    "Suggest rules" button already targets one table at a time via the
    single-table function directly.
    """
    if table_id:
        tables = [{"table_id": table_id}]
    else:
        tables = metadata.list_tables(tenant_id)

    created: List[str] = []
    for t in tables:
        created.extend(suggest_rules_from_profile(t["table_id"], tenant_id, actor=actor))
    return created


def get_latest_execution(rule_id: str) -> Optional[Dict[str, Any]]:
    return database.fetch_one(
        """
        SELECT e.*, res.total_records, res.passed_records, res.failed_records, res.pass_percentage
        FROM dq_rule_execution e
        LEFT JOIN dq_result res ON res.execution_id = e.execution_id
        WHERE e.rule_id = :id ORDER BY e.started_at DESC LIMIT 1
        """,
        {"id": rule_id},
    )


# ---------------------------------------------------------------------------
# Issues & remediation
# ---------------------------------------------------------------------------
def list_issues(tenant_id: str, status: Optional[str] = None) -> List[Dict[str, Any]]:
    where = ["i.tenant_id = :tid"]
    params: Dict[str, Any] = {"tid": tenant_id}
    if status:
        where.append("i.status = :status")
        params["status"] = status
    return database.fetch_all(
        f"""
        SELECT i.*, r.rule_name, r.rule_type, r.column_name, t.table_name
        FROM dq_issue i
        JOIN dq_rule r ON r.rule_id = i.rule_id
        JOIN table_metadata t ON t.table_id = r.table_id
        WHERE {' AND '.join(where)}
        ORDER BY i.status = 'open' DESC, i.created_at DESC
        """,
        params,
    )


def acknowledge_issue(issue_id: str, actor: Optional[str] = None) -> None:
    database.execute("UPDATE dq_issue SET status = 'acknowledged' WHERE issue_id = :id AND status = 'open'", {"id": issue_id})


def resolve_issue(issue_id: str, actor: Optional[str] = None) -> None:
    database.execute(
        "UPDATE dq_issue SET status = 'resolved', resolved_at = :now WHERE issue_id = :id",
        {"id": issue_id, "now": datetime.now(timezone.utc)},
    )


def create_remediation(issue_id: str, action: str, assigned_to: Optional[str] = None, actor: Optional[str] = None) -> str:
    if not editions.enabled("dq_remediation"):   # full-version (dq_remediation)
        raise ValueError("Tracking data-quality fixes is part of the full version.")
    pass  # (full-version code removed in the open edition)


def update_remediation_status(remediation_id: str, status: str, actor: Optional[str] = None) -> None:
    if not editions.enabled("dq_remediation"):   # full-version (dq_remediation)
        raise ValueError("Tracking data-quality fixes is part of the full version.")
    pass  # (full-version code removed in the open edition)


def list_remediations(issue_id: str) -> List[Dict[str, Any]]:
    if not editions.enabled("dq_remediation"):   # full-version (dq_remediation)
        return []
    pass  # (full-version code removed in the open edition)


# ---------------------------------------------------------------------------
# Profiling-based suggestion
# ---------------------------------------------------------------------------
def suggest_rules_from_profile(table_id: str, tenant_id: str, actor: Optional[str] = None) -> List[str]:
    """
    Suggests DQ rules from the table's LATEST profiling run. Only NOT_NULL,
    UNIQUE, and a baseline ROW_COUNT are suggested -- see module docstring
    for why the other 7 rule types aren't fabricated from insufficient
    signal. Skips a suggestion if a rule of the same (rule_type,
    column_name) already exists for this table in ANY non-rejected status,
    so re-running profiling doesn't spam duplicate suggestions.
    Returns the list of newly created rule_ids (empty if nothing new to suggest).
    """
    profile = profiling.get_latest_profile(table_id)
    if not profile:
        return []

    by_column: Dict[str, Dict[str, str]] = {}
    for row in profile:
        by_column.setdefault(row["column_name"], {})[row["attribute_name"]] = row["attribute_value"]

    existing = database.fetch_all(
        "SELECT rule_type, column_name FROM dq_rule WHERE table_id = :tid AND status != 'rejected' AND active_flag = TRUE",
        {"tid": table_id},
    )
    existing_keys = {(r["rule_type"], r["column_name"]) for r in existing}

    created: List[str] = []
    max_row_count = 0

    for col_name, metrics in by_column.items():
        try:
            null_count = int(metrics["null_count"]) if "null_count" in metrics else None
            distinct_count = int(metrics["distinct_count"]) if "distinct_count" in metrics else None
            row_count = int(metrics["row_count"]) if "row_count" in metrics else None
        except (ValueError, TypeError):
            continue
        if row_count:
            max_row_count = max(max_row_count, row_count)

        if null_count == 0 and row_count and ("NOT_NULL", col_name) not in existing_keys:
            rule_id = create_dq_rule(
                tenant_id, table_id, f"{col_name} must not be null", "NOT_NULL", {},
                column_name=col_name, status="suggested", suggested_by="profiling", actor=actor,
            )
            created.append(rule_id)

        if distinct_count is not None and row_count and distinct_count == row_count and row_count > 1 \
                and ("UNIQUE", col_name) not in existing_keys:
            rule_id = create_dq_rule(
                tenant_id, table_id, f"{col_name} must be unique", "UNIQUE", {},
                column_name=col_name, status="suggested", suggested_by="profiling", actor=actor,
            )
            created.append(rule_id)

    if max_row_count and ("ROW_COUNT", None) not in existing_keys:
        rule_id = create_dq_rule(
            tenant_id, table_id, "Row count should not drop below observed baseline", "ROW_COUNT",
            {"min_rows": max_row_count}, column_name=None, status="suggested", suggested_by="profiling", actor=actor,
        )
        created.append(rule_id)

    return created


# auto-activation actor, so every rule this bypasses
# human review for is unambiguously attributable in dq_rule.created_by/
# reviewed_by and governance_audit_log -- distinguishable at a glance from
# anything a real person suggested/reviewed/approved by hand.
_AUTO_DQ_ACTOR = "system:auto_dq_standard"


def suggest_and_activate_standard_rules(table_id: str, tenant_id: str) -> List[str]:
    """
    the "standard" DQ rules (NOT_NULL/UNIQUE/ROW_COUNT
    exactly the 3 types suggest_rules_from_profile() can honestly generate
    from profiling alone, see that function's docstring) are auto-suggested
    AND auto-activated after every profiling sweep in asset_building.py --
    by explicit user decision, NOT the general suggested->reviewed->
    approved->active human-in-the-loop default every other rule (including
    any human-authored rule, and any of the other 7 rule types) still goes
    through untouched.

    Deliberately reuses transition_rule_status() for every step rather than
    inserting a new rule directly with status='active' -- the state
    machine's transition graph and its audit-log side effects (one
    dq_rule_status_changed event per hop) stay the single source of truth
    for how a rule reached 'active', even when nothing paused for a human
    in between. _AUTO_DQ_ACTOR makes every such hop unambiguously
    attributable, both on the rule row (reviewed_by) and in
    governance_audit_log, so "this rule was never actually looked at by a
    person" is always honestly recoverable later, not silently
    indistinguishable from a real review.

    A NEWLY created rule only -- suggest_rules_from_profile() already skips
    re-suggesting anything with an existing non-rejected row for the same
    (rule_type, column_name), so this never re-activates or touches a rule
    a human has already reviewed/rejected/deactivated.

    Returns the rule_ids that are now 'active'.
    """
    created = suggest_rules_from_profile(table_id, tenant_id, actor=_AUTO_DQ_ACTOR)
    for rule_id in created:
        transition_rule_status(rule_id, "reviewed", actor=_AUTO_DQ_ACTOR)
        transition_rule_status(rule_id, "approved", actor=_AUTO_DQ_ACTOR)
        transition_rule_status(rule_id, "active", actor=_AUTO_DQ_ACTOR)
    return created


# ---------------------------------------------------------------------------
# Rule-type reference catalog -- human-facing definitions
# for the fixed V1 rule-type set. Static, not DB-backed: these 10 types are
# deliberately controlled/fixed (see module docstring), so a hardcoded
# reference here carries the same "small, fixed set" intent as the code
# that enforces them (_ALL_RULE_TYPES above), rather than implying they're
# tenant-configurable the way dq_rule rows themselves are.
# ---------------------------------------------------------------------------
RULE_TYPE_CATALOG: List[Dict[str, Any]] = [
    {"rule_type": "NOT_NULL", "scope": "column", "auto_suggested": True,
     "description": "Fails any row where the column is NULL. Auto-suggested when the latest profiling run observed zero NULLs in the sample."},
    {"rule_type": "UNIQUE", "scope": "column", "auto_suggested": True,
     "description": "Fails on any duplicate value in the column. Auto-suggested when the latest profiling run's distinct_count equalled row_count."},
    {"rule_type": "ROW_COUNT", "scope": "table", "auto_suggested": True,
     "description": "Fails if the table's current row count drops below a baseline floor. Auto-suggested using the highest row_count observed in profiling so far."},
    {"rule_type": "VALID_FORMAT", "scope": "column", "auto_suggested": False,
     "description": "Fails any value that doesn't match a configured regex pattern (e.g. email format). Never auto-suggested -- profiling doesn't assess format validity, only presence/cardinality."},
    {"rule_type": "MIN", "scope": "column", "auto_suggested": False,
     "description": "Fails any value below a configured minimum."},
    {"rule_type": "MAX", "scope": "column", "auto_suggested": False,
     "description": "Fails any value above a configured maximum."},
    {"rule_type": "RANGE", "scope": "column", "auto_suggested": False,
     "description": "Fails any value outside a configured [min, max] range."},
    {"rule_type": "ALLOWED_VALUES", "scope": "column", "auto_suggested": False,
     "description": "Fails any value not in a configured allow-list (e.g. a fixed set of status codes). Never auto-suggested -- profiling doesn't determine a column's intended categorical set."},
    {"rule_type": "REFERENCE_EXISTS", "scope": "column", "auto_suggested": False,
     "description": "Fails any value with no matching row in a configured reference table/column (a foreign-key-style check). Never auto-suggested -- requires a human-confirmed relationship, not just profiling stats."},
    {"rule_type": "FRESHNESS", "scope": "column", "auto_suggested": False,
     "description": "Fails if a configured timestamp column's max value is older than an allowed staleness window. Never auto-suggested -- requires a human-chosen staleness threshold."},
]


def list_rule_type_catalog() -> List[Dict[str, Any]]:
    return RULE_TYPE_CATALOG


# ---------------------------------------------------------------------------
# Overview / summary
# ---------------------------------------------------------------------------
def get_quality_overview(tenant_id: str) -> Dict[str, Any]:
    """Aggregate stats for the DQ overview page: overall quality %, rule counts, issue counts."""
    rules = list_dq_rules(tenant_id, status="active")
    passing = failing = 0
    pct_sum = 0.0
    pct_n = 0
    for r in rules:
        latest = get_latest_execution(r["rule_id"])
        if latest and latest["status"] == "success" and latest["pass_percentage"] is not None:
            pct_sum += float(latest["pass_percentage"])
            pct_n += 1
            if latest["failed_records"]:
                failing += 1
            else:
                passing += 1

    overall_quality = round(pct_sum / pct_n, 1) if pct_n else None
    issues = database.fetch_all("SELECT status, severity FROM dq_issue WHERE tenant_id = :tid", {"tid": tenant_id})
    open_issues = sum(1 for i in issues if i["status"] == "open")
    critical_issues = sum(1 for i in issues if i["status"] == "open" and i["severity"] == "critical")

    return {
        "overall_quality": overall_quality, "total_rules": len(rules), "passing": passing, "failing": failing,
        "open_issues": open_issues, "critical_issues": critical_issues,
    }


def get_table_quality(table_id: str) -> Dict[str, Optional[float]]:
    """Per-dimension quality scores for a table's asset page: Completeness/Validity/Uniqueness/Timeliness."""
    rules = database.fetch_all(
        "SELECT rule_id, rule_type FROM dq_rule WHERE table_id = :tid AND status = 'active' AND active_flag = TRUE",
        {"tid": table_id},
    )
    dims = {
        "completeness": ["NOT_NULL"],
        "validity": ["VALID_FORMAT", "MIN", "MAX", "RANGE", "ALLOWED_VALUES", "REFERENCE_EXISTS"],
        "uniqueness": ["UNIQUE"],
        "timeliness": ["FRESHNESS"],
    }
    result: Dict[str, Optional[float]] = {}
    for dim, types in dims.items():
        pcts = []
        for r in rules:
            if r["rule_type"] in types:
                latest = get_latest_execution(r["rule_id"])
                if latest and latest["status"] == "success" and latest["pass_percentage"] is not None:
                    pcts.append(float(latest["pass_percentage"]))
        result[dim] = round(sum(pcts) / len(pcts), 1) if pcts else None
    return result


# ---------------------------------------------------------------------------
# CLI -- run or suggest DQ rules from the command line (previously UI-only;
# for why this was missing and got added).
# ---------------------------------------------------------------------------
def _parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run or suggest Data Quality rules for a BYOD tenant.")
    sub = parser.add_subparsers(dest="command", required=True)

    run_p = sub.add_parser("run", help="Evaluate every ACTIVE rule for a tenant (optionally one table)")
    run_p.add_argument("--tenant-id", required=True)
    run_p.add_argument("--table-id", default=None, help="Limit to one table (default: every table in the tenant)")
    run_p.add_argument("--confirm-large", action="store_true",
                       help="DECISIONS.md #358: allow reading a large table on a paid / shared platform")

    dis_p = sub.add_parser("dismiss-unrun", help="DECISIONS.md #549: dismiss open issues opened only because a rule "
                                                 "could not run (not a data problem)")
    dis_p.add_argument("--tenant-id", required=True)

    suggest_p = sub.add_parser("suggest", help="Suggest rules from each table's latest profiling run")
    suggest_p.add_argument("--tenant-id", required=True)
    suggest_p.add_argument("--table-id", default=None, help="Limit to one table (default: every table in the tenant)")

    parser.add_argument("--log-level", default="INFO", help="Logging level (default: INFO)")
    return parser.parse_args(argv)


def main(argv=None) -> int:
    """
    For 'run': exit code reflects EVALUATION failures (couldn't connect, bad
    SQL, etc.), not RULE results -- a rule that ran fine and found 40 failing
    rows is a successful evaluation reporting a real data problem, not a
    script failure. See the printed table for pass/fail counts; a non-zero
    exit here means an evaluation itself broke, not that data quality is bad.
    """
    args = _parse_args(argv)
    logging.basicConfig(level=args.log_level, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    if args.command == "dismiss-unrun":
        n = dismiss_unrun_issues(args.tenant_id)
        print(f"{n} issue(s) dismissed: each was opened only because its rule could not run -- not a data problem.")
        return 0

    if args.command == "suggest":
        created = suggest_rules_for_tenant(args.tenant_id, table_id=args.table_id)
        if not created:
            print("No new rules suggested (either no profiling data yet, or everything's already covered).")
            return 0
        print(f"{len(created)} rule(s) suggested (status: suggested -- needs review before it affects anything):")
        for rid in created:
            print(f"  {rid}")
        return 0

    if args.command == "run":
        results = run_active_rules_for_tenant(args.tenant_id, table_id=args.table_id, confirm_large=getattr(args, 'confirm_large', False))
        if not results:
            print("No active rules found to run.")
            return 0
        print(f"{'TABLE':<30} {'RULE':<50} {'STATUS':<10} RESULT")
        any_failed = False
        for r in results:
            if r["status"] == "error":
                any_failed = True
                result_str = f"ERROR: {r['error_message']}"
            else:
                result_str = f"{r['passed_records']}/{r['total_records']} ({r['pass_percentage']}%)"
            print(f"{r['table_name']:<30} {r['description']:<50} {r['status']:<10} {result_str}")

        if any_failed:
            print("\nOne or more rules FAILED TO EVALUATE -- see ERROR entries above.")
            return 1
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
