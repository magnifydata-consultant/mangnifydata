"""
consultant.py: the LLM Consultant, Phase 1.

Phase 1 is READ-ONLY: it changes nothing in the pipeline and writes nothing
but its own report. Per connection it

  1. builds a SCHEMA DOSSIER (code, no LLM) from what is already stored:
     every table (row count, description), every column (type, primary key,
     % null, distinct count, numeric min/max, a few real values ONLY where
     sample consent allows, description, approved glossary term), and the
     relationships. Stored with a content hash and its measured token size.
  2. asks the consultant model ONE question -- "what business is this?" --
     before any column is named: domain, main entities and the tables that
     hold them, how they relate, likely key measures and dimensions.
  3. VALIDATES the answer in code (principle): every table and column
     the model names must exist in the dossier; anything else is dropped and
     the drop is recorded, never silently kept.
  4. stores it (consultant_business_model) and renders a readable report
     (CLI and the UI's Business Understanding page).

Model: gpt-6-luna at high reasoning effort by
default, set per deployment with environment variables (a per-workspace
setting comes with Phase 2):
  BYOD_CONSULTANT_MODEL             default gpt-6-luna
  BYOD_CONSULTANT_REASONING_EFFORT  default high
  BYOD_CONSULTANT_MAX_TOKENS        default 32000 (output budget)
  BYOD_CONSULTANT_TIMEOUT           default 900 seconds
  OPENAI_API_KEY the key (never a CLI argument)

On failure it does NOT fall back to anything: the run is stored as
'failed' with the exact cause and what to fix, and the report shows it.

Stored, not regenerated: if the newest 'ok' run for a connection has
the same dossier hash and model, it is reused unless --force.

CLI:
  python consultant.py dossier    --tenant-id T [--connection-id C]    # build + measure, no LLM
  python consultant.py understand --tenant-id T [--connection-id C] [--force] [--yes]
  python consultant.py report     --tenant-id T [--connection-id C]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import re
import sys
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

import database
import governance

logger = logging.getLogger("byod.consultant")

MAX_VALUES = 10            # at most this many real values per column in the dossier
MAX_VALUE_CHARS = 40       # each value truncated to this length


def settings() -> Dict[str, Any]:
    return {
        "model": os.environ.get("BYOD_CONSULTANT_MODEL", "gpt-6-luna"),
        "reasoning_effort": os.environ.get("BYOD_CONSULTANT_REASONING_EFFORT", "high"),
        "max_tokens": int(os.environ.get("BYOD_CONSULTANT_MAX_TOKENS", "32000")),
        "timeout": int(os.environ.get("BYOD_CONSULTANT_TIMEOUT", "900")),
    }


# ---------------------------------------------------------------------------
# 1. Dossier (code only)
# ---------------------------------------------------------------------------
def _profile_map(table_id: str) -> Dict[Optional[str], Dict[str, str]]:
    """Latest value of each profiling attribute per column (None = table level)."""
    rows = database.fetch_all(
        "SELECT DISTINCT ON (column_name, attribute_id) column_name, attribute_id, attribute_value "
        "FROM profiling_results WHERE table_id = :t ORDER BY column_name, attribute_id, profiled_at DESC",
        {"t": table_id})
    out: Dict[Optional[str], Dict[str, str]] = {}
    for r in rows:
        out.setdefault(r["column_name"], {})[r["attribute_id"]] = r["attribute_value"]
    return out


def _num(v: Any) -> Optional[float]:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def build_dossier(tenant_id: str, connection_id: str) -> Dict[str, Any]:
    conn = governance.require_active_connection(connection_id, tenant_id)
    samples_ok = governance.sample_data_allowed(tenant_id) and governance.llm_call_allowed(tenant_id, requires_samples=True)
    tables = database.fetch_all(
        """
        SELECT t.table_id, t.table_name, st.business_name,
               COALESCE(st.business_description, st.ai_business_description) AS description
        FROM table_metadata t LEFT JOIN semantic_table_metadata st ON st.table_id = t.table_id
        WHERE t.tenant_id = :tid AND t.connection_id = :cid AND t.active_flag = TRUE
        ORDER BY t.table_name
        """, {"tid": tenant_id, "cid": connection_id})
    by_id = {t["table_id"]: t["table_name"] for t in tables}
    rels = database.fetch_all(
        """
        SELECT source_table_id, source_column, target_table_id, target_column, relationship_type, is_reviewed,
               confidence_score
        FROM table_relationship_metadata
        WHERE tenant_id = :tid AND active_flag = TRUE
        ORDER BY source_table_id, source_column
        """, {"tid": tenant_id})
    fk_of: Dict[Tuple[str, str], str] = {}
    relationships = []
    # every table of the workspace, to name other connections' tables as @<connection>.<table>
    all_tables = {r["table_id"]: r for r in database.fetch_all(
        "SELECT table_id, table_name, connection_id FROM table_metadata WHERE tenant_id = :tid AND active_flag = TRUE",
        {"tid": tenant_id})}
    for r in rels:
        src_here, tgt_here = r["source_table_id"] in by_id, r["target_table_id"] in by_id
        if src_here != tgt_here and r["source_table_id"] in all_tables and r["target_table_id"] in all_tables:
            def _name(tid, col):
                t = all_tables[tid]
                return f"{t['table_name']}.{col}" if tid in by_id else f"@{t['connection_id']}.{t['table_name']}.{col}"
            relationships.append({"from": _name(r["source_table_id"], r["source_column"]),
                                  "to": _name(r["target_table_id"], r["target_column"]),
                                  "type": r["relationship_type"], "confirmed": bool(r["is_reviewed"]),
                                  "cross_connection": True})
            if src_here:
                fk_of[(r["source_table_id"], r["source_column"])] = _name(r["target_table_id"], r["target_column"])
            continue
        if r["source_table_id"] in by_id and r["target_table_id"] in by_id:
            frm = f"{by_id[r['source_table_id']]}.{r['source_column']}"
            to = f"{by_id[r['target_table_id']]}.{r['target_column']}"
            relationships.append({"from": frm, "to": to, "type": r["relationship_type"],
                                  "confirmed": bool(r["is_reviewed"]) or r["relationship_type"] == "foreign key"})
            fk_of[(r["source_table_id"], r["source_column"])] = to
    terms = {}
    for r in database.fetch_all(
            """
            SELECT m.table_id, m.column_name, g.term FROM glossary_term_mapping m
            JOIN business_glossary g ON g.glossary_id = m.glossary_id
            WHERE m.tenant_id = :tid AND m.status = 'confirmed' AND g.active_flag = TRUE AND g.is_reviewed = TRUE
            """, {"tid": tenant_id}):
        terms.setdefault((r["table_id"], r["column_name"]), []).append(r["term"])

    # (Phase 2 Block 1): what the source database says about itself -- evidence, with its source
    ev_table: Dict[str, List[str]] = {}
    ev_col: Dict[Tuple[str, str], List[str]] = {}
    history: Dict[str, Any] = {"status": None, "filters": [], "examples": [], "usage": {}}
    try:
        import source_evidence
        for e in source_evidence.evidence_for(tenant_id, connection_id):
            k, tn, cn = e["kind"], e["table_name"], e["column_name"]
            if k == "history_status" or k == "reader_status":
                history["status"] = e["content"] if k == "history_status" else (history["status"] or e["content"])
                continue
            elif k == "filter_pattern":
                history["filters"].append(e["content"])
            elif k == "query_example":  # the business's own reason travels with its query
                history["examples"].append(e["content"].replace(" || why: ", "  -- why the business runs it: "))
            elif k == "table_usage" and tn:
                history["usage"][tn] = e["content"]
            elif cn and tn:
                ev_col.setdefault((tn, cn), []).append(f"{e['source']}: {e['content']}")
            elif tn:
                ev_table.setdefault(tn, []).append(f"{e['source']}: {e['content']}")
    except Exception:  # noqa: BLE001 -- an older database without the table: no evidence, as before
        logger.warning("Could not read source evidence", exc_info=True)

    out_tables = []
    values_columns = 0
    for t in tables:
        prof = _profile_map(t["table_id"])
        cols = database.fetch_all(
            """
            SELECT c.column_name, c.data_type, c.is_primary_key, c.source_comment,
                   sc.business_description, sc.ai_business_description, sc.ai_description_source
            FROM column_metadata c
            LEFT JOIN semantic_column_metadata sc ON sc.table_id = c.table_id AND sc.column_name = c.column_name
            WHERE c.table_id = :t ORDER BY c.ordinal_position, c.column_name
            """, {"t": t["table_id"]})
        row_count = None
        out_cols = []
        for c in cols:
            p = prof.get(c["column_name"], {})
            rc = _num(p.get("row_count"))
            row_count = row_count if row_count is not None else rc
            nulls = _num(p.get("null_count"))
            col = {"name": c["column_name"], "type": c["data_type"]}
            if c.get("is_primary_key"):
                col["pk"] = True
            if (t["table_id"], c["column_name"]) in fk_of:
                col["references"] = fk_of[(t["table_id"], c["column_name"])]
            if rc and nulls is not None:
                col["null_pct"] = round(100.0 * nulls / rc, 1)
            if p.get("distinct_count") is not None:
                col["distinct"] = int(_num(p["distinct_count"]) or 0)
            if p.get("min_value") is not None and _num(p.get("min_value")) is not None:
                col["min"], col["max"] = p["min_value"], p.get("max_value")
            if samples_ok and p.get("distinct_values") and governance.is_ai_usable(
                    t["table_id"], c["column_name"], "description_generation"):
                try:
                    vals = json.loads(p["distinct_values"])
                    if isinstance(vals, list) and vals:
                        col["values"] = [str(v)[:MAX_VALUE_CHARS] for v in vals[:MAX_VALUES]]
                        values_columns += 1
                except (TypeError, ValueError):
                    pass
            desc = column_description(c, col.get("distinct"), bool(col.get("pk") or col.get("references")))
            if desc:
                col["description"] = desc
            if (t["table_id"], c["column_name"]) in terms:
                col["glossary"] = terms[(t["table_id"], c["column_name"])]
            if (t["table_name"], c["column_name"]) in ev_col:
                col["evidence"] = ev_col[(t["table_name"], c["column_name"])]
            out_cols.append(col)
        entry = {"table": t["table_name"], "rows": int(row_count) if row_count is not None else None,
                 "columns": out_cols}
        if t.get("description"):
            entry["description"] = t["description"]
        if (t["table_id"], None) in terms:
            entry["glossary"] = terms[(t["table_id"], None)]
        if t["table_name"] in ev_table:
            entry["evidence"] = ev_table[t["table_name"]]
        if t["table_name"] in history["usage"]:
            entry["usage"] = history["usage"][t["table_name"]]
        out_tables.append(entry)
    # the OTHER connections of this workspace, for reference -- names, row counts, keys;
    # full column lists kept for validation only (not rendered, not hashed).
    others, other_columns = [], {}
    counts = {r["table_id"]: r["n"] for r in database.fetch_all(
        "SELECT p.table_id, max(p.attribute_value) AS n FROM profiling_results p JOIN table_metadata t USING (table_id) "
        "WHERE t.tenant_id = :tid AND p.attribute_id = 'row_count' GROUP BY 1", {"tid": tenant_id})}
    for oc in governance.list_active_source_connections(tenant_id):
        if oc["connection_id"] == connection_id:
            continue
        otables = []
        for ot in database.fetch_all("SELECT table_id, table_name FROM table_metadata WHERE tenant_id = :tid "
                                     "AND connection_id = :c AND active_flag = TRUE ORDER BY table_name",
                                     {"tid": tenant_id, "c": oc["connection_id"]}):
            cols_o = database.fetch_all("SELECT column_name, is_primary_key FROM column_metadata WHERE table_id = :t "
                                        "ORDER BY ordinal_position", {"t": ot["table_id"]})
            n = counts.get(ot["table_id"])
            otables.append({"table": ot["table_name"], "rows": int(float(n)) if n is not None else None,
                            "key": [c["column_name"] for c in cols_o if c.get("is_primary_key")]})
            other_columns[f"@{oc['connection_id']}.{ot['table_name']}".lower()] = [c["column_name"] for c in cols_o]
        others.append({"key": oc["connection_id"], "name": oc["connection_name"], "tables": otables})
    dossier = {"connection": {"id": connection_id, "name": conn.get("connection_name"), "type": conn.get("type")},
               "other_connections": others,
               # the tenant allowing samples is not enough -- each column must also be approved for
               # description generation; report how many actually carry values, not just "allowed".
               "sample_values_included": samples_ok and values_columns > 0, "sample_consent": samples_ok,
               "values_columns": values_columns, "tables": out_tables, "relationships": relationships,
               "query_history": history}
    text = render_dossier(dossier)
    dossier["_other_columns"] = other_columns
    # whether this data is live or a copy is asked once per WORKSPACE -- a source question already
    # asked (open), answered or assumed for another connection is not asked again (validate() drops it, with a
    # note). "Open" counts too: all connections are read before any question is answered (measured: 5 of 5 asked).
    dossier["_source_settled"] = source_settled(tenant_id, connection_id)
    dossier["_hash"] = hashlib.sha256(text.encode("utf-8")).hexdigest()
    dossier["_tokens"] = _count_tokens(text)
    return dossier


#  -- cleaner evidence for the consultant, decided by code
CODE_MAX_DISTINCT = 12     # at most this many distinct values ...
CODE_MAX_CHARS = 3         # ... each at most this long: a column of short codes
_AGG_HINT = re.compile(r",?\s*typically aggregated with [A-Za-z_]+", re.I)


def source_settled(tenant_id: str, connection_id: str) -> bool:
    return bool(database.fetch_one(
        "SELECT 1 AS x FROM consultant_question WHERE tenant_id = :t AND connection_id <> :c AND topic = 'source' "
        "AND status IN ('open', 'answered', 'assumed') LIMIT 1", {"t": tenant_id, "c": connection_id}))


def code_key(v: Any) -> str:
    """A code as compared with the data: without the padding a fixed-width column adds ("R " is R) and with one
    spelling for a whole number ("1.0" is 1). Found on the first build-3 measurement: exact comparison threw away
    every label of a padded code column."""
    s = str(v).strip()
    try:
        f = float(s)
        return str(int(f)) if f.is_integer() else repr(f)
    except ValueError:
        return s


def column_description(c: Dict[str, Any], distinct: Optional[int], key: bool) -> Optional[str]:
    """What the consultant is told a column means. A person's reviewed text always. Machine-made text (heuristic or
    model) gives way to the SOURCE's own comment, which the consultant already sees as evidence; on a key or a
    few-valued column it loses its "typically aggregated with SUM" hint (a code is not summed)."""
    if (c.get("business_description") or "").strip():
        return c["business_description"].strip()
    ai = (c.get("ai_business_description") or "").strip()
    if not ai or (c.get("source_comment") or "").strip():
        return None
    if key or (distinct is not None and distinct <= CODE_MAX_DISTINCT):
        ai = _AGG_HINT.sub("", ai).strip()
        ai = ai if ai.endswith(".") else ai + "."
    return ai


def check_lines(t: Dict[str, Any]) -> List[str]:
    """CHECK lines for one dossier table: rows repeat per key; a column holds a few short codes."""
    out = []
    rows = t.get("rows")
    refs = [c for c in t["columns"] if c.get("references") and not c.get("pk") and c.get("distinct") is not None]
    if rows and refs:
        c = max(refs, key=lambda x: x["distinct"])
        if 0 < c["distinct"] < rows:
            out.append(f"CHECK {rows} rows but {c['distinct']} distinct {c['name']}: say what one row is (row_grain) "
                       "and, if the rows are history, which row is current (current_rule)")
    for c in t["columns"]:
        vals = c.get("values") or []
        if (not c.get("pk") and not c.get("references") and vals and len(vals) <= CODE_MAX_DISTINCT
                and (c.get("distinct") is None or c["distinct"] <= CODE_MAX_DISTINCT)
                and all(len(str(v).strip()) <= CODE_MAX_CHARS for v in vals)):
            out.append(f"CHECK {c['name']} holds {len(vals)} short codes ({', '.join(str(v).strip() for v in vals)}): "
                       "give code_labels, or ask what they mean")
    return out


def _count_tokens(text: str) -> int:
    try:
        import embedding_budget
        return int(embedding_budget.count_tokens(text))
    except Exception:  # noqa: BLE001 -- an estimate is fine for sizing
        return len(text) // 4


def render_dossier(d: Dict[str, Any]) -> str:
    """The compact text the model reads -- one line per column."""
    c = d["connection"]
    lines = [f"CONNECTION {c['name']} ({c['type']}): {len(d['tables'])} tables"]
    for t in d["tables"]:
        head = f"\nTABLE {t['table']} ({t['rows'] if t['rows'] is not None else '?'} rows)"
        if t.get("description"):
            head += f" -- {t['description']}"
        if t.get("glossary"):
            head += f" [glossary: {', '.join(t['glossary'])}]"
        if t.get("usage"):
            head += f" [query history: {t['usage']}]"
        lines.append(head)
        for ev in t.get("evidence") or []:
            lines.append(f"  EVIDENCE {ev}")
        for chk in check_lines(t):
            lines.append(f"  {chk}")
        for col in t["columns"]:
            bits = [col["type"] or "?"]
            if col.get("pk"):
                bits.append("PK")
            if col.get("references"):
                bits.append(f"-> {col['references']}")
            if col.get("distinct") is not None:
                bits.append(f"distinct {col['distinct']}")
            if col.get("null_pct"):
                bits.append(f"null {col['null_pct']}%")
            if col.get("min") is not None:
                bits.append(f"range {col['min']}..{col['max']}")
            if col.get("values"):
                bits.append("values: " + ", ".join(col["values"]))
            line = f"  - {col['name']}: " + "; ".join(bits)
            if col.get("description"):
                line += f" -- {col['description']}"
            if col.get("glossary"):
                line += f" [glossary: {', '.join(col['glossary'])}]"
            for ev in col.get("evidence") or []:
                line += f" [EVIDENCE {ev}]"
            lines.append(line)
    if d["relationships"]:
        lines.append("\nRELATIONSHIPS")
        lines += [f"  - {r['from']} -> {r['to']} ({r['type']}{', crosses connections' if r.get('cross_connection') else ''})"
                  for r in d["relationships"]]
    qh = d.get("query_history") or {}
    if qh.get("status") or qh.get("filters") or qh.get("examples"):
        lines.append("\nEVIDENCE FROM QUERY HISTORY PROVIDED BY THE BUSINESS (how people actually query this data, "
                     "with why; literals removed)")
        if qh.get("status"):
            lines.append(f"  status: {qh['status']}")
        if qh.get("filters"):
            lines.append("  recurring filters: " + "; ".join(qh["filters"][:15]))
        for ex in (qh.get("examples") or [])[:15]:
            lines.append(f"  example: {ex}")
    if d.get("other_connections"):
        lines.append("\nOTHER CONNECTIONS IN THIS WORKSPACE (reference only -- name them as @<key>.<table> or "
                     "@<key>.<table>.<column>)")
        for oc in d["other_connections"]:
            items = [f"{t['table']} ({t['rows'] if t['rows'] is not None else '?'} rows"
                     + (f", key {'+'.join(t['key'])})" if t["key"] else ")") for t in oc["tables"]]
            lines.append(f"  @{oc['key']} ({oc['name']}): " + "; ".join(items))
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 2. Understand the business (one LLM call)
# ---------------------------------------------------------------------------
SYSTEM = (
    "You are a senior data and business consultant. You are given a complete description of ONE database "
    "connection: its tables, columns (types, keys, profiling statistics, sometimes real example values), "
    "descriptions and relationships. Before anything else, work out WHAT BUSINESS THIS IS, as a consultant "
    "would on day one. Base every statement on the evidence given; do not invent tables or columns. Name tables "
    "and columns exactly as written. Be honest about uncertainty: give a confidence 0..1 where asked, and list "
    "what you could not tell. Respond with ONLY one JSON object, no prose:\n"
    "{\"domain\": \"<short>\", \"summary\": \"<3-6 sentences in plain business language>\", "
    "\"entities\": [{\"name\": \"<business entity, e.g. Employee>\", \"description\": \"...\", "
    "\"tables\": [\"<table>\"], \"key_columns\": [\"<table.column>\"], \"confidence\": 0.0, "
    "\"row_grain\": \"<what ONE row of its main table is, e.g. one row per person per change>\", "
    "\"current_rule\": {\"table\": \"<table>\", \"filters\": [{\"column\": \"...\", \"op\": \"=|<>|>|>=|<|<=|is_null|is_not_null|in\", "
    "\"value\": null}]} or null}], "
    "\"relationships\": [{\"from_entity\": \"...\", \"to_entity\": \"...\", \"meaning\": \"<in business terms>\", "
    "\"via\": [\"<table.column>\"]}], "
    "\"key_measures\": [{\"name\": \"<business name>\", \"column\": \"<table.column>\", "
    "\"expression\": \"<OR, instead of column: arithmetic over columns of ONE table, each written table.column, "
    "e.g. orders.qty * orders.price>\", \"aggregation\": \"sum|avg|count|min|max|count_distinct\", \"why\": \"...\", "
    "\"filters\": [{\"column\": \"...\", \"op\": \"...\", \"value\": null}], "
    "\"latest_per\": {\"key\": \"<column identifying the entity>\", \"order_by\": \"<date/sequence column>\"} or null}], "
    "\"key_dimensions\": [{\"name\": \"<business name>\", \"column\": \"<table.column>\", \"why\": \"...\", "
    "\"code_labels\": {\"<code as it appears in the data>\": \"<what it means>\"}}], "
    "\"headline_questions\": [\"<questions a business user would most likely ask of this data>\"], "
    "\"uncertainties\": [\"<what you could not tell from the evidence, and what would settle it>\"], "
    "\"data_notes\": [\"<notable data-quality or structural observations>\"], "
    "\"questions\": [{\"topic\": \"source|history|codes|units|overlap|definition|link|other\", "
    "\"subject\": \"<table or table.column, or empty for the whole connection>\", \"question\": \"...\", "
    "\"why\": \"<what the answer would change>\", \"options\": [\"<likely answer>\", \"...\"], "
    "\"best_guess\": \"<the option you think is right, copied exactly, or your own short answer>\"}], "
    "\"master_tables\": [{\"table\": \"<table>\", \"label_column\": \"<the column holding its names, or empty>\", "
    "\"why\": \"...\"}]}\n"
    "OTHER CONNECTIONS: tables of the workspace's other connections are listed for reference. When this "
    "connection's data refers to one of them (e.g. a column holding another connection's key), you may name them as "
    "@<key>.<table> or @<key>.<table>.<column> in entities (tables, key_columns), relationships (via), key_dimensions "
    "and question subjects -- never in key_measures or master_tables. If you are not sure a column really refers to "
    "another connection's table, ask (topic \"link\").\n"
    "EVIDENCE FROM THE SOURCE (lines marked EVIDENCE, and the query-history section) comes from the database "
    "itself: view definitions, comments, check constraints, unique keys, allowed values, and how people actually "
    "query it. Use it: say what it settles, and do NOT ask the business about something it already settles. It "
    "ranks below the business's confirmed answers and above names and statistics; if two pieces of evidence "
    "disagree, ask.\n"
    # rules go into fields -- the later steps read fields, never prose
    "RULES GO INTO FIELDS: every rule you find -- which rows are current (current_rule), that a measure must use only "
    "the latest row per entity (latest_per) or only some rows (filters), what codes mean (code_labels), what one row "
    "is (row_grain) -- MUST be written in those fields; uncertainties, data_notes and descriptions are not read by "
    "the steps that build the vocabulary, the metrics and the facts. Filters and latest_per use columns of the "
    "measure's own table. Lines marked CHECK are computed by code from the statistics: settle each in the fields "
    "(row_grain / current_rule for repeating rows, code_labels for codes) or ask about it.\n"
    "ENTITY NAMES: every from_entity and to_entity must be copied exactly from the name of an entity you list in "
    "entities -- including an entity held in another connection (list it with tables [\"@<key>.<table>\"]). "
    "Put qualifiers (a subtype, role or condition) in the relationship's meaning, not in the entity name.\n"
    "MASTER_TABLES: name up to 12 tables you judge to be master or reference data (the lists of things the "
    "business deals in -- its products, categories, departments, regions, types, statuses ...) whose actual "
    "CONTENTS would most help you understand this business. You will be shown a sample of each, where permitted, "
    "and asked to look again.\n"
    "QUESTIONS are for the people who run this business -- ask only what the evidence here cannot settle and "
    "whose answer would materially change how the data is understood or counted: whether this source is live or "
    "a copy, which rows are current versus history, what codes or flags mean, units and currencies, which of two "
    "overlapping tables to use, what a business word means here. Never ask what the statistics already show. "
    "Ask what codes, measures and rules MEAN before asking where the data comes from (#395). "
    "At most 8, most important first; give 2-4 options and your best guess whenever you can. Do not ask again "
    "anything listed under CONFIRMED BY THE BUSINESS; treat those answers as facts."
)
REFINE_SYSTEM = (
    "You are the same senior consultant. You already wrote a business understanding for this connection; the "
    "business has now answered your questions. Rewrite your understanding so it is consistent with every "
    "CONFIRMED answer (treat them as facts; ASSUMED ones are your own unconfirmed guesses -- keep them but say so "
    "in uncertainties). Same JSON shape as before, with \"questions\": [] -- do not ask anything new now. "
    "Every link the business confirmed belongs in relationships, and every from_entity/to_entity must be the exact "
    "name of an entity in your entities list (an entity held in another connection is listed with tables "
    "[\"@<key>.<table>\"]). "
    "Respond with ONLY the JSON object."
)
QUESTION_TOPICS = ("source", "history", "codes", "units", "overlap", "definition", "link", "other")
MAX_QUESTIONS = 8


# =============================================================================
# (build 5): STRICT STRUCTURED OUTPUTS -- the provider enforces this shape (every field present,
# nothing extra), instead of the answer being parsed from free text and repaired afterwards. The SAME shape the
# prompt describes; two differences forced by strict mode: an optional field is "<type> or null", and code_labels
# travels as a list of {code, label} pairs (strict schemas allow no free-form maps) -- `_from_schema()` turns it back
# into the {code: meaning} map before validate(), so everything after this point is unchanged.
# =============================================================================
def _obj(props: Dict[str, Any]) -> Dict[str, Any]:
    return {"type": "object", "properties": props, "required": list(props), "additionalProperties": False}


_STR, _NUM = {"type": "string"}, {"type": "number"}
_NSTR = {"type": ["string", "null"]}
_STRS = {"type": "array", "items": _STR}
_SCALAR = {"anyOf": [{"type": "string"}, {"type": "number"}, {"type": "boolean"}, {"type": "null"}]}
_FILTER = _obj({"column": _STR, "op": {"type": "string", "enum": ["=", "<>", ">", ">=", "<", "<=", "is_null",
                                                                "is_not_null", "in"]},
                "value": {"anyOf": [_SCALAR, {"type": "array", "items": _SCALAR}]}})
_FILTERS = {"type": "array", "items": _FILTER}
BUSINESS_MODEL_SCHEMA = _obj({
    "domain": _STR, "summary": _STR,
    "entities": {"type": "array", "items": _obj({
        "name": _STR, "description": _STR, "tables": _STRS, "key_columns": _STRS, "confidence": _NUM,
        "row_grain": _NSTR,
        "current_rule": {"anyOf": [_obj({"table": _STR, "filters": _FILTERS}), {"type": "null"}]}})},
    "relationships": {"type": "array", "items": _obj({"from_entity": _STR, "to_entity": _STR, "meaning": _STR,
                                                      "via": _STRS})},
    "key_measures": {"type": "array", "items": _obj({
        "name": _STR, "column": _NSTR, "expression": _NSTR,
        "aggregation": {"type": "string", "enum": ["sum", "avg", "count", "min", "max", "count_distinct"]},
        "why": _STR, "filters": _FILTERS,
        "latest_per": {"anyOf": [_obj({"key": _STR, "order_by": _STR}), {"type": "null"}]}})},
    "key_dimensions": {"type": "array", "items": _obj({
        "name": _STR, "column": _STR, "why": _STR,
        "code_labels": {"type": "array", "items": _obj({"code": _STR, "label": _STR})}})},
    "headline_questions": _STRS, "uncertainties": _STRS, "data_notes": _STRS,
    "questions": {"type": "array", "items": _obj({
        "topic": {"type": "string", "enum": list(QUESTION_TOPICS)}, "subject": _STR, "question": _STR, "why": _STR,
        "options": _STRS, "best_guess": _STR})},
    "master_tables": {"type": "array", "items": _obj({"table": _STR, "label_column": _STR, "why": _STR})},
})
RESPONSE_FORMAT = {"type": "json_schema",
                   "json_schema": {"name": "business_model", "strict": True, "schema": BUSINESS_MODEL_SCHEMA}}


def _from_schema(model: Any) -> Any:
    """The schema's shape -> the shape the prompt describes and validate() reads (code_labels back to a map)."""
    if not isinstance(model, dict):
        return model
    for d in model.get("key_dimensions") or []:
        if isinstance(d, dict) and isinstance(d.get("code_labels"), list):
            d["code_labels"] = {str(p.get("code")): p.get("label") for p in d["code_labels"]
                                if isinstance(p, dict) and p.get("code") is not None and p.get("label")}
    return model


def _ask(call, system: str, user: str, **kw) -> Dict[str, Any]:
    """Send the schema to a caller that takes it (chat_llm's callers do; a test's simple stand-in may not)."""
    import inspect
    try:
        params = inspect.signature(call).parameters
        takes = "response_format" in params or any(p.kind == p.VAR_KEYWORD for p in params.values())
    except (TypeError, ValueError):
        takes = False
    if takes:
        kw["response_format"] = RESPONSE_FORMAT
    return call(system, user, **kw)
# master-data sampling -- the consultant chooses, code enforces these limits
MAX_MASTER_TABLES = 12
MASTER_EXAMPLE_ROWS = 5
MASTER_MAX_LABELS = 50
MASTER_MAX_COLUMNS = 8
MASTER_MAX_CHARS = 14000          # the whole MASTER DATA section
MASTER_FULL_READ_MAX_ROWS = 5000  # a target that can only be read whole (Iceberg) is read only when small
SECOND_LOOK_SYSTEM_NOTE = (
    "\n\nSECOND LOOK: below your first reading you are now shown samples of the master/reference tables you "
    "asked for (real values, as permitted by the business's data-governance settings; withheld columns are "
    "listed as such). Rewrite your COMPLETE answer in the same JSON shape, using what the contents reveal -- "
    "correct anything the contents contradict, and do NOT ask questions that the contents already answer. "
    "Return \"master_tables\": [] this time."
)


def validate(model: Dict[str, Any], dossier: Dict[str, Any]) -> Tuple[Dict[str, Any], List[str]]:
    """Keep only references to real tables/columns; record every drop."""
    tables = {t["table"].lower(): t for t in dossier["tables"]}
    cols = {f"{t['table']}.{c['name']}".lower(): f"{t['table']}.{c['name']}" for t in dossier["tables"] for c in t["columns"]}
    drops: List[str] = []

    # tables/columns of OTHER connections, written @<connection_key>.<table>[.<column>]
    other_cols = {k: v for k, v in (dossier.get("_other_columns") or {}).items()}
    other_tables = {k: k for k in other_cols}  # canonical form is the lower-case key itself
    for oc in dossier.get("other_connections") or []:
        for t in oc["tables"]:
            other_tables[f"@{oc['key']}.{t['table']}".lower()] = f"@{oc['key']}.{t['table']}"
            other_cols.setdefault(f"@{oc['key']}.{t['table']}".lower(), [])

    def tbl_local(name):
        return tables[name.lower()]["table"] if isinstance(name, str) and name.lower() in tables else None

    def col_local(ref):
        return cols.get(ref.lower()) if isinstance(ref, str) else None

    def tbl(name):  # local, or another connection's table
        if isinstance(name, str) and name.strip().startswith("@"):
            return other_tables.get(name.strip().lower())
        return tbl_local(name)

    def col(ref):  # local, or another connection's column
        if isinstance(ref, str) and ref.strip().startswith("@"):
            head, _, column = ref.strip().rpartition(".")
            t = other_tables.get(head.lower())
            if t:
                for c in other_cols.get(head.lower(), []):
                    if c.lower() == column.lower():
                        return f"{t}.{c}"
            return None
        return col_local(ref)

    import re as _re
    _FUNCS = {"coalesce", "nullif", "abs", "round", "greatest", "least"}

    def expression(expr):
        """arithmetic over columns of ONE local table -> (canonical, table, columns) or error."""
        if not isinstance(expr, str) or not expr.strip():
            return None, "empty expression"
        e = expr.strip()
        if len(e) > 300 or not _re.fullmatch(r"[A-Za-z0-9_ .+\-*/(),]+", e):
            return None, f"expression may use only table.column names, numbers, + - * / ( ) and {sorted(_FUNCS)}"
        used, tables_used, bad = [], set(), []

        def swap(m):
            tok = m.group(0)
            if "." in tok:
                c = col_local(tok)
                if not c:
                    bad.append(tok)
                    return tok
                used.append(c)
                tables_used.add(c.split(".", 1)[0])
                return c
            if tok.lower() in _FUNCS:
                return tok.lower()
            bad.append(tok)
            return tok
        canon = _re.sub(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)?", swap, e)
        if bad:
            return None, f"unknown name(s) {bad}"
        if len(tables_used) != 1:
            return None, "an expression must use columns of exactly one table of this connection"
        return (canon, tables_used.pop(), sorted(set(used))), None

    def conf(v):
        try:
            f = float(v)
            return f if 0 <= f <= 1 else None
        except (TypeError, ValueError):
            return None

    # the rule fields are checked with the vocabulary's own cleaners (same table only)
    import vocabulary as _voc
    cols_lower = {t["table"].lower(): {c["name"].lower() for c in t["columns"]} for t in dossier["tables"]}
    values_of = {f"{t['table']}.{c['name']}".lower(): {code_key(v) for v in c["values"]}
                 for t in dossier["tables"] for c in t["columns"] if c.get("values")}

    def rule_filters(filters, table, what):
        kept, fd = _voc.clean_filters(filters, table, cols_lower)
        drops.extend(f"{what}: {d}" for d in fd)
        return kept

    out = {"domain": str(model.get("domain") or "").strip()[:120],
           "summary": str(model.get("summary") or "").strip()[:3000]}
    ents = []
    for e in model.get("entities") or []:
        if not isinstance(e, dict) or not e.get("name"):
            drops.append("an entity without a name"); continue
        ts = [tbl(x) for x in e.get("tables") or []]
        bad = [x for x, ok in zip(e.get("tables") or [], ts) if not ok]
        if bad:
            drops.append(f"entity '{e['name']}': unknown table(s) {bad}")
        kc = [col(x) for x in e.get("key_columns") or []]
        badc = [x for x, ok in zip(e.get("key_columns") or [], kc) if not ok]
        if badc:
            drops.append(f"entity '{e['name']}': unknown column(s) {badc}")
        if not any(ts):
            drops.append(f"entity '{e['name']}' dropped: none of its tables exist"); continue
        kept_t = [t for t in ts if t]
        ent = {"name": str(e["name"])[:80], "description": str(e.get("description") or "")[:600],
               "tables": kept_t, "key_columns": [c for c in kc if c], "confidence": conf(e.get("confidence"))}
        if any(t.startswith("@") for t in kept_t):
            ent["cross_connection"] = True  # held (partly) in another connection
        if str(e.get("row_grain") or "").strip():
            ent["row_grain"] = str(e["row_grain"]).strip()[:200]
        cr = e.get("current_rule")
        if isinstance(cr, dict) and cr:
            ct = tbl_local(cr.get("table"))
            if not ct:
                drops.append(f"entity '{e['name']}': current_rule on unknown table {cr.get('table')!r} -- dropped")
            else:
                f = rule_filters(cr.get("filters"), ct, f"entity '{e['name']}' current_rule")
                if f:
                    ent["current_rule"] = {"table": ct, "filters": f}
                else:
                    drops.append(f"entity '{e['name']}': current_rule has no usable filter -- dropped")
        ents.append(ent)
    out["entities"] = ents
    # a relationship end the model NAMED but never declared as an entity -- "<Entity> (<qualifier>)",
    # "<Entity> (@<connection>.<table>)", or a plain undeclared name -- was dropped whole, and with it links the
    # business had CONFIRMED. Resolve it structurally, never by meaning:
    #   1. the name without a trailing "(...)" is a declared entity -> that entity;
    #   2. else the relationship's own (validated) `via` columns name exactly ONE table the other end does not
    #      hold: if a declared entity holds it -> that entity; if none does -> a reference entity is added with
    #      the model's name and that table (flagged `added_from_relationship`, no confidence of its own).
    #   Anything else is still dropped and recorded.
    by_name = {e["name"].lower(): e for e in ents}

    def _base(n):
        return _re.sub(r"\s*\([^()]*\)\s*$", "", str(n or "")).strip()

    def resolve_end(name, other_tables, via_cols):
        """-> (entity name, new reference entity or None); (None, None) when it can't be resolved."""
        n = str(name or "").strip()
        if n.lower() in by_name:
            return by_name[n.lower()]["name"], None
        b = _base(n)
        if not b:
            return None, None
        if b.lower() in by_name:
            return by_name[b.lower()]["name"], None
        cand = sorted({v.rsplit(".", 1)[0] for v in via_cols if v.rsplit(".", 1)[0].lower() not in other_tables})
        if len(cand) != 1:
            return None, None
        t = cand[0]
        holders = [e for e in ents if t.lower() in {x.lower() for x in e["tables"]}]
        if len(holders) == 1:
            return holders[0]["name"], None
        if holders:
            return None, None
        ent = {"name": b[:80], "description": "", "tables": [t],
               "key_columns": [v for v in via_cols if v.rsplit(".", 1)[0] == t], "confidence": None,
               "added_from_relationship": True}
        if t.startswith("@"):
            ent["cross_connection"] = True
        return ent["name"], ent

    def tables_of(name, new=None):
        e = new or by_name.get(str(name or "").lower())
        return {t.lower() for t in (e["tables"] if e else [])}

    rels = []
    for r in model.get("relationships") or []:
        if not isinstance(r, dict):
            continue
        via = [v for v in (col(x) for x in r.get("via") or []) if v]
        fr, to = str(r.get("from_entity") or ""), str(r.get("to_entity") or "")
        # resolve a declared end first, so the other end can leave out the tables it holds
        if to.lower() in by_name and fr.lower() not in by_name:
            rt, nt = resolve_end(to, set(), via)
            rf, nf = resolve_end(fr, tables_of(rt), via)
        else:
            rf, nf = resolve_end(fr, set(), via)
            rt, nt = resolve_end(to, tables_of(rf, nf), via)
        if not rf or not rt or (nf and nt and nf["name"].lower() == nt["name"].lower() and nf["tables"] != nt["tables"]):
            drops.append(f"relationship {r.get('from_entity')} -> {r.get('to_entity')}: unknown entity"); continue
        for new in (nf, nt):  # a reference entity is added only with a relationship that is kept
            if new and new["name"].lower() not in by_name:
                ents.append(new)
                by_name[new["name"].lower()] = new
        rel = {"from_entity": rf, "to_entity": rt, "meaning": str(r.get("meaning") or "")[:400], "via": via}
        if (rf, rt) != (fr, to):
            rel["as_written"] = f"{fr} -> {to}"
        if any(v.startswith("@") for v in via):
            rel["cross_connection"] = True
        rels.append(rel)
    out["relationships"] = rels  # out["entities"] is the same list, so entities added above are kept
    for key in ("key_measures", "key_dimensions"):
        kept = []
        for m in model.get(key) or []:
            if not isinstance(m, dict):
                continue
            label = key[:-1].replace('_', ' ')
            # a formula may arrive in "expression" or -- as in the user's real run -- in "column"
            formula = m.get("expression") if not m.get("column") else (
                m.get("column") if isinstance(m.get("column"), str) and not col_local(m.get("column"))
                and _re.search(r"[+\-*/()]", m.get("column")) else None)
            if key == "key_measures" and formula:
                got, why_not = expression(formula)
                if not got:
                    drops.append(f"{label} '{m.get('name')}': {why_not} in {formula!r}"); continue
                canon, t_expr, used = got
                item = {"name": str(m.get("name") or canon)[:80], "column": None, "expression": canon, "table": t_expr,
                        "columns": used, "why": str(m.get("why") or "")[:400]}
            else:
                # measures stay within this connection; dimensions may point at another connection
                c = col_local(m.get("column")) if key == "key_measures" else col(m.get("column"))
                if not c:
                    drops.append(f"{label} '{m.get('name')}': unknown column {m.get('column')!r}"); continue
                item = {"name": str(m.get("name") or c)[:80], "column": c, "why": str(m.get("why") or "")[:400]}
                if c.startswith("@"):
                    item["cross_connection"] = True
            if key == "key_measures":
                agg = str(m.get("aggregation") or "").lower()
                item["aggregation"] = agg if agg in ("sum", "avg", "count", "min", "max", "count_distinct") else None
                # the measure's rules, on its own table
                mt = item.get("table") or (item["column"].split(".", 1)[0] if item.get("column") else None)
                if m.get("filters"):
                    f = rule_filters(m.get("filters"), mt, f"{label} '{item['name']}'")
                    if f:
                        item["filters"] = f
                if m.get("latest_per"):
                    lp, ld = _voc.clean_latest_per(m.get("latest_per"), mt, cols_lower)
                    drops.extend(f"{label} '{item['name']}': {d}" for d in ld)
                    if lp:
                        item["latest_per"] = lp
            elif isinstance(m.get("code_labels"), dict) and m["code_labels"] and not item.get("cross_connection"):
                seen_vals = values_of.get(str(item["column"]).lower())
                labels = {}
                for code, lab in list(m["code_labels"].items())[:30]:
                    code, lab = str(code).strip()[:40], str(lab or "").strip()[:80]
                    if not code or not lab:
                        continue
                    if seen_vals is not None and code_key(code) not in seen_vals:
                        drops.append(f"{label} '{item['name']}': code {code} is not a value in the data -- label dropped")
                        continue
                    labels[code] = lab
                if labels:
                    item["code_labels"] = labels
            kept.append(item)
        out[key] = kept
    for key in ("headline_questions", "uncertainties", "data_notes"):
        out[key] = [str(x)[:400] for x in (model.get(key) or []) if isinstance(x, (str, int, float))][:30]
    # questions for the business -- validated like everything else
    qs = []
    for q in model.get("questions") or []:
        if not isinstance(q, dict) or not str(q.get("question") or "").strip():
            continue
        subject = str(q.get("subject") or "").strip()
        if subject:
            real = col(subject) if "." in subject else tbl(subject)
            if not real:
                drops.append(f"question about unknown {subject!r} dropped: {str(q.get('question'))[:80]}")
                continue
            subject = real
        topic = str(q.get("topic") or "other").lower()
        if topic == "source" and dossier.get("_source_settled"):  # provenance once per workspace
            drops.append(f"question about the source dropped -- already settled for this workspace: {str(q.get('question'))[:80]}")
            continue
        options = [str(o).strip()[:200] for o in (q.get("options") or []) if str(o).strip()][:4]
        guess = str(q.get("best_guess") or "").strip()[:200] or None
        if guess and options:
            for i, o in enumerate(options):
                if o.lower() == guess.lower():
                    guess = chr(65 + i)
                    break
        qs.append({"topic": topic if topic in QUESTION_TOPICS else "other", "subject": subject or None,
                   "question": str(q["question"]).strip()[:500], "why": str(q.get("why") or "").strip()[:400] or "(not stated)",
                   "options": options, "best_guess": guess})
        if len(qs) >= MAX_QUESTIONS:
            break
    # what things MEAN before where the data comes from (stable within a rank)
    rank = {"definition": 0, "codes": 0, "history": 1, "units": 1, "overlap": 1, "link": 1, "other": 2, "source": 3}
    out["questions"] = sorted(qs, key=lambda q: rank.get(q["topic"], 2))
    # the consultant's own choice of master/reference tables -- checked, never trusted blindly
    masters, seen = [], set()
    for m in model.get("master_tables") or []:
        if not isinstance(m, dict):
            continue
        t = tbl_local(m.get("table"))
        if not t:
            drops.append(f"master table {m.get('table')!r}: unknown table in this connection")
            continue
        if t in seen:
            continue
        label = str(m.get("label_column") or "").strip()
        if label.lower().startswith(t.lower() + "."):
            # the model often qualifies it ("<table>.<column>"); read literally that became
            # "<table>.<table>.<column>" and the name list was lost.
            label = label[len(t) + 1:]
        label_ref = col_local(f"{t}.{label}") if label else None
        if label and not label_ref:
            drops.append(f"master table {t}: unknown label column {label!r} (sample shown without a name list)")
        masters.append({"table": t, "label_column": label_ref.split(".", 1)[1] if label_ref else None,
                        "why": str(m.get("why") or "")[:300]})
        seen.add(t)
        if len(masters) >= MAX_MASTER_TABLES:
            break
    out["master_tables"] = masters
    return out, drops


def _parse(text: str) -> Dict[str, Any]:
    t = (text or "").strip()
    if t.startswith("```"):
        t = t.strip("`")
        if t.lower().startswith("json"):
            t = t[4:]
    start, end = t.find("{"), t.rfind("}")
    if start < 0 or end < start:
        raise ValueError("the model did not return a JSON object")
    return _from_schema(json.loads(t[start:end + 1]))


def _store(tenant_id, connection_id, dossier, status, s, business_model=None, validation=None,
           tokens=None, cost=None, error=None, actor=None, pass_="understand", answers_used=None) -> str:
    rid = f"cbm_{uuid.uuid4().hex[:12]}"
    d = {k: v for k, v in dossier.items() if not k.startswith("_")}
    database.execute(
        """
        INSERT INTO consultant_business_model (model_run_id, tenant_id, connection_id, dossier_hash, dossier,
            dossier_tokens, status, business_model, validation, model, reasoning_effort, tokens, cost_usd, error,
            created_by, pass, answers_used)
        VALUES (:id, :t, :c, :h, CAST(:d AS JSONB), :tok, :st, CAST(:bm AS JSONB), CAST(:v AS JSONB), :m, :re,
                :tk, :cost, :err, :by, :pass, CAST(:au AS JSONB))
        """, {"id": rid, "t": tenant_id, "c": connection_id, "h": dossier["_hash"], "d": json.dumps(d),
              "tok": dossier.get("_tokens"), "st": status, "bm": json.dumps(business_model) if business_model else None,
              "v": json.dumps(validation) if validation is not None else None, "m": s.get("model"),
              "re": s.get("reasoning_effort"), "tk": tokens, "cost": cost, "err": error, "by": actor,
              "pass": pass_, "au": json.dumps(sorted(answers_used or []))})
    if status in ("ok", "failed"):  # every consultant run is part of the engagement's story
        import engagement
        row = database.fetch_one("SELECT b.*, c.connection_name FROM consultant_business_model b "
                                 "JOIN connection_metadata c USING (connection_id) WHERE b.model_run_id = :r", {"r": rid})
        if row:
            engagement.consultant_event(tenant_id, dict(row), row["connection_name"])
    return rid


# ---------------------------------------------------------------------------
# questions for the business, and their answers
# ---------------------------------------------------------------------------
def settled_answers(tenant_id: str, connection_id: str) -> List[Dict[str, Any]]:
    """Answered (confirmed) and assumed questions for one connection, oldest first."""
    return database.fetch_all(
        "SELECT question_id, topic, subject, question, answer, answer_text, status, answered_by "
        "FROM consultant_question WHERE tenant_id = :t AND connection_id = :c AND status IN ('answered', 'assumed') "
        "ORDER BY answered_at, created_at", {"t": tenant_id, "c": connection_id})


def render_answers(answers: List[Dict[str, Any]]) -> str:
    if not answers:
        return ""
    lines = ["\nCONFIRMED BY THE BUSINESS (facts -- do not ask again):"]
    lines += [f"  - [{a['subject'] or 'connection'}] {a['question']} -> {a['answer_text']}"
              for a in answers if a["status"] == "answered"]
    assumed = [a for a in answers if a["status"] == "assumed"]
    if assumed:
        lines.append("ASSUMED (the business did not know; your own best guess, unconfirmed):")
        lines += [f"  - [{a['subject'] or 'connection'}] {a['question']} -> {a['answer_text']}" for a in assumed]
    return "\n".join(lines)


def _save_questions(tenant_id: str, connection_id: str, model_run_id: str, questions: List[Dict[str, Any]]) -> int:
    # a newer understanding supersedes questions nobody has answered yet
    database.execute("UPDATE consultant_question SET status = 'dismissed' WHERE tenant_id = :t AND connection_id = :c "
                     "AND status = 'open'", {"t": tenant_id, "c": connection_id})
    for q in questions:
        database.execute(
            """
            INSERT INTO consultant_question (question_id, tenant_id, connection_id, model_run_id, topic, subject,
                question, why, options, best_guess)
            VALUES (:id, :t, :c, :r, :topic, :subj, :q, :why, CAST(:opts AS JSONB), :guess)
            """, {"id": f"cq_{uuid.uuid4().hex[:12]}", "t": tenant_id, "c": connection_id, "r": model_run_id,
                  "topic": q["topic"], "subj": q["subject"], "q": q["question"], "why": q["why"],
                  "opts": json.dumps(q["options"]), "guess": q["best_guess"]})
    return len(questions)


def open_questions(tenant_id: str, connection_id: Optional[str] = None) -> List[Dict[str, Any]]:
    return database.fetch_all(
        "SELECT q.*, c.connection_name FROM consultant_question q JOIN connection_metadata c USING (connection_id) "
        "WHERE q.tenant_id = :t AND q.status = 'open' AND (CAST(:c AS TEXT) IS NULL OR q.connection_id = :c) "
        # most important first -- high impact, then rank, then as before
        "ORDER BY (q.impact = 'high') DESC, q.rank DESC, c.connection_name, q.created_at", {"t": tenant_id, "c": connection_id})


def open_count(tenant_id: str) -> int:
    return database.fetch_one("SELECT count(*) AS n FROM consultant_question WHERE tenant_id = :t AND status = 'open'",
                              {"t": tenant_id})["n"]


DONT_KNOW = ("dont_know", "don't know", "dont know", "?", "unknown", "skip")


def _letter_with_reason(raw: str, n_options: int):
    """'A - because ...' / 'B: ...' / 'C) ...' -> ('A', 'because ...') when A is a real option; else None."""
    import glossary_clarification
    letter, reason = glossary_clarification.split_answer(raw)
    if reason and len(letter) == 1 and letter.isalpha() and 0 <= ord(letter) - 65 < n_options:
        return letter, reason
    return None


def answer_question(tenant_id: str, question_id: str, answer: str, actor: str) -> Dict[str, Any]:
    """An option letter, free text, or "don't know" (the best guess is then kept as ASSUMED).
    Raises ValueError with a plain reason when the answer can't be used."""
    q = database.fetch_one("SELECT * FROM consultant_question WHERE question_id = :q AND tenant_id = :t",
                           {"q": question_id, "t": tenant_id})
    if not q:
        raise ValueError(f"no question {question_id}")
    if q["status"] != "open":
        raise ValueError(f"question {question_id} is already {q['status']}")
    raw = (answer or "").strip()
    if not raw:
        raise ValueError("empty answer")
    options = q["options"] if isinstance(q["options"], list) else json.loads(q["options"] or "[]")
    status = "answered"
    if raw.lower() in DONT_KNOW:
        guess = q.get("best_guess") or ""
        if len(guess) == 1 and guess.isalpha() and ord(guess.upper()) - 65 < len(options):
            guess = options[ord(guess.upper()) - 65]
        if not guess:
            raise ValueError("'don't know' needs a best guess to fall back on, and this question has none -- "
                             "give an answer, or leave it for someone who knows")
        status, text, raw = "assumed", guess, "dont_know"
    elif len(raw) == 1 and raw.isalpha():
        i = ord(raw.upper()) - 65
        if not (0 <= i < len(options)):
            raise ValueError(f"'{raw}' is not one of the options ({', '.join(chr(65 + k) for k in range(len(options))) or 'none'})")
        text, raw = options[i], raw.upper()
    elif _letter_with_reason(raw, len(options)):
        # "A - because ..." = option A, with the reason kept (as the glossary answers)
        letter, reason = _letter_with_reason(raw, len(options))
        text, raw = f"{options[ord(letter) - 65]} -- {reason}"[:1000], letter
    elif len(raw) < 2:
        raise ValueError("answer too short")
    else:
        text = raw[:1000]
    database.execute("UPDATE consultant_question SET status = :s, answer = :a, answer_text = :x, answered_by = :by, "
                     "answered_at = now() WHERE question_id = :q", {"s": status, "a": raw, "x": text, "by": actor,
                                                                   "q": question_id})
    clear_context_cache()
    import engagement
    engagement.answer_event(tenant_id, dict(database.fetch_one(
        "SELECT * FROM consultant_question WHERE question_id = :q", {"q": question_id})))
    if q.get("topic") == "conflict" and raw == "B":  # "the database is right" supersedes the old answer
        import question_rules
        question_rules.apply_conflict_outcomes(tenant_id, q["connection_id"])
        clear_context_cache()
    return {"status": status, "answer_text": text}


def latest(tenant_id: str, connection_id: str, status: Optional[str] = None) -> Optional[Dict[str, Any]]:
    return database.fetch_one(
        "SELECT * FROM consultant_business_model WHERE tenant_id = :t AND connection_id = :c "
        "AND (CAST(:s AS TEXT) IS NULL OR status = :s) ORDER BY created_at DESC LIMIT 1",
        {"t": tenant_id, "c": connection_id, "s": status})


def _explain_failure(exc: Exception, s: Dict[str, Any], key_source: Optional[str] = None) -> str:
    """say exactly what to fix, not just what broke.: name the key that was used."""
    msg = str(exc)
    low = msg.lower()
    if "openai_api_key" in low or "--api-key" in low or "credential-tenant" in low:
        return ("No key for the consultant model: store one for this workspace (AI Configuration, or "
                "setup_chat_provider.py --api-key-stdin), or set OPENAI_API_KEY in the app's .env -- then re-run.")
    if "401" in low or "invalid api key" in low or "incorrect api key" in low or "invalid header" in low:
        used = key_source or "the key it was given"
        fix = ("store it again for this workspace (setup_chat_provider.py --api-key-stdin)"
               if key_source and key_source.startswith("the key stored") else "correct OPENAI_API_KEY in the app's .env")
        return f"The consultant model rejected {used} (401): {fix}. Detail: {msg[:300]}"
    if "404" in low or "model" in low and "not found" in low:
        return f"Model '{s['model']}' was not found for this key. Check BYOD_CONSULTANT_MODEL. Detail: {msg[:300]}"
    if "timed out" in low or "timeout" in low:
        return (f"The consultant model did not answer within {s['timeout']}s. Raise BYOD_CONSULTANT_TIMEOUT "
                f"or lower BYOD_CONSULTANT_REASONING_EFFORT. Detail: {msg[:300]}")
    if "llm_mode" in low or "disabled" in low:
        return "LLM calls are disabled for this workspace (llm_mode). Enable them on the AI Configuration page."
    return f"The consultant call failed: {msg[:500]}"


def understand(tenant_id: str, connection_id: str, force: bool = False, actor: str = "system:consultant",
               call=None) -> Dict[str, Any]:
    """One connection. Returns {"status", "model_run_id", "reused"?, "error"?, "drops"?}."""
    import models
    s = models.settings_for(tenant_id, "understanding")
    dossier = build_dossier(tenant_id, connection_id)
    answers = settled_answers(tenant_id, connection_id)
    answer_ids = sorted(a["question_id"] for a in answers)
    prev = latest(tenant_id, connection_id, "ok")
    if prev and not force and prev["dossier_hash"] == dossier["_hash"] and prev["model"] == s["model"] \
            and sorted(prev.get("answers_used") or []) == answer_ids:
        return {"status": "ok", "model_run_id": prev["model_run_id"], "reused": True, "questions": 0}
    if not governance.llm_call_allowed(tenant_id, requires_samples=False):
        err = _explain_failure(ValueError("llm_mode disabled"), s)
        return {"status": "failed", "error": err,
                "model_run_id": _store(tenant_id, connection_id, dossier, "failed", s, error=err, actor=actor)}
    try:
        if call is None:
            # OPENAI_API_KEY, else the workspace's stored OpenAI chat key -- always the
            # consultant's OWN model and effort, never the workspace's bulk setting.
            call = _caller(tenant_id, s)
        result = _ask(call, SYSTEM, render_dossier(dossier) + render_answers(answers), max_tokens=s["max_tokens"], temperature=0.0,
                      log_context={"purpose": "consultant_understand", "table_id": None,
                                   "context_manifest": {"connection_id": connection_id, "dossier_hash": dossier["_hash"],
                                                        "dossier_tokens": dossier["_tokens"],
                                                        "sample_values": dossier["sample_values_included"]}})
        if result.get("finish_reason") == "length":
            raise ValueError(f"the answer was cut off at {s['max_tokens']} tokens -- raise BYOD_CONSULTANT_MAX_TOKENS")
        business_model, drops = validate(_parse(result.get("text", "")), dossier)
        if not business_model["entities"]:
            raise ValueError("the answer named no entity that exists in this connection")
    except Exception as exc:  # noqa: BLE001 -- recorded with the cause and the fix, never hidden
        err = _explain_failure(exc, s, getattr(call, "key_source", None))
        return {"status": "failed", "error": err,
                "model_run_id": _store(tenant_id, connection_id, dossier, "failed", s, error=err, actor=actor)}
    # the consultant named its master tables -> code fetches permitted samples -> SECOND LOOK.
    # The second look rewrites the whole answer, questions included; if it fails, the (valid) first reading stands.
    tokens = result.get("tokens") or 0
    cost = result.get("cost")
    masters = business_model.get("master_tables") or []
    master_data, second_look = None, "not needed (no master tables named)"
    if masters:
        master_data = fetch_master_data(tenant_id, connection_id, masters)
        if not master_data["shown"]:
            second_look = "not needed (nothing could be shown -- see withheld)"
        else:
            first = dict(business_model)
            try:
                r2 = _ask(call, SYSTEM + SECOND_LOOK_SYSTEM_NOTE,
                          render_dossier(dossier) + render_answers(answers) + "\n\nYOUR FIRST READING (JSON):\n"
                          + json.dumps(first) + render_master_data(master_data),
                          max_tokens=s["max_tokens"], temperature=0.0,
                          log_context={"purpose": "consultant_second_look", "table_id": None,
                                       "context_manifest": {"connection_id": connection_id,
                                                            "master_tables_shown": [e["table"] for e in master_data["shown"]],
                                                            "master_tables_withheld": master_data["withheld"]}})
                tokens += r2.get("tokens") or 0
                cost = None if cost is None or r2.get("cost") is None else cost + r2["cost"]
                if r2.get("finish_reason") == "length":
                    raise ValueError(f"cut off at {s['max_tokens']} tokens")
                second, drops2 = validate(_parse(r2.get("text", "")), dossier)
                if not second["entities"]:
                    raise ValueError("the second look named no entity that exists")
                second["master_tables"] = masters  # what it asked for, from the first reading
                business_model, drops = second, drops + [f"(second look) {d}" for d in drops2]
                second_look = "ok"
            except Exception as exc:  # noqa: BLE001
                second_look = f"failed, first reading kept: {str(exc).splitlines()[0][:200]}"
    _CONTEXT_CACHE.pop((tenant_id, connection_id), None)
    questions = business_model.pop("questions", [])
    validation = {"dropped": drops, "second_look": second_look}
    if master_data:
        validation["master_data"] = {
            "shown": [{"table": e["table"], "label_column": e["label_column"], "labels": len(e["labels"]),
                       "labels_complete": e["labels_complete"], "example_rows": len(e["example_rows"]),
                       "columns_shown": e["columns_shown"], "columns_withheld": e["columns_withheld"]}
                      for e in master_data["shown"]],
            "withheld": master_data["withheld"]}
    rid = _store(tenant_id, connection_id, dossier, "ok", s, business_model=business_model,
                 validation=validation, tokens=tokens, cost=cost, actor=actor, answers_used=answer_ids)
    n = _save_questions(tenant_id, connection_id, rid, questions)
    return {"status": "ok", "model_run_id": rid, "drops": drops, "questions": n, "second_look": second_look,
            "master_shown": [e["table"] for e in (master_data or {}).get("shown", [])]}


def _caller(tenant_id: str, s: Dict[str, Any]):
    """(/ .4; default -- reverses order): the workspace's stored OpenAI chat
    key first, OPENAI_API_KEY from the environment only when the workspace has none. The caller carries
    `key_source` -- which key, by its source and last four characters -- for every error message."""
    import ai_keys
    import chat_llm
    api_key, source = None, None
    try:
        cfg = chat_llm.get_active_chat_config(tenant_id)
        if cfg.get("provider") == "ollama":
            # a local open-source model chosen for this workspace -- no key, no cost; its own
            # model name (the consultant's cloud model setting does not apply to it)
            def _local(system, user, max_tokens=300, temperature=0.2, log_context=None, response_format=None):
                return chat_llm.call_chat_with_credentials(
                    None, cfg["model"], system, user, max_tokens, temperature, "ollama", cfg["endpoint"],
                    log_context=log_context, log_tenant_id=tenant_id, timeout=max(s.get("timeout") or 0, 600),
                    **({"response_format": response_format} if response_format else {}))
            _local.key_source = f"the local model {cfg['model']} on this machine (no key)"
            return _local
        if cfg.get("provider") in ai_keys.HOSTED and cfg.get("provider") != "openai" and \
                ai_keys.for_sending(cfg.get("api_key")):
            # (A11): a hosted provider chosen by name (DeepSeek ...) -- ITS address and the
            # model chosen for it (the consultant's OpenAI model setting does not apply to another provider)
            hkey = ai_keys.for_sending(cfg["api_key"])

            def _hosted(system, user, max_tokens=300, temperature=0.2, log_context=None, response_format=None):
                return chat_llm.call_chat_with_credentials(
                    hkey, cfg["model"], system, user, max_tokens, temperature, cfg["provider"], cfg["endpoint"],
                    log_context=log_context, log_tenant_id=tenant_id, timeout=max(s.get("timeout") or 0, 120),
                    **({"response_format": response_format} if response_format else {}))
            _hosted.key_source = (f"the {cfg['provider']} key stored for this workspace (AI Configuration), "
                                  f"{ai_keys.tail(hkey)}")
            return _hosted
        if cfg.get("provider") == "openai" and ai_keys.for_sending(cfg.get("api_key")):
            api_key = ai_keys.for_sending(cfg["api_key"])
            source = f"the key stored for this workspace (AI Configuration), {ai_keys.tail(api_key)}"
    except Exception:  # noqa: BLE001 -- no stored config: fall through to the environment
        api_key = None
    if not api_key and ai_keys.for_sending(os.environ.get("OPENAI_API_KEY")):
        api_key = ai_keys.for_sending(os.environ["OPENAI_API_KEY"])
        source = f"OPENAI_API_KEY from the app's environment (.env), {ai_keys.tail(api_key)}"
    call = chat_llm.resolve_caller(api_key=api_key, model=s["model"], reasoning_effort=s["reasoning_effort"],
                                   timeout=s["timeout"], log_tenant_id=tenant_id)
    call.key_source = source
    return call


def refine(tenant_id: str, connection_id: str, actor: str = "system:consultant", call=None,
           force: bool = False) -> Dict[str, Any]:
    """re-read the understanding with the business's answers. Only when there are answers
    the newest understanding has not taken into account yet; asks nothing new. `force` refines again
    even when every answer is already taken into account -- the CLI accepted --force before but never passed it."""
    import models
    s = models.settings_for(tenant_id, "understanding")
    answers = settled_answers(tenant_id, connection_id)
    answer_ids = sorted(a["question_id"] for a in answers)
    prev = latest(tenant_id, connection_id, "ok")
    if not prev:
        return {"status": "skipped", "reason": "no understanding yet"}
    dossier = build_dossier(tenant_id, connection_id)
    # new EVIDENCE (e.g. the query history the business provided with its answers) is also a
    # reason to re-read -- not only new answers
    same_evidence = prev.get("dossier_hash") == dossier["_hash"]
    if not answers or (not force and sorted(prev.get("answers_used") or []) == answer_ids and same_evidence):
        return {"status": "ok", "model_run_id": prev["model_run_id"], "reused": True}
    before = prev["business_model"] if not isinstance(prev["business_model"], str) else json.loads(prev["business_model"])
    user = (render_dossier(dossier) + "\n\nYOUR EARLIER UNDERSTANDING (JSON):\n" + json.dumps(before)
            + render_answers(answers))
    try:
        call = call or _caller(tenant_id, s)
        result = _ask(call, REFINE_SYSTEM, user, max_tokens=s["max_tokens"], temperature=0.0,
                      log_context={"purpose": "consultant_refine", "table_id": None,
                                   "context_manifest": {"connection_id": connection_id, "answers": answer_ids}})
        if result.get("finish_reason") == "length":
            raise ValueError(f"the answer was cut off at {s['max_tokens']} tokens -- raise BYOD_CONSULTANT_MAX_TOKENS")
        business_model, drops = validate(_parse(result.get("text", "")), dossier)
        business_model.pop("questions", None)  # a refine pass asks nothing new
        if not business_model["entities"]:
            raise ValueError("the answer named no entity that exists in this connection")
    except Exception as exc:  # noqa: BLE001
        err = _explain_failure(exc, s, getattr(call, "key_source", None))
        return {"status": "failed", "error": err,
                "model_run_id": _store(tenant_id, connection_id, dossier, "failed", s, error=err, actor=actor,
                                       pass_="refine", answers_used=answer_ids)}
    _CONTEXT_CACHE.pop((tenant_id, connection_id), None)
    rid = _store(tenant_id, connection_id, dossier, "ok", s, business_model=business_model,
                 validation={"dropped": drops}, tokens=result.get("tokens"), cost=result.get("cost"), actor=actor,
                 pass_="refine", answers_used=answer_ids)
    return {"status": "ok", "model_run_id": rid, "drops": drops}


# ---------------------------------------------------------------------------
# master data -- read what the consultant asked for, under the usual gates
# ---------------------------------------------------------------------------
def _read_master(table_row: Dict[str, Any], cols: List[str], label: Optional[str]) -> Dict[str, Any]:
    """Example rows (the permitted columns) and the label column's distinct values, from wherever the data lives
    (metadata.resolve_table_read_target -- the same resolution profiling uses)."""
    import metadata
    import profiling
    target = metadata.resolve_table_read_target(table_row)
    kind = target["kind"]
    if kind == "sql":
        from sqlalchemy import text as sqltext
        engine = target["engine"]
        q = lambda c: profiling._quote_col(c, engine.dialect.name)  # noqa: E731
        with engine.connect() as conn:
            rows = conn.execute(sqltext(f"SELECT {', '.join(q(c) for c in cols)} FROM {target['physical_name']} "
                                        f"LIMIT {MASTER_EXAMPLE_ROWS}")).mappings().all()
            labels = []
            if label:
                labels = [r[0] for r in conn.execute(sqltext(
                    f"SELECT DISTINCT {q(label)} FROM {target['physical_name']} WHERE {q(label)} IS NOT NULL "
                    f"ORDER BY 1 LIMIT {MASTER_MAX_LABELS + 1}")).fetchall()]
        return {"rows": [dict(r) for r in rows], "labels": labels}
    if kind == "duckdb_file":
        import duckdb
        reader = f"read_parquet('{target['path']}')" if target["format"] != "csv" else f"read_csv_auto('{target['path']}')"
        q = lambda c: profiling._quote_col(c, "duckdb")  # noqa: E731
        con = duckdb.connect(database=":memory:")
        try:
            cur = con.execute(f"SELECT {', '.join(q(c) for c in cols)} FROM {reader} LIMIT {MASTER_EXAMPLE_ROWS}")
            names = [d[0] for d in cur.description]
            rows = [dict(zip(names, r)) for r in cur.fetchall()]
            labels = [r[0] for r in con.execute(
                f"SELECT DISTINCT {q(label)} FROM {reader} WHERE {q(label)} IS NOT NULL ORDER BY 1 "
                f"LIMIT {MASTER_MAX_LABELS + 1}").fetchall()] if label else []
        finally:
            con.close()
        return {"rows": rows, "labels": labels}
    # iceberg: only a whole-table read exists -- allowed only for small master tables
    rc = database.fetch_one(
        "SELECT max(attribute_value) AS n FROM profiling_results WHERE table_id = :t AND attribute_id = 'row_count'",
        {"t": table_row["table_id"]})
    n = int(float(rc["n"])) if rc and rc["n"] else None
    if n is None or n > MASTER_FULL_READ_MAX_ROWS:
        raise ValueError(f"stored as Iceberg and {'of unknown size' if n is None else f'{n} rows'} -- only small "
                         f"Iceberg tables (<= {MASTER_FULL_READ_MAX_ROWS} rows) are sampled")
    df = metadata.fetch_table_dataframe(table_row)
    labels = sorted({v for v in df[label].dropna().tolist()})[:MASTER_MAX_LABELS + 1] if label else []
    return {"rows": df[cols].head(MASTER_EXAMPLE_ROWS).to_dict("records"), "labels": labels}


def fetch_master_data(tenant_id: str, connection_id: str, masters: List[Dict[str, Any]]) -> Dict[str, Any]:
    """For each table the consultant named: only columns permitted to show values (the SAME gate as descriptions:
    workspace consent + the column's description_generation approval), capped. Never raises -- a table that
    can't be read is listed as withheld with the reason."""
    shown, withheld, used = [], [], 0
    samples_ok = governance.sample_data_allowed(tenant_id) and governance.llm_call_allowed(tenant_id, requires_samples=True)
    for m in masters:
        if not samples_ok:
            withheld.append({"table": m["table"], "reason": "sample data is not allowed for this workspace"})
            continue
        t = database.fetch_one("SELECT * FROM table_metadata WHERE tenant_id = :tid AND connection_id = :c "
                               "AND table_name = :n AND active_flag = TRUE", {"tid": tenant_id, "c": connection_id,
                                                                              "n": m["table"]})
        if not t:
            withheld.append({"table": m["table"], "reason": "not an active table"})
            continue
        all_cols = [r["column_name"] for r in database.fetch_all(
            "SELECT column_name FROM column_metadata WHERE table_id = :t ORDER BY ordinal_position", {"t": t["table_id"]})]
        allowed = [c for c in all_cols if governance.is_ai_usable(t["table_id"], c, "description_generation")]
        if not allowed:
            withheld.append({"table": m["table"], "reason": "no column of it is permitted to show values"})
            continue
        label = m.get("label_column") if m.get("label_column") in allowed else None
        label_withheld = m.get("label_column") if m.get("label_column") and not label else None
        cols = ([label] if label else []) + [c for c in allowed if c != label][:MASTER_MAX_COLUMNS - (1 if label else 0)]
        try:
            got = _read_master(dict(t), cols, label)
        except Exception as exc:  # noqa: BLE001 -- one unreadable table never stops the consultant
            withheld.append({"table": m["table"], "reason": f"could not be read: {str(exc).splitlines()[0][:160]}"})
            continue
        cut = lambda v: str(v)[:MAX_VALUE_CHARS]  # noqa: E731
        rows = [{k: cut(v) for k, v in r.items() if v is not None} for r in got["rows"]]
        labels = [cut(v) for v in got["labels"][:MASTER_MAX_LABELS]]
        entry = {"table": m["table"], "why": m.get("why", ""), "label_column": label, "labels": labels,
                 "labels_complete": len(got["labels"]) <= MASTER_MAX_LABELS, "example_rows": rows,
                 "columns_shown": cols, "columns_withheld": len(all_cols) - len(allowed),
                 "label_withheld": label_withheld}
        size = len(json.dumps(entry))
        if used + size > MASTER_MAX_CHARS:
            withheld.append({"table": m["table"], "reason": "size limit for master data reached"})
            continue
        used += size
        shown.append(entry)
    return {"shown": shown, "withheld": withheld}


def render_master_data(md: Dict[str, Any]) -> str:
    if not md or not (md.get("shown") or md.get("withheld")):
        return ""
    lines = ["\nMASTER DATA YOU ASKED FOR (samples):"]
    for e in md["shown"]:
        head = f"  TABLE {e['table']}"
        if e["columns_withheld"]:
            head += f" ({e['columns_withheld']} column(s) withheld by data governance)"
        if e.get("label_withheld"):
            head += f" -- the name column you asked for, {e['label_withheld']}, is withheld by data governance"
        lines.append(head)
        if e["label_column"]:
            more = "" if e["labels_complete"] else f" ... (more than {MASTER_MAX_LABELS})"
            lines.append(f"    all {e['label_column']} values: " + "; ".join(e["labels"]) + more)
        for r in e["example_rows"]:
            lines.append("    row: " + "; ".join(f"{k}={v}" for k, v in r.items()))
    for w in md["withheld"]:
        lines.append(f"  TABLE {w['table']}: not shown -- {w['reason']}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# the consultant LEADS -- its understanding is handed to
# later LLM steps (descriptions first) as a short context note.
# ---------------------------------------------------------------------------
_CONTEXT_CACHE: Dict[Tuple[str, str], Optional[Dict[str, Any]]] = {}
MAX_CONTEXT_CHARS = 1600


def _business_model_for(tenant_id: str, connection_id: str) -> Optional[Dict[str, Any]]:
    key = (tenant_id, connection_id)
    if key not in _CONTEXT_CACHE:
        row = latest(tenant_id, connection_id, "ok")
        bm = None
        if row:
            bm = row["business_model"] if not isinstance(row["business_model"], str) else json.loads(row["business_model"])
        _CONTEXT_CACHE[key] = bm
    return _CONTEXT_CACHE[key]


def business_context(tenant_id: str, table_id: str, column_name: Optional[str] = None) -> str:
    """A short, plain-text note of what the consultant concluded that is
    relevant to ONE table (and column): the business, the entity this table
    holds, how that entity relates to others, and whether this column is one
    of the key measures/dimensions/columns. "" when there is no understanding
    for the connection -- callers then behave exactly as before."""
    t = database.fetch_one("SELECT table_name, connection_id FROM table_metadata WHERE table_id = :x", {"x": table_id})
    if not t:
        return ""
    bm = _business_model_for(tenant_id, t["connection_id"])
    if not bm:
        return ""
    tname = t["table_name"]
    parts = [f"Business context (from the consultant's understanding of this data): {bm.get('domain', '')}."]
    summary = (bm.get("summary") or "").strip()
    if summary:
        parts.append(summary[:300].rsplit(" ", 1)[0] + ("..." if len(summary) > 300 else ""))
    ents = [e for e in bm.get("entities") or [] if tname in (e.get("tables") or [])]
    for e in ents[:2]:
        parts.append(f"Table '{tname}' holds the entity '{e['name']}': {e.get('description', '')}")
        rels = [r for r in bm.get("relationships") or [] if e["name"] in (r.get("from_entity"), r.get("to_entity"))]
        for r in rels[:3]:
            parts.append(f"{r['from_entity']} -> {r['to_entity']}: {r.get('meaning', '')}")
    if column_name:
        ref = f"{tname}.{column_name}".lower()
        for m in bm.get("key_measures") or []:
            if (m.get("column") or "").lower() == ref:
                parts.append(f"This column is a key measure: '{m['name']}' ({m.get('aggregation') or 'aggregated'}).")
            elif ref in [c.lower() for c in m.get("columns") or []]:
                parts.append(f"This column is part of the key measure '{m['name']}' = "
                             f"{m.get('aggregation') or 'aggregated'}({m.get('expression')}).")
        for d in bm.get("key_dimensions") or []:
            if (d.get("column") or "").lower() == ref:
                parts.append(f"This column is a key dimension: '{d['name']}'.")
        for e in ents:
            if ref in [c.lower() for c in e.get("key_columns") or []]:
                parts.append(f"This column is a key column of '{e['name']}'.")
    # what the business confirmed about this table (or column), and the connection as a whole
    for a in settled_answers(tenant_id, t["connection_id"]):
        subj = (a["subject"] or "").lower()
        if subj and not (subj == tname.lower() or (column_name and subj == f"{tname}.{column_name}".lower())
                         or (not column_name and subj.startswith(tname.lower() + "."))):
            continue
        label = "Confirmed by the business" if a["status"] == "answered" else "Assumed (not confirmed)"
        parts.append(f"{label}: {a['question']} -> {a['answer_text']}")
    text = " ".join(p.strip() for p in parts if p.strip())
    return text[:MAX_CONTEXT_CHARS]


def column_roles(tenant_id: str, table_id: str) -> Dict[str, str]:
    """each column's role in the consultant's understanding
    (key measure / key dimension / key column of an entity), for ONE table in one
    lookup -- used by the per-table describer instead of a context note per column."""
    t = database.fetch_one("SELECT table_name, connection_id FROM table_metadata WHERE table_id = :x", {"x": table_id})
    if not t:
        return {}
    bm = _business_model_for(tenant_id, t["connection_id"])
    if not bm:
        return {}
    prefix = t["table_name"].lower() + "."
    roles: Dict[str, List[str]] = {}

    def add(ref, text):
        if isinstance(ref, str) and ref.lower().startswith(prefix):
            roles.setdefault(ref.split(".", 1)[1], []).append(text)
    for m in bm.get("key_measures") or []:
        if m.get("expression"):
            for c in m.get("columns") or []:
                add(c, f"consultant: part of key measure '{m.get('name')}' = "
                       f"{m.get('aggregation') or 'aggregated'}({m['expression']})")
        else:
            add(m.get("column"), f"consultant: key measure '{m.get('name')}' ({m.get('aggregation') or 'aggregated'})")
    for d in bm.get("key_dimensions") or []:
        add(d.get("column"), f"consultant: key dimension '{d.get('name')}'")
    for e in bm.get("entities") or []:
        for c in e.get("key_columns") or []:
            add(c, f"consultant: key column of '{e.get('name')}'")
    return {k: "; ".join(v) for k, v in roles.items()}


def clear_context_cache() -> None:
    _CONTEXT_CACHE.clear()


# ---------------------------------------------------------------------------
# 3. Report
# ---------------------------------------------------------------------------
def render_report(row: Dict[str, Any]) -> str:
    d = row["dossier"] if not isinstance(row["dossier"], str) else json.loads(row["dossier"])
    head = (f"# {d['connection']['name']}\n{len(d['tables'])} tables, {len(d['relationships'])} relationships, "
            f"dossier {row.get('dossier_tokens') or '?'} tokens, real values for {d.get('values_columns', 0)} of "
            f"{sum(len(t['columns']) for t in d['tables'])} columns.\n"
            f"Run {row['model_run_id']} at {row['created_at']} -- model {row.get('model')} ({row.get('reasoning_effort')}), status {row['status']}.")
    if row["status"] == "failed":
        return head + f"\n\nNOT UNDERSTOOD YET. What to fix: {row.get('error')}"
    if row["status"] != "ok":
        return head
    bm = row["business_model"] if not isinstance(row["business_model"], str) else json.loads(row["business_model"])
    out = [head, f"\n## {bm['domain']}\n{bm['summary']}", "\n## Entities"]
    for e in bm["entities"]:
        c = f" (confidence {e['confidence']:.0%})" if e.get("confidence") is not None else ""
        if e.get("added_from_relationship"):
            c += " (named only in a relationship)"
        out.append(f"- **{e['name']}**{c}: {e['description']}\n  tables: {', '.join(e['tables'])}"
                   + (f"; key columns: {', '.join(e['key_columns'])}" if e["key_columns"] else ""))
    if bm["relationships"]:
        out.append("\n## How they relate")
        out += [f"- {r['from_entity']} -> {r['to_entity']}: {r['meaning']}" + (f" (via {', '.join(r['via'])})" if r["via"] else "")
                for r in bm["relationships"]]
    if bm["key_measures"]:
        out.append("\n## Key measures")
        out += [f"- {m['name']}: {m.get('aggregation') or '?'}({m.get('column') or m.get('expression')}) -- {m['why']}"
                for m in bm["key_measures"]]
    if bm["key_dimensions"]:
        out.append("\n## Key dimensions")
        out += [f"- {m['name']}: {m['column']} -- {m['why']}" for m in bm["key_dimensions"]]
    for key, title in (("headline_questions", "Questions people will likely ask"),
                       ("uncertainties", "What it could not tell"), ("data_notes", "Data notes")):
        if bm.get(key):
            out.append(f"\n## {title}")
            out += [f"- {x}" for x in bm[key]]
    v = row.get("validation") or {}
    v = json.loads(v) if isinstance(v, str) else v
    md = v.get("master_data") or {}
    if md.get("shown") or md.get("withheld"):
        out.append(f"\n## Master data it looked at (second look: {v.get('second_look')})")
        out += [f"- {e['table']}: {e['example_rows']} example row(s)"
                + (f", {e['labels']} {e['label_column']} value(s){'' if e['labels_complete'] else '+'}" if e["label_column"] else "")
                + (f"; {e['columns_withheld']} column(s) withheld" if e["columns_withheld"] else "")
                for e in md.get("shown", [])]
        out += [f"- {w['table']}: not shown -- {w['reason']}" for w in md.get("withheld", [])]
    if v.get("dropped"):
        out.append("\n## Dropped by validation (the model named something that does not exist)")
        out += [f"- {x}" for x in v["dropped"]]
    return "\n".join(out)


# ---------------------------------------------------------------------------
# the questions workbook (the UI page is the other way to answer)
# ---------------------------------------------------------------------------
QUESTION_SHEET = "Consultant Questions"
QUERY_SHEET = "Query History"
QUERY_HEADERS = ["connection", "query (SQL)", "why it is used (short summary)", "how often (optional)"]
QUESTION_HEADERS = ["question_id", "connection", "about", "topic", "question", "why it matters", "options",
                    "consultant's best guess", "answer"]


def generate_question_workbook(path: str, tenant_id: str) -> int:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    wb = Workbook()
    ws = wb.active
    ws.title = QUESTION_SHEET
    ws.append(QUESTION_HEADERS)
    for c in ws[1]:
        c.font = Font(bold=True)
    qs = open_questions(tenant_id)
    for q in qs:
        options = q["options"] if isinstance(q["options"], list) else json.loads(q["options"] or "[]")
        ws.append([q["question_id"], q["connection_name"], q["subject"] or "(the whole connection)", q["topic"],
                   q["question"], q["why"], "\n".join(f"{chr(65 + i)}: {o}" for i, o in enumerate(options)),
                   q["best_guess"] or "", ""])
    for col, width in zip("ABCDEFGHI", (18, 28, 32, 11, 60, 45, 45, 22, 24)):
        ws.column_dimensions[col].width = width
    for row in ws.iter_rows(min_row=2):
        for c in row:
            c.alignment = Alignment(wrap_text=True, vertical="top")
        row[8].fill = PatternFill("solid", fgColor="FFF2CC")
    # the business provides its query history here, with why each query is used
    qh = wb.create_sheet(QUERY_SHEET)
    qh.append(QUERY_HEADERS)
    for c in qh[1]:
        c.font = Font(bold=True)
    for col, width in zip("ABCD", (30, 90, 60, 16)):
        qh.column_dimensions[col].width = width
    names = [c["connection_name"] for c in governance.list_active_source_connections(tenant_id)]
    if names:
        from openpyxl.worksheet.datavalidation import DataValidation
        dv = DataValidation(type="list", formula1='"' + ",".join(n.replace('"', "") for n in names)[:250] + '"',
                            allow_blank=True)
        qh.add_data_validation(dv)
        dv.add("A2:A2000")
    notes = wb.create_sheet("How to answer")
    for line in ("The consultant read your data and could not settle these questions from the data alone.",
                 "Answer in the yellow 'answer' column with ONE of:",
                 "  - an option letter (A, B, C ...)",
                 "  - your own answer in words",
                 "  - don't know  (the consultant's best guess is then kept, marked as NOT confirmed)",
                 "Leave a row blank to answer it later -- the run stays paused until every question is answered.",
                 "You can also answer on the Business Understanding page instead of this file.",
                 "",
                 f"Sheet '{QUERY_SHEET}' (optional): paste the queries your team runs against these databases -- one per "
                 "row -- with a short summary of WHY it is used (e.g. 'monthly headcount report for HR').",
                 "  - connection: optional; left blank, it is worked out from the tables the query names",
                 "  - how often: optional (e.g. 30 for a daily report); blank counts as once",
                 "  - values in the queries (names, numbers, dates) are removed before anything is kept; only the "
                 "query's shape and your reason are used"):
        notes.append([line])
    notes.column_dimensions["A"].width = 110
    wb.save(path)
    return len(qs)


def apply_question_workbook(path: str, tenant_id: str, actor: str) -> Dict[str, Any]:
    from openpyxl import load_workbook
    wb = load_workbook(path, read_only=True, data_only=True)
    if QUESTION_SHEET not in wb.sheetnames:
        raise ValueError(f"no '{QUESTION_SHEET}' sheet in {os.path.basename(path)}")
    rows = list(wb[QUESTION_SHEET].iter_rows(values_only=True))
    head = [str(h or "").strip() for h in rows[0]] if rows else []
    if "question_id" not in head or "answer" not in head:
        raise ValueError("the sheet must keep its 'question_id' and 'answer' columns")
    qi, ai = head.index("question_id"), head.index("answer")
    applied, blank, failed = 0, 0, []
    for r in rows[1:]:
        qid = str(r[qi] or "").strip()
        ans = str(r[ai] or "").strip() if ai < len(r) else ""
        if not qid:
            continue
        if not ans:
            blank += 1
            continue
        try:
            answer_question(tenant_id, qid, ans, actor)
            applied += 1
        except ValueError as exc:
            failed.append(f"{qid}: {exc}")
    result = {"applied": applied, "blank": blank, "failed": failed}
    if QUERY_SHEET in wb.sheetnames:
        qrows = list(wb[QUERY_SHEET].iter_rows(values_only=True))
        qhead = [str(h or "").strip().lower() for h in qrows[0]] if qrows else []

        def col(name):
            return next((i for i, h in enumerate(qhead) if h.startswith(name)), None)
        ci, qi2, wi, hi = col("connection"), col("query"), col("why"), col("how often")
        if qi2 is not None:
            items = [{"connection": r[ci] if ci is not None and ci < len(r) else None, "query": r[qi2],
                      "why": r[wi] if wi is not None and wi < len(r) else None,
                      "how_often": r[hi] if hi is not None and hi < len(r) else None}
                     for r in qrows[1:] if qi2 < len(r) and r[qi2] and str(r[qi2]).strip()]
            if items:
                import source_evidence
                result["query_history"] = source_evidence.add_user_queries(tenant_id, items, actor)
    return result


def _query_history_line(q: Dict[str, Any]) -> str:
    """what the Query History sheet contributed, in one line."""
    line = (f"Query history: {q['added']} new and {q['updated']} updated query(ies) for {len(q['connections'])} "
            f"connection(s)")
    if q["no_reason"]:
        line += f"; {q['no_reason']} without a 'why' (kept -- a reason helps the consultant most)"
    if q["unmatched"]:
        line += f"; {len(q['unmatched'])} did not name any known table and were NOT used: " + " | ".join(q["unmatched"][:3])
    return line + "."


def _connections(tenant_id: str, connection_id: Optional[str]) -> List[Dict[str, Any]]:
    if connection_id:
        return [governance.require_active_connection(connection_id, tenant_id)]
    return governance.list_active_source_connections(tenant_id)


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="LLM Consultant, Phase 1: understand the business (read-only). DECISIONS.md #240.")
    sub = p.add_subparsers(dest="cmd", required=True)
    for name in ("dossier", "understand", "report", "refine"):
        s = sub.add_parser(name)
        s.add_argument("--tenant-id", required=True)
        s.add_argument("--connection-id", default=None)
        if name in ("understand", "refine"):
            s.add_argument("--force", action="store_true", help="re-run even if the dossier and model are unchanged")
            s.add_argument("--yes", action="store_true", help="skip the cost confirmation")
            s.add_argument("--actor", default="system:consultant")
    s = sub.add_parser("questions-open", help="#245: JSON {'open': n}")
    s.add_argument("--tenant-id", required=True)
    s = sub.add_parser("questions-template", help="#245: write the questions workbook")
    s.add_argument("--tenant-id", required=True)
    s.add_argument("--output", required=True)
    s = sub.add_parser("questions-apply", help="#245: read answers from the workbook (exit 3 if some were invalid)")
    s.add_argument("--tenant-id", required=True)
    s.add_argument("--file", required=True)
    s.add_argument("--actor", required=True)
    a = p.parse_args(argv)
    if a.cmd == "questions-open":
        print(json.dumps({"open": open_count(a.tenant_id)}))
        return 0
    if a.cmd == "questions-template":
        n = generate_question_workbook(a.output, a.tenant_id)
        print(f"Wrote {n} open question(s) to {a.output}")
        return 0
    if a.cmd == "questions-apply":
        try:
            r = apply_question_workbook(a.file, a.tenant_id, a.actor)
        except (ValueError, OSError) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1
        for f in r["failed"]:
            print(f"  NOT applied: {f}")
        print(f"{r['applied']} answer(s) applied, {r['blank']} left blank, {len(r['failed'])} invalid.")
        if r.get("query_history"):
            print(_query_history_line(r["query_history"]))
        return 3 if r["failed"] else 0
    try:
        conns = _connections(a.tenant_id, a.connection_id)
    except (ValueError, governance.ConnectionUnavailableError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    if not conns:
        print("No active source connections."); return 0
    if a.cmd == "dossier":
        total = 0
        for c in conns:
            d = build_dossier(a.tenant_id, c["connection_id"])
            total += d["_tokens"]
            cols = sum(len(t["columns"]) for t in d["tables"])
            print(f"{c['connection_name']}: {len(d['tables'])} tables, {cols} columns, {len(d['relationships'])} "
                  f"relationships, real values for {d['values_columns']} of {cols} columns"
                  f"{'' if d['sample_consent'] else ' (sample consent is OFF)'} "
                  f"-> {d['_tokens']:,} tokens (hash {d['_hash'][:12]})")
        print(f"TOTAL: {total:,} tokens across {len(conns)} connection(s)")
        return 0
    if a.cmd == "understand":
        import models
        s = models.settings_for(a.tenant_id, "understanding")     # what will really be called
        if not a.yes:
            ans = input(f"About to call {s['model']} ({s['reasoning_effort']}) once per connection for "
                        f"{len(conns)} connection(s). Type 'yes' to continue: ")
            if ans.strip().lower() != "yes":
                print("Skipped."); return 0
        failed = 0
        for c in conns:
            r = understand(a.tenant_id, c["connection_id"], force=a.force, actor=a.actor)
            if r["status"] == "ok":
                note = " (unchanged -- reused the stored answer)" if r.get("reused") else \
                       (f", {len(r.get('drops') or [])} reference(s) dropped by validation" if r.get("drops") else "")
                qn = f"; {r['questions']} question(s) for the business" if r.get("questions") else ""
                if r.get("master_shown"):
                    qn += f"; looked at master data of {len(r['master_shown'])} table(s)"
                print(f"{c['connection_name']}: understood{note}{qn}")
            else:
                failed += 1
                print(f"{c['connection_name']}: NOT understood -- {r['error']}")
        return 1 if failed else 0
    if a.cmd == "refine":
        failed = 0
        for c in conns:
            r = refine(a.tenant_id, c["connection_id"], actor=a.actor, force=a.force)
            if r["status"] == "failed":
                failed += 1
                print(f"{c['connection_name']}: NOT refined -- {r['error']}")
            elif r["status"] == "ok" and not r.get("reused"):
                print(f"{c['connection_name']}: understanding updated with the business's answers")
            else:
                print(f"{c['connection_name']}: nothing new to take into account")
        return 1 if failed else 0
    for c in conns:
        row = latest(a.tenant_id, c["connection_id"])
        print(render_report(row) if row else f"# {c['connection_name']}\nNot analysed yet -- run: consultant.py understand")
        print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
