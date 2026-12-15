"""
review_template.py
===================

Bulk, offline human-review workflow for post-discovery metadata: download an
Excel workbook pre-filled with everything `metadata_populate.py` already
discovered/auto-suggested for a connection, let a human fill the gaps (or
correct suggestions) in bulk outside the UI, then upload it back.

See for the full design history. Summary of what was
locked there:

- Runs strictly AFTER discovery (`metadata_populate.py`) has already
  populated `table_metadata`/`column_metadata`/`semantic_table_metadata`/
  `semantic_column_metadata` for the connection. This module never
  discovers anything itself -- it is a bulk EDIT surface over existing
  rows, not a first-contact intake form.
- 4 source tables, not 5 -- `byod_table_catalog` is deliberately excluded
  stays a pure discovery inventory, untouched by this module.
- `table_metadata.onboarded_flag` (exposed as "active" on the Tables
  sheet) is the real "is this table actually in scope" decision
  found was previously never set TRUE anywhere in the codebase.
  `active_flag` is a SEPARATE, earlier-stage gate this module never
  touches.
- Editing any semantic field on a row sets that row's `is_reviewed = TRUE`
  / `reviewed_by`, via the EXISTING `semantic.update_semantic_table()` /
  `semantic.update_semantic_column()` functions -- this module is a
  second front door onto those, not a new review mechanism. Only fields
  that actually changed from the exported snapshot trigger this, so
  re-uploading an untouched row does not spuriously freeze it.
- An uploaded row whose identity (`table_id` / `table_id`+`column_name`)
  doesn't match an existing row is logged as a warning and skipped --
  every other valid row in the same file is still processed.

NOT in scope for v1, stated explicitly:
- `byod_table_catalog` (see above).
- `ai_approved_description_generation` -- `governance.set_ai_approval()`
  only has parameters for analytics/nl2sql/rag; there is no safe setter
  for the fourth purpose today. Left out rather than writing around a
  function that doesn't support it. A real, separate follow-up if wanted.
- The legacy `sensitivity_class` column on `semantic_column_metadata` --
  `classification` is the field `security.py` actually enforces
  only the current field is exposed here.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence, Tuple

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.datavalidation import DataValidation

import business_rules
import database
import facts_layer
import governance
import metadata
import metrics
import security
import semantic

logger = logging.getLogger("byod.review_template")

TABLES_SHEET = "Tables"
COLUMNS_SHEET = "Columns"
INSTRUCTIONS_SHEET = "Instructions"
# one sheet per LLM-driven pipeline step (the
# toolkit's Glossary / Business Rules / Metrics steps, plus
# Analytical Facts review). OPTIONAL on upload -- a workbook generated
# before (Tables/Columns only) still applies cleanly.
GLOSSARY_SHEET = "Glossary Terms"
RULES_SHEET = "Business Rules"
METRICS_SHEET = "Metrics"
FACTS_SHEET = "Analytical Facts"
MAPPINGS_SHEET = "Glossary Mappings"
CLARIFICATIONS_SHEET = "Glossary Clarifications"
DECISION_VALUES = ["approve", "reject"]

# ---------------------------------------------------------------------------
# Column specs
# ---------------------------------------------------------------------------
# Each entry: (header, db_key, editable, kind, note)
#   kind is one of: "text", "bool", "enum" -- drives styling/validation.
# `db_key` is None for computed/display-only headers with no direct write-back.

_BOOL = "bool"
_TEXT = "text"
_ENUM = "enum"

# schema.sql's own inline comments are the source of truth for these lists.
CLASSIFICATION_VALUES = list(security.CLASSIFICATION_LEVELS)   # the one list of levels
SENSITIVITY_CATEGORY_VALUES = ["None", "PII", "Financial", "Health", "Credential", "Employee", "Commercial"]
TABLE_ROLE_VALUES = ["fact", "dimension", "bridge", "reference", "transaction"]
DATA_ROLE_VALUES = ["dimension", "measure", "identifier", "attribute", "timestamp"]
AGGREGATION_METHOD_VALUES = ["SUM", "AVG", "COUNT", "MIN", "MAX", "NONE"]
SEMANTIC_TYPE_VALUES = ["currency", "date", "percentage", "person", "location", "identifier"]

TABLE_COLUMNS: List[Tuple[str, Optional[str], bool, str, str]] = [
    # --- identity / read-only reference (table_metadata) ---
    ("table_id", "table_id", False, _TEXT, "Row key. Do not edit -- used to match this row back to the database on upload."),
    ("connection_id", "connection_id", False, _TEXT, "Reference only."),
    ("connection_name", "connection_name", False, _TEXT, "Reference only -- which connection this table came from (useful when a workbook combines several)."),
    ("table_name", "table_name", False, _TEXT, "Reference only."),
    ("source_schema", "source_schema", False, _TEXT, "Reference only."),
    ("table_type", "table_type", False, _TEXT, "Reference only, as discovered (table/view/query)."),
    ("primary_key_columns", "primary_key_columns", False, _TEXT, "As discovered; blank if none detected."),
    # --- the real decision this feature exists for
    ("active", "onboarded_flag", True, _BOOL,
     "TRUE = this table is in scope for governance/ingestion/AI. FALSE = discovered only, not onboarded. "
     "This is the actual decision point -- nothing else in the system gates on this today."),
    # --- table_metadata: human-only config, never auto-suggested ---
    ("data_owner", "data_owner", True, _TEXT, "Person or team accountable for this table's data."),
    ("data_steward", "data_steward", True, _TEXT, "Person or team responsible for day-to-day data quality."),
    ("comments", "comments", True, _TEXT, "Free-text notes."),
    ("classification", "classification", True, _ENUM, "; ".join(CLASSIFICATION_VALUES) + ". Enforced access-control ceiling for this table."),
    ("allow_drop_cols", "allow_drop_cols", True, _BOOL, "Allow schema-drift auto-removal of dropped source columns."),
    ("allow_rename_cols", "allow_rename_cols", True, _BOOL, "Allow schema-drift auto-handling of renamed source columns."),
    ("allow_type_change", "allow_type_change", True, _BOOL, "Allow schema-drift auto-handling of source type changes."),
    # --- semantic_table_metadata: auto-suggested, human confirms/edits ---
    ("business_name", "business_name", True, _TEXT, "Auto-suggested. Human-friendly name for this table."),
    ("business_description", "business_description", True, _TEXT, "Auto-suggested. What this table represents."),
    ("ai_description", "ai_business_description", False, _TEXT,
     "Reference. Description written by the description generator -- an LLM or the built-in heuristic (see ai_description_source)."),
    ("ai_description_source", "ai_description_source", False, _TEXT, "Reference. 'llm' or 'heuristic'."),
    ("use_ai_description", None, True, _BOOL,
     "Set TRUE to accept ai_description as this row's business_description (marks the row reviewed). "
     "If you ALSO typed your own business_description, yours wins and this is ignored."),
    # Hidden snapshot of business_description AS EXPORTED (no note -> not in the
    # field reference). Lets upload tell "the reviewer typed this" apart from
    # "this cell is just the exported value" -- comparing against the CURRENT
    # database can't, once an earlier upload has changed it.
    ("_business_description_exported", "business_description", False, _TEXT, ""),
    ("business_domain", "business_domain", True, _TEXT, "Auto-suggested. e.g. Sales, Finance, Operations."),
    ("table_role", "table_role", True, _ENUM, "; ".join(TABLE_ROLE_VALUES)),
    ("synonyms", "synonyms", True, _TEXT, "Comma-separated alternate names."),
    ("usage_notes", "usage_notes", True, _TEXT, "Guidance for anyone (or any AI) querying this table."),
    ("ai_enabled", "ai_enabled", True, _BOOL, "Table-level AI kill switch."),
    # --- read-only review status, so a reviewer can see what's already confirmed ---
    ("is_reviewed", "is_reviewed", False, _BOOL, "Reference only. Set automatically when you edit a semantic field above and re-upload."),
    ("reviewed_by", "reviewed_by", False, _TEXT, "Reference only."),
    ("reviewed_at", "reviewed_at", False, _TEXT, "Reference only."),
]

COLUMN_COLUMNS: List[Tuple[str, Optional[str], bool, str, str]] = [
    # --- identity / read-only reference (column_metadata) ---
    ("table_id", "table_id", False, _TEXT, "Row key part 1. Do not edit."),
    ("connection_name", "connection_name", False, _TEXT, "Reference only -- which connection this column's table came from."),
    ("table_name", "table_name", False, _TEXT, "Reference only, for readability."),
    ("column_name", "column_name", False, _TEXT, "Row key part 2. Do not edit."),
    ("ordinal_position", "ordinal_position", False, _TEXT, "Reference only."),
    ("data_type", "data_type", False, _TEXT, "Reference only, as discovered at the source."),
    ("nullable", "nullable", False, _BOOL, "Reference only, as discovered."),
    ("is_primary_key", "is_primary_key", False, _BOOL, "Reference only, as discovered."),
    # --- semantic_column_metadata: auto-suggested, human confirms/edits ---
    ("business_name", "business_name", True, _TEXT, "Auto-suggested. Human-friendly name for this column."),
    ("business_description", "business_description", True, _TEXT, "Auto-suggested. What this column represents."),
    ("ai_description", "ai_business_description", False, _TEXT,
     "Reference. Description written by the description generator -- an LLM or the built-in heuristic (see ai_description_source)."),
    ("ai_description_source", "ai_description_source", False, _TEXT, "Reference. 'llm' or 'heuristic'."),
    ("use_ai_description", None, True, _BOOL,
     "Set TRUE to accept ai_description as this row's business_description (marks the row reviewed). "
     "If you ALSO typed your own business_description, yours wins and this is ignored."),
    # Hidden snapshot of business_description AS EXPORTED (no note -> not in the
    # field reference). Lets upload tell "the reviewer typed this" apart from
    # "this cell is just the exported value" -- comparing against the CURRENT
    # database can't, once an earlier upload has changed it.
    ("_business_description_exported", "business_description", False, _TEXT, ""),
    ("synonyms", "synonyms", True, _TEXT, "Comma-separated alternate names."),
    ("semantic_type", "semantic_type", True, _ENUM, "; ".join(SEMANTIC_TYPE_VALUES) + " (or leave blank if none apply)."),
    ("data_role", "data_role", True, _ENUM, "; ".join(DATA_ROLE_VALUES)),
    ("aggregation_method", "aggregation_method", True, _ENUM, "; ".join(AGGREGATION_METHOD_VALUES)),
    ("unit_of_measure", "unit_of_measure", True, _TEXT, "e.g. USD, PKR, units, percentage, days."),
    ("pii_category", "pii_category", True, _TEXT, "Free text -- what KIND of PII, e.g. Email, Phone, SSN. Informational only."),
    ("classification", "classification", True, _ENUM, "; ".join(CLASSIFICATION_VALUES) + ". Enforced access-control ceiling -- this is what masking actually reads."),
    ("sensitivity_category", "sensitivity_category", True, _ENUM, "; ".join(SENSITIVITY_CATEGORY_VALUES) + ". Informational only."),
    ("ai_enabled", "ai_enabled", True, _BOOL, "Column-level AI kill switch."),
    # --- governance per-purpose AI approval (governance.set_ai_approval) ---
    ("ai_approved_analytics", "ai_approved_analytics", True, _BOOL, "Approve this column for analytics use. Requires the row to be reviewed first -- edit another field, or leave this blank to review-as-is."),
    ("ai_approved_nl2sql", "ai_approved_nl2sql", True, _BOOL, "Approve this column for NL2SQL (SQL Agent) use."),
    ("ai_approved_rag", "ai_approved_rag", True, _BOOL, "Approve this column for RAG/document retrieval use."),
    # the fourth purpose -- until now absent from the workbook, so no
    # reviewer could ever grant it (and the setter couldn't either until).
    ("ai_approved_description_generation", "ai_approved_description_generation", True, _BOOL,
     "Allow a few REAL values of this column to be shown to the AI (descriptions, the consultant). "
     "Needs sample-data consent on the workspace. Leave FALSE for anything personal or secret."),
    # --- read-only review status ---
    ("is_reviewed", "is_reviewed", False, _BOOL, "Reference only. Set automatically when you edit a semantic field above and re-upload."),
    ("reviewed_by", "reviewed_by", False, _TEXT, "Reference only."),
    ("reviewed_at", "reviewed_at", False, _TEXT, "Reference only."),
]

# why a row was approved or rejected -- optional; a rejection's reason goes into the engagement
# journal so later steps do not propose the same thing again. Never written to the reviewed object itself.
_REASON_NOTE = "Optional. Why -- especially for a reject: recorded in the implementation journal."
_DECISION_NOTE = ("approve / reject / blank. Blank = no decision this upload. Works on any row, so a past "
                  "decision can be reversed. On a PENDING row, edits are only applied together with a decision.")

GLOSSARY_COLUMNS: List[Tuple[str, Optional[str], bool, str, str]] = [
    ("glossary_id", "glossary_id", False, _TEXT, "Row key. Do not edit."),
    ("status", "status", False, _TEXT, "Reference. pending (awaiting review) / approved / rejected."),
    ("term", "term", False, _TEXT, "Reference. The term itself is not renamed here -- other rows are built around it."),
    ("source", "term_source", False, _TEXT, "Reference. 'llm' = suggested by the glossary-term suggester; 'human' = entered by a person."),
    ("mapped_to", "mapped_to", False, _TEXT, "Reference. Table(s)/column(s) this term is linked to."),
    ("definition", "definition", True, _TEXT, "What the term means, in business language."),
    ("synonyms", "synonyms", True, _TEXT, "Comma-separated alternate names."),
    ("business_domain", "business_domain", True, _TEXT, "e.g. Sales, Finance."),
    ("decision", None, True, _ENUM, _DECISION_NOTE),
    ("decision_reason", None, True, _TEXT, _REASON_NOTE),
    ("reviewed_by", "reviewed_by", False, _TEXT, "Reference only."),
]

RULE_COLUMNS: List[Tuple[str, Optional[str], bool, str, str]] = [
    ("rule_id", "rule_id", False, _TEXT, "Row key. Do not edit."),
    ("status", "status", False, _TEXT, "Reference. pending / approved / rejected."),
    ("connection_name", "connection_name", False, _TEXT, "Reference only."),
    ("table_name", "table_name", False, _TEXT, "Reference. The table this rule is evaluated against."),
    ("glossary_term", "glossary_term", False, _TEXT, "Reference. The glossary term this rule defines."),
    ("glossary_term_status", "glossary_term_status", False, _TEXT,
     "Reference. If the term isn't approved, approving the rule still works but is flagged in the upload result."),
    ("rule_name", "rule_name", True, _TEXT, "Short name for the rule."),
    ("description", "description", True, _TEXT, "What the rule means."),
    ("conditions_json", "conditions_json", True, _TEXT,
     "The rule's conditions as JSON (never raw SQL). Validated against the real table on upload -- an invalid edit "
     "fails that row only, and the rule is NOT approved with its old conditions by accident."),
    ("conditions_readable", "conditions_readable", False, _TEXT, "Reference. Plain-language reading of the current conditions."),
    ("decision", None, True, _ENUM, _DECISION_NOTE),
    ("decision_reason", None, True, _TEXT, _REASON_NOTE),
    ("reviewed_by", "reviewed_by", False, _TEXT, "Reference only."),
]

METRIC_COLUMNS: List[Tuple[str, Optional[str], bool, str, str]] = [
    ("metric_id", "metric_id", False, _TEXT, "Row key. Do not edit."),
    ("status", "status", False, _TEXT,
     "Reference. pending / approved (usable by Ask MagnifyData) / not_ai_eligible (reviewed, switched off for AI) / rejected."),
    ("connection_name", "connection_name", False, _TEXT, "Reference only (blank for a metric with no base table)."),
    ("base_table", "base_table_name", False, _TEXT, "Reference. Table the metric is computed from."),
    ("metric_name", "metric_name", True, _TEXT, "Must stay unique within the workspace -- a clash fails that row only."),
    ("business_description", "business_description", True, _TEXT, "What the metric measures."),
    ("business_definition", "business_definition", True, _TEXT, "Precise business definition."),
    ("sql_expression", "sql_expression", True, _TEXT, "The aggregate expression, e.g. SUM(amount)."),
    ("aggregation_method", "aggregation_method", True, _ENUM, "; ".join(AGGREGATION_METHOD_VALUES)),
    ("unit_of_measure", "unit_of_measure", True, _TEXT, "e.g. USD, PKR, units."),
    ("business_domain", "business_domain", True, _TEXT, "e.g. Sales, Finance."),
    ("synonyms", "synonyms", True, _TEXT, "Comma-separated alternate names."),
    ("decision", None, True, _ENUM, _DECISION_NOTE),
    ("decision_reason", None, True, _TEXT, _REASON_NOTE),
    ("reviewed_by", "reviewed_by", False, _TEXT, "Reference only."),
]

FACT_COLUMNS: List[Tuple[str, Optional[str], bool, str, str]] = [
    ("fact_id", "fact_id", False, _TEXT, "Row key. Do not edit."),
    ("status", "status", False, _TEXT, "Reference. pending / approved / rejected."),
    ("connection_name", "connection_name", False, _TEXT, "Reference only."),
    ("table_name", "table_name", False, _TEXT, "Reference only."),
    ("group_by", "dimension", False, _TEXT, "Reference. The low-cardinality column the result is grouped by."),
    ("measure", "measure", False, _TEXT, "Reference. The numeric column aggregated (blank = row count per group)."),
    ("fact_text", "fact_text", False, _TEXT,
     "Reference. The precomputed answer. Nothing to edit -- the numbers are computed directly from the data; "
     "the question is only whether this combination is worth keeping."),
    ("decision", None, True, _ENUM, _DECISION_NOTE + " A rejected combination is never recomputed."),
    ("decision_reason", None, True, _TEXT, _REASON_NOTE),
    ("reviewed_by", "reviewed_by", False, _TEXT, "Reference only."),
]

# Fields that live on table_metadata itself (written via metadata.update_table_metadata_fields).
_TABLE_META_KEYS = {"onboarded_flag", "data_owner", "data_steward", "comments",
                     "classification", "allow_drop_cols", "allow_rename_cols", "allow_type_change"}
# Fields that live on semantic_table_metadata (written via semantic.update_semantic_table).
_SEMANTIC_TABLE_KEYS = {"business_name", "business_description", "business_domain",
                         "table_role", "synonyms", "usage_notes", "ai_enabled"}
# Fields that live on semantic_column_metadata (written via semantic.update_semantic_column).
_SEMANTIC_COLUMN_KEYS = {"business_name", "business_description", "synonyms", "semantic_type",
                          "data_role", "aggregation_method", "unit_of_measure", "pii_category",
                          "classification", "sensitivity_category", "ai_enabled"}
# Fields that live on semantic_column_metadata but are written via governance.set_ai_approval,
# not update_semantic_column -- and require the row to already be (or become) reviewed first.
_AI_APPROVAL_KEYS = {"ai_approved_analytics", "ai_approved_nl2sql", "ai_approved_rag",
                     "ai_approved_description_generation"}
_PURPOSE_BY_KEY = {"ai_approved_analytics": "analytics", "ai_approved_nl2sql": "nl2sql", "ai_approved_rag": "rag",
                   "ai_approved_description_generation": "description_generation"}

# ---------------------------------------------------------------------------
# Styling
# ---------------------------------------------------------------------------
_HEADER_FILL = PatternFill(start_color="FF2F5496", end_color="FF2F5496", fill_type="solid")
_HEADER_FONT = Font(name="Arial", bold=True, color="FFFFFFFF")
_EDITABLE_FILL = PatternFill(start_color="FFFFF2CC", end_color="FFFFF2CC", fill_type="solid")  # yellow -- fill me in
_READONLY_FILL = PatternFill(start_color="FFF2F2F2", end_color="FFF2F2F2", fill_type="solid")  # grey -- reference only
_BODY_FONT = Font(name="Arial")
_WRAP = Alignment(wrap_text=True, vertical="top")

# --- Instructions-sheet-only styling
_TITLE_FILL = PatternFill(start_color="FF1F3864", end_color="FF1F3864", fill_type="solid")
_SUBTITLE_FILL = PatternFill(start_color="FF2F5496", end_color="FF2F5496", fill_type="solid")
_SECTION_FILL = PatternFill(start_color="FF2F5496", end_color="FF2F5496", fill_type="solid")
_INFO_BOX_FILL = PatternFill(start_color="FFEAF0FA", end_color="FFEAF0FA", fill_type="solid")
_STEP_ALT_FILL = PatternFill(start_color="FFF7F9FC", end_color="FFF7F9FC", fill_type="solid")
_BADGE_EDIT_FILL = PatternFill(start_color="FFD9EAD3", end_color="FFD9EAD3", fill_type="solid")
_BADGE_EDIT_FONT = Font(name="Arial", bold=True, size=9, color="FF38761D")
_BADGE_REF_FILL = PatternFill(start_color="FFE8E8E8", end_color="FFE8E8E8", fill_type="solid")
_BADGE_REF_FONT = Font(name="Arial", bold=True, size=9, color="FF666666")
_FIELD_ROW_ALT_FILL = PatternFill(start_color="FFF7F9FC", end_color="FFF7F9FC", fill_type="solid")
_THIN_SIDE = Side(style="thin", color="FFCCCCCC")
_THIN_BORDER = Border(left=_THIN_SIDE, right=_THIN_SIDE, top=_THIN_SIDE, bottom=_THIN_SIDE)
_TITLE_FONT = Font(name="Arial", bold=True, size=20, color="FFFFFFFF")
_SUBTITLE_FONT = Font(name="Arial", size=11, color="FFFFFFFF")
_SECTION_FONT = Font(name="Arial", bold=True, size=13, color="FFFFFFFF")
_INFO_LABEL_FONT = Font(name="Arial", bold=True, size=10, color="FF1F3864")
_INFO_VALUE_FONT = Font(name="Arial", size=10, color="FF333333")
_STEP_NUM_FILL = PatternFill(start_color="FF2F5496", end_color="FF2F5496", fill_type="solid")
_STEP_NUM_FONT = Font(name="Arial", bold=True, size=10, color="FFFFFFFF")
_FIELD_SHEET_FONT = Font(name="Arial", bold=True, size=9, color="FF888888")
_FIELD_NAME_FONT = Font(name="Arial", bold=True, size=10, color="FF1F3864")
_CENTER = Alignment(horizontal="center", vertical="center")
_CENTER_WRAP = Alignment(horizontal="center", vertical="center", wrap_text=True)


def _fetch_tables(connection_id: Optional[str] = None, tenant_id: Optional[str] = None) -> List[Dict[str, Any]]:
    """
    exactly one of connection_id/tenant_id must be
    given. connection_id -> the original single-connection scope.
    tenant_id -> combined across every ACTIVE connection for that tenant
    (inactive connections excluded here directly, same posture
    already established -- not left to the caller to filter after the
    fact). `conn.connection_name` is now always selected (both modes) so
    a combined workbook can be sorted/filtered by connection at a glance,
    not just by the connection_id prefix buried in table_id.
    """
    assert (connection_id is None) != (tenant_id is None), "exactly one of connection_id or tenant_id must be given"
    where = "t.connection_id = :cid" if connection_id else "t.tenant_id = :tid AND conn.active_flag = TRUE"
    params = {"cid": connection_id} if connection_id else {"tid": tenant_id}
    return database.fetch_all(
        f"""
        SELECT
            t.table_id, t.connection_id, conn.connection_name, t.table_name, t.source_schema, t.table_type,
            t.primary_key_columns, t.onboarded_flag, t.data_owner, t.data_steward,
            t.comments, t.classification, t.allow_drop_cols, t.allow_rename_cols, t.allow_type_change,
            s.business_name, s.business_description, s.ai_business_description, s.ai_description_source,
            s.business_domain, s.table_role,
            s.synonyms, s.usage_notes, s.ai_enabled, s.is_reviewed, s.reviewed_by, s.reviewed_at
        FROM table_metadata t
        JOIN connection_metadata conn ON conn.connection_id = t.connection_id
        LEFT JOIN semantic_table_metadata s ON s.table_id = t.table_id
        WHERE {where}
        ORDER BY conn.connection_name, t.table_name
        """,
        params,
    )


def _fetch_columns(connection_id: Optional[str] = None, tenant_id: Optional[str] = None) -> List[Dict[str, Any]]:
    """Same connection_id/tenant_id contract as _fetch_tables() above."""
    assert (connection_id is None) != (tenant_id is None), "exactly one of connection_id or tenant_id must be given"
    where = "t.connection_id = :cid" if connection_id else "t.tenant_id = :tid AND conn.active_flag = TRUE"
    params = {"cid": connection_id} if connection_id else {"tid": tenant_id}
    return database.fetch_all(
        f"""
        SELECT
            c.table_id, conn.connection_name, t.table_name, c.column_name, c.ordinal_position, c.data_type,
            c.nullable, c.is_primary_key,
            s.business_name, s.business_description, s.ai_business_description, s.ai_description_source,
            s.synonyms, s.semantic_type, s.data_role,
            s.aggregation_method, s.unit_of_measure, s.pii_category, s.classification,
            s.sensitivity_category, s.ai_enabled,
            s.ai_approved_analytics, s.ai_approved_nl2sql, s.ai_approved_rag, s.ai_approved_description_generation,
            s.is_reviewed, s.reviewed_by, s.reviewed_at
        FROM column_metadata c
        JOIN table_metadata t ON t.table_id = c.table_id
        JOIN connection_metadata conn ON conn.connection_id = t.connection_id
        LEFT JOIN semantic_column_metadata s ON s.table_id = c.table_id AND s.column_name = c.column_name
        WHERE {where}
        ORDER BY conn.connection_name, t.table_name, c.ordinal_position
        """,
        params,
    )


# ---------------------------------------------------------------------------
# LLM-step sheets -- fetch
# ---------------------------------------------------------------------------
# Scope mirrors _fetch_tables(): connection_id -> objects tied to that
# connection's tables; tenant_id -> every object for the tenant tied to
# an ACTIVE connection (posture). Glossary terms and metrics can
# exist with no table at all (tenant-wide vocabulary / a metric with no
# base table) -- those appear in tenant-wide mode only, since they belong
# to no single connection.
def _scope(connection_id: Optional[str], tenant_id: Optional[str]) -> Tuple[str, Dict[str, Any]]:
    assert (connection_id is None) != (tenant_id is None), "exactly one of connection_id or tenant_id must be given"
    if connection_id:
        return "conn.connection_id = :cid", {"cid": connection_id}
    return "conn.tenant_id = :tid AND conn.active_flag = TRUE", {"tid": tenant_id}


MAPPING_COLUMNS: List[Tuple[str, Optional[str], bool, str, str]] = [
    ("mapping_id", "mapping_id", False, _TEXT, "Row key. Do not edit."),
    ("status", "status", False, _TEXT, "Reference. pending (awaiting review) / confirmed (used for answering) / rejected."),
    ("connection_name", "connection_name", False, _TEXT, "Reference only."),
    ("table_name", "table_name", False, _TEXT, "Reference."),
    ("column_name", "column_name", False, _TEXT, "Reference. Blank = the term describes the whole table."),
    ("term", "term", False, _TEXT, "Reference. The glossary term this table/column would be linked to."),
    ("definition", "definition", False, _TEXT, "Reference. What the term means."),
    ("term_origin", "term_origin", False, _TEXT, "Reference. reference pack / llm / human."),
    ("proposed_by", "source", False, _TEXT, "Reference. deterministic (exact name match) / llm / human."),
    ("confidence", "confidence", False, _TEXT, "Reference. The proposer's confidence, 0-1."),
    ("reason", "reason", False, _TEXT, "Reference. Why this link was proposed."),
    ("decision", None, True, _ENUM, _DECISION_NOTE + " A rejected link is never proposed again."),
    ("decision_reason", None, True, _TEXT, _REASON_NOTE),
    ("reviewed_by", "reviewed_by", False, _TEXT, "Reference only."),
]


def _fetch_glossary_mappings(connection_id: Optional[str] = None, tenant_id: Optional[str] = None) -> List[Dict[str, Any]]:
    """every glossary LINK in scope, pending first."""
    where, params = _scope(connection_id, tenant_id)
    return database.fetch_all(
        f"""
        SELECT m.mapping_id, m.status, m.column_name, m.source, m.reviewed_by,
               CASE WHEN m.confidence IS NULL THEN NULL ELSE to_char(m.confidence, 'FM0.000') END AS confidence,
               m.reason, g.term, g.definition,
               CASE WHEN g.reference_term_id IS NOT NULL THEN 'reference pack' ELSE g.term_source END AS term_origin,
               t.table_name, conn.connection_name
        FROM glossary_term_mapping m
        JOIN business_glossary g ON g.glossary_id = m.glossary_id
        JOIN table_metadata t ON t.table_id = m.table_id
        JOIN connection_metadata conn ON conn.connection_id = t.connection_id
        WHERE {where}
        ORDER BY (m.status = 'pending') DESC, t.table_name, m.column_name NULLS FIRST, g.term
        """,
        params,
    )


def _fetch_glossary_terms(connection_id: Optional[str] = None, tenant_id: Optional[str] = None) -> List[Dict[str, Any]]:
    where, params = _scope(connection_id, tenant_id)
    in_scope = f"""EXISTS (SELECT 1 FROM glossary_term_mapping m2
                  JOIN table_metadata t2 ON t2.table_id = m2.table_id
                  JOIN connection_metadata conn ON conn.connection_id = t2.connection_id
                  WHERE m2.glossary_id = g.glossary_id AND {where})
               OR EXISTS (SELECT 1 FROM table_metadata t3
                  JOIN connection_metadata conn ON conn.connection_id = t3.connection_id
                  WHERE t3.table_id = g.related_table_id AND {where})"""
    if tenant_id:
        in_scope = "g.tenant_id = :tid"  # tenant-wide: every term, mapped or not
    return database.fetch_all(
        f"""
        SELECT g.glossary_id, g.term, g.term_source, g.definition, g.synonyms, g.business_domain, g.reviewed_by,
               CASE WHEN NOT g.is_reviewed THEN 'pending' WHEN g.active_flag THEN 'approved' ELSE 'rejected' END AS status,
               (SELECT string_agg(t.table_name || COALESCE('.' || m.column_name, ''), ', ')  -- no DISTINCT needed: glossary_term_mapping is unique on (glossary_id, table_id, column)
                  FROM glossary_term_mapping m JOIN table_metadata t ON t.table_id = m.table_id
                  WHERE m.glossary_id = g.glossary_id AND m.status = 'confirmed') AS mapped_to  -- #197: pending links are on the Glossary Mappings sheet
        FROM business_glossary g
        WHERE {in_scope}
        ORDER BY (NOT g.is_reviewed) DESC, g.term
        """,
        params,
    )


def _fetch_rules(connection_id: Optional[str] = None, tenant_id: Optional[str] = None) -> List[Dict[str, Any]]:
    where, params = _scope(connection_id, tenant_id)
    rows = database.fetch_all(
        f"""
        SELECT r.rule_id, r.rule_name, r.description, r.conditions, r.reviewed_by, conn.connection_name, t.table_name,
               g.term AS glossary_term,
               CASE WHEN NOT r.is_reviewed THEN 'pending' WHEN r.is_active THEN 'approved' ELSE 'rejected' END AS status,
               CASE WHEN NOT g.is_reviewed THEN 'pending' WHEN g.active_flag THEN 'approved' ELSE 'rejected' END AS glossary_term_status
        FROM business_rule_metadata r
        JOIN table_metadata t ON t.table_id = r.table_id
        JOIN connection_metadata conn ON conn.connection_id = t.connection_id
        JOIN business_glossary g ON g.glossary_id = r.glossary_id
        WHERE {where}
        ORDER BY (NOT r.is_reviewed) DESC, t.table_name, r.rule_name
        """,
        params,
    )
    for r in rows:
        conds = json.loads(r["conditions"]) if r.get("conditions") else []
        r["conditions_json"] = json.dumps(conds)
        r["conditions_readable"] = business_rules.describe_conditions(conds)
    return rows


def _fetch_metrics(connection_id: Optional[str] = None, tenant_id: Optional[str] = None) -> List[Dict[str, Any]]:
    where, params = _scope(connection_id, tenant_id)
    if tenant_id:
        where = f"m.tenant_id = :tid AND (m.base_table_id IS NULL OR ({where}))"
    return database.fetch_all(
        f"""
        SELECT m.metric_id, m.metric_name, m.business_description, m.business_definition, m.sql_expression,
               m.aggregation_method, m.unit_of_measure, m.business_domain, m.synonyms, m.reviewed_by,
               t.table_name AS base_table_name, conn.connection_name,
               CASE WHEN NOT m.is_reviewed THEN 'pending' WHEN NOT m.active_flag THEN 'rejected'
                    WHEN m.ai_eligible THEN 'approved' ELSE 'not_ai_eligible' END AS status
        FROM metric_metadata m
        LEFT JOIN table_metadata t ON t.table_id = m.base_table_id
        LEFT JOIN connection_metadata conn ON conn.connection_id = t.connection_id
        WHERE {where}
        ORDER BY (NOT m.is_reviewed) DESC, m.metric_name
        """,
        params,
    )


def _fetch_analytical_facts(connection_id: Optional[str] = None, tenant_id: Optional[str] = None) -> List[Dict[str, Any]]:
    where, params = _scope(connection_id, tenant_id)
    return database.fetch_all(
        f"""
        SELECT f.fact_id, f.fact_text, f.reviewed_by, conn.connection_name, t.table_name, s.column_name AS dimension,
               (SELECT ms.column_name FROM intelligence_fact_source ms WHERE ms.fact_id = f.fact_id AND ms.role = 'measure') AS measure,
               CASE WHEN NOT f.is_reviewed THEN 'pending' WHEN f.active_flag THEN 'approved' ELSE 'rejected' END AS status
        FROM intelligence_fact f
        JOIN intelligence_fact_source s ON s.fact_id = f.fact_id AND s.role = 'grouping_key'
        JOIN table_metadata t ON t.table_id = s.table_id
        JOIN connection_metadata conn ON conn.connection_id = t.connection_id
        WHERE f.fact_type = 'analytical' AND {where}
        ORDER BY (NOT f.is_reviewed) DESC, t.table_name, s.column_name, measure NULLS FIRST
        """,
        params,
    )


def _write_sheet(wb: Workbook, sheet_name: str, columns_spec: List[Tuple[str, Optional[str], bool, str, str]],
                  rows: List[Dict[str, Any]]) -> None:
    ws = wb.create_sheet(sheet_name)
    headers = [c[0] for c in columns_spec]

    for col_idx, (header, _db_key, editable, _kind, note) in enumerate(columns_spec, start=1):
        cell = ws.cell(row=1, column=col_idx, value=header)
        cell.font = _HEADER_FONT
        cell.fill = _HEADER_FILL
        if note:
            cell.comment = None  # placeholder; real per-column notes live on the Instructions sheet instead

    for row_idx, row in enumerate(rows, start=2):
        for col_idx, (_header, db_key, editable, _kind, _note) in enumerate(columns_spec, start=1):
            value = row.get(db_key) if db_key else None
            if isinstance(value, datetime):
                value = value.isoformat(sep=" ", timespec="seconds")
            cell = ws.cell(row=row_idx, column=col_idx, value=value)
            cell.font = _BODY_FONT
            cell.fill = _EDITABLE_FILL if editable else _READONLY_FILL

    # Column widths + enum dropdown validation
    for col_idx, (header, _db_key, _editable, kind, _note) in enumerate(columns_spec, start=1):
        letter = get_column_letter(col_idx)
        ws.column_dimensions[letter].width = max(14, min(40, len(header) + 4))
        if kind == _ENUM:
            values_lookup = {
                "classification": CLASSIFICATION_VALUES,
                "sensitivity_category": SENSITIVITY_CATEGORY_VALUES,
                "table_role": TABLE_ROLE_VALUES,
                "data_role": DATA_ROLE_VALUES,
                "aggregation_method": AGGREGATION_METHOD_VALUES,
                "semantic_type": SEMANTIC_TYPE_VALUES,
                "decision": DECISION_VALUES,
            }
            values = values_lookup.get(header)
            if values and rows:
                dv = DataValidation(type="list", formula1='"{}"'.format(",".join(values)), allow_blank=True)
                dv.error = f"Choose one of: {', '.join(values)}"
                dv.errorTitle = "Invalid value"
                ws.add_data_validation(dv)
                dv.add(f"{letter}2:{letter}{len(rows) + 1}")
        elif kind == _BOOL and rows:
            dv = DataValidation(type="list", formula1='"TRUE,FALSE"', allow_blank=True)
            ws.add_data_validation(dv)
            letter_range = f"{letter}2:{letter}{len(rows) + 1}"
            dv.add(letter_range)

    for col_idx, (header, *_rest) in enumerate(columns_spec, start=1):
        if header.startswith("_"):  # internal snapshot columns -- hidden, never edited
            ws.column_dimensions[get_column_letter(col_idx)].hidden = True

    ws.freeze_panes = "A2"
    ws.auto_filter.ref = f"A1:{get_column_letter(len(headers))}{max(len(rows) + 1, 1)}"


def _write_instructions(wb: Workbook, scope_label: str, table_count: int, column_count: int, connection_count: int = 1,
                        llm_counts: Optional[Dict[str, Tuple[int, int]]] = None) -> None:
    """
    beautified -- previously a single wrapped column
    of plain text. Now a real layout: a title banner, side-by-side
    overview/legend boxes (the legend shows ACTUAL colored swatches
    matching the Tables/Columns sheets' own fills, not just a text
    description of them), a styled numbered step list, and the field
    reference as a proper 3-column table (sheet / field+badge /
    description) with a header row and alternating row shading, instead
    of one long flat wrapped paragraph per field. Purely cosmetic --
    no data, validation, or upload-matching logic changed.
    """
    ws = wb.create_sheet(INSTRUCTIONS_SHEET, 0)
    for letter, width in (("A", 14), ("B", 26), ("C", 14), ("D", 70)):
        ws.column_dimensions[letter].width = width
    ws.sheet_view.showGridLines = False
    ws.page_setup.orientation = "landscape"
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 0
    ws.sheet_properties.pageSetUpPr.fitToPage = True

    scope_line = (
        f"Connection: {scope_label}" if connection_count == 1
        else f"Tenant: {scope_label} — combined across {connection_count} active connections"
    )

    row = 1
    # --- Title banner ---
    ws.merge_cells(f"A{row}:D{row}")
    ws.row_dimensions[row].height = 34
    cell = ws.cell(row=row, column=1, value="MagnifyData BYOD")
    cell.fill = _TITLE_FILL
    cell.font = _TITLE_FONT
    cell.alignment = Alignment(horizontal="left", vertical="center", indent=1)
    for col in range(2, 5):
        ws.cell(row=row, column=col).fill = _TITLE_FILL
    row += 1

    ws.merge_cells(f"A{row}:D{row}")
    ws.row_dimensions[row].height = 22
    cell = ws.cell(row=row, column=1, value="Bulk Metadata Review Template")
    cell.fill = _SUBTITLE_FILL
    cell.font = _SUBTITLE_FONT
    cell.alignment = Alignment(horizontal="left", vertical="center", indent=1)
    for col in range(2, 5):
        ws.cell(row=row, column=col).fill = _SUBTITLE_FILL
    row += 2

    # --- Overview box (A:B) and Legend box (C:D), side by side ---
    box_top = row
    overview_rows = [
        ("Scope", scope_line.split(": ", 1)[-1] if ": " in scope_line else scope_line),
        ("Generated", f"{datetime.now(timezone.utc).isoformat(sep=' ', timespec='seconds')} UTC"),
        ("Tables", str(table_count)),
        ("Columns", str(column_count)),
    ]
    # one overview line per LLM-step sheet, "N rows (P pending)"
    # -- the pending count is the actual review workload this file carries.
    for sheet_name, (total, pending) in (llm_counts or {}).items():
        overview_rows.append((sheet_name, f"{total} ({pending} pending review)"))
    for label, value in overview_rows:
        lc = ws.cell(row=row, column=1, value=label)
        lc.font = _INFO_LABEL_FONT
        lc.fill = _INFO_BOX_FILL
        lc.alignment = Alignment(vertical="center", indent=1)
        lc.border = _THIN_BORDER
        vc = ws.cell(row=row, column=2, value=value)
        vc.font = _INFO_VALUE_FONT
        vc.fill = _INFO_BOX_FILL
        vc.alignment = Alignment(vertical="center", wrap_text=True, indent=1)
        vc.border = _THIN_BORDER
        row += 1
    box_bottom = row - 1

    legend_row = box_top
    lc = ws.cell(row=legend_row, column=3, value="EDITABLE")
    lc.fill = _EDITABLE_FILL
    lc.font = Font(name="Arial", bold=True, size=10, color="FF7F6000")
    lc.alignment = _CENTER
    lc.border = _THIN_BORDER
    vc = ws.cell(row=legend_row, column=4, value="Fill in a gap, or correct a suggestion")
    vc.font = _INFO_VALUE_FONT
    vc.alignment = Alignment(vertical="center", wrap_text=True, indent=1)
    vc.border = _THIN_BORDER
    legend_row += 1
    lc = ws.cell(row=legend_row, column=3, value="REFERENCE")
    lc.fill = _READONLY_FILL
    lc.font = Font(name="Arial", bold=True, size=10, color="FF666666")
    lc.alignment = _CENTER
    lc.border = _THIN_BORDER
    vc = ws.cell(row=legend_row, column=4, value="Read-only; edits here are ignored on upload")
    vc.font = _INFO_VALUE_FONT
    vc.alignment = Alignment(vertical="center", wrap_text=True, indent=1)
    vc.border = _THIN_BORDER
    legend_row += 1
    lc = ws.cell(row=legend_row, column=3, value="active")
    lc.fill = _EDITABLE_FILL
    lc.font = Font(name="Arial", bold=True, size=10, color="FF7F6000")
    lc.alignment = _CENTER
    lc.border = _THIN_BORDER
    vc = ws.cell(row=legend_row, column=4, value="The real in-scope decision -- see step 5")
    vc.font = _INFO_VALUE_FONT
    vc.alignment = Alignment(vertical="center", wrap_text=True, indent=1)
    vc.border = _THIN_BORDER
    for r in range(box_top, max(box_bottom, legend_row) + 1):
        ws.row_dimensions[r].height = 20
    row = max(box_bottom, legend_row) + 2

    # --- "How this works" section ---
    ws.merge_cells(f"A{row}:D{row}")
    ws.row_dimensions[row].height = 22
    cell = ws.cell(row=row, column=1, value="HOW THIS WORKS")
    cell.fill = _SECTION_FILL
    cell.font = _SECTION_FONT
    cell.alignment = Alignment(vertical="center", indent=1)
    for col in range(2, 5):
        ws.cell(row=row, column=col).fill = _SECTION_FILL
    row += 1

    steps = [
        "This file reflects what discovery already found and what the system already "
        "auto-suggested. Nothing here is blank by accident — blanks are fields nobody has "
        "filled in yet.",
        "Yellow cells are editable — fill in gaps or correct a suggestion. Grey cells are "
        "reference only; edits to grey cells are ignored on upload.",
        "Do not edit table_id / column_name / connection_id — these are the row keys used "
        "to match your edits back to the right database row. A row whose key doesn't match "
        "anything is skipped (logged as a warning), not silently discarded from the run.",
        "Boolean fields: type TRUE or FALSE (a dropdown is provided).",
        "On the Tables sheet, 'active' is the real decision for whether a discovered table "
        "is actually in scope for governance/ingestion/AI. Everything else on that row still "
        "gets saved even if 'active' is FALSE.",
        "Editing any yellow field on a row marks that row as human-reviewed once you "
        "re-upload — it will no longer be silently overwritten by future auto-suggestion runs.",
        "AI approval columns (Columns sheet) require the row to be reviewed. If you only "
        "want to approve AI use without changing anything else, that's fine — the row will be "
        "marked reviewed automatically.",
        "Descriptions: ai_description (Tables and Columns sheets) is what the description "
        "generator wrote. Set use_ai_description to TRUE to accept it as the business "
        "description — or type your own business_description, which always wins.",
        "Glossary Terms / Business Rules / Metrics / Analytical Facts: these are what the "
        "AI suggestion steps proposed. Put approve or reject in the 'decision' column. Pending "
        "rows sort to the top. Blank = leave as is. You can also reverse an earlier decision.",
        "On a PENDING row, edits are only applied together with a decision — an edit with no "
        "decision is reported and skipped, so nothing is left half-reviewed. Edits on a rejected "
        "row are ignored; approve it first.",
    ]
    for i, text in enumerate(steps, start=1):
        alt = _STEP_ALT_FILL if i % 2 == 0 else None
        num_cell = ws.cell(row=row, column=1, value=i)
        num_cell.fill = _STEP_NUM_FILL
        num_cell.font = _STEP_NUM_FONT
        num_cell.alignment = _CENTER
        ws.merge_cells(f"B{row}:D{row}")
        text_cell = ws.cell(row=row, column=2, value=text)
        text_cell.font = _BODY_FONT
        text_cell.alignment = _WRAP
        if alt:
            text_cell.fill = alt
            ws.cell(row=row, column=3).fill = alt
            ws.cell(row=row, column=4).fill = alt
        ws.row_dimensions[row].height = 32
        row += 1
    row += 1

    # --- "Field reference" section, as a real table ---
    ws.merge_cells(f"A{row}:D{row}")
    ws.row_dimensions[row].height = 22
    cell = ws.cell(row=row, column=1, value="FIELD REFERENCE")
    cell.fill = _SECTION_FILL
    cell.font = _SECTION_FONT
    cell.alignment = Alignment(vertical="center", indent=1)
    for col in range(2, 5):
        ws.cell(row=row, column=col).fill = _SECTION_FILL
    row += 1

    table_header_fill = PatternFill(start_color="FFD9D9D9", end_color="FFD9D9D9", fill_type="solid")
    for col, label in ((1, "Sheet"), (2, "Field"), (3, "Type"), (4, "Description")):
        hc = ws.cell(row=row, column=col, value=label)
        hc.fill = table_header_fill
        hc.font = Font(name="Arial", bold=True, size=10, color="FF333333")
        hc.border = _THIN_BORDER
        hc.alignment = Alignment(vertical="center", indent=1)
    row += 1

    field_rows = [("Tables", h, e, n) for h, _k, e, _kind, n in TABLE_COLUMNS if n]
    field_rows += [("Columns", h, e, n) for h, _k, e, _kind, n in COLUMN_COLUMNS if n]
    for sheet_name, spec in ((GLOSSARY_SHEET, GLOSSARY_COLUMNS), (MAPPINGS_SHEET, MAPPING_COLUMNS), (RULES_SHEET, RULE_COLUMNS),
                             (METRICS_SHEET, METRIC_COLUMNS), (FACTS_SHEET, FACT_COLUMNS)):
        field_rows += [(sheet_name, h, e, n) for h, _k, e, _kind, n in spec if n]
    for i, (sheet_name, header, editable, note) in enumerate(field_rows):
        fill = _FIELD_ROW_ALT_FILL if i % 2 == 1 else None
        sc = ws.cell(row=row, column=1, value=sheet_name)
        sc.font = _FIELD_SHEET_FONT
        sc.border = _THIN_BORDER
        sc.alignment = Alignment(vertical="top", indent=1)
        nc = ws.cell(row=row, column=2, value=header)
        nc.font = _FIELD_NAME_FONT
        nc.border = _THIN_BORDER
        nc.alignment = Alignment(vertical="top", wrap_text=True, indent=1)
        bc = ws.cell(row=row, column=3, value="EDITABLE" if editable else "REFERENCE")
        bc.fill = _BADGE_EDIT_FILL if editable else _BADGE_REF_FILL
        bc.font = _BADGE_EDIT_FONT if editable else _BADGE_REF_FONT
        bc.alignment = _CENTER_WRAP
        bc.border = _THIN_BORDER
        dc = ws.cell(row=row, column=4, value=note)
        dc.font = _BODY_FONT
        dc.alignment = _WRAP
        dc.border = _THIN_BORDER
        if fill:
            for c in (sc, nc, bc, dc):
                c.fill = fill
        # Rough row height from note length so long descriptions aren't clipped.
        ws.row_dimensions[row].height = max(18, 14 * (len(note) // 70 + 1))
        row += 1

    ws.freeze_panes = "A1"


def generate_review_template(connection_id: Optional[str], output_path: str, tenant_id: Optional[str] = None) -> Dict[str, int]:
    """
    Build the bulk-review workbook for one connection, OR
    for every ACTIVE connection under one tenant, combined into a
    single workbook. Discovery (`metadata_populate.py`) must already
    have run for whichever connection(s) are in scope -- this only reads
    what's already in `table_metadata`/`column_metadata`/
    `semantic_table_metadata`/`semantic_column_metadata`; it discovers
    nothing itself.

    Two calling shapes:
      - connection_id given (tenant_id optional, asserted if given): the
        original single-connection scope (validation applies
        must exist, must be active, must belong to tenant_id if given).
      - connection_id=None, tenant_id given: NEW -- combines every
        connection under that tenant with `active_flag = TRUE` into one
        workbook. Inactive connections are excluded from the combine
        directly (not left for the caller to filter afterward, same
        posture already established). Raises if the tenant has
        no active connections at all, or none of them have been
        discovered yet.

    single-connection mode validates the connection
    itself before touching table_metadata at all -- must exist, must be
    `active_flag = TRUE`, and, when `tenant_id` is given, must belong to
    that tenant. Raises a clear, named ValueError rather than silently
    proceeding or failing later with a confusing "no tables found."
    """
    if connection_id is not None:
        connection = database.fetch_one(
            "SELECT tenant_id, active_flag FROM connection_metadata WHERE connection_id = :id", {"id": connection_id}
        )
        if connection is None:
            raise ValueError(f"connection_id '{connection_id}' not found in connection_metadata.")
        if not connection["active_flag"]:
            raise ValueError(f"connection_id '{connection_id}' is inactive (active_flag = FALSE) -- reactivate it before generating a review template.")
        if tenant_id is not None and connection["tenant_id"] != tenant_id:
            raise ValueError(f"connection_id '{connection_id}' belongs to tenant '{connection['tenant_id']}', not '{tenant_id}'.")

        tables = _fetch_tables(connection_id=connection_id)
        columns = _fetch_columns(connection_id=connection_id)
        connection_count = 1
        scope_label = connection_id
        if not tables:
            raise ValueError(
                f"No tables found for connection_id '{connection_id}' in table_metadata -- "
                f"has metadata_populate.py been run for this connection yet?"
            )
    else:
        if tenant_id is None:
            raise ValueError("generate_review_template() needs either connection_id or tenant_id.")
        active_connections = database.fetch_all(
            "SELECT connection_id FROM connection_metadata WHERE tenant_id = :tid AND active_flag = TRUE", {"tid": tenant_id}
        )
        if not active_connections:
            raise ValueError(f"tenant_id '{tenant_id}' has no active connections in connection_metadata.")

        tables = _fetch_tables(tenant_id=tenant_id)
        columns = _fetch_columns(tenant_id=tenant_id)
        connection_count = len(active_connections)
        scope_label = tenant_id
        if not tables:
            raise ValueError(
                f"tenant_id '{tenant_id}' has {connection_count} active connection(s), but no tables found in "
                f"table_metadata for any of them -- has metadata_populate.py been run yet?"
            )

    # the LLM-step sheets, same scope as Tables/Columns.
    scope_kw = {"connection_id": connection_id} if connection_id is not None else {"tenant_id": tenant_id}
    llm_sheets = [
        (GLOSSARY_SHEET, GLOSSARY_COLUMNS, _fetch_glossary_terms(**scope_kw)),
        (MAPPINGS_SHEET, MAPPING_COLUMNS, _fetch_glossary_mappings(**scope_kw)),
        (RULES_SHEET, RULE_COLUMNS, _fetch_rules(**scope_kw)),
        (METRICS_SHEET, METRIC_COLUMNS, _fetch_metrics(**scope_kw)),
        (FACTS_SHEET, FACT_COLUMNS, _fetch_analytical_facts(**scope_kw)),
    ]

    wb = Workbook()
    wb.remove(wb.active)  # drop the default blank sheet; _write_instructions/_write_sheet add real ones
    _write_sheet(wb, TABLES_SHEET, TABLE_COLUMNS, tables)
    _write_sheet(wb, COLUMNS_SHEET, COLUMN_COLUMNS, columns)
    llm_counts: Dict[str, Tuple[int, int]] = {}
    for sheet_name, spec, rows in llm_sheets:
        _write_sheet(wb, sheet_name, spec, rows)
        llm_counts[sheet_name] = (len(rows), sum(1 for r in rows if r.get("status") == "pending"))
    clar_tenant = tenant_id or (database.fetch_one("SELECT tenant_id FROM connection_metadata WHERE connection_id = :c",
                                                   {"c": connection_id}) or {}).get("tenant_id")
    clar_rows = _fetch_clarifications(clar_tenant) if clar_tenant else []
    if clar_rows:  # only when something is actually open
        _write_clarification_sheet(wb, clar_rows)
        llm_counts[CLARIFICATIONS_SHEET] = (len(clar_rows), len(clar_rows))
    _write_instructions(wb, scope_label, len(tables), len(columns), connection_count, llm_counts)
    wb.save(output_path)

    logger.info("Wrote review template for '%s' (%d connection(s)) -> %s (%d tables, %d columns, %s)",
                scope_label, connection_count, output_path, len(tables), len(columns), llm_counts)
    return {"tables": len(tables), "columns": len(columns), "connections": connection_count,
            "llm_sheets": {k: {"rows": v[0], "pending": v[1]} for k, v in llm_counts.items()}}



# ---------------------------------------------------------------------------
# glossary clarification questions
# ---------------------------------------------------------------------------
CLARIFICATION_ANSWER_VALUES = ["A", "B", "C", "D", "E", "none", "skip"]
CLARIFICATION_COLUMNS: List[Tuple[str, Optional[str], bool, str, str]] = [
    ("clarification_id", "clarification_id", False, _TEXT, "Row key. Do not edit."),
    ("connection_name", "connection_name", False, _TEXT, "Reference. Where the table lives."),
    ("table_name", "table_name", False, _TEXT, "The table that needs clarification."),
    ("column_name", "column_name", False, _TEXT, "The column that needs clarification. Blank = the whole table."),
    ("table_description", "table_description", False, _TEXT, "Reference. What we currently know about the table."),
    ("column_description", "column_description", False, _TEXT, "Reference. What we currently know about the column."),
    ("proposed_term", "proposed_term", False, _TEXT, "The glossary term the system leans towards, if any (option A)."),
    ("proposed_confidence", "proposed_confidence", False, _TEXT, "Reference. How sure the system was, 0-1 (blank if it asked outright)."),
    ("why_clarification_needed", "reason", False, _TEXT, "Why the system could not decide on its own."),
    ("question", "question", False, _TEXT, "The question for you."),
    ("options", "options_text", False, _TEXT, "The terms you can choose from: letter) term -- definition."),
    ("answer_format", "answer_format", False, _TEXT, "What to put in the answer column."),
    ("answer", None, True, _ENUM, "Your answer: one option letter, 'none' (none fit) or 'skip' (can't tell) -- optionally followed by your reason, e.g. 'A - because ...'. Blank = still open -- the run waits for it."),
    ("note", None, True, _TEXT, "Optional. Anything the next reviewer should know."),
    ("status", "status", False, _TEXT, "Reference. open / applied."),
]


def _fetch_clarifications(tenant_id: str) -> List[Dict[str, Any]]:
    import glossary_clarification as gc
    rows = gc.list_questions(tenant_id, "open")
    for r in rows:
        r["options_text"] = gc.options_text(r["options"])
        if r.get("proposed_confidence") is not None:
            r["proposed_confidence"] = float(r["proposed_confidence"])
    return rows


def _write_clarification_sheet(wb: Workbook, rows: List[Dict[str, Any]]) -> None:
    _write_sheet(wb, CLARIFICATIONS_SHEET, CLARIFICATION_COLUMNS, rows)
    ws = wb[CLARIFICATIONS_SHEET]
    headers = [c[0] for c in CLARIFICATION_COLUMNS]
    if rows:
        letter = get_column_letter(headers.index("answer") + 1)
        dv = DataValidation(type="list", formula1='"{}"'.format(",".join(CLARIFICATION_ANSWER_VALUES)), allow_blank=True)
        dv.error = "Choose an option letter shown in 'options', or none / skip"
        dv.errorTitle = "Invalid answer"
        ws.add_data_validation(dv)
        dv.add(f"{letter}2:{letter}{len(rows) + 1}")
    wrap = Alignment(wrap_text=True, vertical="top")
    for name, width in (("question", 50), ("options", 60), ("why_clarification_needed", 45),
                        ("column_description", 40), ("table_description", 40), ("answer_format", 34)):
        col = headers.index(name) + 1
        ws.column_dimensions[get_column_letter(col)].width = width
        for r in range(2, len(rows) + 2):
            ws.cell(row=r, column=col).alignment = wrap


def generate_clarification_template(output_path: str, tenant_id: str) -> Dict[str, int]:
    """A workbook with ONLY the open clarification questions (plus a short
    instruction sheet) -- what the implementation run hands to the user when
    it pauses for clarification."""
    rows = _fetch_clarifications(tenant_id)
    wb = Workbook()
    ws = wb.active
    ws.title = INSTRUCTIONS_SHEET
    lines = [
        "Glossary clarification -- the implementation is paused until these are answered.",
        "",
        f"The system linked your tables and columns to pre-built glossary terms, but for {len(rows)} of them the "
        "available names and descriptions were not enough to choose confidently. Instead of guessing, it asks you.",
        "",
        f"1. Open the '{CLARIFICATIONS_SHEET}' sheet.",
        "2. For each row read the question, why it is needed, and the options.",
        "3. In 'answer' put ONE option letter (A, B, ...), or 'none' if none of the terms fit, or 'skip' if you can't tell.",
        "4. Optionally add a note. Save the file and return it (upload it on the Run Implementation page, or save it in",
        "   place and re-run run_implementation.ps1). The run then applies your answers and continues.",
        "",
        "A letter links that term and counts as approved -- nothing else to review. 'none' leaves the column unlinked and",
        "those terms are not offered for it again. A blank answer leaves the question open: the run waits for it.",
    ]
    for i, line in enumerate(lines, 1):
        ws.cell(row=i, column=1, value=line).font = _HEADER_FONT if i == 1 else _BODY_FONT
    ws.cell(row=1, column=1).fill = _HEADER_FILL
    ws.column_dimensions["A"].width = 120
    _write_clarification_sheet(wb, rows)
    wb.save(output_path)
    logger.info("Wrote clarification template for '%s' -> %s (%d question(s))", tenant_id, output_path, len(rows))
    return {"questions": len(rows)}


def apply_clarification_sheet(ws, tenant_id: str, actor: Optional[str]) -> Dict[str, Any]:
    """Apply every row with an answer; a blank answer stays open. One bad row
    never stops the others."""
    import glossary_clarification as gc
    idx, rows = _sheet_rows(ws)
    out: Dict[str, Any] = {"applied": 0, "unanswered": 0, "failed": [], "results": []}
    for row in rows:
        qid = row[idx["clarification_id"]] if "clarification_id" in idx else None
        if not qid:
            continue
        answer = _normalize(row[idx["answer"]]) if "answer" in idx else None
        if answer in (None, ""):
            out["unanswered"] += 1
            continue
        note = _normalize(row[idx["note"]]) if "note" in idx else None
        try:
            out["results"].append(gc.apply_answer(str(qid), tenant_id, answer, actor=actor, note=note))
            out["applied"] += 1
        except ValueError as exc:
            if "already applied" in str(exc):
                continue  # re-uploading a file that was already processed is harmless
            out["failed"].append(f"{qid}: {exc}")
    return out


def apply_clarification_template(file_path: str, tenant_id: str, actor: Optional[str] = None) -> Dict[str, Any]:
    wb = load_workbook(file_path, data_only=True)
    if CLARIFICATIONS_SHEET not in wb.sheetnames:
        raise ValueError(f"'{file_path}' has no '{CLARIFICATIONS_SHEET}' sheet -- not a clarification template")
    return apply_clarification_sheet(wb[CLARIFICATIONS_SHEET], tenant_id, actor)


# ---------------------------------------------------------------------------
# Upload / apply
# ---------------------------------------------------------------------------
def _normalize(value: Any) -> Any:
    """Treat None/''/whitespace-only as equivalent, and coerce bool-like text for comparison."""
    if value is None:
        return None
    if isinstance(value, str):
        stripped = value.strip()
        return stripped if stripped else None
    return value


def _sheet_rows(ws) -> Tuple[Dict[str, int], List[Tuple]]:
    headers = [c.value for c in next(ws.iter_rows(min_row=1, max_row=1))]
    idx = {h: i for i, h in enumerate(headers) if h is not None}
    rows = list(ws.iter_rows(min_row=2, values_only=True))
    return idx, rows


def _truthy(value: Any) -> bool:
    """A TRUE typed in Excel arrives as a real bool; a TRUE pasted as text
    arrives as a string -- accept both, reject everything else."""
    if isinstance(value, bool):
        return value
    return isinstance(value, str) and value.strip().upper() in ("TRUE", "YES", "1")


def _refuse_unknown_classification(updates: Dict[str, Any], label: str, summary: Dict[str, Any]) -> None:
    """a pasted class that is not one of the four levels is NOT applied (the Excel dropdown can be
    bypassed); the rest of the row still applies and the person is told under "Needs your attention"."""
    v = updates.get("classification")
    if v is not None and str(v).strip() and str(v).strip() not in security.CLASSIFICATION_LEVELS:
        updates.pop("classification")
        summary["warnings"].append(f"{label}: classification '{v}' not applied -- use Public, Internal, "
                                   "Confidential or Restricted")


def _maybe_accept_ai_description(row, idx, existing_sem: Dict[str, Any], sem_updates: Dict[str, Any],
                                 summary: Dict[str, Any], label: str) -> None:
    """(Descriptions step): use_ai_description=TRUE sets
    business_description to the generator's ai_business_description, via the
    SAME update_semantic_* call as the row's other edits (so it reviews/
    freezes the row exactly like a typed edit).

    "Did the reviewer type their own description?" is decided against the
    hidden _business_description_exported snapshot -- what this cell held
    when the file was generated -- NOT against the current database. Found
    on the first idempotency test: comparing to the database made a typed
    description look "unchanged" on RE-upload (the first upload had already
    saved it), so the flag then overwrote the reviewer's own words with the
    AI text. With the snapshot: typed (cell differs from export) -> typed
    text wins, flag ignored and reported; untouched or cleared cell -> AI
    text accepted, and the stale exported cell is NOT also applied. A
    workbook without the snapshot column (earlier) falls back to comparing
    against the database.
    """
    if "use_ai_description" not in idx or not _truthy(row[idx["use_ai_description"]]):
        return
    ai_text = _normalize(existing_sem.get("ai_business_description"))
    cell = _normalize(row[idx["business_description"]]) if "business_description" in idx else None
    if "_business_description_exported" in idx:
        exported = _normalize(row[idx["_business_description_exported"]])
    else:
        exported = _normalize(existing_sem.get("business_description"))
    typed = cell is not None and cell != exported
    if typed:
        if cell != ai_text:
            summary["warnings"].append(f"{label}: use_ai_description ignored -- you also typed your own business_description, which wins")
        return
    sem_updates.pop("business_description", None)  # the cell is just the stale exported value, not an instruction
    if ai_text is None:
        summary["warnings"].append(f"{label}: use_ai_description ignored -- there is no ai_description to accept")
    elif ai_text != _normalize(existing_sem.get("business_description")):
        sem_updates["business_description"] = ai_text
        summary["ai_descriptions_accepted"] += 1


def _apply_tables_sheet(ws, actor: Optional[str], summary: Dict[str, Any], expected_tenant_id: Optional[str] = None) -> None:
    idx, rows = _sheet_rows(ws)
    for row in rows:
        table_id = row[idx["table_id"]] if "table_id" in idx else None
        if not table_id:
            continue
        existing = database.fetch_one("SELECT * FROM table_metadata WHERE table_id = :id", {"id": table_id})
        if existing is None:
            summary["tables_skipped"].append(table_id)
            logger.warning("Tables sheet: table_id '%s' not found in table_metadata -- row skipped", table_id)
            continue
        # the real tenant-ownership check -- expected_
        # tenant_id was accepted as a parameter and documented as enforcing
        # this, but the body was a literal no-op (`pass`) until
        # now. A row belonging to a different tenant is treated exactly
        # like a row that doesn't exist -- skipped and warned, not a fatal
        # error for the rest of the file, same posture as an unmatched row.
        if expected_tenant_id is not None and existing.get("tenant_id") != expected_tenant_id:
            summary["tables_skipped"].append(table_id)
            logger.warning(
                "Tables sheet: table_id '%s' belongs to tenant '%s', not the expected '%s' -- row skipped",
                table_id, existing.get("tenant_id"), expected_tenant_id,
            )
            continue
        existing_sem = semantic.get_semantic_table(table_id) or {}

        tm_updates: Dict[str, Any] = {}
        sem_updates: Dict[str, Any] = {}
        for header, db_key, editable, _kind, _note in TABLE_COLUMNS:
            if not editable or header not in idx:
                continue
            new_val = row[idx[header]]
            if new_val is None:
                continue
            if db_key in _TABLE_META_KEYS:
                if _normalize(existing.get(db_key)) != _normalize(new_val):
                    tm_updates[db_key] = new_val
            elif db_key in _SEMANTIC_TABLE_KEYS:
                if _normalize(existing_sem.get(db_key)) != _normalize(new_val):
                    sem_updates[db_key] = new_val

        _maybe_accept_ai_description(row, idx, existing_sem, sem_updates, summary, table_id)
        if tm_updates:
            metadata.update_table_metadata_fields(table_id, updated_by=actor, **tm_updates)
        if sem_updates:
            semantic.update_semantic_table(table_id, reviewed_by=actor, **sem_updates)

        if tm_updates or sem_updates:
            summary["tables_updated"] += 1
        else:
            summary["tables_unchanged"] += 1


def _apply_columns_sheet(ws, actor: Optional[str], summary: Dict[str, Any], expected_tenant_id: Optional[str] = None) -> None:
    idx, rows = _sheet_rows(ws)
    for row in rows:
        table_id = row[idx["table_id"]] if "table_id" in idx else None
        column_name = row[idx["column_name"]] if "column_name" in idx else None
        if not table_id or not column_name:
            continue
        existing = database.fetch_one(
            "SELECT t.tenant_id FROM column_metadata c JOIN table_metadata t ON t.table_id = c.table_id "
            "WHERE c.table_id = :tid AND c.column_name = :col",
            {"tid": table_id, "col": column_name},
        )
        if existing is None:
            summary["columns_skipped"].append(f"{table_id}.{column_name}")
            logger.warning(
                "Columns sheet: '%s'.'%s' not found in column_metadata -- row skipped", table_id, column_name
            )
            continue
        # same real tenant-ownership check as the
        # Tables sheet above -- table_metadata is joined in specifically
        # to get tenant_id, since column_metadata itself carries no
        # tenant_id of its own.
        if expected_tenant_id is not None and existing.get("tenant_id") != expected_tenant_id:
            summary["columns_skipped"].append(f"{table_id}.{column_name}")
            logger.warning(
                "Columns sheet: '%s'.'%s' belongs to tenant '%s', not the expected '%s' -- row skipped",
                table_id, column_name, existing.get("tenant_id"), expected_tenant_id,
            )
            continue

        existing_sem = database.fetch_one(
            "SELECT * FROM semantic_column_metadata WHERE table_id = :tid AND column_name = :col",
            {"tid": table_id, "col": column_name},
        ) or {}

        sem_updates: Dict[str, Any] = {}
        approvals_requested: Dict[str, bool] = {}
        for header, db_key, editable, _kind, _note in COLUMN_COLUMNS:
            if not editable or header not in idx:
                continue
            new_val = row[idx[header]]
            if new_val is None:
                continue
            if db_key in _SEMANTIC_COLUMN_KEYS:
                if _normalize(existing_sem.get(db_key)) != _normalize(new_val):
                    sem_updates[db_key] = new_val
            elif db_key in _AI_APPROVAL_KEYS:
                if bool(existing_sem.get(db_key)) != bool(new_val):
                    approvals_requested[db_key] = bool(new_val)

        _refuse_unknown_classification(sem_updates, f"{table_id}.{column_name}", summary)
        _maybe_accept_ai_description(row, idx, existing_sem, sem_updates, summary, f"{table_id}.{column_name}")
        row_changed = bool(sem_updates)
        if sem_updates:
            semantic.update_semantic_column(table_id, column_name, reviewed_by=actor, **sem_updates)
            existing_sem["is_reviewed"] = True

        if approvals_requested:
            granting = any(v for v in approvals_requested.values())
            if granting and not existing_sem.get("is_reviewed"):
                # Approving AI use with no other edit on the row -- confirm the row's
                # current auto-suggested values "as is", same semantics as the UI's
                # own "looks right, approve" action (semantic.mark_reviewed).
                semantic.mark_reviewed(table_id, column_name, reviewed_by=actor)
                row_changed = True
            try:
                governance.set_ai_approval(
                    table_id, column_name,
                    analytics=approvals_requested.get("ai_approved_analytics"),
                    nl2sql=approvals_requested.get("ai_approved_nl2sql"),
                    rag=approvals_requested.get("ai_approved_rag"),
                    description_generation=approvals_requested.get("ai_approved_description_generation"),
                    approved_by=actor,
                )
                summary["approvals_applied"] += len(approvals_requested)
                row_changed = True
            except governance.NotReviewedError as exc:
                summary["approvals_failed"].append(f"{table_id}.{column_name}: {exc}")
                logger.warning("Columns sheet: AI approval skipped for '%s'.'%s' -- %s",
                                table_id, column_name, exc)

        if row_changed:
            summary["columns_updated"] += 1
        else:
            summary["columns_unchanged"] += 1


# ---------------------------------------------------------------------------
# LLM-step sheets -- apply
# ---------------------------------------------------------------------------
def _new_llm_summary() -> Dict[str, Any]:
    return {"approved": 0, "rejected": 0, "updated": 0, "unchanged": 0, "skipped": [], "failed": [], "warnings": []}


def _apply_review_sheet(ws, spec, key_header: str, cfg: Dict[str, Any], actor: Optional[str],
                        out: Dict[str, Any], expected_tenant_id: Optional[str]) -> None:
    """
    One engine for all four LLM-step sheets. Per row:
      1. Resolve the row key to a real object (cfg["load"]) -- unknown key or
         a different tenant's object is skipped and warned, never applied
         (posture, unchanged).
      2. Normalize `decision` (approve / reject / blank); anything else fails
         the row.
      3. Work out which editable fields actually changed from the database's
         CURRENT value (not the exported snapshot) -- re-uploading an
         untouched file is a no-op.
      4. Guard rails, each reported in `warnings` rather than silently
         dropped: edits on a PENDING row with no decision are skipped (a
         metric edited without a decision would otherwise be left reviewed-
         but-not-eligible -- metrics.update_metric() marks reviewed on any
         edit); edits alongside `reject`, or on an already-rejected row
         with no decision, are ignored.
      5. Edits are applied BEFORE the decision, and a failed edit (invalid
         rule conditions, a metric name clash) fails the whole row -- an
         approve must never go through with the OLD values by accident.
      6. The decision runs only if it changes the status, via the REAL
         confirm/reject functions (same audit trail as the UI).
    """
    idx, rows = _sheet_rows(ws)
    if key_header not in idx:
        out["failed"].append(f"sheet has no '{key_header}' column -- not applied")
        return
    editable = [(h, k) for h, k, e, _kind, _n in spec if e and k is not None]
    approved_before, rejected_before, sheet_tenant = out["approved"], out["rejected"], expected_tenant_id
    for row in rows:
        key = row[idx[key_header]]
        if not key:
            continue
        obj = cfg["load"](key)
        if obj is None or (expected_tenant_id is not None and obj["tenant_id"] != expected_tenant_id):
            out["skipped"].append(key)
            logger.warning("%s: '%s' not found for this tenant -- row skipped", ws.title, key)
            continue

        raw = _normalize(row[idx["decision"]]) if "decision" in idx else None
        decision = str(raw).strip().lower() if raw is not None else None
        if decision is not None and decision not in DECISION_VALUES:
            out["failed"].append(f"{key}: decision '{raw}' is not one of {DECISION_VALUES}")
            continue

        edits: Dict[str, Any] = {}
        for header, db_key in editable:
            if header not in idx:
                continue
            new_val = _normalize(row[idx[header]])
            if new_val is None:
                continue
            compare = cfg.get("compare", {}).get(db_key)
            changed = compare(obj.get(db_key), new_val) if compare else _normalize(obj.get(db_key)) != new_val
            if changed:
                edits[db_key] = new_val

        status = obj["status"]
        if edits and decision == "reject":
            out["warnings"].append(f"{key}: edits ignored -- row is being rejected")
            edits = {}
        elif edits and status == "rejected" and decision is None:
            out["warnings"].append(f"{key}: edits ignored on a rejected row -- set decision to approve to apply them")
            edits = {}
        elif edits and status == "pending" and decision is None:
            out["warnings"].append(f"{key}: edits not applied -- a pending row needs a decision (approve/reject) alongside edits")
            edits = {}

        try:
            if edits:
                cfg["edit"](key, obj, edits)
            did = False
            if decision == "approve" and status != "approved":
                warn = cfg["approve"](key, obj)
                if warn:
                    out["warnings"].append(f"{key}: {warn}")
                out["approved"] += 1
                did = True
            elif decision == "reject" and status != "rejected":
                cfg["reject"](key, obj)
                out["rejected"] += 1
                did = True
                # every rejection is journalled with its reason
                import engagement
                why = _normalize(row[idx["decision_reason"]]) if "decision_reason" in idx else None
                engagement.review_event(obj["tenant_id"], ws.title, "reject", _item_label(key, {**{h: row[i] for h, i in idx.items()}, **{k: v for k, v in obj.items() if v is not None}}),
                                        str(why) if why is not None else None, actor=actor, key=str(key))
            sheet_tenant = sheet_tenant or obj.get("tenant_id")
        except Exception as exc:  # validation errors, unique-name clashes, etc. -- this row only
            out["failed"].append(f"{key}: {exc}")
            logger.warning("%s: row '%s' failed -- %s", ws.title, key, exc)
            continue
        if edits:
            out["updated"] += 1
        elif not did:
            out["unchanged"] += 1
    if sheet_tenant:
        import engagement  # one summary entry per reviewed sheet
        engagement.review_summary_event(sheet_tenant, ws.title, out["approved"] - approved_before,
                                        out["rejected"] - rejected_before, actor=actor)


def _item_label(key: Any, obj: Dict[str, Any]) -> str:
    """A readable name for a reviewed row (from the object and the sheet row): its term / rule / metric / fact, plus
    table and column if known."""
    name = next((obj.get(k) for k in ("term", "rule_name", "metric_name", "fact_name", "name") if obj.get(k)), None)
    if not name and obj.get("fact_text"):
        name = str(obj["fact_text"])[:80]
    where = ".".join(str(obj[k]) for k in ("table_name", "column_name") if obj.get(k))
    label = f"'{name}'" if name else str(key)
    return f"{label} on {where}" if where else label


def _llm_sheet_configs(actor: Optional[str]) -> Dict[str, Tuple[List, str, Dict[str, Any]]]:
    """Sheet name -> (column spec, key header, engine config). Every write
    goes through an EXISTING domain function (or two new glossary
    helpers) -- this module still never writes these tables with its own SQL."""

    def load_term(gid):
        return database.fetch_one(
            "SELECT glossary_id, tenant_id, definition, synonyms, business_domain, active_flag, "
            "CASE WHEN NOT is_reviewed THEN 'pending' WHEN active_flag THEN 'approved' ELSE 'rejected' END AS status "
            "FROM business_glossary WHERE glossary_id = :id", {"id": gid})

    def reject_term(gid, obj):
        semantic.reject_glossary_term(gid, actor=actor)
        if obj["active_flag"]:  # reject_glossary_term() alone leaves an APPROVED term active
            semantic.set_glossary_term_active(gid, obj["tenant_id"], False, actor=actor)

    def load_rule(rid):
        row = database.fetch_one(
            "SELECT r.rule_id, r.tenant_id, r.rule_name, r.description, r.conditions, r.is_active, "
            "g.active_flag AS term_active, g.is_reviewed AS term_reviewed, g.term, "
            "CASE WHEN NOT r.is_reviewed THEN 'pending' WHEN r.is_active THEN 'approved' ELSE 'rejected' END AS status "
            "FROM business_rule_metadata r JOIN business_glossary g ON g.glossary_id = r.glossary_id WHERE r.rule_id = :id",
            {"id": rid})
        if row:
            row["conditions_json"] = json.loads(row["conditions"]) if row["conditions"] else []
        return row

    def compare_conditions(current, new_text):
        try:
            return json.loads(new_text) != current
        except (TypeError, ValueError):
            return True  # unparseable -> treated as an edit, then fails validation in edit_rule() with a clear message

    def edit_rule(rid, obj, edits):
        conditions = None
        if "conditions_json" in edits:
            try:
                conditions = json.loads(edits["conditions_json"])
            except ValueError as exc:
                raise ValueError(f"conditions_json is not valid JSON ({exc})")
            if not isinstance(conditions, list):
                raise ValueError("conditions_json must be a JSON list of condition objects")
        business_rules.update_business_rule(rid, rule_name=edits.get("rule_name"), description=edits.get("description"),
                                            conditions=conditions, actor=actor)

    def approve_rule(rid, obj):
        business_rules.confirm_business_rule(rid, actor=actor)
        if not (obj["term_active"] and obj["term_reviewed"]):
            return f"approved, but its glossary term '{obj['term']}' is not approved -- review it on the Glossary Terms sheet"
        return None

    def reject_rule(rid, obj):
        business_rules.reject_business_rule(rid, actor=actor)
        if obj["is_active"]:  # reject_business_rule() alone leaves an APPROVED rule active
            business_rules.deactivate_business_rule(rid, actor=actor)

    def load_metric(mid):
        return database.fetch_one(
            "SELECT metric_id, tenant_id, metric_name, business_description, business_definition, sql_expression, "
            "aggregation_method, unit_of_measure, business_domain, synonyms, active_flag, "
            "CASE WHEN NOT is_reviewed THEN 'pending' WHEN NOT active_flag THEN 'rejected' "
            "WHEN ai_eligible THEN 'approved' ELSE 'not_ai_eligible' END AS status "
            "FROM metric_metadata WHERE metric_id = :id", {"id": mid})

    def edit_metric(mid, obj, edits):
        # Checked up front so a clash reads as a plain sentence in the upload
        # result instead of a raw UniqueViolation traceback (found on the
        # first live test run). The database's own UNIQUE constraint
        # still backs this up if two uploads ever race.
        if "metric_name" in edits and database.fetch_one(
                "SELECT 1 FROM metric_metadata WHERE tenant_id = :t AND metric_name = :n AND metric_id <> :id",
                {"t": obj["tenant_id"], "n": edits["metric_name"], "id": mid}):
            raise ValueError(f"metric name '{edits['metric_name']}' is already used by another metric in this workspace")
        if "aggregation_method" in edits and str(edits["aggregation_method"]).upper() not in AGGREGATION_METHOD_VALUES:
            raise ValueError(f"aggregation_method must be one of {AGGREGATION_METHOD_VALUES}")
        metrics.update_metric(mid, obj["tenant_id"], **edits)

    def approve_metric(mid, obj):
        if not obj["active_flag"]:  # reversing a rejection -- confirm_metric() doesn't reactivate
            metrics.set_metric_active(mid, obj["tenant_id"], True)
        metrics.confirm_metric(mid, obj["tenant_id"], reviewed_by=actor)
        return None

    def load_fact(fid):
        return database.fetch_one(
            "SELECT fact_id, tenant_id, "
            "CASE WHEN NOT is_reviewed THEN 'pending' WHEN active_flag THEN 'approved' ELSE 'rejected' END AS status "
            "FROM intelligence_fact WHERE fact_id = :id AND fact_type = 'analytical'", {"id": fid})

    def _no_edits(*_a):
        raise ValueError("this sheet has no editable fields")

    def load_mapping(mid):
        row = semantic.get_glossary_mapping(mid)
        if row is None:
            return None
        row["status"] = {"confirmed": "approved"}.get(row["status"], row["status"])  # engine's vocabulary
        return row

    def approve_mapping(mid, obj):
        semantic.confirm_glossary_mapping(mid, obj["tenant_id"], actor=actor)
        if not (obj["term_reviewed"] and obj["term_active"]):
            return (f"link confirmed, but its glossary term '{obj['term']}' is not approved -- it won't be used "
                    f"until the term is approved on the Glossary Terms sheet")
        return None

    return {
        GLOSSARY_SHEET: (GLOSSARY_COLUMNS, "glossary_id", {
            "load": load_term,
            "edit": lambda gid, obj, e: semantic.update_glossary_term(gid, obj["tenant_id"], actor=actor, **e),
            "approve": lambda gid, obj: semantic.confirm_glossary_term(gid, actor=actor),
            "reject": reject_term,
        }),
        MAPPINGS_SHEET: (MAPPING_COLUMNS, "mapping_id", {  # after terms, before rules
            "load": load_mapping, "edit": _no_edits, "approve": approve_mapping,
            "reject": lambda mid, obj: semantic.reject_glossary_mapping(mid, obj["tenant_id"], actor=actor),
        }),
        RULES_SHEET: (RULE_COLUMNS, "rule_id", {
            "load": load_rule, "edit": edit_rule, "approve": approve_rule, "reject": reject_rule,
            "compare": {"conditions_json": compare_conditions},
        }),
        METRICS_SHEET: (METRIC_COLUMNS, "metric_id", {
            "load": load_metric, "edit": edit_metric, "approve": approve_metric,
            "reject": lambda mid, obj: metrics.reject_metric(mid, obj["tenant_id"], reviewed_by=actor),
        }),
        FACTS_SHEET: (FACT_COLUMNS, "fact_id", {
            "load": load_fact, "edit": _no_edits,
            "approve": lambda fid, obj: (facts_layer.confirm_analytical_fact(fid, obj["tenant_id"], actor), None)[1],
            "reject": lambda fid, obj: facts_layer.reject_analytical_fact(fid, obj["tenant_id"], actor),
        }),
    }


def _workbook_tenant(wb) -> Optional[str]:
    """The tenant a full review workbook belongs to, read from its first table row."""
    if TABLES_SHEET not in wb.sheetnames:
        return None
    idx, rows = _sheet_rows(wb[TABLES_SHEET])
    if "table_id" not in idx or not rows:
        return None
    row = database.fetch_one("SELECT tenant_id FROM table_metadata WHERE table_id = :id", {"id": rows[0][idx["table_id"]]})
    return row["tenant_id"] if row else None


def apply_review_template(file_path: str, actor: Optional[str] = None,
                           expected_tenant_id: Optional[str] = None) -> Dict[str, Any]:
    """
    Read a workbook produced by generate_review_template() (possibly
    hand-edited in between) and write every real change back to the
    database, using the exact same review/freeze functions the UI uses.

    Pass `expected_tenant_id` when the caller knows which tenant is
    uploading -- every table_id/column row touched is checked to belong
    to that tenant before anything is written; a mismatch is treated the
    same as a row that doesn't exist (skipped, warned), not a fatal
    error for the rest of the file.

    this docstring's promise is now actually kept
    `expected_tenant_id` used to be accepted here and silently discarded
    (a no-op `pass` where the real check should have been), so passing
    it gave a false sense of tenant isolation. Fixed by threading it
    through to _apply_tables_sheet()/_apply_columns_sheet(), which now do
    the real per-row check.
    """
    wb = load_workbook(file_path, data_only=True)
    for required in (TABLES_SHEET, COLUMNS_SHEET):
        if required not in wb.sheetnames:
            raise ValueError(f"'{file_path}' is missing the required '{required}' sheet -- not a valid review template")

    summary: Dict[str, Any] = {
        "tables_updated": 0, "tables_unchanged": 0, "tables_skipped": [],
        "columns_updated": 0, "columns_unchanged": 0, "columns_skipped": [],
        "approvals_applied": 0, "approvals_failed": [],
    }

    summary["ai_descriptions_accepted"] = 0
    summary["warnings"] = []
    _apply_tables_sheet(wb[TABLES_SHEET], actor, summary, expected_tenant_id)
    _apply_columns_sheet(wb[COLUMNS_SHEET], actor, summary, expected_tenant_id)

    # LLM-step sheets -- optional, so a earlier workbook
    # (Tables/Columns only) still applies exactly as before. Applied in
    # dependency order: glossary terms before the rules that reference them.
    summary["llm_sheets"] = {}
    for sheet_name, (spec, key_header, cfg) in _llm_sheet_configs(actor).items():
        if sheet_name not in wb.sheetnames:
            continue
        out = _new_llm_summary()
        _apply_review_sheet(wb[sheet_name], spec, key_header, cfg, actor, out, expected_tenant_id)
        summary["llm_sheets"][sheet_name] = out
        logger.info("Applied %s: %s", sheet_name, {k: (v if isinstance(v, int) else len(v)) for k, v in out.items()})

    if CLARIFICATIONS_SHEET in wb.sheetnames:
        clar_tenant = expected_tenant_id or _workbook_tenant(wb)
        if clar_tenant:
            summary["clarifications"] = apply_clarification_sheet(wb[CLARIFICATIONS_SHEET], clar_tenant, actor)
        else:
            summary["warnings"].append("Glossary Clarifications sheet skipped: could not tell which workspace it belongs to")

    logger.info(
        "Applied review template '%s': tables updated=%d unchanged=%d skipped=%d; "
        "columns updated=%d unchanged=%d skipped=%d; approvals applied=%d failed=%d",
        file_path, summary["tables_updated"], summary["tables_unchanged"], len(summary["tables_skipped"]),
        summary["columns_updated"], summary["columns_unchanged"], len(summary["columns_skipped"]),
        summary["approvals_applied"], len(summary["approvals_failed"]),
    )
    return summary


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def _parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Bulk Excel review template: generate or apply.")
    sub = parser.add_subparsers(dest="command", required=True)

    gen = sub.add_parser("generate", help="Generate a review template for a connection.")
    gen.add_argument("--connection-id", default=None, help="Omit to combine every ACTIVE connection under --tenant-id instead.")
    gen.add_argument("--output", required=True, help="Path to write the .xlsx file.")
    gen.add_argument("--tenant-id", required=True, help="Required. Asserted against --connection-id if given; the scope itself if --connection-id is omitted.")

    apply_p = sub.add_parser("apply", help="Apply an edited review template back to the database.")
    apply_p.add_argument("--file", required=True, help="Path to the edited .xlsx file.")
    apply_p.add_argument("--actor", default=None, help="Identity string recorded as reviewed_by/updated_by.")
    apply_p.add_argument("--tenant-id", default=None, help="Expected tenant_id, for defensive checking.")

    gc_gen = sub.add_parser("generate-clarifications", help="Workbook of open glossary clarification questions (#234).")
    gc_gen.add_argument("--tenant-id", required=True)
    gc_gen.add_argument("--output", required=True)
    gc_apply = sub.add_parser("apply-clarifications", help="Apply answered clarification questions (#234).")
    gc_apply.add_argument("--tenant-id", required=True)
    gc_apply.add_argument("--file", required=True)
    gc_apply.add_argument("--actor", default=None)

    parser.add_argument("--log-level", default="INFO")
    return parser.parse_args(argv)


def main(argv=None) -> int:
    args = _parse_args(argv)
    logging.basicConfig(level=args.log_level, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if args.command == "generate":
        result = generate_review_template(args.connection_id, args.output, tenant_id=args.tenant_id)
        print(f"Wrote {args.output}: {result['tables']} tables, {result['columns']} columns across {result['connections']} connection(s)")
        for sheet, c in result["llm_sheets"].items():
            print(f"  {sheet}: {c['rows']} row(s), {c['pending']} pending review")
    elif args.command == "apply":
        result = apply_review_template(args.file, actor=args.actor, expected_tenant_id=args.tenant_id)
        print(result)
    elif args.command == "generate-clarifications":
        r = generate_clarification_template(args.output, args.tenant_id)
        print(f"Wrote {args.output}: {r['questions']} open clarification question(s)")
    elif args.command == "apply-clarifications":
        r = apply_clarification_template(args.file, args.tenant_id, actor=args.actor)
        for line in r["results"]:
            print(f"  {line}")
        for f in r["failed"]:
            print(f"  NOT applied: {f}")
        print(f"Applied {r['applied']} answer(s); {r['unanswered']} left blank; {len(r['failed'])} could not be applied.")
        return 3 if r["failed"] else 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
