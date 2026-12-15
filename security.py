"""
security.py
=============

Governance ENFORCEMENT, as distinct from governance DETECTION (semantic.py).
`semantic.py` answers "is this column sensitive, and what kind?" -- this
module answers "given that, who is actually allowed to see it, and what do
we show everyone else?" It's the first code in this project to ever read or
write `data_access_policy`, which existed in the schema from day one but had
zero enforcement behind it until now.

Design: secure by default, policy-driven allowlisting
--------------------------------------------------------
There is no hardcoded superuser/admin bypass anywhere in this module. Every
role -- including one you might call "admin" -- sees only what an explicit
`data_access_policy` row grants it, or the default ceiling
(`DEFAULT_MAX_CLASSIFICATION`) if no policy exists for that role on that
table. This is deliberate: a hardcoded bypass is a governance hole that's
invisible in the data (you'd never see it by querying `data_access_policy`),
whereas a policy row granting "admin" full access is visible, auditable,
and consistent with how every other role is granted access.

Two kinds of policy, matching `data_access_policy.policy_type`:
  - "table"  -- grants a role visibility up to a given classification tier
               for EVERY column on a table. policy_expression:
               {"role": "analyst", "max_classification": "Confidential"}
  - "column" -- grants a role visibility into SPECIFIC columns regardless
               of their classification tier. policy_expression:
               {"role": "compliance", "allowed_columns": ["email", "ssn"]}

CLASSIFICATION vs SENSITIVITY CATEGORY (Phase 1, see
this module enforces ONLY `classification`
`sensitivity_category` (PII/Financial/Health/Credential/Employee/
Commercial) is informational, describing WHAT KIND of sensitive data a
column holds, independent of who can see it. A column can be
Classification=Restricted with Sensitivity=Financial (employee.salary) or
Classification=Confidential with Sensitivity=PII (customer.email) -- two
genuinely different facts. `sensitivity_category` is used here only to
make a mask message more specific (e.g. "[REDACTED: FINANCIAL]" instead of
a generic "[REDACTED: RESTRICTED]") -- it never affects an access
decision. If category-driven access rules are wanted later (e.g. "always
mask Financial regardless of classification"), that's a deliberate future
extension, not something silently implied by this module today.

Classification ranking:
  Public(0) < Internal(1) < Confidential(2) < Restricted(3)

The legacy `sensitivity_class` field (Public/Internal/Confidential/PII,
where PII was simply the highest access tier) is NO LONGER READ by any
function in this module -- it's kept in the schema for a migration window
only. See `migrate_classification.py` for how existing sensitivity_class/
pii_category/policy data was carried forward into the new fields, and
for why a column's own PII tag maps to classification=
Confidential during migration while an existing POLICY's 'PII' ceiling
maps to classification=Restricted -- these are deliberately different
mappings, not an inconsistency.

A column is visible to a role if EITHER:
  - it's explicitly named in a "column" policy for that role on that table, OR
  - its classification tier is <= the role's "table" policy ceiling for
    that table (or <= DEFAULT_MAX_CLASSIFICATION if no such policy exists)

Columns that fail both checks are masked, never simply omitted -- the
caller (a UI, an API, a future SQL agent) always sees every column exists,
just not its real value, which is important for not leaking schema
structure while still being transparent that masking occurred.
"""

from __future__ import annotations

import json
import logging
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence

import audit
import database
import editions

logger = logging.getLogger("byod.security")

_CLASSIFICATION_RANK = {"Public": 0, "Internal": 1, "Confidential": 2, "Restricted": 3}
# the ONE list of levels (review_template, doc_evidence read it), and an unknown value FAILS
# CLOSED -- treated as Restricted. Before, _CLASSIFICATION_RANK.get(level, 0) ranked it Public (visible to every
# role). A column with NO class stays Internal, as before.
CLASSIFICATION_LEVELS = tuple(_CLASSIFICATION_RANK)


def effective_level(value: Optional[str]) -> str:
    """The level masking enforces for a column's stored class: the four as they are; none -> Internal; any other
    value -> Restricted (fail closed)."""
    v = str(value or "").strip()
    if not v:
        return "Internal"
    return v if v in _CLASSIFICATION_RANK else "Restricted"

# Ceiling applied when NO policy exists for a role on a table at all.
# "Internal" means Public/Internal columns are visible by default, and
# Confidential/Restricted require an explicit policy grant -- secure by
# default, but not so locked down that an unconfigured system shows nothing.
DEFAULT_MAX_CLASSIFICATION = "Internal"

_MASK_TEXT_BY_CLASSIFICATION = {
    "Confidential": "[REDACTED: CONFIDENTIAL]",
    "Restricted": "[REDACTED: RESTRICTED]",
}


# ---------------------------------------------------------------------------
# Policy CRUD
# ---------------------------------------------------------------------------
def create_access_policy(
    tenant_id: str,
    table_id: str,
    role: str,
    policy_type: str,
    max_classification: Optional[str] = None,
    allowed_columns: Optional[Sequence[str]] = None,
    created_by: Optional[str] = None,
) -> str:
    """
    Create (or replace, if one already exists for this exact role+table+type)
    an access policy row.

    policy_type="table"  requires max_classification (one of Public/
                          Internal/Confidential/Restricted).
    policy_type="column" requires allowed_columns (a list of column names).

    `created_by` records who granted this policy -- see semantic.
    update_semantic_table's docstring for what this identity string means
    given there's no real auth system yet.
    """
    if not editions.enabled("access_control"):   # full-version (access_control)
        raise ValueError("Access policies are part of the full version.")
    pass  # (full-version code removed in the open edition)


def get_policies_for_table(table_id: str, tenant_id: Optional[str] = None) -> List[Dict[str, Any]]:
    """
    All active policies for a table, with policy_expression parsed from JSON.

    `tenant_id`, if given, is enforced -- not just an optional filter. A
    table_id already implies a specific tenant (it's derived from
    connection_id, which is tenant-scoped), so passing the wrong tenant_id
    here returns nothing rather than another tenant's policies. This is the
    defense-in-depth half of tenant isolation: `metadata.get_table_scoped_to_tenant()`
    is the check a caller (e.g. the UI) should do BEFORE even reaching this
    function, but this function doesn't rely on the caller having done that
    correctly -- it verifies again itself.
    """
    if not editions.enabled("access_control"):   # full-version (access_control)
        return []
    pass  # (full-version code removed in the open edition)


def revoke_policy(policy_id: str, actor: Optional[str] = None) -> None:
    if not editions.enabled("access_control"):   # full-version (access_control)
        raise ValueError("Access policies are part of the full version.")
    pass  # (full-version code removed in the open edition)


# ---------------------------------------------------------------------------
# Access decision
# ---------------------------------------------------------------------------
def _get_column_classification(table_id: str) -> Dict[str, str]:
    """column_name -> classification, defaulting to 'Internal' for columns
    with no semantic row yet (matches semantic.py's own default)."""
    rows = database.fetch_all(
        "SELECT column_name, classification FROM semantic_column_metadata WHERE table_id = :id",
        {"id": table_id},
    )
    known = {r["column_name"]: (r["classification"] or "Internal") for r in rows}
    all_columns = database.fetch_all(
        "SELECT column_name FROM column_metadata WHERE table_id = :id", {"id": table_id}
    )
    return {c["column_name"]: known.get(c["column_name"], "Internal") for c in all_columns}


def _get_column_sensitivity_category(table_id: str) -> Dict[str, Optional[str]]:
    """column_name -> sensitivity_category (or None) -- informational only, used to make mask labels more specific."""
    rows = database.fetch_all(
        "SELECT column_name, sensitivity_category FROM semantic_column_metadata WHERE table_id = :id",
        {"id": table_id},
    )
    return {r["column_name"]: r["sensitivity_category"] for r in rows}


def _role_table_ceiling(role: str, policies: Sequence[Dict[str, Any]]) -> str:
    """Highest max_classification any 'table' policy grants this role; DEFAULT_MAX_CLASSIFICATION if none."""
    ceiling = DEFAULT_MAX_CLASSIFICATION
    for p in policies:
        expr = p["policy_expression"]
        if p["policy_type"] == "table" and expr.get("role") == role:
            candidate = expr.get("max_classification", DEFAULT_MAX_CLASSIFICATION)
            if _CLASSIFICATION_RANK.get(candidate, 0) > _CLASSIFICATION_RANK.get(ceiling, 0):
                ceiling = candidate
    return ceiling


def _role_allowed_columns(role: str, policies: Sequence[Dict[str, Any]]) -> set:
    """Union of every column explicitly granted to this role via a 'column' policy."""
    allowed = set()
    for p in policies:
        expr = p["policy_expression"]
        if p["policy_type"] == "column" and expr.get("role") == role:
            allowed.update(expr.get("allowed_columns", []))
    return allowed


def get_visibility(role: str, table_id: str, tenant_id: Optional[str] = None) -> Dict[str, bool]:
    """
    Compute, for every column on a table, whether `role` can see its real
    value. Returns {column_name: True/False}. This is the core decision
    function -- everything else (masking rows/dataframes) is built on it.

    Pass `tenant_id` to enforce that `table_id` actually belongs to that
    tenant -- see get_policies_for_table's docstring for why this matters.
    """
    classification = _get_column_classification(table_id)
    policies = get_policies_for_table(table_id, tenant_id=tenant_id)
    ceiling = _role_table_ceiling(role, policies)
    explicit_allowed = _role_allowed_columns(role, policies)

    return {
        col: (col in explicit_allowed)
        or (_CLASSIFICATION_RANK[effective_level(level)] <= _CLASSIFICATION_RANK.get(ceiling, 0))
        for col, level in classification.items()
    }


def is_column_visible(role: str, table_id: str, column_name: str, tenant_id: Optional[str] = None) -> bool:
    return get_visibility(role, table_id, tenant_id=tenant_id).get(column_name, True)


# ---------------------------------------------------------------------------
# Applying masking to real data
# ---------------------------------------------------------------------------
def _mask_label(classification: str, category: Optional[str]) -> str:
    """Prefer the more specific sensitivity_category label (e.g. '[REDACTED: FINANCIAL]') when known; fall back to the classification tier's generic label."""
    if category:
        return f"[REDACTED: {category.upper()}]"
    return _MASK_TEXT_BY_CLASSIFICATION.get(effective_level(classification), "[REDACTED]")


def mask_rows(rows: Sequence[Dict[str, Any]], table_id: str, role: str, tenant_id: Optional[str] = None,
              also_visible: Optional[set] = None) -> List[Dict[str, Any]]:
    """
    Mask a list of row-dicts (e.g. from database.fetch_all) according to
    `role`'s visibility on `table_id`. Never drops a column -- replaces
    hidden values with a mask placeholder, so schema shape is preserved.

    Pass `tenant_id` to enforce the table-belongs-to-tenant check.
    """
    if not rows:
        return []
    visibility = get_visibility(role, table_id, tenant_id=tenant_id)
    for col in (also_visible or ()):          # a person cleared for classified data (checked first)
        visibility[col] = True
    classification = _get_column_classification(table_id)
    category = _get_column_sensitivity_category(table_id)
    masked = []
    for row in rows:
        new_row = dict(row)
        for col in new_row:
            if col in visibility and not visibility[col]:
                new_row[col] = _mask_label(classification.get(col, "Confidential"), category.get(col))
        masked.append(new_row)
    return masked


def mask_dataframe(df, table_id: str, role: str, tenant_id: Optional[str] = None):
    """Same as mask_rows but for a pandas DataFrame -- used by ingestion.py-style code."""
    visibility = get_visibility(role, table_id, tenant_id=tenant_id)
    classification = _get_column_classification(table_id)
    category = _get_column_sensitivity_category(table_id)
    df = df.copy()
    for col in df.columns:
        if col in visibility and not visibility[col]:
            df[col] = _mask_label(classification.get(col, "Confidential"), category.get(col))
    return df
