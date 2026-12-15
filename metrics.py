"""
metrics.py
==========

Phase 10 (Metrics) /. First real code for
`metric_metadata` -- the table has existed since before this session
(with `ai_eligible` added ahead of time as prep for the
Governed Context Layer), but nothing ever created a row in it. This
module is plain CRUD, matching `metadata.py`'s `data_layer` functions
(closest existing precedent -- a simple, tenant-scoped, admin-managed
config object) in both shape and error-handling posture: no audit-log
call (data_layer doesn't log either), tenant-boundary checks done HERE
for any cross-object reference (base_table_id), not left to the caller.

A metric is deliberately NOT computed/evaluated by this module -- there
is no "run this metric" concept here, only definition management.
Evaluation (turning `sql_expression` into a real number against live or
landed data) is out of scope for Phase 10 and not part of this pass.
"""
from __future__ import annotations

import uuid
from typing import Any, Dict, List, Optional

import database
import metadata


def get_metric(metric_id: str) -> Optional[Dict[str, Any]]:
    return database.fetch_one("SELECT * FROM metric_metadata WHERE metric_id = :id", {"id": metric_id})


def metric_belongs_to_tenant(metric_id: str, tenant_id: str) -> bool:
    row = database.fetch_one(
        "SELECT 1 AS ok FROM metric_metadata WHERE metric_id = :id AND tenant_id = :tid",
        {"id": metric_id, "tid": tenant_id},
    )
    return row is not None


def metric_name_exists(tenant_id: str, metric_name: str) -> bool:
    """checked BEFORE insert by suggest_metrics.py,
    rather than catching the UNIQUE(tenant_id, metric_name) IntegrityError
    after the fact -- avoids depending on a DB-specific exception type,
    matches this codebase's general check-then-write preference. The
    constraint itself is correct and deliberately NOT loosened to be
    per-table: Layer 3's metric bypass picks one best match
    tenant-wide, so two different tables each claiming "Total Revenue"
    really would be retrieval-ambiguous, not a false alarm."""
    row = database.fetch_one(
        "SELECT 1 AS ok FROM metric_metadata WHERE tenant_id = :tid AND metric_name = :name",
        {"tid": tenant_id, "name": metric_name},
    )
    return row is not None


def list_metrics(tenant_id: str, include_inactive: bool = False) -> List[Dict[str, Any]]:
    """Tenant's metrics, joined to the base table's name for display --
    ordered alphabetically, matching list_data_layers()'s simplicity."""
    clause = "" if include_inactive else "AND m.active_flag = TRUE"
    return database.fetch_all(
        f"""
        SELECT m.*, t.table_name AS base_table_name
        FROM metric_metadata m
        LEFT JOIN table_metadata t ON t.table_id = m.base_table_id
        WHERE m.tenant_id = :tid {clause}
        ORDER BY m.metric_name
        """,
        {"tid": tenant_id},
    )


def list_confirmed_metrics_for_table(tenant_id: str, table_id: str) -> List[Dict[str, Any]]:
    """
    the table-scoped, CONFIRMED-only counterpart to
    list_metrics() above -- needed by description_generation.py's new
    context-deepening (a column's description can reference an already-
    confirmed metric built on the same table, e.g. "this column feeds
    the confirmed Total Revenue metric"). `is_reviewed = TRUE` -- a
    still-unconfirmed suggested metric is not yet "governed evidence,"
    same reasoning semantic.get_glossary_terms_for_table() already uses.
    """
    return database.fetch_all(
        "SELECT * FROM metric_metadata WHERE tenant_id = :tid AND base_table_id = :table_id "
        "AND active_flag = TRUE AND is_reviewed = TRUE ORDER BY metric_name",
        {"tid": tenant_id, "table_id": table_id},
    )


def create_metric(
    tenant_id: str, metric_name: str, business_description: Optional[str] = None,
    business_definition: Optional[str] = None, sql_expression: Optional[str] = None,
    base_table_id: Optional[str] = None, aggregation_method: Optional[str] = None,
    unit_of_measure: Optional[str] = None, business_domain: Optional[str] = None,
    synonyms: Optional[str] = None, ai_eligible: bool = True, is_reviewed: bool = True,
    metric_source: str = "human", reference_metric_id: Optional[str] = None,
    joined_table_id: Optional[str] = None, join_relationship_id: Optional[str] = None,
) -> str:
    """Create a tenant's metric_metadata row. Returns the new metric_id.

    Uses execute(), not fetch_one() with INSERT...RETURNING -- same
    reasoning as create_data_layer() (fetch_one()
    doesn't commit).

    base_table_id, if given, must belong to this tenant -- checked HERE,
    not left to the caller, matching assign_table_layer()'s pattern
    (own "cross-object write" rule) rather than
    create_data_layer()'s target_connection_id (deliberately left
    unchecked per) -- base_table_id is more consequential, since a
    wrong tenant's table_id here would let one tenant's metric silently
    reference another tenant's schema.

    is_reviewed/ai_eligible are both TRUE by default
    -- a human typing a metric into this function IS the review (same
    posture as every other human-entered field in this schema). Only
    suggest_metrics.py's LLM-proposed rows pass both False explicitly --
    unreviewed suggestions are never ai_eligible, so they can never be
    used for Layer 3's metric bypass until a human confirms them.

    metric_source ('human' | 'llm' | 'reference') and
    reference_metric_id are optional, additive fields -- every existing
    caller (suggest_metrics.py included) is unaffected and keeps the
    'human' default. bind_reference_metrics.py is the only caller that
    passes metric_source='reference' + a real reference_metric_id.

    joined_table_id/join_relationship_id are optional,
    additive fields for a Job 3b cross-table metric. Both, if given, are
    checked against this tenant HERE (same reasoning as base_table_id
    above) -- joined_table_id must belong to the tenant, and
    join_relationship_id must be a CONFIRMED (is_reviewed=TRUE) tenant
    relationship connecting base_table_id and joined_table_id, in either
    direction. ai_eligible is forced FALSE for a joined metric regardless
    of what the caller passes -- execution isn't built yet (confirm_metric()
    enforces the same rule when a suggested one is later reviewed).
    """
    if metric_source not in ("human", "llm", "reference"):
        raise ValueError("metric_source must be one of 'human', 'llm', 'reference'")
    if base_table_id is not None and not metadata.table_belongs_to_tenant(base_table_id, tenant_id):
        raise ValueError(f"base_table_id '{base_table_id}' does not belong to tenant '{tenant_id}'.")
    if joined_table_id is not None:
        if base_table_id is None:
            raise ValueError("joined_table_id requires base_table_id")
        if not metadata.table_belongs_to_tenant(joined_table_id, tenant_id):
            raise ValueError(f"joined_table_id '{joined_table_id}' does not belong to tenant '{tenant_id}'.")
        if not join_relationship_id:
            raise ValueError("joined_table_id requires join_relationship_id")
        rel = database.fetch_one(
            "SELECT source_table_id, target_table_id FROM table_relationship_metadata "
            "WHERE relationship_id = :rid AND tenant_id = :tid AND is_reviewed = TRUE AND active_flag = TRUE",
            {"rid": join_relationship_id, "tid": tenant_id})
        if not rel or {rel["source_table_id"], rel["target_table_id"]} != {base_table_id, joined_table_id}:
            raise ValueError(f"join_relationship_id '{join_relationship_id}' is not a confirmed relationship "
                             f"connecting base_table_id and joined_table_id for this tenant.")
        ai_eligible = False  # execution not built yet, regardless of caller intent
    metric_id = f"metric_{uuid.uuid4().hex[:12]}"
    database.execute(
        """
        INSERT INTO metric_metadata
            (metric_id, tenant_id, metric_name, business_description, business_definition,
             sql_expression, base_table_id, aggregation_method, unit_of_measure,
             business_domain, synonyms, ai_eligible, is_reviewed, metric_source, reference_metric_id,
             joined_table_id, join_relationship_id)
        VALUES
            (:metric_id, :tenant_id, :metric_name, :business_description, :business_definition,
             :sql_expression, :base_table_id, :aggregation_method, :unit_of_measure,
             :business_domain, :synonyms, :ai_eligible, :is_reviewed, :metric_source, :reference_metric_id,
             :joined_table_id, :join_relationship_id)
        """,
        {
            "metric_id": metric_id, "tenant_id": tenant_id, "metric_name": metric_name,
            "business_description": business_description, "business_definition": business_definition,
            "sql_expression": sql_expression, "base_table_id": base_table_id,
            "aggregation_method": aggregation_method, "unit_of_measure": unit_of_measure,
            "business_domain": business_domain, "synonyms": synonyms, "ai_eligible": ai_eligible,
            "is_reviewed": is_reviewed, "metric_source": metric_source,
            "reference_metric_id": reference_metric_id,
            "joined_table_id": joined_table_id, "join_relationship_id": join_relationship_id,
        },
    )
    return metric_id


def update_metric(metric_id: str, tenant_id: str, **fields: Any) -> None:
    """Update a metric_metadata row -- caller (app.py) must verify
    metric_id belongs to tenant_id via metric_belongs_to_tenant() BEFORE
    calling this; the tenant_id filter below is defense-in-depth, same
    two-layer pattern as update_data_layer()."""
    allowed = {
        "metric_name", "business_description", "business_definition", "sql_expression",
        "base_table_id", "aggregation_method", "unit_of_measure", "business_domain",
        "synonyms", "active_flag", "ai_eligible",
        "latest_per",  # a JSON {"key", "order_by"} -- see below
    }
    updates = {k: v for k, v in fields.items() if k in allowed}
    if "latest_per" in updates and updates["latest_per"] is not None and not isinstance(updates["latest_per"], str):
        import json as _json
        updates["latest_per"] = _json.dumps(updates["latest_per"])
    if not updates:
        return
    if "base_table_id" in updates and updates["base_table_id"] is not None:
        if not metadata.table_belongs_to_tenant(updates["base_table_id"], tenant_id):
            raise ValueError(f"base_table_id '{updates['base_table_id']}' does not belong to tenant '{tenant_id}'.")
    set_clause = ", ".join(f"{k} = :{k}" for k in updates)
    # editing ANY field implies review, same as
    # relationships.update_relationship() -- a human touching a
    # suggested metric's fields is itself a form of reviewing it, even
    # outside the dedicated confirm_metric()/reject_metric() path.
    set_clause += ", is_reviewed = TRUE"
    updates["metric_id"] = metric_id
    updates["tenant_id"] = tenant_id
    database.execute(
        f"UPDATE metric_metadata SET {set_clause} WHERE metric_id = :metric_id AND tenant_id = :tenant_id",
        updates,
    )


def set_metric_active(metric_id: str, tenant_id: str, active: bool) -> None:
    """Deactivate/reactivate -- soft delete only, matching every other
    *_metadata table's active_flag convention in this schema (never a
    real DELETE for a definitional object something else might
    reference -- a metric could be linked from a future SQL Agent
    answer's provenance)."""
    update_metric(metric_id, tenant_id, active_flag=active)


def list_suggested_metrics(tenant_id: str) -> List[Dict[str, Any]]:
    """unreviewed, LLM-proposed metrics awaiting a
    human's confirm/reject -- same shape as list_metrics() but filtered
    to is_reviewed=FALSE, for the /metrics page's "Suggested" section."""
    return database.fetch_all(
        """
        SELECT m.*, t.table_name AS base_table_name
        FROM metric_metadata m
        LEFT JOIN table_metadata t ON t.table_id = m.base_table_id
        WHERE m.tenant_id = :tid AND m.is_reviewed = FALSE AND m.active_flag = TRUE
        ORDER BY m.metric_name
        """,
        {"tid": tenant_id},
    )


def confirm_metric(metric_id: str, tenant_id: str, reviewed_by: Optional[str] = None) -> None:
    """Promotes a suggested metric to reviewed + ai_eligible -- the ONLY
    way a suggest_metrics.py row can become usable for Layer 3's metric
    bypass. Mirrors relationships.confirm_relationship() exactly.

    a JOINED metric (joined_table_id set, Job 3b) is
    still confirmed here -- a human or LLM reviewer can approve its
    DEFINITION -- but never becomes ai_eligible, because nothing downstream
    (facts_layer._compute_metric_value / Layer 5) yet knows how to execute
    a two-table metric. It surfaces as the existing 'not_ai_eligible'
    status (review_template.py already distinguishes this from 'approved'
    and 'pending' -- no new status needed) until Job 3b's execution half
    ships. Confirming it now is still useful: the definition is locked in
    and won't be re-suggested.
    """
    m = get_metric(metric_id)
    ai_eligible = not (m and m.get("joined_table_id"))
    database.execute(
        """
        UPDATE metric_metadata SET is_reviewed = TRUE, ai_eligible = :ai_eligible,
            reviewed_by = :reviewed_by, reviewed_at = now(), updated_at = now()
        WHERE metric_id = :metric_id AND tenant_id = :tenant_id
        """,
        {"metric_id": metric_id, "tenant_id": tenant_id, "reviewed_by": reviewed_by, "ai_eligible": ai_eligible},
    )


def reject_metric(metric_id: str, tenant_id: str, reviewed_by: Optional[str] = None) -> None:
    """Soft-deletes a suggested metric a human decided was wrong/not
    useful -- is_reviewed=TRUE so it stops showing as pending, active_flag=FALSE
    so it's excluded everywhere else (list_metrics(), Layer 3). Mirrors
    relationships.reject_relationship() exactly."""
    database.execute(
        """
        UPDATE metric_metadata SET is_reviewed = TRUE, active_flag = FALSE,
            reviewed_by = :reviewed_by, reviewed_at = now(), updated_at = now()
        WHERE metric_id = :metric_id AND tenant_id = :tenant_id
        """,
        {"metric_id": metric_id, "tenant_id": tenant_id, "reviewed_by": reviewed_by},
    )


# ---------------------------------------------------------------------------
# CLI -- convention: every CRUD module gets a script
# entry point, not UI-only. `create` is the one that matters most here --
# lets metrics be created for real (and then compiled/embedded)
# without needing the UI built first.
# ---------------------------------------------------------------------------
import argparse
import sys


def _parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Manage BYOD metric definitions (ROADMAP.md Phase 10).")
    sub = parser.add_subparsers(dest="command", required=True)

    p_list = sub.add_parser("list", help="List a tenant's metrics")
    p_list.add_argument("--tenant-id", required=True)
    p_list.add_argument("--include-inactive", action="store_true")

    p_create = sub.add_parser("create", help="Create a metric")
    p_create.add_argument("--tenant-id", required=True)
    p_create.add_argument("--metric-name", required=True)
    p_create.add_argument("--business-description", default=None)
    p_create.add_argument("--business-definition", default=None)
    p_create.add_argument("--sql-expression", default=None)
    p_create.add_argument("--base-table-id", default=None)
    p_create.add_argument("--aggregation-method", default=None)
    p_create.add_argument("--unit-of-measure", default=None)
    p_create.add_argument("--business-domain", default=None)
    p_create.add_argument("--synonyms", default=None)

    return parser.parse_args(argv)


def main(argv=None) -> int:
    args = _parse_args(argv)
    if args.command == "list":
        rows = list_metrics(args.tenant_id, include_inactive=args.include_inactive)
        if not rows:
            print("No metrics found.")
            return 0
        for r in rows:
            print(f"{r['metric_id']}  {r['metric_name']!r}  base_table={r.get('base_table_name') or '-'}  "
                  f"active={r['active_flag']}  ai_eligible={r['ai_eligible']}")
        return 0
    if args.command == "create":
        metric_id = create_metric(
            args.tenant_id, args.metric_name,
            business_description=args.business_description,
            business_definition=args.business_definition,
            sql_expression=args.sql_expression,
            base_table_id=args.base_table_id,
            aggregation_method=args.aggregation_method,
            unit_of_measure=args.unit_of_measure,
            business_domain=args.business_domain,
            synonyms=args.synonyms,
        )
        print(f"Created metric_id={metric_id}")
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
