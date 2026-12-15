"""
semantic.py
============

Semantic metadata: turns physical `table_metadata`/`column_metadata` into
business-meaningful `semantic_table_metadata`/`semantic_column_metadata`,
plus a simple `business_glossary`.

Two-stage design, deliberately:

1. **Auto-suggest** (`populate_semantic_defaults`) -- generates best-guess
   business names and PII/sensitivity flags from column names alone (no
   data sampling, so it's cheap and safe to run on every discovered table).
   This is intentionally a starting point, not an authoritative answer --
   heuristics catch obvious cases (a column literally named "email") and
   miss subtle ones (a column named "contact_info" that happens to hold
   emails). It exists so there's always *something* to review, closing the
   real governance gap identified earlier: `table_metadata.sensitivity_
   classification` was NULL on every discovered table with no code to ever
   set it.

2. **Human correction** (`update_semantic_column` / `update_semantic_table`)
   -- overrides the auto-suggestion. This is what a review UI's "save"
   button calls. Auto-suggestions are never treated as final; they're a
   draft a person is expected to confirm or correct.

This module also propagates the strongest column-level sensitivity found
up to `table_metadata.sensitivity_classification`, since that's the field
the rest of the schema (and any future access-policy enforcement) actually
reads.
"""

from __future__ import annotations

import json
import logging
import re
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence

import audit
import column_classifier
import database
import editions
import metadata

logger = logging.getLogger("byod.semantic")


# ---------------------------------------------------------------------------
# PII / sensitivity heuristics
# ---------------------------------------------------------------------------
# Ordered by severity so the last match found for a table wins when
# propagating up to table_metadata.sensitivity_classification.
_SENSITIVITY_RANK = {"Public": 0, "Internal": 1, "Confidential": 2, "PII": 3}

# Column-name substrings (case-insensitive) that suggest PII. Deliberately
# name-based, not data-sampling-based -- fast, safe to run on every table,
# but a heuristic: it will miss PII in ambiguously-named columns and can
# false-positive on things like "employee_id" (flagged as an identifier,
# not PII, by the id-pattern check below). This is exactly why the human
# review step exists.
_PII_PATTERNS = {
    "email": r"e[-_]?mail",
    "phone": r"phone|mobile|cell",
    "ssn": r"ssn|social[-_]?security",
    "name": r"(?<!user)(?<!file)(?<!table)(?<!column)(first|last|full|middle)[-_]?name|(?<!login)[-_]name$",
    "address": r"address|street|zipcode|zip[-_]?code|postal",
    "dob": r"date[-_]?of[-_]?birth|birth[-_]?date|\bdob\b",
    "credit_card": r"credit[-_]?card|card[-_]?number|cvv",
    "password": r"password|passwd|secret|api[-_]?key|token",
    "national_id": r"passport|national[-_]?id|driver[-_]?licen[sc]e",
}

_IDENTIFIER_PATTERN = re.compile(r"(^id$|_id$|^id_|_key$|_code$)", re.IGNORECASE)

# Human-readable label per _PII_PATTERNS key -- used by detect_pii_category()
# below. Kept as a separate mapping (not folded into _PII_PATTERNS itself) so
# the pattern dict stays purely about matching and this stays purely about
# display, in case the two ever need to diverge.
_PII_CATEGORY_LABELS = {
    "email": "Email",
    "phone": "Phone",
    "ssn": "SSN",
    "name": "Name",
    "address": "Address",
    "dob": "Date of Birth",
    "credit_card": "Credit Card",
    "password": "Password/Secret",
    "national_id": "National ID",
}


def detect_pii_category(column_name: str) -> Optional[str]:
    """
    Best-guess PII *category* for a column name -- i.e. "what kind of
    sensitive data is this" (Email, Phone, SSN, ...), as distinct from
    detect_sensitivity()'s "who should be allowed to see it" (Public/
    Internal/Confidential/PII). These are deliberately separate questions
    with separate fields (pii_category / sensitivity_class) -- a column
    could plausibly need its access ceiling adjusted without that changing
    what kind of data it structurally holds, or vice versa.

    Reuses the same _PII_PATTERNS name-matching used by detect_sensitivity()
    rather than a second heuristic, so the two never disagree about which
    columns look sensitive -- they can only disagree about the human-facing
    detail (which category), never about the underlying pattern match.

    Returns a human-readable label (e.g. "Email"), or None if no pattern
    matches. Like sensitivity, this is a name-only heuristic and a starting
    point for review, not an authoritative classification -- and unlike
    sensitivity_class, it's plain free text: a human can always overwrite it
    with something the fixed pattern list doesn't cover.
    """
    name = column_name.lower()
    for key, pattern in _PII_PATTERNS.items():
        if re.search(pattern, name):
            return _PII_CATEGORY_LABELS[key]
    return None


# ---------------------------------------------------------------------------
# Phase 1: Classification vs Sensitivity Category (see
# `sensitivity_category` is a FIXED enum (unlike the
# free-text legacy `pii_category` above) -- one of None/PII/Financial/
# Health/Credential/Employee/Commercial -- because it now has to be
# something `classification` can be mechanically derived FROM, not just a
# human-facing label. Broader pattern coverage than _PII_PATTERNS
# deliberately: the legacy dict only ever needed to answer "is this PII or
# not," so it never needed Financial/Health/Employee/Commercial signals at
# all.
# ---------------------------------------------------------------------------
_SENSITIVITY_CATEGORY_PATTERNS = [
    # (pattern, category) -- checked in order, most specific first.
    (r"credit[-_]?card|card[-_]?number|cvv|bank[-_]?account|account[-_]?number|iban|routing[-_]?number|salary|compensation|\bwage\b", "Financial"),
    (r"diagnos|medical|health[-_]?record|prescription|allerg|treatment", "Health"),
    (r"password|passwd|secret|api[-_]?key|\btoken\b|private[-_]?key", "Credential"),
    (r"performance[-_]?rating|performance[-_]?review|disciplinary|employee[-_]?review", "Employee"),
    (r"contract[-_]?value|deal[-_]?amount|discount[-_]?rate|pricing[-_]?tier", "Commercial"),
    (r"e[-_]?mail", "PII"),
    (r"phone|mobile|cell", "PII"),
    (r"ssn|social[-_]?security", "PII"),
    (r"(?<!user)(?<!file)(?<!table)(?<!column)(first|last|full|middle)[-_]?name|(?<!login)[-_]name$", "PII"),
    (r"address|street|zipcode|zip[-_]?code|postal", "PII"),
    (r"date[-_]?of[-_]?birth|birth[-_]?date|\bdob\b", "PII"),
    (r"passport|national[-_]?id|driver[-_]?licen[sc]e", "PII"),
]

# Default classification suggested for each sensitivity_category -- a
# starting point for review, not an authoritative decision (a human can
# always override classification independently of category, same as every
# other suggest->review->freeze field in this module). Credential/Health/
# Financial default to the top tier since secrets, health data, and
# compensation are the categories most orgs restrict hardest in practice;
# general PII (an email address) defaults one tier lower -- matches the
# customer.email=Confidential / employee.salary=Restricted example in
# Phase 1 exactly.
_CATEGORY_DEFAULT_CLASSIFICATION = {
    "PII": "Confidential",
    "Financial": "Restricted",
    "Health": "Restricted",
    "Credential": "Restricted",
    "Employee": "Confidential",
    "Commercial": "Confidential",
}


def detect_sensitivity_category(column_name: str) -> Optional[str]:
    """
    Best-guess FIXED-ENUM sensitivity category (PII/Financial/Health/
    Credential/Employee/Commercial), or None. This is what
    `classification` gets derived FROM by suggest_classification() below --
    unlike detect_pii_category() (free text, informational only), this
    heuristic's output has to be one of a small known set.
    """
    name = column_name.lower()
    for pattern, category in _SENSITIVITY_CATEGORY_PATTERNS:
        if re.search(pattern, name):
            return category
    return None


def suggest_classification(sensitivity_category: Optional[str]) -> str:
    """Default classification tier for a given sensitivity_category. A human can always override independently -- see update_semantic_column's `classification` field."""
    return _CATEGORY_DEFAULT_CLASSIFICATION.get(sensitivity_category, "Internal")


def detect_sensitivity(column_name: str) -> Optional[str]:
    """
    Best-guess sensitivity classification for a column name.

    Returns "PII" if the name matches a known PII pattern, None otherwise
    (caller defaults unmatched columns to "Internal"). Never returns
    "Confidential" on its own -- that tier is intended for human judgment
    calls (e.g. financial figures) that a name-only heuristic shouldn't
    presume to make.
    """
    name = column_name.lower()
    for _, pattern in _PII_PATTERNS.items():
        if re.search(pattern, name):
            return "PII"
    return None


def _humanize(identifier: str) -> str:
    """'customer_id' -> 'Customer Id'; used as the auto-suggested business name."""
    return " ".join(part.capitalize() for part in re.split(r"[_\-]+", identifier) if part)


def _guess_semantic_type(data_type: str, column_name: str) -> str:
    dt = (data_type or "").lower()
    name = column_name.lower()
    if "amount" in name or "price" in name or "revenue" in name or "cost" in name:
        return "currency"
    if "date" in dt or "timestamp" in dt:
        return "date"
    if "percent" in name or "pct" in name:
        return "percentage"
    if _IDENTIFIER_PATTERN.search(name):
        return "identifier"
    if any(t in dt for t in ("int", "numeric", "decimal", "double", "float", "bigint")):
        return "numeric"
    return "text"


def _guess_data_role(column_name: str, is_primary_key: bool, semantic_type: str) -> str:
    if is_primary_key or _IDENTIFIER_PATTERN.search(column_name.lower()):
        return "identifier"
    if semantic_type in ("currency", "numeric", "percentage"):
        return "measure"
    if semantic_type == "date":
        return "timestamp"
    return "dimension"


def _guess_aggregation(data_role: str) -> str:
    return "SUM" if data_role == "measure" else "NONE"


# ---------------------------------------------------------------------------
# AI description/tags -- cheap, local, name-pattern-based (no LLM, no new
# dependency; see). This is deliberately a restatement of
# signals semantic.py already computes (semantic_type, data_role,
# pii_category, foreign-key membership) into a sentence/tag-list, NOT a
# generative model -- quality is "better than nothing, always current,"
# not "reads like a human wrote it." A human's own business_description/
# tags remain the trustworthy source; these are the system's rolling guess.
# ---------------------------------------------------------------------------
def _generate_ai_tags_for_column(
    data_role: str, is_primary_key: bool, is_foreign_key: bool,
    pii_category: Optional[str], sensitivity: Optional[str],
) -> List[str]:
    tags = []
    if is_primary_key:
        tags.append("primary-key")
    if is_foreign_key:
        tags.append("foreign-key")
    if data_role in ("identifier", "measure", "timestamp", "dimension"):
        tags.append(data_role)
    if pii_category:
        tags.append("pii")
        tags.append(pii_category.lower().replace(" ", "-"))
    if sensitivity in ("Confidential", "PII"):
        tags.append("sensitive")
    seen = []
    for t in tags:
        if t not in seen:
            seen.append(t)
    return seen


def _generate_ai_description_for_column(
    business_name: str, semantic_type: str, data_role: str, is_primary_key: bool,
    pii_category: Optional[str], is_foreign_key: bool, ref_table_business_name: Optional[str],
    aggregation_method: Optional[str] = "SUM",
) -> str:
    name = business_name.lower()
    if is_primary_key:
        return "Unique identifier for each record in this table."
    if is_foreign_key:
        return f"References a record in {ref_table_business_name}." if ref_table_business_name else "References a record in a related table."
    if pii_category:
        return f"Contains {pii_category.lower()} information ({name})."
    if data_role == "measure":
        # the stored aggregation (from evidence), not always SUM
        agg = (aggregation_method or "SUM").upper()
        if agg == "SUM":
            return f"A numeric measure representing {name}, typically aggregated with SUM."
        import column_evidence
        return f"A numeric measure representing {name}, {column_evidence.describe_aggregation(agg)}."
    if data_role == "timestamp":
        return f"The date/time associated with this record's {name}."
    if semantic_type == "text":
        return f"A text field storing this record's {name}."
    return f"Stores the {name} value for this record."


def _generate_ai_tags_for_table(column_count: int, pii_column_count: int, has_relationships: bool) -> List[str]:
    tags = []
    if pii_column_count:
        tags.append("contains-pii")
    if has_relationships:
        tags.append("has-relationships")
    if column_count and column_count <= 5:
        tags.append("narrow")
    elif column_count and column_count >= 20:
        tags.append("wide")
    return tags


def _generate_ai_description_for_table(business_name: str, column_count: int, pii_column_count: int) -> str:
    base = f"{business_name} table with {column_count} tracked column(s)."
    if pii_column_count:
        base += f" Contains {pii_column_count} column(s) with personal/sensitive data."
    return base


def _evidence_drafts(table_row: Dict[str, Any], table_id: str) -> Optional[Dict[str, Any]]:
    """the evidence drafts for a table's template descriptions, or None (the old template then)."""
    try:
        import evidence_drafts
        return evidence_drafts.drafts_for_table(table_row.get("tenant_id"), table_id)
    except Exception:  # noqa: BLE001 -- a template description must never fail discovery
        logger.warning("evidence drafts unavailable for %s; the plain template is used", table_id, exc_info=True)
        return None


def refresh_ai_suggestions(table_id: str) -> None:
    """
    Regenerates ai_business_description/ai_tags for a table and every one
    of its columns from the current heuristics, and writes them
    UNCONDITIONALLY for anything still source='heuristic' -- unlike
    save_semantic_columns()/save_semantic_table(), this never checks
    is_reviewed, because ai_ fields were never something a human
    "reviews" in the frozen sense.

    correcting the reasoning above -- it stopped being
    fully true once added a second, deliberate way to populate this
    same field: a real LLM call, not the heuristic. A column/table whose
    ai_description_source is 'llm' is skipped for its DESCRIPTION --
    that value was a human's deliberate choice to call an LLM, and must
    never be silently clobbered by the next routine pipeline run.

    description and tags are now checked and written
    INDEPENDENTLY, via separate ai_description_source/ai_tags_source
    columns -- a column can have an LLM description with still-heuristic
    tags (or vice versa), and each must be protected or refreshed on its
    own, not as one all-or-nothing pair. The previous version checked
    only ai_description_source and let it gate BOTH fields together,
    which would have silently blocked a legitimate heuristic tag refresh
    on any column that happened to have an LLM description, and vice
    versa -- fixed here, before it could cause that.
    """
    table_row = database.fetch_one("SELECT * FROM table_metadata WHERE table_id = :id", {"id": table_id})
    if table_row is None:
        return

    columns = database.fetch_all(
        "SELECT * FROM column_metadata WHERE table_id = :id ORDER BY ordinal_position", {"id": table_id}
    )
    stored = {
        r["column_name"]: r
        for r in database.fetch_all(
            "SELECT column_name, ai_description_source, ai_tags_source, semantic_type, data_role, aggregation_method "
            "FROM semantic_column_metadata WHERE table_id = :id",
            {"id": table_id},
        )
    }
    existing_sources = {c: (r["ai_description_source"], r["ai_tags_source"]) for c, r in stored.items()}
    relationships = database.fetch_all(
        "SELECT source_column, target_table_id FROM table_relationship_metadata WHERE source_table_id = :id AND active_flag = TRUE",
        {"id": table_id},
    )
    fk_columns = {r["source_column"]: r["target_table_id"] for r in relationships}
    ref_table_names: Dict[str, Optional[str]] = {}
    for target_id in set(fk_columns.values()):
        t = database.fetch_one("SELECT table_name FROM table_metadata WHERE table_id = :id", {"id": target_id})
        ref_table_names[target_id] = _humanize(t["table_name"]) if t else None

    pii_count = 0
    suggested = column_classifier.classify_table(table_row.get("table_name"), [c["column_name"] for c in columns])
    drafts = _evidence_drafts(table_row, table_id)
    for col in columns:
        # describe the column by its STORED type / role / aggregation (evidence-based, or a
        # person's correction) -- the name guess only when nothing is stored yet
        st_row = stored.get(col["column_name"]) or {}
        semantic_type = st_row.get("semantic_type") or _guess_semantic_type(col.get("data_type", ""), col["column_name"])
        data_role = st_row.get("data_role") or _guess_data_role(col["column_name"], bool(col.get("is_primary_key")), semantic_type)
        aggregation_method = st_row.get("aggregation_method") or _guess_aggregation(data_role)
        pii_category = suggested[col["column_name"]]["pii_label"]       # the same table-aware rule
        sensitivity = "PII" if pii_category else None
        is_fk = col["column_name"] in fk_columns
        business_name = _humanize(col["column_name"])
        if pii_category:
            pii_count += 1

        desc_source, tags_source = existing_sources.get(col["column_name"], (None, None))
        set_clauses, params = [], {"tid": table_id, "col": col["column_name"]}

        if desc_source != "llm":
            ai_description = _generate_ai_description_for_column(
                business_name, semantic_type, data_role, bool(col.get("is_primary_key")), pii_category, is_fk,
                ref_table_names.get(fk_columns.get(col["column_name"])), aggregation_method,
            )
            # the evidence draft (the database's comment first, then the facts) when there is one
            ev = (drafts.get("columns") or {}).get(col["column_name"]) if drafts else None
            if ev and ev.get("text"):
                ai_description = ev["text"]
            set_clauses.append("ai_business_description = :desc")
            params["desc"] = ai_description
        if tags_source != "llm":
            ai_tags = _generate_ai_tags_for_column(data_role, bool(col.get("is_primary_key")), is_fk, pii_category, sensitivity)
            set_clauses.append("ai_tags = :tags")
            params["tags"] = json.dumps(ai_tags)

        if set_clauses:  # skip the UPDATE entirely if BOTH fields are llm-sourced -- nothing to refresh
            database.execute(
                f"UPDATE semantic_column_metadata SET {', '.join(set_clauses)} WHERE table_id = :tid AND column_name = :col",
                params,
            )

    table_sources = database.fetch_one(
        "SELECT ai_description_source, ai_tags_source FROM semantic_table_metadata WHERE table_id = :id", {"id": table_id}
    )
    table_desc_source = table_sources.get("ai_description_source") if table_sources else None
    table_tags_source = table_sources.get("ai_tags_source") if table_sources else None

    table_business_name = _humanize(table_row["table_name"])
    table_set_clauses, table_params = [], {"id": table_id}
    if table_desc_source != "llm":
        ai_table_description = _generate_ai_description_for_table(table_business_name, len(columns), pii_count)
        if drafts and (drafts.get("table") or {}).get("text"):
            ai_table_description = drafts["table"]["text"]
        table_set_clauses.append("ai_business_description = :desc")
        table_params["desc"] = ai_table_description
    if table_tags_source != "llm":
        ai_table_tags = _generate_ai_tags_for_table(len(columns), pii_count, bool(fk_columns))
        table_set_clauses.append("ai_tags = :tags")
        table_params["tags"] = json.dumps(ai_table_tags)

    if table_set_clauses:  # same all-llm early-exit at the table level
        database.execute(
            f"UPDATE semantic_table_metadata SET {', '.join(table_set_clauses)} WHERE table_id = :id",
            table_params,
        )


# ---------------------------------------------------------------------------
# Auto-suggestion: the "draft" a human is expected to review
# ---------------------------------------------------------------------------
def suggest_semantic_table(table_row: Dict[str, Any]) -> Dict[str, Any]:
    """Build a draft semantic_table_metadata row from a table_metadata row."""
    now = datetime.now(timezone.utc)
    return {
        "semantic_table_id": f"sem_{table_row['table_id']}",
        "tenant_id": table_row.get("tenant_id"),
        "table_id": table_row["table_id"],
        "business_name": _humanize(table_row["table_name"]),
        "business_description": None,  # left for a human -- no safe auto-guess here
        "business_domain": table_row.get("business_domain"),
        "table_role": None,
        "synonyms": None,
        "usage_notes": None,
        "ai_enabled": True,
        "is_reviewed": False,
        "created_at": now,
        "updated_at": now,
    }


def suggest_semantic_columns(table_row: Dict[str, Any], columns: Sequence[Dict[str, Any]],
                             verdicts: Optional[Dict[str, Dict[str, Any]]] = None) -> List[Dict[str, Any]]:
    """Build draft semantic_column_metadata rows from column_metadata rows.

    `verdicts` -- the stored evidence verdict per column (`column_evidence`, written by
    evidence_roles.py) -- wins over the name guesses, so a later discovery keeps the evidence-based roles."""
    now = datetime.now(timezone.utc)
    verdicts = verdicts or {}
    # the classification uses the TABLE as context (a table of people, organizations,
    # a patient's clinical record) -- column_classifier; each suggestion carries its reason
    suggested = column_classifier.classify_table(table_row.get("table_name"), [c["column_name"] for c in columns])
    rows = []
    for col in columns:
        v = verdicts.get(col["column_name"]) or {}
        semantic_type = v.get("semantic_type") or _guess_semantic_type(col.get("data_type", ""), col["column_name"])
        data_role = v.get("data_role") or _guess_data_role(col["column_name"], bool(col.get("is_primary_key")), semantic_type)
        cls = suggested[col["column_name"]]
        sensitivity = "PII" if cls["category"] == "PII" else "Internal"   # legacy field, kept in step with it
        sensitivity_category = cls["category"]
        rows.append(
            {
                "semantic_column_id": f"sem_{table_row['table_id']}_{col['column_name']}",
                "tenant_id": table_row.get("tenant_id"),
                "table_id": table_row["table_id"],
                "column_name": col["column_name"],
                "business_name": _humanize(col["column_name"]),
                "business_description": None,
                "synonyms": None,
                "semantic_type": semantic_type,
                "data_role": data_role,
                "aggregation_method": v.get("aggregation_method") or _guess_aggregation(data_role),
                "unit_of_measure": None,
                "sensitivity_class": sensitivity,
                "pii_category": cls["pii_label"],
                "classification": cls["classification"],
                "sensitivity_category": sensitivity_category,
                "classification_reason": cls["reason"],
                "ai_enabled": True,
                "is_reviewed": False,
                "created_at": now,
                "updated_at": now,
            }
        )
    return rows


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------
def save_semantic_table(row: Dict[str, Any]) -> None:
    """
    Upsert a semantic_table_metadata row, keyed on table_id (unique constraint).

    Once a row is marked `is_reviewed = TRUE`, this update is skipped
    entirely (the WHERE clause on DO UPDATE) -- a reviewed row is frozen
    against auto-suggestion refresh, not just individually-protected fields.
    """
    database.execute(
        """
        INSERT INTO semantic_table_metadata (
            semantic_table_id, tenant_id, table_id, business_name, business_description,
            business_domain, table_role, synonyms, usage_notes, ai_enabled, is_reviewed,
            created_at, updated_at
        ) VALUES (
            :semantic_table_id, :tenant_id, :table_id, :business_name, :business_description,
            :business_domain, :table_role, :synonyms, :usage_notes, :ai_enabled, :is_reviewed,
            :created_at, :updated_at
        )
        ON CONFLICT (table_id) DO UPDATE SET
            business_name        = EXCLUDED.business_name,
            business_description = COALESCE(semantic_table_metadata.business_description, EXCLUDED.business_description),
            updated_at           = EXCLUDED.updated_at
        WHERE semantic_table_metadata.is_reviewed = FALSE
        """,
        row,
    )


def save_semantic_columns(rows: Sequence[Dict[str, Any]]) -> int:
    """
    Upsert semantic_column_metadata rows, keyed on (table_id, column_name).

    Once a row is marked `is_reviewed = TRUE`, this update is skipped
    entirely (the WHERE clause on DO UPDATE) -- a human-reviewed row is
    frozen against auto-suggestion refresh. For not-yet-reviewed rows,
    `sensitivity_class`/`business_description` are still individually
    protected via COALESCE as defense-in-depth, in case either was set
    directly without going through `update_semantic_column` (which sets
    is_reviewed itself).
    """
    if not rows:
        return 0
    rows = [{"classification_reason": None, **r} for r in rows]     # callers that predate the reason
    return database.execute_many(
        """
        INSERT INTO semantic_column_metadata (
            semantic_column_id, tenant_id, table_id, column_name, business_name, business_description,
            synonyms, semantic_type, data_role, aggregation_method, unit_of_measure,
            sensitivity_class, pii_category, classification, sensitivity_category, classification_reason,
            ai_enabled, is_reviewed, created_at, updated_at
        ) VALUES (
            :semantic_column_id, :tenant_id, :table_id, :column_name, :business_name, :business_description,
            :synonyms, :semantic_type, :data_role, :aggregation_method, :unit_of_measure,
            :sensitivity_class, :pii_category, :classification, :sensitivity_category, :classification_reason,
            :ai_enabled, :is_reviewed, :created_at, :updated_at
        )
        ON CONFLICT (table_id, column_name) DO UPDATE SET
            business_name       = EXCLUDED.business_name,
            semantic_type       = EXCLUDED.semantic_type,
            data_role           = EXCLUDED.data_role,
            aggregation_method  = EXCLUDED.aggregation_method,
            business_description = COALESCE(semantic_column_metadata.business_description, EXCLUDED.business_description),
            sensitivity_class    = COALESCE(semantic_column_metadata.sensitivity_class, EXCLUDED.sensitivity_class),
            pii_category         = COALESCE(semantic_column_metadata.pii_category, EXCLUDED.pii_category),
            classification_reason = CASE WHEN semantic_column_metadata.classification IS NULL
                                         THEN EXCLUDED.classification_reason
                                         ELSE semantic_column_metadata.classification_reason END,   -- #527: travels with the class
            classification        = COALESCE(semantic_column_metadata.classification, EXCLUDED.classification),
            sensitivity_category  = COALESCE(semantic_column_metadata.sensitivity_category, EXCLUDED.sensitivity_category),
            updated_at          = EXCLUDED.updated_at
        WHERE semantic_column_metadata.is_reviewed = FALSE
        """,
        rows,
    )


def _propagate_table_sensitivity(table_id: str, column_rows: Sequence[Dict[str, Any]]) -> None:
    """
    Set table_metadata.sensitivity_classification to the highest sensitivity
    found among this table's columns. This is the specific governance gap
    identified earlier -- that field existed but nothing ever set it.

    LEGACY as Phase 1 -- still called
    during the migration window for backward compatibility, but nothing
    reads sensitivity_classification for enforcement anymore. See
    _propagate_table_classification below for its replacement.
    """
    highest = "Public"
    for col in column_rows:
        level = col.get("sensitivity_class") or "Public"
        if _SENSITIVITY_RANK.get(level, 0) > _SENSITIVITY_RANK.get(highest, 0):
            highest = level
    database.execute(
        "UPDATE table_metadata SET sensitivity_classification = :level WHERE table_id = :table_id",
        {"level": highest, "table_id": table_id},
    )


_CLASSIFICATION_RANK = {"Public": 0, "Internal": 1, "Confidential": 2, "Restricted": 3}


def _propagate_table_classification(table_id: str, column_rows: Sequence[Dict[str, Any]]) -> None:
    """
    Set table_metadata.classification to the highest classification found
    among this table's columns -- the Phase 1 replacement for
    _propagate_table_sensitivity above, using the new 4-tier scale
    (Public/Internal/Confidential/Restricted) that security.py actually
    enforces against.
    """
    highest = "Public"
    for col in column_rows:
        level = col.get("classification") or "Public"
        if _CLASSIFICATION_RANK.get(level, 0) > _CLASSIFICATION_RANK.get(highest, 0):
            highest = level
    database.execute(
        "UPDATE table_metadata SET classification = :level WHERE table_id = :table_id",
        {"level": highest, "table_id": table_id},
    )


def populate_semantic_defaults(table_id: str) -> Dict[str, Any]:
    """
    Main entry point: auto-suggest and save semantic metadata for one table,
    based on whatever is currently in table_metadata/column_metadata.

    Reviewed rows (is_reviewed = TRUE) are frozen -- save_semantic_columns
    skips updating them entirely. Table-level sensitivity propagation reads
    back the ACTUAL stored rows after the upsert (not the pre-upsert
    suggestions), specifically so a reviewed column's real, possibly
    human-corrected value is what counts -- using the suggestion instead
    would silently ignore a reviewed correction when computing the table's
    overall classification.
    """
    table_row = database.fetch_one("SELECT * FROM table_metadata WHERE table_id = :id", {"id": table_id})
    if table_row is None:
        raise ValueError(f"table_id '{table_id}' not found in table_metadata")

    columns = database.fetch_all(
        "SELECT * FROM column_metadata WHERE table_id = :id ORDER BY ordinal_position", {"id": table_id}
    )

    table_suggestion = suggest_semantic_table(table_row)
    # the stored evidence verdicts (none until evidence_roles.py has run)
    verdicts = {r["column_name"]: r for r in database.fetch_all(
        "SELECT column_name, semantic_type, data_role, aggregation_method FROM column_evidence WHERE table_id = :id",
        {"id": table_id})}
    column_suggestions = suggest_semantic_columns(table_row, columns, verdicts)

    save_semantic_table(table_suggestion)
    save_semantic_columns(column_suggestions)
    refresh_ai_suggestions(table_id)  # unconditional -- see its docstring for why this is separate from the guarded upsert above

    actual_columns = get_semantic_columns(table_id)  # real post-upsert state, not the suggestions
    _propagate_table_sensitivity(table_id, actual_columns)
    _propagate_table_classification(table_id, actual_columns)

    pii_count = sum(1 for c in actual_columns if c["sensitivity_class"] == "PII")
    logger.info(
        "Semantic defaults populated for '%s': %d column(s), %d flagged PII",
        table_row["table_name"], len(actual_columns), pii_count,
    )
    return {"table_id": table_id, "columns": len(actual_columns), "pii_columns": pii_count}


def populate_semantic_defaults_for_connection(connection_id: str) -> List[Dict[str, Any]]:
    """Run populate_semantic_defaults for every active table under a connection."""
    tables = database.fetch_all(
        "SELECT table_id FROM table_metadata WHERE connection_id = :cid AND active_flag = TRUE",
        {"cid": connection_id},
    )
    return [populate_semantic_defaults(t["table_id"]) for t in tables]


# ---------------------------------------------------------------------------
# Human correction -- what a review UI's "save" button calls
# ---------------------------------------------------------------------------
def update_semantic_table(table_id: str, reviewed_by: Optional[str] = None, **fields: Any) -> None:
    """
    Human override for a semantic_table_metadata row. Accepts any subset of
    business_name/business_description/business_domain/table_role/synonyms/
    usage_notes/ai_enabled. Calling this always sets is_reviewed = TRUE --
    editing a field IS the act of review, so the row is frozen against
    future auto-suggestion overwrites from this point on.

    `reviewed_by` records who performed the review -- there's no real auth
    system yet, so this is whatever identity string the caller provides
    (e.g. a UI's "acting as" field), not a verified login. Still real
    provenance: it answers "who" even if "who" is self-reported for now.
    """
    allowed = {"business_name", "business_description", "business_domain", "table_role", "synonyms",
               "usage_notes", "ai_enabled", "tags", "classification"}
    updates = {k: v for k, v in fields.items() if k in allowed}
    set_clause = ", ".join(f"{k} = :{k}" for k in updates)
    if set_clause:
        set_clause += ", "
    updates["table_id"] = table_id
    updates["updated_at"] = datetime.now(timezone.utc)
    updates["reviewed_by"] = reviewed_by
    updates["reviewed_at"] = updates["updated_at"]
    database.execute(
        f"""UPDATE semantic_table_metadata SET {set_clause}is_reviewed = TRUE, updated_at = :updated_at,
            reviewed_by = :reviewed_by, reviewed_at = :reviewed_at
            WHERE table_id = :table_id""",
        updates,
    )
    row = database.fetch_one("SELECT tenant_id FROM semantic_table_metadata WHERE table_id = :id", {"id": table_id})
    if row:
        audit.log_event(row["tenant_id"], "semantic_table_reviewed", reviewed_by or "unknown",
                         table_id=table_id, details=str(list(updates.keys())))


def update_semantic_column(table_id: str, column_name: str, reviewed_by: Optional[str] = None, **fields: Any) -> None:
    """
    Human override for a semantic_column_metadata row -- e.g. correcting a
    missed PII flag or fixing an auto-suggested business name. Calling this
    always sets is_reviewed = TRUE (see update_semantic_table's docstring),
    then re-propagates table-level sensitivity in case the correction
    changed it. See update_semantic_table for what `reviewed_by` means.

    `pii_category` is free text (unlike `sensitivity_class`, which is
    constrained to Public/Internal/Confidential/PII by security.py's
    masking logic) -- it's a human-facing classification, not an access
    control input, so there's no fixed list to validate against here.
    """
    allowed = {"business_name", "business_description", "synonyms", "semantic_type", "data_role",
               "aggregation_method", "unit_of_measure", "sensitivity_class", "pii_category", "ai_enabled", "tags",
               "classification", "sensitivity_category"}
    updates = {k: v for k, v in fields.items() if k in allowed}
    before = database.fetch_one("SELECT tenant_id, pii_category FROM semantic_column_metadata WHERE table_id = :t "
                                "AND column_name = :c", {"t": table_id, "c": column_name}) if "pii_category" in updates \
        else None
    set_clause = ", ".join(f"{k} = :{k}" for k in updates)
    if set_clause:
        set_clause += ", "
    updates["table_id"] = table_id
    updates["column_name"] = column_name
    updates["updated_at"] = datetime.now(timezone.utc)
    updates["reviewed_by"] = reviewed_by
    updates["reviewed_at"] = updates["updated_at"]
    database.execute(
        f"""UPDATE semantic_column_metadata SET {set_clause}is_reviewed = TRUE, updated_at = :updated_at,
            reviewed_by = :reviewed_by, reviewed_at = :reviewed_at
            WHERE table_id = :table_id AND column_name = :column_name""",
        updates,
    )
    if before is not None:   # (F5): keep the personal-data finding a person reviewed
        old_v, new_v = (before.get("pii_category") or "").strip(), (updates.get("pii_category") or "").strip()
        decision = ("confirmed" if old_v and new_v == old_v else "rejected" if old_v and not new_v
                    else "changed" if old_v else "added" if new_v else None)
        if decision:
            _pii_review(before["tenant_id"], table_id, column_name, old_v or None, decision, new_v or None, reviewed_by)
    current_columns = database.fetch_all(
        "SELECT sensitivity_class FROM semantic_column_metadata WHERE table_id = :id", {"id": table_id}
    )
    _propagate_table_sensitivity(table_id, current_columns)
    row = database.fetch_one(
        "SELECT tenant_id FROM semantic_column_metadata WHERE table_id = :id AND column_name = :c",
        {"id": table_id, "c": column_name},
    )
    if row:
        audit.log_event(row["tenant_id"], "semantic_column_reviewed", reviewed_by or "unknown",
                         table_id=table_id, column_name=column_name, details=str(list(updates.keys())))


def _pii_review(tenant_id: str, table_id: str, column_name: str, finding: Optional[str], decision: str,
                new_value: Optional[str], reviewed_by: Optional[str]) -> None:
    """(F5): record a person's review of a personal-data finding -- confirmed, changed,
    rejected or added -- with the finding itself. Additive: a failure here never stops the review (it is logged)."""
    try:
        database.execute(
            "INSERT INTO pii_review_event (tenant_id, table_id, column_name, finding, decision, new_value, "
            "reviewed_by) VALUES (:t, :x, :c, :f, :d, :n, :b)",
            {"t": tenant_id, "x": table_id, "c": column_name, "f": finding, "d": decision, "n": new_value,
             "b": reviewed_by or "unknown"})
    except Exception:  # pragma: no cover -- e.g. the schema not yet applied
        logging.getLogger(__name__).warning("pii_review_event not recorded for %s.%s", table_id, column_name)


def mark_reviewed(table_id: str, column_name: Optional[str] = None, reviewed_by: Optional[str] = None) -> None:
    """
    Confirm a row's CURRENT value as correct, without changing any field --
    the "yes, this auto-suggestion is right" case, as distinct from
    correcting it. Pass column_name for a column row, or omit it for the
    table-level row. See update_semantic_table for what `reviewed_by` means.
    """
    now = datetime.now(timezone.utc)
    if column_name is None:
        database.execute(
            """UPDATE semantic_table_metadata SET is_reviewed = TRUE, updated_at = :now,
               reviewed_by = :reviewed_by, reviewed_at = :now WHERE table_id = :id""",
            {"id": table_id, "now": now, "reviewed_by": reviewed_by},
        )
        row = database.fetch_one("SELECT tenant_id FROM semantic_table_metadata WHERE table_id = :id", {"id": table_id})
        if row:
            audit.log_event(row["tenant_id"], "semantic_table_confirmed_as_is", reviewed_by or "unknown", table_id=table_id)
    else:
        database.execute(
            """UPDATE semantic_column_metadata SET is_reviewed = TRUE, updated_at = :now,
               reviewed_by = :reviewed_by, reviewed_at = :now
               WHERE table_id = :id AND column_name = :col""",
            {"id": table_id, "col": column_name, "now": now, "reviewed_by": reviewed_by},
        )
        row = database.fetch_one(
            "SELECT tenant_id, pii_category FROM semantic_column_metadata WHERE table_id = :id AND column_name = :c",
            {"id": table_id, "c": column_name},
        )
        if row:
            audit.log_event(row["tenant_id"], "semantic_column_confirmed_as_is", reviewed_by or "unknown",
                             table_id=table_id, column_name=column_name)
            if (row.get("pii_category") or "").strip():   # (F5): a confirmed personal-data finding
                _pii_review(row["tenant_id"], table_id, column_name, row["pii_category"], "confirmed",
                            row["pii_category"], reviewed_by)


# ---------------------------------------------------------------------------
# Read helpers (what a review UI would call to render the screen)
# ---------------------------------------------------------------------------
def get_semantic_table(table_id: str) -> Optional[Dict[str, Any]]:
    return database.fetch_one("SELECT * FROM semantic_table_metadata WHERE table_id = :id", {"id": table_id})


def get_semantic_columns(table_id: str) -> List[Dict[str, Any]]:
    return database.fetch_all(
        "SELECT * FROM semantic_column_metadata WHERE table_id = :id ORDER BY column_name", {"id": table_id}
    )


# ---------------------------------------------------------------------------
# Business glossary (simple CRUD)
# ---------------------------------------------------------------------------
def add_glossary_term(
    tenant_id: str,
    term: str,
    definition: str,
    synonyms: Optional[str] = None,
    business_domain: Optional[str] = None,
    related_table_id: Optional[str] = None,
    related_column_name: Optional[str] = None,
    name_aliases: Optional[str] = None,
    data_kind: str = "any",
    applies_to: str = "column",
) -> str:
    """name_aliases/data_kind/applies_to are optional so
    every existing caller (and every row already in the table) is unaffected;
    they only matter to link_reference_glossary.py, which treats a confirmed,
    active, domain-matched term exactly like a reference-pack term."""
    if data_kind not in ("numeric", "text", "date", "identifier", "boolean", "any"):
        raise ValueError("data_kind must be one of numeric, text, date, identifier, boolean, any")
    if applies_to not in ("column", "table"):
        raise ValueError("applies_to must be 'column' or 'table'")
    glossary_id = f"gloss_{uuid.uuid4().hex[:12]}"
    now = datetime.now(timezone.utc)
    database.execute(
        """
        INSERT INTO business_glossary (
            glossary_id, tenant_id, term, definition, synonyms, business_domain,
            related_table_id, related_column_name, name_aliases, data_kind, applies_to,
            active_flag, created_at, updated_at
        ) VALUES (
            :glossary_id, :tenant_id, :term, :definition, :synonyms, :business_domain,
            :related_table_id, :related_column_name, :name_aliases, :data_kind, :applies_to,
            TRUE, :now, :now
        )
        ON CONFLICT (tenant_id, term) DO UPDATE SET
            definition = EXCLUDED.definition, updated_at = EXCLUDED.updated_at
        """,
        {
            "glossary_id": glossary_id, "tenant_id": tenant_id, "term": term, "definition": definition,
            "synonyms": synonyms, "business_domain": business_domain, "related_table_id": related_table_id,
            "related_column_name": related_column_name, "name_aliases": name_aliases,
            "data_kind": data_kind, "applies_to": applies_to, "now": now,
        },
    )
    return glossary_id


def get_workspace_glossary_candidates(tenant_id: str, domain_names: List[str]) -> List[Dict[str, Any]]:
    """the tenant's OWN confirmed, active glossary terms
    that link_reference_glossary.py may propose as candidates for a table --
    the workspace counterpart to a pack's terms.

    Eligibility, matching "none" decision exactly:
    - `business_domain` must case-insensitively match ONE of the table's
      effective domain names (a NULL/blank domain is never eligible -- a
      term with no domain applies to no table, not every table).
    - `reference_term_id IS NULL` -- a term ALREADY adopted from a pack is
      skipped here; the pack's own version is already a candidate, and
      including both would offer the LLM two entries for one concept.
    - is_reviewed/active_flag TRUE, same "only confirmed evidence" rule
      every other consumer of business_glossary follows.
    """
    domains = [d.strip().lower() for d in (domain_names or []) if d and d.strip()]
    if not domains:
        return []
    return database.fetch_all(
        """
        SELECT glossary_id, term, definition, synonyms, name_aliases, business_domain,
               COALESCE(data_kind, 'any') AS data_kind, COALESCE(applies_to, 'column') AS applies_to
        FROM business_glossary
        WHERE tenant_id = :tid AND is_reviewed = TRUE AND active_flag = TRUE AND reference_term_id IS NULL
          AND LOWER(TRIM(business_domain)) = ANY(:domains)
        ORDER BY term
        """,
        {"tid": tenant_id, "domains": domains},
    )


def get_glossary_terms(tenant_id: str) -> List[Dict[str, Any]]:
    return database.fetch_all(
        "SELECT * FROM business_glossary WHERE tenant_id = :tid AND active_flag = TRUE ORDER BY term",
        {"tid": tenant_id},
    )


def get_glossary_terms_for_table(tenant_id: str, table_id: str) -> List[Dict[str, Any]]:
    """
    the table-scoped counterpart to get_glossary_
    terms() above -- neither that function (tenant-wide) nor anything
    else in this codebase answered "which CONFIRMED glossary terms are
    actually mapped to this one table," which is exactly what suggest_
    metrics.py/description_generation.py's new context-deepening needs.
    Mirrors business_rules.list_rules_for_table()'s exact shape and
    reasoning. `is_reviewed = TRUE` -- only CONFIRMED terms feed
    downstream context, never a still-unreviewed suggestion (a term a
    human hasn't confirmed yet is not "governed evidence").
    """
    return database.fetch_all(
        """
        SELECT DISTINCT g.* FROM business_glossary g
        JOIN glossary_term_mapping m ON m.glossary_id = g.glossary_id
        WHERE m.table_id = :table_id AND g.tenant_id = :tid AND g.active_flag = TRUE AND g.is_reviewed = TRUE
          AND m.status = 'confirmed'  -- DECISIONS.md #197: a pending link is not governed evidence either
        ORDER BY g.term
        """,
        {"table_id": table_id, "tid": tenant_id},
    )


def suggest_glossary_term(
    tenant_id: str,
    term: str,
    definition: str,
    table_id: str,
    column_name: Optional[str] = None,
    synonyms: Optional[str] = None,
    business_domain: Optional[str] = None,
    actor: Optional[str] = None,
) -> Optional[str]:
    """
    the LLM-suggestion counterpart to
    add_glossary_term() -- deliberately a SEPARATE function, not a mode
    switch on the existing one, because add_glossary_term()'s own
    ON CONFLICT ... DO UPDATE unconditionally overwrites and always sets
    active_flag=TRUE -- reusing it for a suggestion would either corrupt
    a real, already-confirmed human term's definition, or skip the
    review gate entirely. Populates BOTH business_glossary AND
    glossary_term_mapping in one call, exactly as asked -- a suggested
    term is useless without knowing which table it's about.

    Inserted with term_source='llm', is_reviewed=FALSE, active_flag=FALSE
    -- invisible to get_glossary_terms() (already filters active_flag=
    TRUE) and to suggest_business_rules.py's candidate query (also
    added an active_flag filter there -- see that file) until a human
    confirms it via confirm_glossary_term().

    Collision-safe via ON CONFLICT DO NOTHING, not disambiguate
    with-table-name pattern -- deliberately different: a metric can
    reasonably exist once per table ("Total Sales" on orders AND on
    refunds are both meaningful), but a glossary TERM is meant to be one
    canonical piece of vocabulary per tenant; if the name collides,
    skipping is more honest than manufacturing "Active Customer (2)".
    Returns None (not the colliding term's existing glossary_id) when
    skipped -- callers must not assume a return value means something
    new was created.
    """
    # the column must really exist on the table, checked
    # BEFORE the term row is written so an invented column never leaves an
    # orphan term behind. Case is normalised to the discovered spelling.
    if column_name is not None:
        real = metadata.resolve_column_name(table_id, column_name)
        if real is None:
            raise ValueError(f"column '{column_name}' does not exist on table '{table_id}'")
        column_name = real
    glossary_id = f"gloss_{uuid.uuid4().hex[:12]}"
    now = datetime.now(timezone.utc)
    # database.execute() returns rowcount, not a RETURNING value -- exactly
    # what's needed here (0 on ON CONFLICT DO NOTHING, 1 on real insert),
    # so no RETURNING clause is used; glossary_id is already known from
    # the uuid generated above, nothing to read back.
    rowcount = database.execute(
        """
        INSERT INTO business_glossary (
            glossary_id, tenant_id, term, definition, synonyms, business_domain,
            active_flag, term_source, is_reviewed, created_at, updated_at
        ) VALUES (
            :glossary_id, :tenant_id, :term, :definition, :synonyms, :business_domain,
            FALSE, 'llm', FALSE, :now, :now
        )
        ON CONFLICT (tenant_id, term) DO NOTHING
        """,
        {
            "glossary_id": glossary_id, "tenant_id": tenant_id, "term": term, "definition": definition,
            "synonyms": synonyms, "business_domain": business_domain, "now": now,
        },
    )
    if not rowcount:
        # previously returned here immediately on
        # any name collision. Real, confirmed bug that followed from that:
        # `glossary_term_mapping.table_id` is `ON DELETE CASCADE` from
        # `table_metadata`, but `business_glossary` (the term row itself)
        # has no equivalent link -- so if a term's ONLY mapping is ever
        # removed (a table rediscovered under a new table_id, a connection
        # reset), the term name is permanently squatted: `ON CONFLICT
        # (tenant_id, term) DO NOTHING` means no future suggestion run can
        # EVER recreate a valid mapping for it again, silently, with no
        # error anywhere. Confirmed live in the user's own data: 141 of 212
        # approved terms in a real review workbook had zero mapping rows.
        # Fix: on collision, add a mapping to the EXISTING term for this
        # (table_id, column_name) if one doesn't already exist -- safe
        # (glossary_term_mapping's own unique index already no-ops a
        # duplicate) and is the natural completion of the many-to-many
        # model already established (a term CAN legitimately apply to
        # more than one table) rather than a new mechanism.
        existing = database.fetch_one(
            "SELECT glossary_id FROM business_glossary WHERE tenant_id = :tid AND term = :term",
            {"tid": tenant_id, "term": term},
        )
        if not existing:
            return None  # defensive: shouldn't happen (rowcount=0 implies a row exists), but never assume
        glossary_id = existing["glossary_id"]
        remap_id = f"map_{uuid.uuid4().hex[:12]}"
        remapped = database.execute(
            """
            INSERT INTO glossary_term_mapping (mapping_id, tenant_id, glossary_id, table_id, column_name, created_at,
                                               status, source, reason)
            VALUES (:mid, :tid, :gid, :table_id, :col, :now, 'pending', 'llm',
                    'Suggested by the glossary-term suggester for an existing term of the same name.')
            ON CONFLICT (glossary_id, table_id, COALESCE(column_name, '')) DO NOTHING
            """,
            # this link points at an EXISTING term,
            # which may already be confirmed -- so it lands PENDING. Before
            # it was live immediately, with no review of the link itself.
            {"mid": remap_id, "tid": tenant_id, "gid": glossary_id, "table_id": table_id, "col": column_name, "now": now},
        )
        if remapped:
            audit.log_event(
                tenant_id, "glossary_term_remapped", actor or "system:llm_suggestion", table_id=table_id,
                details=f"{glossary_id}: name collision on '{term}' -- added mapping to keep term reachable "
                        f"(its existing mapping(s) may have been orphaned by a table reset/rediscovery)",
            )
        return None  # still None: no NEW term row created, matches the pre-existing contract callers rely on

    mapping_id = f"map_{uuid.uuid4().hex[:12]}"
    # status set explicitly (the column default is now
    # 'pending'). A NEW LLM term is itself pending review, and a reviewer
    # judges the term together with the table/column it was proposed for
    # (the Glossary Terms sheet shows `mapped_to`), so this link is recorded
    # as confirmed-by-that-review: nothing reads it until the term is
    # confirmed, and rejecting the term hides it again.
    database.execute(
        """
        INSERT INTO glossary_term_mapping (mapping_id, tenant_id, glossary_id, table_id, column_name, created_at,
                                           status, source)
        VALUES (:mid, :tid, :gid, :table_id, :col, :now, 'confirmed', 'llm')
        ON CONFLICT (glossary_id, table_id, COALESCE(column_name, '')) DO NOTHING
        """,
        {"mid": mapping_id, "tid": tenant_id, "gid": glossary_id, "table_id": table_id, "col": column_name, "now": now},
    )
    audit.log_event(tenant_id, "glossary_term_suggested", actor or "system:llm_suggestion", table_id=table_id, details=glossary_id)
    return glossary_id


def confirm_glossary_term(glossary_id: str, actor: Optional[str] = None) -> None:
    """mirrors metrics.confirm_metric()/business_rules.
    confirm_business_rule() -- reviewed AND active in one step."""
    row = database.fetch_one("SELECT tenant_id FROM business_glossary WHERE glossary_id = :id", {"id": glossary_id})
    database.execute(
        "UPDATE business_glossary SET is_reviewed = TRUE, active_flag = TRUE, reviewed_by = :actor, "
        "reviewed_at = now(), updated_at = now() WHERE glossary_id = :id",
        {"id": glossary_id, "actor": actor},
    )
    # a NEW suggested term's own link is written
    # 'confirmed' with no reviewer (it is judged together with the term
    # via "Mapped to"). Approving the term IS that review, so it is recorded
    # on the link too -- before this, reviewed_by/reviewed_at stayed NULL
    # forever and the row could never say who approved it (principle #8).
    # Only links nobody has reviewed yet; a human's own link keeps its record.
    database.execute(
        "UPDATE glossary_term_mapping SET reviewed_by = :actor, reviewed_at = now() "
        "WHERE glossary_id = :id AND status = 'confirmed' AND source = 'llm' AND reviewed_by IS NULL",
        {"id": glossary_id, "actor": actor or "unknown"},
    )
    audit.log_event(row["tenant_id"] if row else None, "glossary_term_confirmed", actor or "unknown", details=glossary_id)


def reject_glossary_term(glossary_id: str, actor: Optional[str] = None) -> None:
    """mirrors the same pattern -- reviewed WITHOUT
    activating, stays inert rather than deleted."""
    row = database.fetch_one("SELECT tenant_id FROM business_glossary WHERE glossary_id = :id", {"id": glossary_id})
    database.execute(
        "UPDATE business_glossary SET is_reviewed = TRUE, reviewed_by = :actor, reviewed_at = now(), "
        "updated_at = now() WHERE glossary_id = :id",
        {"id": glossary_id, "actor": actor},
    )
    audit.log_event(row["tenant_id"] if row else None, "glossary_term_rejected", actor or "unknown", details=glossary_id)


def update_glossary_term(glossary_id: str, tenant_id: str, actor: Optional[str] = None, **fields: Any) -> bool:
    """
    the missing edit path for a glossary term -- no
    function in this codebase could change a term's definition/synonyms/
    domain after creation (add_glossary_term()'s ON CONFLICT only ever
    overwrote `definition`, and only by re-adding). Needed by
    review_template.py's Glossary Terms sheet.

    Deliberately does NOT touch is_reviewed/active_flag -- unlike
    metrics.update_metric() (which marks reviewed on any edit), a term's
    review decision stays a separate, explicit act via confirm_glossary_
    term()/reject_glossary_term(). `term` itself is not editable here: it
    is UNIQUE per tenant and is the vocabulary other rows (rules,
    mappings, prompts) are built around -- renaming is a different
    operation from correcting a definition. Tenant-scoped in the WHERE
    clause; returns False if nothing matched.
    """
    allowed = {"definition", "synonyms", "business_domain"}
    updates = {k: v for k, v in fields.items() if k in allowed}
    if not updates:
        return False
    set_clause = ", ".join(f"{k} = :{k}" for k in updates)
    updates.update({"id": glossary_id, "tid": tenant_id})
    n = database.execute(
        f"UPDATE business_glossary SET {set_clause}, updated_at = now() WHERE glossary_id = :id AND tenant_id = :tid",
        updates,
    )
    if n:
        audit.log_event(tenant_id, "glossary_term_updated", actor or "unknown", details=f"{glossary_id}: {sorted(k for k in fields if k in allowed)}")
    return bool(n)


def set_glossary_term_active(glossary_id: str, tenant_id: str, active: bool, actor: Optional[str] = None) -> bool:
    """
    reject_glossary_term() only sets is_reviewed -- it
    was written for PENDING suggestions (already active_flag=FALSE from
    suggest_glossary_term()), so calling it on an already-APPROVED term
    leaves the term active. This is the explicit deactivate/reactivate
    that makes "reject an approved term" actually take it out of use.
    """
    n = database.execute(
        "UPDATE business_glossary SET active_flag = :a, updated_at = now() WHERE glossary_id = :id AND tenant_id = :tid",
        {"a": active, "id": glossary_id, "tid": tenant_id},
    )
    if n:
        audit.log_event(tenant_id, "glossary_term_activated" if active else "glossary_term_deactivated", actor or "unknown", details=glossary_id)
    return bool(n)


def list_suggested_glossary_terms(tenant_id: str) -> List[Dict[str, Any]]:
    """mirrors metrics.list_suggested_metrics()
    business_rules.list_suggested_rules()."""
    return database.fetch_all(
        """
        SELECT g.*, gm.table_id, gm.column_name, t.table_name FROM business_glossary g
        LEFT JOIN glossary_term_mapping gm ON gm.glossary_id = g.glossary_id
        LEFT JOIN table_metadata t ON t.table_id = gm.table_id
        WHERE g.tenant_id = :tid AND g.is_reviewed = FALSE ORDER BY g.created_at DESC
        """,
        {"tid": tenant_id},
    )


# ---------------------------------------------------------------------------
# reviewed glossary LINKS + reference-term adoption
# ---------------------------------------------------------------------------
MAPPING_SOURCES = ("human", "llm", "deterministic")


def adopt_reference_term(tenant_id: str, ref_term_id: str, actor: Optional[str] = None) -> str:
    """Return the tenant's glossary_id for a reference (pre-built) term,
    adopting it into business_glossary on first use.

    - Already adopted (same reference_term_id) -> that term.
    - A CONFIRMED tenant term with the same name and no reference link ->
      reuse it and record the link to the reference term. Its definition is
      left untouched: the tenant's own confirmed wording wins.
    - Otherwise -> a new term, term_source='reference', confirmed and active
      (pack content is platform-curated and pre-approved). If the name is
      taken by a pending/rejected/other-reference term, the adopted term is
      named '<term> (<pack name>)' -- a qualified name, never a silent merge
      into something nobody approved.

    Adopting a term makes nothing retrievable by itself: every reader only
    uses CONFIRMED links, and links from the linker land pending."""
    if not editions.enabled("reference_packs"):
        raise ValueError("Pre-built glossary packs are part of the full version.")
    pass  # (full-version code removed in the open edition)


def propose_glossary_mapping(tenant_id: str, glossary_id: str, table_id: str, column_name: Optional[str],
                             source: str, confidence: Optional[float] = None, reason: Optional[str] = None,
                             actor: Optional[str] = None) -> bool:
    """Write a PENDING link. Returns True only if a new row was created.
    Any existing row for the same (term, table, column) -- pending,
    confirmed or rejected -- is left exactly as it is, so a rejected link is
    never re-proposed and a confirmed one is never demoted."""
    if source not in MAPPING_SOURCES:
        raise ValueError(f"source must be one of {MAPPING_SOURCES}")
    if confidence is not None and not 0 <= float(confidence) <= 1:
        raise ValueError("confidence must be between 0 and 1")
    table = database.fetch_one("SELECT tenant_id FROM table_metadata WHERE table_id = :id", {"id": table_id})
    term = database.fetch_one("SELECT tenant_id FROM business_glossary WHERE glossary_id = :id", {"id": glossary_id})
    if not table or not term or table["tenant_id"] != tenant_id or term["tenant_id"] != tenant_id:
        raise ValueError("table and glossary term must both exist and belong to this tenant")
    if column_name is not None:  # same column check as every other link writer
        real = metadata.resolve_column_name(table_id, column_name)
        if real is None:
            raise ValueError(f"column '{column_name}' does not exist on table '{table_id}'")
        column_name = real
    created = database.execute(
        """
        INSERT INTO glossary_term_mapping (mapping_id, tenant_id, glossary_id, table_id, column_name, created_at,
                                           status, source, confidence, reason)
        VALUES (:mid, :tid, :gid, :table_id, :col, :now, 'pending', :source, :conf, :reason)
        ON CONFLICT (glossary_id, table_id, COALESCE(column_name, '')) DO NOTHING
        """,
        {"mid": f"map_{uuid.uuid4().hex[:12]}", "tid": tenant_id, "gid": glossary_id, "table_id": table_id,
         "col": column_name, "now": datetime.now(timezone.utc), "source": source,
         "conf": None if confidence is None else round(float(confidence), 3), "reason": reason},
    )
    if created:
        audit.log_event(tenant_id, "glossary_mapping_proposed", actor or f"system:{source}", table_id=table_id,
                        column_name=column_name, details=f"{glossary_id} ({source}, confidence={confidence})")
    return bool(created)


def get_glossary_mapping(mapping_id: str) -> Optional[Dict[str, Any]]:
    return database.fetch_one(
        """
        SELECT m.*, g.term, g.definition, g.is_reviewed AS term_reviewed, g.active_flag AS term_active,
               t.table_name, t.connection_id
        FROM glossary_term_mapping m
        JOIN business_glossary g ON g.glossary_id = m.glossary_id
        JOIN table_metadata t ON t.table_id = m.table_id
        WHERE m.mapping_id = :id
        """, {"id": mapping_id})


def _set_mapping_status(mapping_id: str, tenant_id: str, status: str, actor: Optional[str]) -> None:
    row = get_glossary_mapping(mapping_id)
    if row is None or row["tenant_id"] != tenant_id:
        raise ValueError(f"glossary mapping '{mapping_id}' not found for this tenant")
    database.execute(
        "UPDATE glossary_term_mapping SET status = :st, reviewed_by = :actor, reviewed_at = :now WHERE mapping_id = :id",
        {"st": status, "actor": actor, "now": datetime.now(timezone.utc), "id": mapping_id})
    audit.log_event(tenant_id, f"glossary_mapping_{status}", actor or "unknown", table_id=row["table_id"],
                    column_name=row["column_name"], details=f"{mapping_id}: '{row['term']}'")


def confirm_glossary_mapping(mapping_id: str, tenant_id: str, actor: Optional[str] = None) -> None:
    """Confirm a link. Takes effect on the next compile (governed_context
    only uses confirmed links), like any other glossary change."""
    _set_mapping_status(mapping_id, tenant_id, "confirmed", actor)


def reject_glossary_mapping(mapping_id: str, tenant_id: str, actor: Optional[str] = None) -> None:
    """Reject a link. Kept, not deleted, so the linker never proposes it again."""
    _set_mapping_status(mapping_id, tenant_id, "rejected", actor)


def list_glossary_mappings(tenant_id: str, status: Optional[str] = None,
                           connection_id: Optional[str] = None) -> List[Dict[str, Any]]:
    return database.fetch_all(
        """
        SELECT m.mapping_id, m.status, m.source, m.confidence, m.reason, m.column_name, m.reviewed_by,
               g.term, g.definition, g.term_source, g.reference_term_id,
               t.table_id, t.table_name, c.connection_name
        FROM glossary_term_mapping m
        JOIN business_glossary g ON g.glossary_id = m.glossary_id
        JOIN table_metadata t ON t.table_id = m.table_id
        JOIN connection_metadata c ON c.connection_id = t.connection_id
        WHERE m.tenant_id = :tid AND (:st IS NULL OR m.status = :st) AND (:cid IS NULL OR t.connection_id = :cid)
        ORDER BY (m.status = 'pending') DESC, t.table_name, m.column_name NULLS FIRST, g.term
        """, {"tid": tenant_id, "st": status, "cid": connection_id})

