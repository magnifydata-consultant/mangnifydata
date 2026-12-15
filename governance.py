"""
governance.py
===============

Closes two specific gaps identified against the product vision's own
convergence model (Catalog + Profiling + Relationships + Glossary +
Governance + Lineage -> Trusted Context -> AI):

1. **Business Glossary <-> Catalog linking.** `business_glossary` existed
   as a standalone table with no code ever connecting a term to the actual
   columns it describes. The vision's own example is explicit that a term
   ("Revenue") maps to MULTIPLE assets simultaneously
   (orders.total_amount AND invoices.net_amount) -- `glossary_term_mapping`
   is the many-to-many junction table that makes this real, and this module
   is what reads/writes it.

2. **Ownership.** `table_metadata.data_owner`/`data_steward` existed as
   columns with zero code ever setting them.

3. **Per-purpose AI-usage approval.** `semantic_column_metadata.ai_enabled`
   was one blanket flag. The vision wants granular gates: a column can be
   approved for analytics without being approved for an AI agent to
   reference in generated SQL, or for RAG retrieval. All three
   (`ai_approved_analytics`/`ai_approved_nl2sql`/`ai_approved_rag`) default
   to FALSE -- secure by default, the same principle as security.py:
   nothing is AI-usable until a human explicitly approves it for that
   specific purpose.

Nothing here is auto-suggested the way semantic.py's PII detection is --
ownership and glossary linkage aren't guessable from a column name, and
AI-usage approval is deliberately a human decision, not a heuristic. This
module is pure CRUD + read helpers; a UI's "save" button calls straight
into these functions.
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import audit
import database

logger = logging.getLogger("byod.governance")

_AI_PURPOSES = {"analytics", "nl2sql", "rag", "description_generation"}
_PURPOSE_COLUMN = {
    "analytics": "ai_approved_analytics",
    "nl2sql": "ai_approved_nl2sql",
    "rag": "ai_approved_rag",
    # completes original design -- named back
    # then, never built until now.
    "description_generation": "ai_approved_description_generation",
}


# ---------------------------------------------------------------------------
# Glossary <-> Catalog linking
# ---------------------------------------------------------------------------
def link_term_to_asset(
    tenant_id: str,
    glossary_id: str,
    table_id: str,
    column_name: Optional[str] = None,
    actor: Optional[str] = None,
) -> str:
    """
    Link a business glossary term to a table (column_name=None) or a
    specific column. Idempotent: re-linking the same (term, table, column)
    never creates a duplicate row.

    a PERSON linking a term is itself the review, so the
    link is written `confirmed` / source `human`. If an automated proposal
    (pending) or an earlier rejection already exists for the same pair, a
    human link confirms it -- the most recent explicit human decision wins.
    """
    # both sides of the link must belong to this tenant
    # (principle #7) -- the UI routes only ever checked the table side.
    owned = database.fetch_one(
        "SELECT (SELECT tenant_id FROM business_glossary WHERE glossary_id = :gid) AS term_tenant, "
        "       (SELECT tenant_id FROM table_metadata WHERE table_id = :tid) AS table_tenant",
        {"gid": glossary_id, "tid": table_id})
    if not owned or owned["term_tenant"] != tenant_id or owned["table_tenant"] != tenant_id:
        raise ValueError("glossary term and table must both exist and belong to this tenant")
    if column_name is not None:
        # the column must exist on the table (there is no
        # FK). Imported here, not at module top, to keep governance.py's own
        # import surface as small as it has always been.
        import metadata
        real = metadata.resolve_column_name(table_id, column_name)
        if real is None:
            raise ValueError(f"column '{column_name}' does not exist on table '{table_id}'")
        column_name = real
    mapping_id = f"map_{uuid.uuid4().hex[:12]}"
    now = datetime.now(timezone.utc)
    database.execute(
        """
        INSERT INTO glossary_term_mapping (mapping_id, tenant_id, glossary_id, table_id, column_name, created_at,
                                           status, source, reviewed_by, reviewed_at)
        VALUES (:mapping_id, :tenant_id, :glossary_id, :table_id, :column_name, :now,
                'confirmed', 'human', :actor, :now)
        ON CONFLICT (glossary_id, table_id, COALESCE(column_name, '')) DO UPDATE SET
            status = 'confirmed', reviewed_by = EXCLUDED.reviewed_by, reviewed_at = EXCLUDED.reviewed_at
            WHERE glossary_term_mapping.status <> 'confirmed'
        """,
        {
            "mapping_id": mapping_id, "tenant_id": tenant_id, "glossary_id": glossary_id,
            "table_id": table_id, "column_name": column_name, "now": now, "actor": actor,
        },
    )
    return mapping_id


def unlink_term_from_asset(glossary_id: str, table_id: str, column_name: Optional[str] = None,
                           actor: Optional[str] = None) -> None:
    """unlinking marks the link `rejected` instead of
    deleting it. Deleting would let the next automated linking run propose
    the exact same link again; a rejected row is remembered (reject != delete,
    principle #9) and is invisible to everything that uses links, which only
    reads `confirmed`. A later explicit human link re-confirms it."""
    database.execute(
        """
        UPDATE glossary_term_mapping SET status = 'rejected', reviewed_by = :actor, reviewed_at = :now
        WHERE glossary_id = :gid AND table_id = :tid AND COALESCE(column_name, '') = COALESCE(:col, '')
        """,
        {"gid": glossary_id, "tid": table_id, "col": column_name, "actor": actor,
         "now": datetime.now(timezone.utc)},
    )


def get_terms_for_column(table_id: str, column_name: str) -> List[Dict[str, Any]]:
    """
    Every glossary term linked to a specific column. This is the "what does
    this mean?" answer the vision's orders.total_amount example wants shown
    inline on the column, not as a separate lookup.
    """
    return database.fetch_all(
        """
        SELECT g.* FROM glossary_term_mapping m
        JOIN business_glossary g ON g.glossary_id = m.glossary_id
        WHERE m.table_id = :tid AND m.column_name = :col AND g.active_flag = TRUE
          AND m.status = 'confirmed'  -- DECISIONS.md #197
        ORDER BY g.term
        """,
        {"tid": table_id, "col": column_name},
    )


def get_terms_for_table(table_id: str) -> List[Dict[str, Any]]:
    """Every glossary term linked at the table level (column_name IS NULL)."""
    return database.fetch_all(
        """
        SELECT g.* FROM glossary_term_mapping m
        JOIN business_glossary g ON g.glossary_id = m.glossary_id
        WHERE m.table_id = :tid AND m.column_name IS NULL AND g.active_flag = TRUE
          AND m.status = 'confirmed'  -- DECISIONS.md #197
        ORDER BY g.term
        """,
        {"tid": table_id},
    )


def get_mapped_assets_for_term(glossary_id: str) -> List[Dict[str, Any]]:
    """
    Every asset a term maps to -- the reverse direction. This is what
    powers "Revenue -> orders.total_amount, invoices.net_amount" on the
    glossary side.
    """
    return database.fetch_all(
        """
        SELECT m.table_id, m.column_name, t.table_name
        FROM glossary_term_mapping m
        JOIN table_metadata t ON t.table_id = m.table_id
        WHERE m.glossary_id = :gid AND m.status = 'confirmed'  -- DECISIONS.md #197
        ORDER BY t.table_name, m.column_name
        """,
        {"gid": glossary_id},
    )


# ---------------------------------------------------------------------------
# Ownership
# ---------------------------------------------------------------------------
def set_ownership(table_id: str, data_owner: Optional[str] = None, data_steward: Optional[str] = None, actor: Optional[str] = None) -> None:
    """Set owner/steward on table_metadata. Only updates fields actually passed."""
    updates: Dict[str, Any] = {}
    if data_owner is not None:
        updates["data_owner"] = data_owner
    if data_steward is not None:
        updates["data_steward"] = data_steward
    if not updates:
        return
    set_clause = ", ".join(f"{k} = :{k}" for k in updates)
    updates["updated_at"] = datetime.now(timezone.utc)
    updates["table_id"] = table_id
    database.execute(
        f"UPDATE table_metadata SET {set_clause}, updated_at = :updated_at WHERE table_id = :table_id",
        updates,
    )
    row = database.fetch_one("SELECT tenant_id FROM table_metadata WHERE table_id = :id", {"id": table_id})
    if row:
        audit.log_event(row["tenant_id"], "ownership_set", actor or "unknown", table_id=table_id,
                         details=f"owner={data_owner!r}, steward={data_steward!r}")


def get_ownership(table_id: str) -> Dict[str, Optional[str]]:
    row = database.fetch_one(
        "SELECT data_owner, data_steward FROM table_metadata WHERE table_id = :id", {"id": table_id}
    )
    return row or {"data_owner": None, "data_steward": None}


def list_unowned_tables(tenant_id: str) -> List[Dict[str, Any]]:
    """Tables with no owner set yet -- a governance completeness signal, same
    spirit as the maturity-assessment idea discussed earlier."""
    return database.fetch_all(
        """
        SELECT table_id, table_name FROM table_metadata
        WHERE tenant_id = :tid AND active_flag = TRUE AND (data_owner IS NULL OR data_owner = '')
        ORDER BY table_name
        """,
        {"tid": tenant_id},
    )


# ---------------------------------------------------------------------------
# Per-purpose AI-usage approval
# ---------------------------------------------------------------------------
class NotReviewedError(PermissionError):
    """Raised when AI approval is attempted on a column that hasn't been
    reviewed yet. This is Step 2's actual enforcement: is_reviewed=TRUE and
    ai_approved_*=TRUE were previously two independent, unordered flags --
    nothing stopped an untouched auto-suggestion from being AI-approved.
    This makes REVIEWED a hard prerequisite for APPROVED, matching the
    product roadmap's DISCOVERED -> REVIEWED -> APPROVED lifecycle."""


def set_ai_approval(
    table_id: str,
    column_name: str,
    analytics: Optional[bool] = None,
    nl2sql: Optional[bool] = None,
    rag: Optional[bool] = None,
    approved_by: Optional[str] = None,
    description_generation: Optional[bool] = None,
) -> None:
    """
    Set one or more AI-usage approval flags for a column. Only updates the
    purposes actually passed (None means "leave unchanged").

    Enforces review-before-approval: raises NotReviewedError if the column's
    semantic_column_metadata.is_reviewed isn't TRUE yet and any purpose is
    being set to True. Revoking approval (setting a purpose to False) is
    always allowed regardless of review state -- removing access should
    never be blocked by a missing review.

    `approved_by` is recorded per-purpose (own _by/_at columns per purpose),
    since analytics/nl2sql/rag can be approved independently by different
    people at different times -- one shared timestamp couldn't answer
    "who approved this for NL2SQL specifically."
    """
    # the fourth purpose finally has a setter. Before,
    # nothing could set it: this function rejected the keyword, so the UI's
    # per-column toggle raised TypeError (a 500), and every column stayed
    # FALSE -- meaning no LLM step ever received real values, consent or not.
    # Same rules as the other three: review first to grant, revoke always.
    requested = {"analytics": analytics, "nl2sql": nl2sql, "rag": rag,
                 "description_generation": description_generation}
    granting = any(v is True for v in requested.values())

    if granting:
        row = database.fetch_one(
            "SELECT is_reviewed FROM semantic_column_metadata WHERE table_id = :tid AND column_name = :col",
            {"tid": table_id, "col": column_name},
        )
        if not row or not row.get("is_reviewed"):
            raise NotReviewedError(
                f"Cannot approve '{table_id}.{column_name}' for AI use -- it hasn't been reviewed yet. "
                f"Call semantic.update_semantic_column() or semantic.mark_reviewed() first."
            )

    now = datetime.now(timezone.utc)
    updates: Dict[str, Any] = {}
    for purpose, value in requested.items():
        if value is not None:
            col = _PURPOSE_COLUMN[purpose]
            updates[col] = value
            updates[f"{col}_by"] = approved_by
            updates[f"{col}_at"] = now
    if not updates:
        return
    set_clause = ", ".join(f"{k} = :{k}" for k in updates)
    updates["updated_at"] = now
    updates["table_id"] = table_id
    updates["column_name"] = column_name
    database.execute(
        f"""UPDATE semantic_column_metadata SET {set_clause}, updated_at = :updated_at
            WHERE table_id = :table_id AND column_name = :column_name""",
        updates,
    )
    row = database.fetch_one(
        "SELECT tenant_id FROM semantic_column_metadata WHERE table_id = :id AND column_name = :c",
        {"id": table_id, "c": column_name},
    )
    if row:
        for purpose, value in requested.items():
            if value is not None:
                action = f"ai_approved_{purpose}" if value else f"ai_revoked_{purpose}"
                audit.log_event(row["tenant_id"], action, approved_by or "unknown",
                                 table_id=table_id, column_name=column_name)


def get_ai_approval(table_id: str, column_name: str) -> Dict[str, Any]:
    row = database.fetch_one(
        """
        SELECT ai_approved_analytics, ai_approved_nl2sql, ai_approved_rag, ai_approved_description_generation,
               ai_approved_analytics_by, ai_approved_analytics_at,
               ai_approved_nl2sql_by, ai_approved_nl2sql_at,
               ai_approved_rag_by, ai_approved_rag_at,
               ai_approved_description_generation_by, ai_approved_description_generation_at
        FROM semantic_column_metadata WHERE table_id = :tid AND column_name = :col
        """,
        {"tid": table_id, "col": column_name},
    )
    # Secure by default: no semantic row at all means nothing is approved,
    # not an accidental "everything allowed" if the dict were simply empty.
    return row or {
        "ai_approved_analytics": False, "ai_approved_nl2sql": False, "ai_approved_rag": False, "ai_approved_description_generation": False,
        "ai_approved_analytics_by": None, "ai_approved_analytics_at": None,
        "ai_approved_nl2sql_by": None, "ai_approved_nl2sql_at": None,
        "ai_approved_rag_by": None, "ai_approved_rag_at": None,
        "ai_approved_description_generation_by": None, "ai_approved_description_generation_at": None,
    }


def is_ai_usable(table_id: str, column_name: str, purpose: str) -> bool:
    """
    The actual gate a future sql_agent.py/rag.py MUST check before touching
    a column. purpose is one of "analytics"/"nl2sql"/"rag".
    """
    if purpose not in _AI_PURPOSES:
        raise ValueError(f"purpose must be one of {_AI_PURPOSES}, got {purpose!r}")
    approval = get_ai_approval(table_id, column_name)
    return bool(approval.get(_PURPOSE_COLUMN[purpose], False))


_LLM_MODES = ("DISABLED", "METADATA_ONLY", "METADATA_AND_SAMPLES")


def get_llm_mode(tenant_id: str) -> str:
    """
    the tenant-level CEILING for cloud LLM use -- not a
    per-table/connection cascade like retention_days, deliberately
    tenant-only (locked shape). Returns 'DISABLED' if the tenant row
    itself is missing (secure by default, same as everywhere else in this
    file), not just relying on the column's own DB default.
    """
    row = database.fetch_one("SELECT llm_mode FROM tenant_metadata WHERE tenant_id = :tid", {"tid": tenant_id})
    return row["llm_mode"] if row and row.get("llm_mode") in _LLM_MODES else "DISABLED"


def sample_data_allowed(tenant_id: str) -> bool:
    """
    THE gate for "may real sample VALUES be extracted
    from this tenant's live data at all" -- genuinely separate from
    llm_call_allowed(), which gates "may a cloud LLM be called." A real
    misuse was found and fixed: profiling.py's distinct-value capture
    touches no LLM whatsoever -- a plain SQL query against the
    tenant's own source -- yet was checking llm_call_allowed(requires_
    samples=True), reusing a gate whose own docstring says it's for
    cloud LLM calls specifically. This function is what that code should
    have checked instead, and now does.

    Secure by default, same posture as everywhere else in this file:
    returns False if the tenant row is missing, exactly like
    get_llm_mode() above.
    """
    row = database.fetch_one("SELECT sample_data_consent FROM tenant_metadata WHERE tenant_id = :tid", {"tid": tenant_id})
    return bool(row and row.get("sample_data_consent"))


def llm_call_allowed(tenant_id: str, requires_samples: bool) -> bool:
    """
    THE gate any code that calls a cloud LLM API MUST check first --
    description_generation.py and any future Layer 2
    Phase 15/Phase 6/MDM code that touches a cloud LLM, locked
    "applies uniformly, not re-decided per feature" scope. Does NOT
    replace per-column is_ai_usable() approval or PII hard
    exclusion -- this is the ceiling those checks still operate within,
    not a substitute for them.
    """
    mode = get_llm_mode(tenant_id)
    if mode == "DISABLED":
        return False
    if requires_samples:
        return mode == "METADATA_AND_SAMPLES"
    return True  # METADATA_ONLY or METADATA_AND_SAMPLES both permit a metadata-only call


class ConnectionUnavailableError(Exception):
    """
    Raised by require_active_connection() below. Carries connection_id
    and a short, human-readable reason (never found for this tenant /
    inactive) -- callers catch this and present it however fits their
    own context (CLI print+exit, an HTTP redirect message, a `{"mode":
    "declined", ...}` dict, re-raised as a more specific error type like
    Layer5Error) rather than this function dictating one presentation
    for every caller.
    """
    def __init__(self, connection_id: str, reason: str):
        self.connection_id = connection_id
        self.reason = reason
        super().__init__(f"connection_id '{connection_id}': {reason}")


def require_active_connection(connection_id: str, tenant_id: str) -> Dict[str, Any]:
    """
    THE single shared choke point for "does this connection exist for
    this tenant, and is it active" -- own explicit
    finding: this exact check had been independently reimplemented (or
    forgotten) at eight-plus separate call sites across this project
    (layer5_execution.py/data_quality.py/profiling.py
    review_template.py; layer3_retrieval.py; description_
    generation.py/suggest_metrics.py/suggest_glossary_terms.py/suggest_
    business_rules.py) before this function existed, with no shared
    choke point enforcing it -- meaning a ninth new call site could
    silently repeat the same mistake. Returns the full connection_
    metadata row (a dict) on success. Raises ConnectionUnavailableError
    otherwise -- never returns None/False, so a caller can't accidentally
    skip checking a falsy return value the way a few of the fixed sites
    almost did.

    Deliberately does NOT filter on connection_role, storage type, or
    anything else beyond existence/tenant ownership/active_flag -- those
    are separate, caller-specific concerns (e.g. workspace.html's TARGET-
    only dropdown), not part of this one shared check's job.
    """
    row = database.fetch_one(
        "SELECT * FROM connection_metadata WHERE connection_id = :id AND tenant_id = :tid",
        {"id": connection_id, "tid": tenant_id},
    )
    if row is None:
        raise ConnectionUnavailableError(connection_id, f"not found for tenant '{tenant_id}'")
    if not row["active_flag"]:
        raise ConnectionUnavailableError(connection_id, "is inactive (active_flag = FALSE)")
    return row


def list_active_connections(tenant_id: str, role: Optional[str] = None) -> List[Dict[str, Any]]:
    """
    the general form of `list_active_source_
    connections()` below -- every UI connection SELECTOR that feeds a
    real trigger (generate facts, suggest metrics/terms/rules, run AI
    Layer, run profiling, view relationships, pick a transformation/
    workspace default) was listing `metadata.list_connections()`
    UNFILTERED, meaning an inactive connection was still fully
    SELECTABLE from every one of them -- the dropdown itself never
    prevented picking one, only the backend call after submission did
    (correctly, per ``-``). This is the shared choke point for
    that: `role=None` for "any active connection," `role='SOURCE'`/
    `'TARGET'` to narrow, same as `metadata.list_connections()`'s own
    `connection_role` field.
    """
    if role:
        return database.fetch_all(
            "SELECT * FROM connection_metadata WHERE tenant_id = :tid AND connection_role = :role AND active_flag = TRUE "
            # a FILE connection is not a SQL source -- its data is reached through its linked
            # landed connection (an ordinary PostgreSQL SOURCE), so the sweeps skip it
            "AND COALESCE(type, '') NOT IN ('files', 'odata') "
            "ORDER BY connection_name",
            {"tid": tenant_id, "role": role},
        )
    return database.fetch_all(
        "SELECT * FROM connection_metadata WHERE tenant_id = :tid AND active_flag = TRUE ORDER BY connection_name",
        {"tid": tenant_id},
    )


def list_active_source_connections(tenant_id: str) -> List[Dict[str, Any]]:
    """
    the shared "no specific connection given -- do it
    for every active SOURCE connection instead" helper. Matches flow_
    controller.py's own long-established sweep query exactly (`WHERE
    tenant_id = :tid AND connection_role = 'SOURCE' AND active_flag =
    TRUE`) and the same convention review_template.py's tenant-wide
    combined mode already used -- omitting `--connection-id`
    means "sweep everything usable," not "pick a hardcoded fallback"
    (real bug) and NOT "refuse to run" (own overcorrection,
    caught directly by the user immediately after).

    TARGET connections are deliberately excluded -- every caller of this
    function processes SOURCE data (descriptions, suggestions,
    embeddings), never a TARGET connection, same distinction ingestion.py
    /metadata_populate.py already enforce elsewhere.

    now a thin wrapper over the more general list_
    active_connections(tenant_id, role="SOURCE") above -- kept as its
    own named function since every one of its six existing callers
    (the CLI scripts) already calls it by this name; not worth churning
    those call sites just to remove one function.
    """
    return list_active_connections(tenant_id, role="SOURCE")


def list_ai_approved_columns(tenant_id: str, purpose: str) -> List[Dict[str, Any]]:
    """Every column approved for a given AI purpose -- what sql_agent.py/rag.py
    would actually query to know its allowed surface area."""
    if purpose not in _AI_PURPOSES:
        raise ValueError(f"purpose must be one of {_AI_PURPOSES}, got {purpose!r}")
    col = _PURPOSE_COLUMN[purpose]
    return database.fetch_all(
        f"""
        SELECT s.table_id, s.column_name, t.table_name
        FROM semantic_column_metadata s
        JOIN table_metadata t ON t.table_id = s.table_id
        WHERE s.tenant_id = :tid AND s.{col} = TRUE
        ORDER BY t.table_name, s.column_name
        """,
        {"tid": tenant_id},
    )
