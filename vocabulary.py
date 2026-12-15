"""
vocabulary.py -- (Phase 2 Block 2). The consultant drafts the
business VOCABULARY for a connection -- built on what it already established,
not from scratch:

  * its own KEY MEASURES (column or formula + aggregation) and KEY DIMENSIONS
    (Stage 2, refined with the business's answers) are the backbone;
  * for each, one model call per connection adds the business TERM, a
    DEFINITION (required -- Stage 5 showed a measure without one is rightly
    rejected), SYNONYMS (incl. the short everyday word), the FILTERS the
    measure needs as structured conditions ("<flag column> = true"), and -- only
    where the meaning truly matches -- the pre-built PACK term it borrows;
  * reusable business CONDITIONS ("Active Employee", "Current department
    assignment") come from the measures' filters, the business's answers, the
    source's evidence and query history -- not from per-column not-null checks

CODE decides what is kept (principle: the model proposes, code checks): every
measure/dimension must be one the consultant established; every column must
exist in that table; filter operators come from a fixed list and values are
bound parameters (never raw SQL); a pack term must be one of the candidates
offered; and every formula is TEST-RUN on the source, read-only, with a time
limit -- a formula that fails is marked `check_failed` with the error, never
silently kept.

A DRAFT only (table `vocabulary_draft`): nothing here is used for answering
until the business signs it off (Block 4). The model reads its role and the
journal briefing and the run is journalled with its numbers.

Usage:
    python vocabulary.py draft --tenant-id <t> [--connection-id <c>] --yes
    python vocabulary.py show  --tenant-id <t> --connection-id <c>
"""
from __future__ import annotations

import argparse
import json

import sqlglot
import re
import sys
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import text

import database
import editions
import governance

AGGREGATIONS = {"sum": "SUM({x})", "avg": "AVG({x})", "count": "COUNT({x})", "min": "MIN({x})", "max": "MAX({x})",
                "count_distinct": "COUNT(DISTINCT {x})"}
FILTER_OPS = {"=": "=", "<>": "<>", "!=": "<>", ">": ">", ">=": ">=", "<": "<", "<=": "<=",
              "is_null": "IS NULL", "is_not_null": "IS NOT NULL", "in": "IN"}
MIN_DEFINITION = 20          # characters -- a definition shorter than this says nothing
MAX_SYNONYMS = 8
MAX_PACK_CANDIDATES = 5
TEST_TIMEOUT_MS = 20000
REQUIRED = ("vocabulary_draft", "consultant_business_model", "engagement_journal")


SYSTEM = (
    "You are the data consultant who already studied this connection (your understanding, its key measures and "
    "key dimensions, the business's confirmed answers and the evidence from the source are given). Now draft the "
    "business vocabulary. For EACH key measure and EACH key dimension listed, give:\n"
    "- term: the business name people use (Title Case, no table or column names);\n"
    "- definition: 1-3 plain sentences saying exactly what it is -- for a measure: what is counted/summed, over "
    "which rows, in which unit;\n"
    "- synonyms: 3-6 everyday words or phrases people would type, including at least one SHORT colloquial word;\n"
    "- filters (measures only, may be empty): the conditions the measure needs, as structured items "
    "{\"column\": \"<column of the SAME table>\", \"op\": \"=|<>|>|>=|<|<=|is_null|is_not_null|in\", \"value\": ...} -- "
    "use the business's confirmed answers and the evidence (e.g. 'NULL = current' -> is_null);\n"
    "- latest_per (measures only, optional): when the measure must use only the LATEST row per entity in a history "
    "table (e.g. each employee's current pay rate), {\"key\": \"<column identifying the entity>\", \"order_by\": "
    "\"<date/sequence column>\"} -- both in the measure's own table; otherwise null. The definition and the formula "
    "must say the same thing;\n"
    "- pack_term_id: the id of ONE offered pre-built term ONLY if its meaning truly matches, else null.\n"
    "Also list reusable business CONDITIONS the business relies on (e.g. an active or current state), each with "
    "term, definition, synonyms, table and filters -- ONLY from confirmed answers, evidence, query history or your "
    "measures' filters; never generic 'is not null' checks.\n"
    "Refer to measures and dimensions by the exact ref given. Respond with ONLY one JSON object:\n"
    "{\"items\": [{\"ref\": \"measure:<name>|dimension:<name>\", \"term\": \"...\", \"definition\": \"...\", "
    "\"synonyms\": [\"...\"], \"filters\": [], \"latest_per\": null, \"pack_term_id\": null}], "
    "\"conditions\": [{\"term\": \"...\", \"definition\": \"...\", \"synonyms\": [\"...\"], \"table\": \"<table>\", "
    "\"filters\": [{\"column\": \"...\", \"op\": \"...\", \"value\": null}]}]}"
)


# ---------------------------------------------------------------------------
# Inputs (code only)
# ---------------------------------------------------------------------------
def _tokens(*texts: Optional[str]) -> set:
    out = set()
    for t in texts:
        out |= {w for w in re.split(r"[^a-z0-9]+", str(t or "").lower()) if len(w) > 2}
    return out


def pack_candidates(connection_id: str, name: str, column: Optional[str]) -> List[Dict[str, Any]]:
    """Pre-built terms of the connection's packs whose words overlap the measure/dimension's name or column --
    offered to the model as a dictionary; it may borrow one only where the meaning matches."""
    if not editions.enabled("reference_packs"):   # no packs in the open edition -> no candidates
        return []
    pass  # (full-version code removed in the open edition)


def inputs(tenant_id: str, connection_id: str) -> Dict[str, Any]:
    """The consultant's newest understanding: its measures and dimensions, as refs the model must use."""
    import consultant
    row = consultant.latest(tenant_id, connection_id, "ok")
    if not row:
        raise ValueError("the consultant has no understanding of this connection yet (run consultant.py understand)")
    bm = row["business_model"] if not isinstance(row["business_model"], str) else json.loads(row["business_model"])
    return {"model_run_id": row["model_run_id"], **inputs_from_model(bm, connection_id)}


def inputs_from_model(bm: Dict[str, Any], connection_id: Optional[str]) -> Dict[str, Any]:
    """The drafter's input from a (validated) business model.: the consultant's RULES travel
    with it -- a measure's filters / latest_per, a dimension's code_labels, an entity's current_rule and row_grain --
    so the drafter encodes them and code can keep one the draft leaves out."""
    cand = (lambda name, col: pack_candidates(connection_id, name, col)) if connection_id else (lambda name, col: [])
    measures, dimensions = [], []
    for m in bm.get("key_measures") or []:
        ref = f"measure:{m['name']}"
        table = m.get("table") or (m["column"].split(".")[0] if m.get("column") else None)
        measures.append({**m, "ref": ref, "table": table, "candidates": cand(m["name"], m.get("column"))})
    for d in bm.get("key_dimensions") or []:
        ref = f"dimension:{d['name']}"
        dimensions.append({**d, "ref": ref, "table": None if str(d.get("column") or "").startswith("@")
                           else str(d.get("column") or "").split(".")[0],
                           "candidates": cand(d["name"], d.get("column"))})
    current_rules = [{"entity": e["name"], "table": e["current_rule"]["table"], "filters": e["current_rule"]["filters"],
                      "row_grain": e.get("row_grain")} for e in bm.get("entities") or [] if e.get("current_rule")]
    grains = [{"entity": e["name"], "row_grain": e["row_grain"]} for e in bm.get("entities") or [] if e.get("row_grain")]
    return {"measures": measures, "dimensions": dimensions, "current_rules": current_rules, "row_grains": grains,
            "headline_questions": bm.get("headline_questions") or []}


def _filter_text(f: Dict[str, Any]) -> str:
    return f"{f['column']} {f['op']}" + ("" if f.get("value") is None else f" {f['value']}")


def code_labels_text(labels: Dict[str, str]) -> str:
    return "; ".join(f"{k} = {v}" for k, v in labels.items())


def render(inp: Dict[str, Any]) -> str:
    lines = ["KEY MEASURES (refer to each by its ref):"]
    for m in inp["measures"]:
        what = m.get("expression") or m.get("column")
        lines.append(f"- ref {m['ref']}: {m.get('aggregation') or '?'}({what}) -- {m.get('why') or ''}")
        for c in m["candidates"]:
            lines.append(f"    pre-built term {c['id']}: {c['term']} -- {c['definition']}")
    lines.append("\nKEY DIMENSIONS:")
    for d in inp["dimensions"]:
        lines.append(f"- ref {d['ref']}: {d.get('column')} -- {d.get('why') or ''}")
        for c in d["candidates"]:
            lines.append(f"    pre-built term {c['id']}: {c['term']} -- {c['definition']}")
    rules = []
    for m in inp["measures"]:
        if m.get("latest_per"):
            rules.append(f"- {m['ref']}: latest row per {m['latest_per']['key']} by {m['latest_per']['order_by']} "
                         "(latest_per)")
        for f in m.get("filters") or []:
            rules.append(f"- {m['ref']}: only rows where {_filter_text(f)} (filters)")
    for d in inp["dimensions"]:
        if d.get("code_labels"):
            rules.append(f"- {d['ref']}: codes: {code_labels_text(d['code_labels'])} -- say them in the definition")
    for r in inp.get("current_rules") or []:
        rules.append(f"- current {r['entity']} rows: {' and '.join(_filter_text(f) for f in r['filters'])} -- "
                     f"a condition on {r['table']}")
    for g in inp.get("row_grains") or []:
        rules.append(f"- {g['entity']}: {g['row_grain']}")
    if rules:
        lines.append("\nESTABLISHED RULES (the consultant found these in the data and the business's answers -- encode "
                     "each in your fields; the definition must say the same thing):")
        lines += rules
    if inp["headline_questions"]:
        lines.append("\nQUESTIONS THE BUSINESS WILL LIKELY ASK: " + " | ".join(inp["headline_questions"][:10]))
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Validation (code decides)
# ---------------------------------------------------------------------------
def _types_of(tenant_id: str, connection_id: str) -> Dict[str, Dict[str, str]]:
    """table -> column -> data type (lower case), for the placeholder check."""
    out: Dict[str, Dict[str, str]] = {}
    for r in database.fetch_all(
            "SELECT t.table_name, c.column_name, c.data_type FROM table_metadata t JOIN column_metadata c ON "
            "c.table_id = t.table_id WHERE t.tenant_id = :t AND t.connection_id = :c AND t.active_flag = TRUE",
            {"t": tenant_id, "c": connection_id}):
        out.setdefault(r["table_name"].lower(), {})[r["column_name"].lower()] = str(r["data_type"] or "").lower()
    return out


def _columns_of(tenant_id: str, connection_id: str) -> Dict[str, set]:
    out: Dict[str, set] = {}
    for r in database.fetch_all(
            "SELECT t.table_name, c.column_name FROM table_metadata t JOIN column_metadata c ON c.table_id = t.table_id "
            "WHERE t.tenant_id = :t AND t.connection_id = :c AND t.active_flag = TRUE", {"t": tenant_id, "c": connection_id}):
        out.setdefault(r["table_name"].lower(), set()).add(r["column_name"].lower())
    return out


def clean_filters(filters: Any, table: Optional[str], cols: Dict[str, set]) -> Tuple[List[Dict[str, Any]], List[str]]:
    """Structured filters on the SAME table only; operators from a fixed list; scalar/list values. Anything else is
    dropped with a reason -- never turned into SQL."""
    kept, drops = [], []
    tcols = cols.get((table or "").lower(), set())
    for f in filters or []:
        if not isinstance(f, dict):
            continue
        c = str(f.get("column") or "").strip().strip('"')
        if "." in c:
            t_part, c = c.rsplit(".", 1)
            if t_part.lower() != (table or "").lower():
                drops.append(f"filter on another table ({f.get('column')}) -- only the measure's own table"); continue
        op = str(f.get("op") or "").strip().lower().replace(" ", "_")
        if c.lower() not in tcols:
            drops.append(f"filter on unknown column {f.get('column')!r}"); continue
        if op not in FILTER_OPS:
            drops.append(f"filter operator {f.get('op')!r} not allowed"); continue
        v = f.get("value")
        if op in ("is_null", "is_not_null"):
            v = None
        elif op == "in":
            if not isinstance(v, list) or not v or not all(isinstance(x, (str, int, float, bool)) for x in v):
                drops.append(f"filter 'in' on {c} needs a list of values"); continue
        elif not isinstance(v, (str, int, float, bool)):
            drops.append(f"filter on {c} has no usable value"); continue
        kept.append({"column": c.lower(), "op": op, "value": v})
    return kept, drops


def clean_latest_per(v: Any, table: Optional[str], cols: Dict[str, set]) -> Tuple[Optional[Dict[str, str]], List[str]]:
    """{"key", "order_by"} -- both real columns of the measure's own table; anything else dropped with a reason."""
    if not v:
        return None, []
    if not isinstance(v, dict):
        return None, ["latest_per is not {key, order_by} -- ignored"]
    tcols = cols.get((table or "").lower(), set())
    out = {}
    for part in ("key", "order_by"):
        c = str(v.get(part) or "").strip().strip('"')
        if "." in c:
            t_part, c = c.rsplit(".", 1)
            if t_part.lower() != (table or "").lower():
                return None, [f"latest_per {part} on another table ({v.get(part)}) -- ignored"]
        if c.lower() not in tcols:
            return None, [f"latest_per {part} {v.get(part)!r} is not a column of {table} -- ignored"]
        out[part] = c.lower()
    return out, []


_LATEST_WORDS = re.compile(r"\b(latest|most recent|newest|last recorded|current (?:rate|price|value|cost|amount|balance|level))\b", re.I)


_LATEST_COLUMN = re.compile(r"(last|latest|recent|current|prev)", re.I)


def referenced_tables(tenant_id: str) -> set:
    """tables other tables point to (discovered relationships) -- lookups and masters."""
    return {r["table_name"].lower() for r in database.fetch_all(
        "SELECT DISTINCT t.table_name FROM table_relationship_metadata r JOIN table_metadata t ON t.table_id = r.target_table_id "
        "WHERE r.tenant_id = :t AND r.active_flag = TRUE AND r.source_table_id <> r.target_table_id", {"t": tenant_id})}


_NEGATION = re.compile(r"\b(not|never|rather than|instead of|unlike|excluding|other than)\b[^.;]{0,40}$", re.I)


def _latest_word_affirmed(definition: str) -> bool:
    """True if a latest/most-recent word appears WITHOUT a negation just before it."""
    for m in _LATEST_WORDS.finditer(definition):
        if not _NEGATION.search(definition[:m.start()]):
            return True
    return False


def flags_for(r: Dict[str, Any]) -> List[str]:
    """warnings code can see -- for the Block 3 questions, never a silent keep.
    - definition_mismatch: a measure's definition speaks of the latest/most recent value but its formula has no
      latest-per-key rule (the test-run proves the SQL runs, not that it matches the words);
    - not_a_grouping: a dimension with (nearly) one distinct value per row -- an identifier, not a way to slice;
    - single_value: a dimension or condition that selects everything / has one value."""
    out = []
    # a column whose NAME already says last/latest/recent/current/previous holds the latest value on every row
    # "most recent receipt cost" then describes the column, not a latest-per-key selection (the Purchasing false alarm)
    col_says_latest = bool(_LATEST_COLUMN.search(str(r.get("column_name") or "")))
    # (gap): no alarm when the business confirmed the table holds only current rows, or when the word is
    # NEGATED ("not the prices from their most recent receipts")
    if (r["kind"] == "measure" and not r.get("latest_per") and not col_says_latest and not r.get("current_only_table")
            and _latest_word_affirmed(r.get("definition") or "")):
        out.append("definition_mismatch")
    try:
        res = json.loads(r.get("check_result") or "{}")
        value, rows = float(res.get("value") or 0), float(res.get("rows_used") or 0)
    except (TypeError, ValueError):
        return out
    if r["kind"] == "dimension":
        # in a LOOKUP / master table (other tables point to it -- stores, products, vendors, countries) one value
        # per row is exactly what a grouping looks like: each row IS one member. Only elsewhere is it an identifier.
        if rows > 20 and value >= 0.95 * rows and not r.get("referenced_table"):
            out.append("not_a_grouping")
        elif rows and value <= 1:
            out.append("single_value")
    return out


def _synonyms(v: Any) -> str:
    items = v if isinstance(v, list) else str(v or "").split(",")
    seen, out = set(), []
    for s in items:
        s = str(s).strip().lower()
        if s and s not in seen and len(s) <= 60:
            seen.add(s); out.append(s)
    return ", ".join(out[:MAX_SYNONYMS])


_MEANINGLESS = re.compile(r"\b(means? nothing|no meaning|meaningless|placeholder|dummy|not used|unused|no longer used|"
                          r"ignore (it|this)|can be ignored|has no business meaning|filler)\b", re.I)


def says_meaningless(text: Optional[str]) -> bool:
    """does an ANSWER say the column means nothing ("a placeholder", "not used", "ignore
    it")? A stated list of phrases -- not a guess at meaning."""
    return bool(_MEANINGLESS.search(text or ""))


def meaningless_columns(tenant_id: str, connection_id: str) -> set:
    """'table.column' the business ANSWERED means nothing (answered questions only -- an assumption is not an answer)."""
    import consultant
    return {str(a["subject"]).lower() for a in consultant.settled_answers(tenant_id, connection_id)
            if a["status"] == "answered" and a.get("subject") and "." in str(a["subject"])
            and says_meaningless(a.get("answer_text"))}


_TIME_OR_NUMBER = re.compile(r"date|time|timestamp|int|numeric|decimal|real|double|float|money|number", re.I)


def placeholder_in(expression: Optional[str], table: Optional[str], cols: Dict[str, set],
                   types: Optional[Dict[str, Dict[str, str]]]) -> Optional[str]:
    """why a formula is not a real formula -- a column it names does not exist, or a date
    number column is compared with a phrase of words ('reporting date'); None when it is fine. A TEXT column compared
    with a label ("stage = 'Closed Won'") is fine."""
    if not expression or not table:
        return None
    try:
        tree = sqlglot.parse_one(expression, read="postgres")
    except Exception:  # noqa: BLE001 -- unreadable is its own problem, left to the test run
        return None
    known = cols.get(table.lower(), set())
    for c in tree.find_all(sqlglot.exp.Column):
        if c.name and c.name.lower() not in known:
            return f"it names '{c.name}', which is not a column of {table}"
    ttypes = (types or {}).get(table.lower(), {})
    for cmp_ in tree.find_all(sqlglot.exp.EQ, sqlglot.exp.NEQ, sqlglot.exp.GT, sqlglot.exp.GTE, sqlglot.exp.LT,
                              sqlglot.exp.LTE):
        sides = [cmp_.left, cmp_.right]
        col = next((x for x in sides if isinstance(x, sqlglot.exp.Column)), None)
        lit = next((x for x in sides if isinstance(x, sqlglot.exp.Literal) and x.is_string), None)
        if col and lit and _TIME_OR_NUMBER.search(ttypes.get(col.name.lower(), "")) \
                and re.fullmatch(r"[A-Za-z][A-Za-z ]*[A-Za-z]", lit.this or "") and " " in (lit.this or ""):
            return f"it compares the {ttypes[col.name.lower()]} column '{col.name}' with the words '{lit.this}' -- a placeholder"
    return None


def validate(answer: Dict[str, Any], inp: Dict[str, Any], cols: Dict[str, set],
             types: Optional[Dict[str, Dict[str, str]]] = None,
             meaningless: Optional[set] = None) -> Tuple[List[Dict[str, Any]], List[str]]:
    by_ref = {x["ref"].lower(): x for x in inp["measures"] + inp["dimensions"]}
    rows, drops, seen = [], [], set()
    meaningless = {m.lower() for m in (meaningless or set())}
    for it in answer.get("items") or []:
        if not isinstance(it, dict):
            continue
        base = by_ref.get(str(it.get("ref") or "").strip().lower())
        if not base:
            drops.append(f"unknown ref {it.get('ref')!r} -- only the consultant's own measures and dimensions"); continue
        if base["ref"] in seen:
            continue
        seen.add(base["ref"])
        kind = "measure" if base["ref"].startswith("measure:") else "dimension"
        # a column the business ANSWERED means nothing is not offered
        if str(base.get("column") or "").lower() in meaningless:
            drops.append(f"{base['ref']}: not offered -- the business answered that {base['column']} means nothing")
            continue
        # a formula with a placeholder is not proposed (it used to reach confirmation)
        why = placeholder_in(base.get("expression"), base.get("table"), cols, types) if kind == "measure" else None
        if why:
            drops.append(f"{base['ref']}: not offered -- its formula has a placeholder: {why}")
            continue
        filters, fd = clean_filters(it.get("filters") if kind == "measure" else [], base.get("table"), cols)
        drops += [f"{base['ref']}: {d}" for d in fd]
        latest, ld = clean_latest_per(it.get("latest_per") if kind == "measure" else None, base.get("table"), cols)
        drops += [f"{base['ref']}: {d}" for d in ld]
        definition = str(it.get("definition") or "").strip()[:1200] or None
        # a rule the consultant established and the draft left out is KEPT by code
        if kind == "measure" and not filters and base.get("filters"):
            filters, _fd = clean_filters(base["filters"], base.get("table"), cols)
            if filters:
                drops.append(f"{base['ref']}: the consultant's rule kept -- filters {[_filter_text(f) for f in filters]}")
        if kind == "measure" and not latest and base.get("latest_per"):
            latest, _ld = clean_latest_per(base["latest_per"], base.get("table"), cols)
            if latest:
                drops.append(f"{base['ref']}: the consultant's rule kept -- latest_per {latest}")
        if kind == "dimension" and base.get("code_labels"):
            missing = {k: v for k, v in base["code_labels"].items() if v.lower() not in (definition or "").lower()}
            if missing:
                definition = ((definition or "").rstrip(". ") + (". " if definition else "")
                              + f"Codes: {code_labels_text(base['code_labels'])}.")[:1200]
                drops.append(f"{base['ref']}: the consultant's rule kept -- code labels added to the definition")
        offered = {c["id"] for c in base["candidates"]}
        pack = it.get("pack_term_id") if it.get("pack_term_id") in offered else None
        if it.get("pack_term_id") and not pack:
            drops.append(f"{base['ref']}: pre-built term {it.get('pack_term_id')!r} was not offered -- ignored")
        col = base.get("column")
        rows.append({"kind": kind, "term": str(it.get("term") or base["name"]).strip()[:120],
                     "definition": definition,
                     "synonyms": _synonyms(it.get("synonyms")), "table_name": base.get("table"),
                     "column_name": col.split(".", 1)[1] if col and "." in col and not col.startswith("@") else col,
                     "expression": base.get("expression"), "aggregation": base.get("aggregation") if kind == "measure" else None,
                     "filters": filters, "latest_per": latest, "pack_term_id": pack, "source_ref": base["ref"],
                     "cross_connection": bool(base.get("cross_connection"))})
    for missing in [x["ref"] for x in inp["measures"] + inp["dimensions"] if x["ref"] not in seen]:
        drops.append(f"{missing}: not drafted by the model")
    for c in answer.get("conditions") or []:
        if not isinstance(c, dict):
            continue
        table = str(c.get("table") or "").strip().lower()
        if table not in cols:
            drops.append(f"condition {c.get('term')!r}: unknown table {c.get('table')!r}"); continue
        filters, fd = clean_filters(c.get("filters"), table, cols)
        drops += [f"condition {c.get('term')!r}: {d}" for d in fd]
        if not filters:
            drops.append(f"condition {c.get('term')!r}: no usable filter"); continue
        rows.append({"kind": "condition", "term": str(c.get("term") or "").strip()[:120] or "Condition",
                     "definition": str(c.get("definition") or "").strip()[:1200] or None,
                     "synonyms": _synonyms(c.get("synonyms")), "table_name": table, "column_name": None,
                     "expression": None, "aggregation": None, "filters": filters, "latest_per": None, "pack_term_id": None,
                     "source_ref": "condition", "cross_connection": False})
    # an entity's current_rule becomes a business condition unless one already says the same
    def _same(fs):
        return sorted((f["column"], f["op"], json.dumps(f.get("value"), default=str)) for f in fs)
    have = {(r["table_name"], json.dumps(_same(r["filters"]))) for r in rows if r["kind"] == "condition"}
    for cr in inp.get("current_rules") or []:
        table = str(cr["table"]).lower()
        filters, _fd = clean_filters(cr["filters"], table, cols)
        if not filters or (table, json.dumps(_same(filters))) in have:
            continue
        have.add((table, json.dumps(_same(filters))))
        grain = f" ({cr['row_grain']})" if cr.get("row_grain") else ""
        rows.append({"kind": "condition", "term": f"Current {cr['entity']}"[:120],
                     "definition": f"Only the current {cr['entity']} rows{grain}: "
                                   + " and ".join(_filter_text(f) for f in filters) + ".",
                     "synonyms": "", "table_name": table, "column_name": None, "expression": None, "aggregation": None,
                     "filters": filters, "latest_per": None, "pack_term_id": None, "source_ref": "condition",
                     "cross_connection": False})
        drops.append(f"condition 'Current {cr['entity']}': the consultant's current rule kept")
    return rows, drops


# ---------------------------------------------------------------------------
# Test-run on the source (read-only, time-limited, bound parameters)
# ---------------------------------------------------------------------------
def _q(name: str, dialect: str) -> str:
    import source
    return source.quote_identifier(name, dialect)


def build_check_sql(row: Dict[str, Any], qualified_table: str, dialect: str) -> Tuple[str, Dict[str, Any]]:
    """The one SQL statement that proves a draft item works. Identifiers quoted; every value a bound parameter."""
    params: Dict[str, Any] = {}
    where = []
    for i, f in enumerate(row.get("filters") or []):
        col, op = _q(f["column"], dialect), FILTER_OPS[f["op"]]
        if op in ("IS NULL", "IS NOT NULL"):
            where.append(f"{col} {op}")
        elif op == "IN":
            names = []
            for j, v in enumerate(f["value"]):
                params[f"p{i}_{j}"] = v; names.append(f":p{i}_{j}")
            where.append(f"{col} IN ({', '.join(names)})")
        else:
            params[f"p{i}"] = f["value"]; where.append(f"{col} {op} :p{i}")
    w = (" WHERE " + " AND ".join(where)) if where else ""
    if row["kind"] == "measure":
        if row.get("expression"):
            x = re.sub(r"\b[a-z_][\w]*\.([a-z_][\w]*)\b", lambda m: _q(m.group(1), dialect), row["expression"], flags=re.I)
        else:
            x = _q(row["column_name"], dialect)
        agg = AGGREGATIONS.get(row.get("aggregation") or "", "COUNT({x})")
        lp = row.get("latest_per")
        if lp:  # only the latest row per key (a standard window function -- Postgres, SQL Server, Oracle, MySQL 8)
            inner = (f"SELECT t.*, ROW_NUMBER() OVER (PARTITION BY {_q(lp['key'], dialect)} ORDER BY "
                     f"{_q(lp['order_by'], dialect)} DESC) AS byod_rn FROM {qualified_table} t{w}")
            return f"SELECT {agg.format(x=x)} AS value, COUNT(*) AS rows_used FROM ({inner}) latest WHERE byod_rn = 1", params
        return f"SELECT {agg.format(x=x)} AS value, COUNT(*) AS rows_used FROM {qualified_table}{w}", params
    if row["kind"] == "dimension":
        c = _q(row["column_name"], dialect)
        return f"SELECT COUNT(DISTINCT {c}) AS value, COUNT(*) AS rows_used FROM {qualified_table}", params
    return f"SELECT COUNT(*) AS value FROM {qualified_table}{w}", params


def test_run(tenant_id: str, connection_id: str, rows: List[Dict[str, Any]], engine_factory=None) -> None:
    """Fills status/check_* on each row. A missing definition is flagged first; cross-connection items are not tested
    here (their table lives in another connection)."""
    import source
    conn = governance.require_active_connection(connection_id, tenant_id)
    src = source.build_source_connection(conn)
    engine = engine_factory(conn) if engine_factory else source._sqlalchemy_engine(src)
    for r in rows:
        if r["kind"] in ("measure", "condition") and (not r["definition"] or len(r["definition"]) < MIN_DEFINITION):
            r["status"] = "needs_definition"
        if r.get("cross_connection") or not r.get("table_name"):
            r.setdefault("status", "not_tested"); r["check_error"] = "lives in another connection -- tested there"
            continue
        sql, params = build_check_sql(r, source.qualified_table_name(src, r["table_name"]), src.dialect)
        r["check_sql"] = sql
        try:
            with engine.connect() as c:
                if src.dialect == "postgresql":
                    c.execute(text(f"SET statement_timeout = {TEST_TIMEOUT_MS}"))
                got = c.execute(text(sql), params).mappings().first()
            r["check_result"] = json.dumps({k: (str(v) if v is not None else None) for k, v in dict(got).items()})
            r.setdefault("status", "ok")
        except Exception as exc:  # noqa: BLE001 -- the formula failed: say so, never keep it silently
            r["status"] = "check_failed"
            r["check_error"] = str(exc).splitlines()[0][:400]
    lookups = referenced_tables(tenant_id)
    for r in rows:
        r["referenced_table"] = (r.get("table_name") or "").lower() in lookups
        r["flags"] = flags_for(r)


# ---------------------------------------------------------------------------
# Draft (one model call per connection) + store + journal
# ---------------------------------------------------------------------------
def draft_connection(tenant_id: str, connection_id: str, call=None, engine_factory=None,
                     force: bool = False) -> Dict[str, Any]:
    import consultant
    import engagement
    # a draft the business has already DECIDED on (confirmed, rejected, edited, published) is their
    # work -- a re-draft would silently replace it. Skipped unless forced.
    decided = database.fetch_one("SELECT count(*) AS n FROM vocabulary_draft WHERE tenant_id = :t AND connection_id = :c "
                                 "AND (decision IS NOT NULL OR published_at IS NOT NULL)",
                                 {"t": tenant_id, "c": connection_id})["n"]
    if decided and not force:
        return {"connection_id": connection_id, "status": "skipped",
                "reason": f"{decided} item(s) already decided or published by the business -- not re-drafted "
                          f"(vocabulary.py draft --force re-drafts and discards those decisions)"}
    inp = inputs(tenant_id, connection_id)
    if not inp["measures"] and not inp["dimensions"]:
        return {"connection_id": connection_id, "status": "skipped", "reason": "no key measures or dimensions"}
    dossier = consultant.build_dossier(tenant_id, connection_id)
    answers = consultant.settled_answers(tenant_id, connection_id)
    brief = engagement.briefing(tenant_id, "draft_vocabulary", connection_id)
    user = (brief + "\n\n" if brief else "") + consultant.render_dossier(dossier) + consultant.render_answers(answers) \
        + "\n\n" + render(inp)
    s = consultant.settings()
    call = call or consultant._caller(tenant_id, s)
    result = call(SYSTEM, user, max_tokens=s["max_tokens"], temperature=0.0,
                  log_context={"purpose": "draft_vocabulary", "table_id": None,
                               "context_manifest": {"connection_id": connection_id, "engagement_briefing": bool(brief),
                                                    "measures": len(inp["measures"]),
                                                    "dimensions": len(inp["dimensions"]),
                                                    "answers": len(answers), "model_run_id": inp["model_run_id"]}})
    if result.get("finish_reason") == "length":
        raise ValueError(f"the answer was cut off at {s['max_tokens']} tokens -- raise BYOD_CONSULTANT_MAX_TOKENS")
    answer = consultant._parse(result.get("text", ""))
    cols = _columns_of(tenant_id, connection_id)
    rows, drops = validate(answer, inp, cols, types=_types_of(tenant_id, connection_id),
                           meaningless=meaningless_columns(tenant_id, connection_id))
    test_run(tenant_id, connection_id, rows, engine_factory=engine_factory)
    run_id = f"vd_{uuid.uuid4().hex[:12]}"
    now = datetime.now(timezone.utc)
    database.execute("DELETE FROM vocabulary_draft WHERE tenant_id = :t AND connection_id = :c",
                     {"t": tenant_id, "c": connection_id})
    for r in rows:
        database.execute(
            "INSERT INTO vocabulary_draft (draft_id, tenant_id, connection_id, run_id, kind, term, definition, synonyms, "
            "table_name, column_name, expression, aggregation, filters, latest_per, pack_term_id, source_ref, status, "
            "check_sql, check_result, check_error, flags, created_at) VALUES (:id, :t, :c, :run, :kind, :term, :def, :syn, "
            ":tn, :cn, :ex, :agg, CAST(:f AS JSONB), CAST(:lp AS JSONB), :pack, :ref, :st, :sql, :res, :err, :fl, :at)",
            {"id": f"voc_{uuid.uuid4().hex[:12]}", "t": tenant_id, "c": connection_id, "run": run_id, "kind": r["kind"],
             "term": r["term"], "def": r["definition"], "syn": r["synonyms"], "tn": r["table_name"],
             "cn": r["column_name"], "ex": r["expression"], "agg": r["aggregation"], "f": json.dumps(r["filters"]),
             "lp": json.dumps(r["latest_per"]) if r.get("latest_per") else None, "fl": ", ".join(r.get("flags") or []) or None,
             "pack": r["pack_term_id"], "ref": r["source_ref"], "st": r.get("status", "not_tested"),
             "sql": r.get("check_sql"), "res": r.get("check_result"), "err": r.get("check_error"), "at": now})
    counts = {k: sum(1 for r in rows if r["kind"] == k) for k in ("measure", "dimension", "condition")}
    status = {k: sum(1 for r in rows if r.get("status") == k) for k in ("ok", "check_failed", "needs_definition", "not_tested")}
    flag_counts = {f: sum(1 for r in rows if f in (r.get("flags") or [])) for f in ("definition_mismatch", "not_a_grouping", "single_value")}
    summary = {"connection_id": connection_id, "status": "ok", "run_id": run_id, "counts": counts, "checks": status,
               "flags": flag_counts,
               "pack_terms_borrowed": sum(1 for r in rows if r["pack_term_id"]), "dropped": drops,
               "tokens": result.get("tokens"), "cost": result.get("cost")}
    name = (dossier.get("connection") or {}).get("name") or connection_id
    cost = f"${float(result['cost']):.4f}" if result.get("cost") is not None else "cost unknown"
    engagement.record(
        tenant_id, "problem" if status["check_failed"] or status["needs_definition"] else "outcome",
        f"Vocabulary drafted for {name}: {counts['measure']} measure(s), {counts['dimension']} dimension(s), "
        f"{counts['condition']} business condition(s); formulas test-run -- {status['ok']} worked, "
        f"{status['check_failed']} failed, {status['needs_definition']} without a proper definition, "
        f"{status['not_tested']} not tested here; flagged for the business: {flag_counts['definition_mismatch']} "
        f"definition/formula mismatch(es), {flag_counts['not_a_grouping']} dimension(s) that do not group, "
        f"{flag_counts['single_value']} with a single value; {summary['pack_terms_borrowed']} pre-built term(s) borrowed; "
        f"{len(drops)} item(s) dropped by the checks; {cost}.",
        source_key=f"vocabulary:{connection_id}:{run_id}", step_id="draft_vocabulary", connection_id=connection_id,
        happened_at=now, details={k: v for k, v in summary.items() if k != "dropped"} | {"dropped": drops[:40]})
    return summary


def draft(tenant_id: str, connection_id: Optional[str] = None, call=None, force: bool = False) -> List[Dict[str, Any]]:
    conns = [governance.require_active_connection(connection_id, tenant_id)] if connection_id \
        else governance.list_active_source_connections(tenant_id)
    out = []
    for c in conns:
        try:
            out.append(draft_connection(tenant_id, c["connection_id"], call=call, force=force))
        except Exception as exc:  # noqa: BLE001 -- one connection failing is reported; the others still run
            out.append({"connection_id": c["connection_id"], "status": "failed", "reason": str(exc).splitlines()[0][:300]})
    return out


def missing_tables() -> List[str]:
    return [t for t in REQUIRED if not database.fetch_one("SELECT to_regclass(:t) AS x", {"t": f"public.{t}"})["x"]]


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="Draft the business vocabulary (DECISIONS.md #278, Phase 2 Block 2).")
    p.add_argument("cmd", choices=["draft", "show"])
    p.add_argument("--tenant-id", required=True)
    p.add_argument("--connection-id", default=None)
    p.add_argument("--yes", action="store_true", help="do not ask before the model calls (unattended runs, #267)")
    p.add_argument("--force", action="store_true",
                   help="re-draft even a connection the business already decided on -- DISCARDS those decisions (#300)")
    a = p.parse_args(argv)
    miss = missing_tables()
    if miss:
        print(f"ERROR: table(s) {', '.join(miss)} missing -- run apply_schema.py with the current sql/schema.sql first.")
        return 2
    if a.cmd == "show":
        if not a.connection_id:
            p.error("show needs --connection-id")
        for r in database.fetch_all("SELECT * FROM vocabulary_draft WHERE tenant_id = :t AND connection_id = :c "
                                    "ORDER BY kind, term", {"t": a.tenant_id, "c": a.connection_id}):
            def _f(f):  # readable -- "enddate is empty", no "None"
                op = {"is_null": "is empty", "is_not_null": "is not empty"}.get(f["op"])
                return f"{f['column']} {op}" if op else f"{f['column']} {f['op']} {f.get('value')}"
            if r["kind"] == "measure":
                what = f"{r['aggregation'] or ''}({r['expression'] or (r['table_name'] or '') + '.' + (r['column_name'] or '')})"
            elif r["kind"] == "condition":
                what = f"rows of {r['table_name']}"
            else:
                what = f"{r['table_name']}.{r['column_name'] or ''}"
            filt = " where " + " and ".join(_f(f) for f in r["filters"]) if r["filters"] else ""
            lp = r.get("latest_per")
            if lp:
                filt += f" -- latest row per {lp['key']} by {lp['order_by']}"
            print(f"[{r['kind']}] {r['term']}: {what}{filt}\n    {r['definition'] or '(NO DEFINITION)'}\n"
                  f"    synonyms: {r['synonyms'] or '-'} | pack: {r['pack_term_id'] or '-'} | check: {r['status']} "
                  f"{r['check_result'] or r['check_error'] or ''}" + (f" | FLAGS: {r['flags']}" if r.get("flags") else ""))
        return 0
    n_conn = 1 if a.connection_id else len(governance.list_active_source_connections(a.tenant_id))
    if not a.yes:
        if not sys.stdin.isatty():
            print(f"ERROR: about to make {n_conn} model call(s), but nobody can confirm. Pass --yes.")
            return 3
        if input(f"About to make {n_conn} model call(s) (one per connection). Type 'yes' to continue: ").strip().lower() != "yes":
            print("Nothing drafted.")
            return 0
    rc = 0
    for s in draft(a.tenant_id, a.connection_id, force=a.force):
        if s["status"] != "ok":
            print(f"{s['connection_id']}: {s['status'].upper()} -- {s.get('reason')}")
            rc = 1 if s["status"] == "failed" else rc
            continue
        c, k = s["counts"], s["checks"]
        print(f"{s['connection_id']}: {c['measure']} measures, {c['dimension']} dimensions, {c['condition']} conditions | "
              f"checks: {k['ok']} worked, {k['check_failed']} failed, {k['needs_definition']} need a definition, "
              f"{k['not_tested']} not tested | flags: {sum(s['flags'].values())} | {s['pack_terms_borrowed']} pack terms "
              f"borrowed | {len(s['dropped'])} dropped")
        for d in s["dropped"][:10]:
            print(f"    dropped: {d}")
    return rc


if __name__ == "__main__":
    sys.exit(main())
