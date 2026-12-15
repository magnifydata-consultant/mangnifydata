"""
table_describer.py: describe a TABLE and its COLUMNS in
one LLM call, instead of two calls per column and two per table.

Why: describe_schema made ~1,600 separate calls on the user's data (708
columns x description + tags, 87 tables x description + tags) -- about an
hour -- and each column was described alone, without its neighbours. One call
per table sends the table's context ONCE (business understanding, glossary
terms, rules, metrics, every column with its statistics) and gets back the
table's description and tags plus every requested column's description and
tags as JSON. Better context, ~90 calls instead of ~1,600.

Everything the per-column prompt used is still here (type, role, business
name, human tags, PII category, observed range, sample values behind the SAME
two gates, glossary terms, rules, metrics, the consultant's note) -- nothing
is dropped for the sake of batching.

Checked in code (principle #4): only requested items are ever written; an
answer for a column that doesn't exist or wasn't asked for is ignored; empty
or over-long answers are rejected; tags are normalised. Whatever the batch did
NOT answer is returned as missing, and the caller falls back to the old
single-item functions -- nothing is silently left undescribed.

Wide tables are split: at most CHUNK_COLUMNS columns are ASKED about per call
(all columns are still shown as context); the table itself is asked about in
the first chunk only.
"""
from __future__ import annotations

import json
from typing import Any, Dict, List, Optional, Set

import chat_llm
import database

CHUNK_COLUMNS = 40
MAX_DESCRIPTION_CHARS = 400
TOKENS_PER_COLUMN = 90       # answer budget per requested column (description + tags)
TOKENS_FOR_TABLE = 120

SYSTEM = (
    "You are a data consultant writing the business catalog for a database. For ONE table you get its business "
    "context and every column with what is known about it. Write short, plain-English, business-user-facing "
    "descriptions -- one sentence each -- and 2-5 short, lowercase, hyphenated business tags. Use the column's "
    "neighbours and the business context to decide what it means, but do not invent facts the evidence does not "
    "support. For a column marked PII, describe its PURPOSE and never repeat any value. Name columns EXACTLY as "
    "given. Respond with ONLY one JSON object, no prose:\n"
    "{\"table\": {\"description\": \"...\", \"tags\": [\"...\"]}, "
    "\"columns\": [{\"name\": \"<column>\", \"description\": \"...\", \"tags\": [\"...\"]}]}\n"
    "Include \"table\" only when asked for it, and in \"columns\" only the columns you are asked about."
)


def _columns(table_id: str) -> List[Dict[str, Any]]:
    return database.fetch_all(
        """
        SELECT c.column_name, c.data_type, c.is_primary_key, s.business_name, s.semantic_type, s.data_role,
               s.pii_category, s.tags
        FROM column_metadata c
        LEFT JOIN semantic_column_metadata s ON s.table_id = c.table_id AND s.column_name = c.column_name
        WHERE c.table_id = :t ORDER BY c.ordinal_position, c.column_name
        """, {"t": table_id})


def _tags(raw) -> List[str]:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            raw = [x for x in raw.split(",")]
    if not isinstance(raw, list):
        return []
    out = []
    for t in raw:
        t = str(t).strip().lower().replace(" ", "-").strip("#\"'")
        if t and t not in out and len(t) <= 40:
            out.append(t)
    return out[:5]


def _parse(text: str) -> Dict[str, Any]:
    t = (text or "").strip()
    if t.startswith("```"):
        t = t.strip("`")
        if t.lower().startswith("json"):
            t = t[4:]
    start, end = t.find("{"), t.rfind("}")
    if start < 0 or end < start:
        raise ValueError("the model did not return a JSON object")
    return json.loads(t[start:end + 1])


def _clean_description(v) -> Optional[str]:
    if not isinstance(v, str):
        return None
    v = " ".join(v.split())
    return v if 0 < len(v) <= MAX_DESCRIPTION_CHARS else None


def build_prompt(tenant_id: str, table: Dict[str, Any], columns: List[Dict[str, Any]], ask_columns: List[str],
                 ask_table_desc: bool, ask_table_tags: bool) -> (str, Dict[str, Any]):
    """The user prompt, and the manifest of what evidence went into it."""
    import business_rules
    import consultant
    import description_generation as desc
    import metrics
    import semantic

    table_id = table["table_id"]
    business = consultant.business_context(tenant_id, table_id)
    roles = consultant.column_roles(tenant_id, table_id)
    glossary = semantic.get_glossary_terms_for_table(tenant_id, table_id)
    rules = business_rules.list_rules_for_table(table_id)
    table_metrics = metrics.list_confirmed_metrics_for_table(tenant_id, table_id)

    # the engagement briefing -- this step's role, and what earlier steps established
    import engagement
    t_conn = database.fetch_one("SELECT connection_id FROM table_metadata WHERE table_id = :t", {"t": table_id})
    brief = engagement.briefing(tenant_id, "describe_schema", t_conn["connection_id"] if t_conn else None)
    lines = ([brief, ""] if brief else []) + [f"TABLE {table['table_name']} ({len(columns)} columns)"]
    if table.get("business_name"):
        lines.append(f"Human-given business name: {table['business_name']}.")
    if table.get("business_domain"):
        lines.append(f"Business domain: {table['business_domain']}.")
    if business:
        lines.append(business)
    if glossary:
        lines.append("Confirmed business terms for this table: " + "; ".join(f"{g['term']} ({g['definition']})" for g in glossary) + ".")
    if rules:
        lines.append("Confirmed business rules: " + "; ".join(r["rule_name"] for r in rules) + ".")
    if table_metrics:
        lines.append("Confirmed metrics on this table: " + "; ".join(m["metric_name"] for m in table_metrics) + ".")
    lines.append("\nCOLUMNS")
    samples_used: Dict[str, Any] = {}
    for c in columns:
        name = c["column_name"]
        bits = [c.get("semantic_type") or c.get("data_type") or "?", f"role {c.get('data_role') or '?'}"]
        if c.get("is_primary_key"):
            bits.append("primary key")
        if c.get("business_name"):
            bits.append(f"business name '{c['business_name']}'")
        human_tags = _tags(c.get("tags"))
        if human_tags:
            bits.append("tags " + ", ".join(human_tags))
        if c.get("pii_category"):
            bits.append(f"PII ({c['pii_category']})")
        mm = desc.fetch_min_max(table_id, name)
        if mm:
            bits.append(f"range {mm[0]}..{mm[1]}")
        values = desc.fetch_sample_context(tenant_id, table_id, name)  # the SAME two gates as before
        if values:
            bits.append("values: " + ", ".join(str(v) for v in values[:10]))
            samples_used[name] = values[:10]
        if roles.get(name):
            bits.append(roles[name])
        lines.append(f"- {name}: " + "; ".join(bits))
    asks = []
    if ask_table_desc or ask_table_tags:
        want = " and ".join(x for x, on in (("a description", ask_table_desc), ("tags", ask_table_tags)) if on)
        asks.append(f"the TABLE: {want}")
    if ask_columns:
        asks.append("these COLUMNS (description and tags each): " + ", ".join(ask_columns))
    lines.append("\nWRITE for " + "; and for ".join(asks) + ".")
    manifest = {"table_id": table_id, "columns_asked": ask_columns, "table_asked": bool(ask_table_desc or ask_table_tags),
                "business_context": bool(business), "sample_values": samples_used or None,
                "glossary_terms": [g["term"] for g in glossary], "business_rules": [r["rule_name"] for r in rules],
                "confirmed_metrics": [m["metric_name"] for m in table_metrics],
                "engagement_briefing": bool(brief)}
    return "\n".join(lines), manifest


def describe_table(tenant_id: str, table: Dict[str, Any], want_col_desc: Set[str], want_col_tags: Set[str],
                   want_table_desc: bool, want_table_tags: bool, call=None) -> Dict[str, Any]:
    """Returns {"table_desc", "table_tags", "col_desc": {col: text}, "col_tags": {col: [..]},
    "missing": {"col_desc": set, "col_tags": set, "table_desc": bool, "table_tags": bool},
    "calls", "tokens", "cost", "model", "errors": [..]} -- only requested items, validated."""
    call = call or (lambda system, user, max_tokens, log_context:
                    chat_llm.call_chat(tenant_id, system, user, max_tokens=max_tokens, temperature=0.2,
                                       log_context=log_context))
    columns = _columns(table["table_id"])
    real = {c["column_name"].lower(): c["column_name"] for c in columns}
    wanted = [c["column_name"] for c in columns if c["column_name"] in want_col_desc | want_col_tags]
    chunks = [wanted[i:i + CHUNK_COLUMNS] for i in range(0, len(wanted), CHUNK_COLUMNS)] or [[]]
    out = {"table_desc": None, "table_tags": None, "col_desc": {}, "col_tags": {}, "calls": 0, "tokens": 0,
           "cost": 0.0, "cost_unknown": False, "model": None, "errors": []}
    for n, chunk in enumerate(chunks):
        ask_td, ask_tt = (want_table_desc, want_table_tags) if n == 0 else (False, False)
        if not chunk and not (ask_td or ask_tt):
            continue
        prompt, manifest = build_prompt(tenant_id, table, columns, chunk, ask_td, ask_tt)
        manifest["chunk"] = f"{n + 1}/{len(chunks)}"
        budget = TOKENS_PER_COLUMN * len(chunk) + (TOKENS_FOR_TABLE if (ask_td or ask_tt) else 0) + 100
        try:
            result = call(SYSTEM, prompt, budget, {"purpose": "describe_table_batch", "table_id": table["table_id"],
                                                   "column_name": None, "context_manifest": manifest})
            out["calls"] += 1
            out["tokens"] += result.get("tokens") or 0
            if result.get("cost") is None:
                out["cost_unknown"] = True
            else:
                out["cost"] += result["cost"]
            out["model"] = result.get("model") or out["model"]
            data = _parse(result.get("text", ""))
        except Exception as exc:  # noqa: BLE001 -- the caller falls back per item; the reason is kept
            out["errors"].append(f"chunk {n + 1}: {exc}")
            continue
        t = data.get("table") if isinstance(data.get("table"), dict) else {}
        if ask_td and _clean_description(t.get("description")):
            out["table_desc"] = _clean_description(t["description"])
        if ask_tt and _tags(t.get("tags")):
            out["table_tags"] = _tags(t["tags"])
        asked = {c.lower() for c in chunk}
        for item in data.get("columns") or []:
            if not isinstance(item, dict):
                continue
            key = str(item.get("name", "")).lower()
            if key not in asked or key not in real:
                continue  # not asked, or not a real column: ignored
            name = real[key]
            if name in want_col_desc and name not in out["col_desc"] and _clean_description(item.get("description")):
                out["col_desc"][name] = _clean_description(item["description"])
            if name in want_col_tags and name not in out["col_tags"] and _tags(item.get("tags")):
                out["col_tags"][name] = _tags(item["tags"])
    out["missing"] = {"col_desc": set(want_col_desc) - set(out["col_desc"]),
                      "col_tags": set(want_col_tags) - set(out["col_tags"]),
                      "table_desc": bool(want_table_desc and not out["table_desc"]),
                      "table_tags": bool(want_table_tags and not out["table_tags"])}
    return out
