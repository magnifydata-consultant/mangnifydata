"""
evidence_drafts.py -- (phase 3d): gathers what the workspace holds about a table and its columns
and asks the pure writer (`evidence_description.py`) for the evidence drafts.

Read here: the database's comments (column `source_comment`, the table comment in `source_evidence`), the evidence
verdict per column (`column_evidence`), the latest profile, declared or confirmed relationships (what a column
refers to; the tables a table refers to), the latest `table_profile`, the personal-data category, and the
captured values -- ONLY through `description_generation.fetch_sample_context`, the two gates (the workspace's
sample-data consent, the column's approval for description generation). Personal-data columns never get values.

Used by `semantic.refresh_ai_suggestions` (the template description -- no AI) and by the Catalog
(`notes_for_table`: the database's comment and checked labels shown beside a description, for people). The AI
describer is UNCHANGED (four measurements showed the drafts in the AI path do not improve answers).
"""
from __future__ import annotations

from collections import defaultdict
from typing import Any, Dict

import database
import evidence_description as ed
import evidence_roles


def _settings(tenant_id: str):
    return evidence_roles.settings(tenant_id), evidence_roles.word_lists(tenant_id).get("identifier_phrase") or []


def drafts_for_table(tenant_id: str, table_id: str) -> Dict[str, Any]:
    """{"table": draft, "columns": {column_name: draft}} -- see evidence_description for a draft's shape."""
    import description_generation
    settings, phrases = _settings(tenant_id)
    table = database.fetch_one("SELECT * FROM table_metadata WHERE table_id = :t", {"t": table_id}) or {}
    cols = database.fetch_all(
        "SELECT c.column_name, c.data_type, c.is_primary_key, c.source_comment, s.pii_category, s.aggregation_method, "
        "e.kind FROM column_metadata c "
        "LEFT JOIN semantic_column_metadata s ON s.table_id = c.table_id AND s.column_name = c.column_name "
        "LEFT JOIN column_evidence e ON e.table_id = c.table_id AND e.column_name = c.column_name "
        "WHERE c.table_id = :t ORDER BY c.ordinal_position", {"t": table_id})
    run = database.fetch_one("SELECT run_id FROM profiling_results WHERE table_id = :t ORDER BY profiled_at DESC LIMIT 1",
                             {"t": table_id})
    prof: Dict[str, Dict[str, Any]] = defaultdict(dict)
    if run:
        for r in database.fetch_all("SELECT column_name, attribute_id, attribute_value FROM profiling_results "
                                    "WHERE table_id = :t AND run_id = :r", {"t": table_id, "r": run["run_id"]}):
            prof[r["column_name"]][r["attribute_id"]] = r["attribute_value"]
    refs: Dict[str, str] = {}
    ref_tables = []
    for r in database.fetch_all(
            "SELECT r.source_column, g.table_name, r.target_column FROM table_relationship_metadata r "
            "JOIN table_metadata g ON g.table_id = r.target_table_id WHERE r.source_table_id = :t AND r.active_flag "
            "AND (r.relationship_type = 'foreign key' OR r.is_reviewed) ORDER BY g.table_name", {"t": table_id}):
        refs.setdefault(r["source_column"], f"{r['table_name']}.{r['target_column']}")
        if r["table_name"] not in ref_tables and r["table_name"] != table.get("table_name"):
            ref_tables.append(r["table_name"])
    columns = {}
    inputs = {}
    for c in cols:
        name, p = c["column_name"], prof.get(c["column_name"], {})
        pii = bool(c.get("pii_category"))
        values = None if pii else description_generation.fetch_sample_context(tenant_id, table_id, name)
        inputs[name] = {
            "column_name": name, "data_type": c["data_type"], "comment": c.get("source_comment"),
            "kind": c.get("kind"), "aggregation_method": c.get("aggregation_method"), "reference": refs.get(name),
            "rows": p.get("row_count"), "distinct": p.get("distinct_count"), "nulls": p.get("null_count"),
            "min_value": p.get("min_value"), "max_value": p.get("max_value"), "values": values, "pii": pii,
        }
        columns[name] = ed.column_draft(inputs[name], phrases, settings)
    comment = database.fetch_one(
        "SELECT content FROM source_evidence WHERE tenant_id = :tn AND connection_id = :c AND table_name = :n AND "
        "kind = 'table_comment' LIMIT 1", {"tn": tenant_id, "c": table.get("connection_id"), "n": table.get("table_name")})
    tp = database.fetch_one("SELECT row_count, duplicate_rows_except_key FROM table_profile WHERE table_id = :t "
                            "ORDER BY profiled_at DESC LIMIT 1", {"t": table_id}) or {}
    rows = tp.get("row_count")
    if rows is None:
        rows = next((p.get("row_count") for p in prof.values() if p.get("row_count") not in (None, "")), None)
    tdraft = ed.table_draft({"table_name": table.get("table_name"), "comment": (comment or {}).get("content"),
                             "rows": rows, "key": [c["column_name"] for c in cols if c["is_primary_key"]],
                             "references": ref_tables, "duplicate_rows_except_key": tp.get("duplicate_rows_except_key")},
                            phrases, settings)
    return {"table": tdraft, "columns": columns, "inputs": inputs}


def sql_facts_for_table(tenant_id: str, table_id: str) -> Dict[str, str]:
    """{column: the SQL writer's bracket of labelled facts} -- only columns with something to say.
    Read at question time; never stored, never embedded."""
    d = drafts_for_table(tenant_id, table_id)
    out = {}
    for name, inp in d["inputs"].items():
        f = ed.sql_facts(inp, d["columns"][name])
        if f:
            out[name] = f
    return out


def notes_for_table(tenant_id: str, table_id: str) -> Dict[str, Dict[str, Any]]:
    """what the Catalog shows BESIDE a column's description -- the database's own comment, the
    code labels checked against the values seen, and any conflict between them. For people only: none of it enters
    the description text that is embedded and read by the SQL writer (the measurement showed that text in the
    descriptions does not improve answers and can hurt them)."""
    out: Dict[str, Dict[str, Any]] = {}
    for name, d in drafts_for_table(tenant_id, table_id)["columns"].items():
        comment = next((f["fact"].split(": ", 1)[1].strip('"') for f in d["facts"]
                        if f["fact"].startswith("the database's comment")), None)
        conflicts = [f["fact"] for f in d["facts"]
                     if "not seen in the data" in f["fact"] or "without a label" in f["fact"]]
        if comment or d["labels"]:
            out[name] = {"comment": comment, "labels": d["labels"], "conflicts": conflicts}
    return out
