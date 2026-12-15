"""
business_rules.py
==================

Business Rules: named, evaluatable conditions that define a business
concept in terms of real data (e.g. "Active Customer" = customers with
order_date within the last 90 days). Attaches to a business_glossary term
(glossary_id) -- the glossary term and the rule that computes it are two
views of the same business concept -- scoped to a single table_id
(`rule_type` is a real column so cross-table rules can be added later
without a migration, but only 'single_table' is implemented here; see
schema.sql's comment above business_rule_metadata and).

CONDITIONS ARE STRUCTURED JSON, NOT RAW SQL. This is the whole point of the
design already drafted in schema.sql: a rule's `conditions` column holds a
JSON array of objects, ANDed together, e.g.:

    [{"column": "order_date", "operator": "gte", "value": 90, "value_type": "days_ago"}]

Each condition is validated (real column on the table, known operator,
known value_type) and compiled into a parameterized SQL fragment -- values
are ALWAYS bound parameters, never string-formatted into SQL. Only column
identifiers are spliced directly into the SQL text, and only after being
checked against an exact whitelist (the table's real column names from
column_metadata) -- never against user-typed text. This is a materially
stronger boundary than a "validate a raw SQL string" approach: there is no
raw SQL for a condition's VALUE to ever escape from, structurally, because
values never touch the SQL string at all.

Two tables (already defined in schema.sql, not created by this module):
- business_rule_metadata  -- the rule definition (one row per rule).
- business_rule_execution -- one row per evaluation run (matched/total
  counts, status, error), append-only, same "preserve trend over time"
  pattern as profiling_results/etl_run_logs.

Rules are human-authored, not auto-suggested -- there's no suggest->review->
freeze cycle here the way there is for semantic.py's fields; `created_by`
records who wrote it, that's the whole provenance story for a rule.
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
from engines import sql_ops as SQ
import metadata as metadata_module
import source

logger = logging.getLogger("byod.business_rules")


class InvalidRuleConditionError(ValueError):
    """Raised when a rule's conditions fail validation against the table's real columns/known operators."""


# ---------------------------------------------------------------------------
# Condition compilation -- structured JSON -> parameterized SQL
# ---------------------------------------------------------------------------
_OPERATOR_SQL = {
    "eq": "=", "neq": "!=", "gt": ">", "gte": ">=", "lt": "<", "lte": "<=",
    "in": "IN", "not_in": "NOT IN",
    "contains": "ILIKE", "starts_with": "ILIKE", "ends_with": "ILIKE",
    # is_null / is_not_null are handled specially below (no operand)
}
_NO_VALUE_OPERATORS = {"is_null", "is_not_null"}
_ALL_OPERATORS = set(_OPERATOR_SQL) | _NO_VALUE_OPERATORS
_RELATIVE_DATE_VALUE_TYPES = {"days_ago": "days", "months_ago": "months", "years_ago": "years"}
_VALUE_TYPES = {"literal", "date"} | set(_RELATIVE_DATE_VALUE_TYPES)


# the rule suggester's model often writes the SYMBOL
# (">", ">=") instead of the operator NAME, even though its prompt lists the
# names -- 9 of the user's suggested rules were lost to exactly this.
# Pure, unambiguous synonyms are mapped to the canonical name; anything else
# is still rejected by _compile_conditions(). Applied at the two write paths
# (create/update, so the STORED form is canonical) and on read.
_OPERATOR_ALIASES = {
    ">": "gt", ">=": "gte", "=>": "gte", "<": "lt", "<=": "lte", "=<": "lte",
    "=": "eq", "==": "eq", "!=": "neq", "<>": "neq", "ne": "neq", "not_eq": "neq",
    "not in": "not_in", "notin": "not_in", "is null": "is_null", "is not null": "is_not_null",
    "startswith": "starts_with", "endswith": "ends_with", "like": "contains",
}


def normalize_conditions(conditions: Any) -> Any:
    """Return a copy of `conditions` with operator synonyms mapped to their
    canonical names (case- and whitespace-insensitive). Anything that isn't
    a list of dicts is returned unchanged for the validator to reject."""
    if not isinstance(conditions, list):
        return conditions
    out = []
    for cond in conditions:
        if isinstance(cond, dict) and isinstance(cond.get("operator"), str):
            op = " ".join(cond["operator"].strip().lower().split())
            op = _OPERATOR_ALIASES.get(op, op)
            cond = {**cond, "operator": op}
        out.append(cond)
    return out


def _table_columns(table_id: str) -> Dict[str, str]:
    """Lowercase column_name -> real-cased column_name, for this table."""
    rows = database.fetch_all("SELECT column_name FROM column_metadata WHERE table_id = :id", {"id": table_id})
    return {row["column_name"].lower(): row["column_name"] for row in rows}


def _compile_conditions(table_id: str, conditions: List[Dict[str, Any]], engine: Optional[str] = None):
    """
    Validates `conditions` against the table's real columns and returns
    (where_sql, params, expanding_param_names) ready for source.count_rows().: written for
    `engine` (the source's engine id; PostgreSQL when not given) through engines.sql_ops -- quoting, case-
    insensitive matching, "N units ago" and dates per engine.
    Raises InvalidRuleConditionError on anything that doesn't check out --
    nothing partially valid is ever returned.
    """
    conditions = normalize_conditions(conditions)
    if not isinstance(conditions, list) or not conditions:
        raise InvalidRuleConditionError("conditions must be a non-empty list.")

    columns = _table_columns(table_id)
    if not columns:
        raise InvalidRuleConditionError(f"table_id '{table_id}' has no known columns to validate against.")

    clauses: List[str] = []
    params: Dict[str, Any] = {}
    expanding: List[str] = []

    for i, cond in enumerate(conditions):
        if not isinstance(cond, dict):
            raise InvalidRuleConditionError(f"Condition {i} must be an object.")

        col = cond.get("column")
        if not col or not isinstance(col, str) or col.lower() not in columns:
            raise InvalidRuleConditionError(f"Condition {i}: '{col}' is not a recognized column on this table.")
        real_col = columns[col.lower()]
        qc = SQ.q(real_col, engine)

        op = cond.get("operator")
        if op not in _ALL_OPERATORS:
            raise InvalidRuleConditionError(
                f"Condition {i}: unsupported operator '{op}'. Allowed: {sorted(_ALL_OPERATORS)}"
            )

        if op in _NO_VALUE_OPERATORS:
            clauses.append(f'{qc} IS {"NOT " if op == "is_not_null" else ""}NULL')
            continue

        value_type = cond.get("value_type", "literal")
        if value_type not in _VALUE_TYPES:
            raise InvalidRuleConditionError(
                f"Condition {i}: unsupported value_type '{value_type}'. Allowed: {sorted(_VALUE_TYPES)}"
            )

        if "value" not in cond or cond["value"] is None:
            raise InvalidRuleConditionError(f"Condition {i}: operator '{op}' requires a value.")
        value = cond["value"]

        pname = f"p{i}"
        sql_op = _OPERATOR_SQL[op]

        if value_type in _RELATIVE_DATE_VALUE_TYPES:
            unit = _RELATIVE_DATE_VALUE_TYPES[value_type]
            clauses.append(f'{qc} {sql_op} {SQ.ago(unit, pname, engine)}')
            params[pname] = value
        elif value_type == "date":
            clauses.append(f'{qc} {sql_op} {SQ.as_date(pname, engine)}')
            params[pname] = value
        elif op in ("in", "not_in"):
            clauses.append(f'{qc} {sql_op} :{pname}')
            params[pname] = value if isinstance(value, list) else [value]
            expanding.append(pname)
        elif op == "contains":
            clauses.append(SQ.ci_like(qc, pname, engine))
            params[pname] = f"%{value}%"
        elif op == "starts_with":
            clauses.append(SQ.ci_like(qc, pname, engine))
            params[pname] = f"{value}%"
        elif op == "ends_with":
            clauses.append(SQ.ci_like(qc, pname, engine))
            params[pname] = f"%{value}"
        else:
            clauses.append(f'{qc} {sql_op} :{pname}')
            params[pname] = value

    return " AND ".join(clauses), params, expanding


def validate_conditions(table_id: str, conditions: List[Dict[str, Any]]) -> None:
    """Public validation entry point -- raises InvalidRuleConditionError, returns nothing on success."""
    _compile_conditions(table_id, conditions)


def describe_conditions(conditions: List[Dict[str, Any]]) -> str:
    """Human-readable summary for display, e.g. 'order_date >= 90 days ago AND status = active'. Not used for SQL."""
    parts = []
    symbol = {"eq": "=", "neq": "!=", "gt": ">", "gte": ">=", "lt": "<", "lte": "<="}
    for cond in conditions:
        col, op, value = cond.get("column"), cond.get("operator"), cond.get("value")
        value_type = cond.get("value_type", "literal")
        if op in _NO_VALUE_OPERATORS:
            parts.append(f"{col} {'is not null' if op == 'is_not_null' else 'is null'}")
        elif value_type in _RELATIVE_DATE_VALUE_TYPES:
            unit = _RELATIVE_DATE_VALUE_TYPES[value_type]
            parts.append(f"{col} {symbol.get(op, op)} {value} {unit} ago")
        elif op in ("in", "not_in"):
            parts.append(f"{col} {'not ' if op == 'not_in' else ''}in {value}")
        elif op in ("contains", "starts_with", "ends_with"):
            parts.append(f"{col} {op.replace('_', ' ')} '{value}'")
        else:
            parts.append(f"{col} {symbol.get(op, op)} {value}")
    return " AND ".join(parts)


# ---------------------------------------------------------------------------
# CRUD
# ---------------------------------------------------------------------------
def create_business_rule(
    tenant_id: str,
    glossary_id: str,
    table_id: str,
    rule_name: str,
    conditions: List[Dict[str, Any]],
    description: Optional[str] = None,
    actor: Optional[str] = None,
    is_active: bool = True,
    is_reviewed: bool = True,
) -> str:
    """
    Validates conditions, then stores a new rule. Nothing is written if
    validation fails.

    `is_active`/`is_reviewed` default to `True`
    every EXISTING call site (human-authored rules, created through the
    UI) is unaffected, exactly like ``'s identical extension to
    `create_metric()`. `suggest_business_rules.py` is the only caller
    that passes `is_active=False, is_reviewed=False` -- an LLM-suggested
    rule cannot be evaluated or surfaced until a human confirms it,
    mirroring the metrics suggest->review->confirm cycle exactly.
    """
    conditions = normalize_conditions(conditions)  # store the canonical form
    validate_conditions(table_id, conditions)

    rule_id = f"rule_{uuid.uuid4().hex[:12]}"
    now = datetime.now(timezone.utc)
    database.execute(
        """
        INSERT INTO business_rule_metadata (
            rule_id, tenant_id, glossary_id, table_id, rule_name, description,
            rule_type, conditions, is_active, is_reviewed, created_by, created_at, updated_at
        ) VALUES (
            :rule_id, :tenant_id, :glossary_id, :table_id, :rule_name, :description,
            'single_table', :conditions, :is_active, :is_reviewed, :created_by, :now, :now
        )
        """,
        {
            "rule_id": rule_id, "tenant_id": tenant_id, "glossary_id": glossary_id, "table_id": table_id,
            "rule_name": rule_name, "description": description, "conditions": json.dumps(conditions),
            "is_active": is_active, "is_reviewed": is_reviewed, "created_by": actor, "now": now,
        },
    )
    audit.log_event(tenant_id, "business_rule_created", actor or "unknown", table_id=table_id, details=rule_id)
    return rule_id


def confirm_business_rule(rule_id: str, actor: Optional[str] = None) -> None:
    """mirrors metrics.confirm_metric() -- marks a
    suggested rule reviewed AND activates it, in one step. A rule stays
    invisible to evaluate_business_rule()/list_business_rules() (both
    filter WHERE is_active = TRUE) until this runs."""
    rule = get_business_rule(rule_id)  # fetched ONCE, reused below -- an earlier version called this twice
    database.execute(
        "UPDATE business_rule_metadata SET is_reviewed = TRUE, is_active = TRUE, reviewed_by = :actor, "
        "reviewed_at = now(), updated_at = now() WHERE rule_id = :id",
        {"id": rule_id, "actor": actor},
    )
    audit.log_event(rule["tenant_id"] if rule else None, "business_rule_confirmed", actor or "unknown", details=rule_id)


def reject_business_rule(rule_id: str, actor: Optional[str] = None) -> None:
    """mirrors metrics.reject_metric() -- marks
    reviewed WITHOUT activating; a rejected suggestion stays inert
    (is_active stays FALSE) rather than being deleted, preserving a
    record that an LLM proposed it and a human said no."""
    rule = get_business_rule(rule_id)  # fetched ONCE, reused below
    database.execute(
        "UPDATE business_rule_metadata SET is_reviewed = TRUE, reviewed_by = :actor, reviewed_at = now(), "
        "updated_at = now() WHERE rule_id = :id",
        {"id": rule_id, "actor": actor},
    )
    audit.log_event(rule["tenant_id"] if rule else None, "business_rule_rejected", actor or "unknown", details=rule_id)


def list_suggested_rules(tenant_id: str) -> List[Dict[str, Any]]:
    """mirrors metrics.list_suggested_metrics()
    is_reviewed=FALSE, regardless of is_active (a suggestion is always
    inactive until confirmed, but filtering on is_reviewed alone is the
    honest "what's pending" query)."""
    rows = database.fetch_all(
        """
        SELECT r.*, g.term AS glossary_term, t.table_name FROM business_rule_metadata r
        JOIN business_glossary g ON g.glossary_id = r.glossary_id
        JOIN table_metadata t ON t.table_id = r.table_id
        WHERE r.tenant_id = :tid AND r.is_reviewed = FALSE ORDER BY r.created_at DESC
        """,
        {"tid": tenant_id},
    )
    for row in rows:
        row["conditions"] = json.loads(row["conditions"])
    return rows


def update_business_rule(
    rule_id: str,
    rule_name: Optional[str] = None,
    description: Optional[str] = None,
    conditions: Optional[List[Dict[str, Any]]] = None,
    actor: Optional[str] = None,
) -> None:
    row = database.fetch_one("SELECT tenant_id, table_id FROM business_rule_metadata WHERE rule_id = :id", {"id": rule_id})
    if row is None:
        raise ValueError(f"rule_id '{rule_id}' not found")

    fields, params = [], {"id": rule_id}
    if rule_name is not None:
        fields.append("rule_name = :rule_name")
        params["rule_name"] = rule_name
    if description is not None:
        fields.append("description = :description")
        params["description"] = description
    if conditions is not None:
        conditions = normalize_conditions(conditions)
        validate_conditions(row["table_id"], conditions)
        fields.append("conditions = :conditions")
        params["conditions"] = json.dumps(conditions)

    if not fields:
        return

    database.execute(f"UPDATE business_rule_metadata SET {', '.join(fields)} WHERE rule_id = :id", params)
    audit.log_event(row["tenant_id"], "business_rule_updated", actor or "unknown", table_id=row["table_id"], details=rule_id)


def deactivate_business_rule(rule_id: str, actor: Optional[str] = None) -> None:
    row = database.fetch_one("SELECT tenant_id, table_id FROM business_rule_metadata WHERE rule_id = :id", {"id": rule_id})
    database.execute("UPDATE business_rule_metadata SET is_active = FALSE WHERE rule_id = :id", {"id": rule_id})
    if row:
        audit.log_event(row["tenant_id"], "business_rule_deactivated", actor or "unknown", table_id=row["table_id"], details=rule_id)


def get_business_rule(rule_id: str) -> Optional[Dict[str, Any]]:
    row = database.fetch_one("SELECT * FROM business_rule_metadata WHERE rule_id = :id", {"id": rule_id})
    if row:
        row["conditions"] = json.loads(row["conditions"])
    return row


def list_business_rules(tenant_id: str) -> List[Dict[str, Any]]:
    rows = database.fetch_all(
        """
        SELECT r.*, g.term AS glossary_term, t.table_name
        FROM business_rule_metadata r
        JOIN business_glossary g ON g.glossary_id = r.glossary_id
        JOIN table_metadata t ON t.table_id = r.table_id
        WHERE r.tenant_id = :tid AND r.is_active = TRUE
        ORDER BY g.term, r.rule_name
        """,
        {"tid": tenant_id},
    )
    for row in rows:
        row["conditions"] = json.loads(row["conditions"])
    return rows


def list_rules_for_glossary_term(glossary_id: str) -> List[Dict[str, Any]]:
    rows = database.fetch_all(
        """
        SELECT r.*, t.table_name FROM business_rule_metadata r
        JOIN table_metadata t ON t.table_id = r.table_id
        WHERE r.glossary_id = :gid AND r.is_active = TRUE ORDER BY r.rule_name
        """,
        {"gid": glossary_id},
    )
    for row in rows:
        row["conditions"] = json.loads(row["conditions"])
    return rows


def list_rules_for_table(table_id: str) -> List[Dict[str, Any]]:
    """added to wire business rules into the Governed
    Context Layer 1/4 pipeline -- neither list_business_rules() (tenant-
    wide) nor list_rules_for_glossary_term() (by glossary term) answer
    "what active rules apply to this ONE table," which is exactly what
    compile_table_context()/layer4_assembly.build_table_context() each
    need. Mirrors list_rules_for_glossary_term()'s exact shape."""
    rows = database.fetch_all(
        """
        SELECT r.*, g.term AS glossary_term FROM business_rule_metadata r
        JOIN business_glossary g ON g.glossary_id = r.glossary_id
        WHERE r.table_id = :tid AND r.is_active = TRUE ORDER BY r.rule_name
        """,
        {"tid": table_id},
    )
    for row in rows:
        row["conditions"] = json.loads(row["conditions"])
    return rows


# ---------------------------------------------------------------------------
# Evaluation
# ---------------------------------------------------------------------------
def evaluate_business_rule(rule_id: str, confirm_large: bool = False) -> Dict[str, Any]:
    """
    Runs the rule's conditions against the LIVE SOURCE table (not
    byod_manager) via source.py, records a business_rule_execution row, and
    returns {"matched_row_count", "total_row_count", "match_pct", "status", "error_message"}.

    Re-validates/re-compiles the stored conditions before executing --
    defense in depth in case a row was ever written by something other than
    create_business_rule/update_business_rule.
    """
    rule = get_business_rule(rule_id)
    if rule is None:
        raise ValueError(f"rule_id '{rule_id}' not found")

    matched = total = match_pct = None
    status = "success"
    error_message = None
    try:
        table = database.fetch_one("SELECT * FROM table_metadata WHERE table_id = :id", {"id": rule["table_id"]})
        if table is None:
            raise ValueError(f"table_id '{rule['table_id']}' not found in table_metadata")

        connection = metadata_module.get_connection(table["connection_id"])
        if connection is None:
            raise ValueError(f"connection_id '{table['connection_id']}' not found (or inactive)")

        src = source.build_source_connection(connection)
        from engines import cost_guard   # a rule reads every row -- refused on a large paid table
        cost_guard.check_full_scan(src, table["table_name"], confirm_large, what=f"The business rule '{rule.get('name') or rule_id}'")
        where_sql, params, expanding = _compile_conditions(rule["table_id"], rule["conditions"], src.dialect)
        counts = source.count_rows(
            src, table["table_name"], where_sql=where_sql, params=params, expanding_params=expanding
        )
        matched, total = counts["matched"], counts["total"]
        match_pct = round(100.0 * matched / total, 2) if total else 0.0
    except Exception as exc:
        logger.exception("Business rule evaluation failed for rule_id=%s", rule_id)
        status = "error"
        error_message = str(exc)

    database.execute(
        """
        INSERT INTO business_rule_execution (
            rule_id, tenant_id, matched_row_count, total_row_count, match_pct, status, error_message, executed_at
        ) VALUES (
            :rule_id, :tenant_id, :matched, :total, :match_pct, :status, :error_message, :now
        )
        """,
        {
            "rule_id": rule_id, "tenant_id": rule["tenant_id"], "matched": matched, "total": total,
            "match_pct": match_pct, "status": status, "error_message": error_message,
            "now": datetime.now(timezone.utc),
        },
    )
    return {
        "matched_row_count": matched, "total_row_count": total, "match_pct": match_pct,
        "status": status, "error_message": error_message,
    }


def get_latest_execution(rule_id: str) -> Optional[Dict[str, Any]]:
    return database.fetch_one(
        "SELECT * FROM business_rule_execution WHERE rule_id = :id ORDER BY executed_at DESC LIMIT 1",
        {"id": rule_id},
    )


# ---------------------------------------------------------------------------
# CLI -- evaluate business rules from the command line (previously UI-only;
# for why this was missing and got added).
# ---------------------------------------------------------------------------
def _parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Evaluate Business Rules for a BYOD tenant.")
    parser.add_argument("--tenant-id", required=True, help="tenant_id to evaluate rules for")
    parser.add_argument("--rule-id", default=None, help="Evaluate only this rule (default: every active rule for the tenant)")
    parser.add_argument("--log-level", default="INFO", help="Logging level (default: INFO)")
    parser.add_argument("--confirm-large", action="store_true",
                        help="DECISIONS.md #358: allow reading a large table on a paid / shared platform")
    return parser.parse_args(argv)


def main(argv=None) -> int:
    """
    Exit code reflects EVALUATION failures (couldn't connect, bad SQL, etc.),
    not RULE results -- a rule that ran fine and matched 0 rows is a
    successful evaluation, not a script failure. See the printed table for
    match counts; a non-zero exit here means something actually broke.
    """
    args = _parse_args(argv)
    logging.basicConfig(level=args.log_level, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    if args.rule_id:
        rule = get_business_rule(args.rule_id)
        if rule is None:
            print(f"rule_id '{args.rule_id}' not found", file=sys.stderr)
            return 1
        table = database.fetch_one("SELECT table_name FROM table_metadata WHERE table_id = :id", {"id": rule["table_id"]})
        rules_to_run = [{"rule_id": args.rule_id, "glossary_term": "-", "table_name": table["table_name"] if table else "-"}]
    else:
        rules_to_run = list_business_rules(args.tenant_id)

    if not rules_to_run:
        print("No active business rules found.")
        return 0

    print(f"{'TERM':<25} {'RULE_ID':<20} {'TABLE':<25} RESULT")
    any_failed = False
    for r in rules_to_run:
        res = evaluate_business_rule(r["rule_id"], confirm_large=args.confirm_large)
        if res["error"]:
            any_failed = True
            result_str = f"ERROR: {res['error']}"
        else:
            result_str = f"{res['matched']}/{res['total']} matched"
        print(f"{r.get('glossary_term', '-'):<25} {r['rule_id']:<20} {r.get('table_name', '-'):<25} {result_str}")

    if any_failed:
        print("\nOne or more rules FAILED TO EVALUATE -- see ERROR entries above.")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
