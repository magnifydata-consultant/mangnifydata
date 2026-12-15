"""
catalog_view.py: what the Data Catalog list and a table's context panel show.

Read-only and metadata-only (no source is opened): one row per table with its connection's NAME, schema, description
status (Confirmed / Suggested / none), open data-quality issues and when it was last profiled; and, for one table, the
status / linked / next-step panel shown beside its tabs.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

import database
import editions


def description_status(business_description: Optional[str], is_reviewed: Optional[bool],
                       ai_description: Optional[str]) -> Dict[str, str]:
    """Confirmed = a person confirmed a written description; Suggested = only a suggestion or an unconfirmed text."""
    if (business_description or "").strip() and is_reviewed:
        return {"key": "confirmed", "label": "Confirmed", "tone": "conf"}
    if (business_description or "").strip() or (ai_description or "").strip():
        return {"key": "suggested", "label": "Suggested", "tone": "sugg"}
    return {"key": "none", "label": "No description", "tone": ""}


def quality_status(open_issues: Optional[int], rules: Optional[int]) -> Dict[str, str]:
    if open_issues:
        return {"key": "issues", "label": f"{open_issues} open issue{'s' if open_issues != 1 else ''}", "tone": "bad"}
    if rules:
        return {"key": "passing", "label": "No open issues", "tone": "ok"}
    return {"key": "unchecked", "label": "Not checked", "tone": ""}


# data layers are full-version -- the open edition has no data_layer table, so the join (and the
# layer's name) is added only where layers exist
_LAYER_NAME, _LAYER_JOIN = "CAST(NULL AS TEXT) AS layer_name", ""
pass  # (full-version code removed in the open edition)

_ROWS_SQL = """
SELECT t.table_id, t.table_name, t.source_schema, t.connection_id, c.connection_name,
       t.classification, """ + _LAYER_NAME + """,   -- #498: the enforced class (highest of its columns)
       (SELECT count(*) FROM column_metadata cm WHERE cm.table_id = t.table_id) AS column_count,
       st.business_name, st.business_description, st.is_reviewed, st.ai_business_description,
       (SELECT max(p.profiled_at) FROM profiling_results p WHERE p.table_id = t.table_id) AS last_profiled,
       (SELECT count(*) FROM dq_rule r WHERE r.table_id = t.table_id) AS rule_count,
       (SELECT count(*) FROM dq_issue i JOIN dq_rule r ON r.rule_id = i.rule_id
         WHERE r.table_id = t.table_id AND i.status = 'open') AS open_issues
FROM table_metadata t
LEFT JOIN connection_metadata c ON c.connection_id = t.connection_id
""" + _LAYER_JOIN + """
LEFT JOIN semantic_table_metadata st ON st.table_id = t.table_id
WHERE t.tenant_id = :t AND (CAST(:id AS TEXT) IS NULL OR t.table_id = :id)
ORDER BY c.connection_name, t.source_schema NULLS FIRST, t.table_name
"""


def _decorate(r: Dict[str, Any]) -> Dict[str, Any]:
    r = dict(r)
    r["description"] = description_status(r.get("business_description"), r.get("is_reviewed"),
                                          r.get("ai_business_description"))
    r["quality"] = quality_status(r.get("open_issues"), r.get("rule_count"))
    return r


def rows_sentence(tp: Optional[Dict[str, Any]]) -> Optional[str]:
    """the table's latest row checks in one plain line, or None before the first profile."""
    if not tp:
        return None
    parts: List[str] = []
    d, dk = tp.get("duplicate_rows"), tp.get("duplicate_rows_except_key")
    if d is not None:
        parts.append("No duplicate rows" if d == 0 else f"{d:,} duplicate row{'s' if d != 1 else ''}")
    if dk:
        parts.append(f"{dk:,} identical except their key")
    if tp.get("changed") is True:
        delta = tp.get("row_delta")
        parts.append("content changed since the last profile"
                     + (f" ({delta:+,} rows)" if delta else ""))
    elif tp.get("changed") is False:
        parts.append("content unchanged since the last profile")
    if not parts:
        return "Not checked (see the profile)"
    return " · ".join(parts)


def catalog_rows(tenant_id: str) -> List[Dict[str, Any]]:
    return [_decorate(r) for r in database.fetch_all(_ROWS_SQL, {"t": tenant_id, "id": None})]


def table_context(tenant_id: str, table_id: str) -> Optional[Dict[str, Any]]:
    """The panel beside a table's tabs: its status, what it links to, and the one next step that matters most."""
    rows = database.fetch_all(_ROWS_SQL, {"t": tenant_id, "id": table_id})
    if not rows:
        return None
    r = _decorate(rows[0])
    r["terms"] = database.fetch_one(
        "SELECT count(DISTINCT m.glossary_id) AS n FROM glossary_term_mapping m JOIN business_glossary g "
        "ON g.glossary_id = m.glossary_id WHERE m.table_id = :id AND m.status = 'confirmed' AND g.active_flag",
        {"id": table_id})["n"]
    r["rows"] = rows_sentence(database.fetch_one(
        "SELECT duplicate_rows, duplicate_rows_except_key, changed, row_delta FROM table_profile WHERE table_id = :id "
        "ORDER BY profiled_at DESC LIMIT 1", {"id": table_id}))
    r["schema_changes"] = database.fetch_one(
        "SELECT count(*) AS n FROM schema_audit_log WHERE table_id = :id", {"id": table_id})["n"]
    if r["quality"]["key"] == "issues":
        r["next"] = {"text": "Review the open data-quality issues on this table.", "tab": "quality",
                     "label": "Open quality"}
    elif r["description"]["key"] != "confirmed":
        r["next"] = {"text": "Confirm the description so answers can rely on it.", "tab": "semantics",
                     "label": "Review the description"}
    elif not r["last_profiled"]:
        r["next"] = {"text": "Profile this table to learn what its columns contain.", "tab": "profile",
                     "label": "Open profile"}
    else:
        r["next"] = None
    return r
