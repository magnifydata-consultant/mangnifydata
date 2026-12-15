"""
layer4_assembly.py -- Governed Context Layer 4 (Assembly)
own locked spec.

Takes Layer 3's `retrieve()` output and turns it into an assembled
context (a structured dict) PLUS a rendered prompt string -- ready for a
future Layer 5/Phase 15 SQL-generating LLM call. Does NOT call an LLM
itself: this is pure assembly/templating against data already in the
metadata repository, which means it costs nothing to run and is fully
testable without any live API.

Per own words, Layer 4 assembles:
  "Compiled summary + full column list + real join paths from
  table_relationship_metadata, CONFIRMED status only (already exists,
  no new discovery needed) + relevant profiling stats (distinct values
  for low-cardinality filter columns, so the LLM isn't guessing at
  WHERE clause contents)."

(locked BEFORE this module was written, deliberately):
everything here is keyed by `table_id` -- already connection-qualified
by construction throughout this whole codebase -- and connection/dialect
is resolved PER TABLE via a metadata lookup, never from one outer
`connection_id` applied uniformly. This is what lets a future
multi-connection Layer 3 output flow through this module unchanged.

distinct-value capture for low-cardinality columns
now exists in `profiling_results` (gated, see profiling.py) -- this
module is that feature's first real consumer.
"""
from __future__ import annotations

import json
import logging
import re
from typing import Any, Dict, List, Optional

import database
import business_rules
import layer3_retrieval

logger = logging.getLogger("byod.layer4_assembly")


# ---------------------------------------------------------------------------
# Per-table context (keyed by table_id throughout)
# ---------------------------------------------------------------------------
def resolve_table_connection(table_id: str) -> Dict[str, Any]:
    """table_id -> its real connection/dialect -- looked up fresh per
    table, never assumed from a single outer connection_id. This
    is the one function a future multi-connection Layer 3 would need
    called once per distinct table_id it returns; nothing else in this
    module changes."""
    row = database.fetch_one(
        """
        SELECT t.table_id, t.table_name, t.connection_id, c.type AS dialect, c.connection_name
        FROM table_metadata t
        JOIN connection_metadata c ON c.connection_id = t.connection_id
        WHERE t.table_id = :id
        """,
        {"id": table_id},
    )
    if not row:
        return {"table_id": table_id, "table_name": None, "connection_id": None, "dialect": None, "connection_name": None}
    return dict(row)


def fetch_full_columns(table_id: str) -> List[Dict[str, Any]]:
    """ALL ai_eligible columns for a table -- deliberately NOT scoped to
    Layer 3's top-K scored candidates ("full column list").
    A future SQL Agent needs to see every column it's allowed to use,
    not just the ones that happened to score well against this one
    question's wording."""
    return database.fetch_all(
        """
        SELECT column_name, searchable_text
        FROM governed_context_column
        WHERE table_id = :id AND ai_eligible = TRUE
        ORDER BY column_name
        """,
        {"id": table_id},
    )


def fetch_distinct_values(table_id: str, column_names: List[str]) -> Dict[str, List[str]]:
    """first real consumer. `profiling_results` is
    append-only (every run adds new rows, never overwrites) -- this
    takes only the MOST RECENT distinct_values row per column, via
    DISTINCT ON, not every historical one. Columns with no captured
    values (ungated tenant, high cardinality, or never profiled) simply
    don't appear in the returned dict -- callers check with .get(), a
    missing entry is not an error."""
    if not column_names:
        return {}
    rows = database.fetch_all(
        """
        SELECT DISTINCT ON (column_name) column_name, attribute_value, profiled_at
        FROM profiling_results
        WHERE table_id = :table_id AND attribute_id = 'distinct_values' AND column_name = ANY(:cols)
        ORDER BY column_name, profiled_at DESC
        """,
        {"table_id": table_id, "cols": column_names},
    )
    out = {}
    for r in rows:
        try:
            out[r["column_name"]] = json.loads(r["attribute_value"])
        except (json.JSONDecodeError, TypeError):
            continue
    return out


def strip_unoffered_columns(summary: Optional[str], offered: set) -> Optional[str]:
    """remove from a compiled table description every "Name (column): text [tags: ...]" entry whose
    column is not offered -- so the model never reads a column it may not use, not even its name."""
    if not summary or "Columns: " not in summary:
        return summary
    head, cols = summary.split("Columns: ", 1)
    kept = [part for part in re.split(r";\s+(?=[^;()]*\([^()]+\):)", cols)
            if (m := re.search(r"\(([^()]+)\):", part)) and m.group(1) in offered]
    return head + "Columns: " + "; ".join(kept)


def build_table_context(table_id: str, compiled_summary: Optional[str] = None,
                         column_scores: Optional[Dict[str, Dict[str, Any]]] = None) -> Dict[str, Any]:
    """The full per-table assembly unit -- connection/dialect, every
    eligible column, and distinct values for whichever of those columns
    have them captured. `compiled_summary`, if the caller already has it
    (Layer 3's output carries it for a single_table match), is passed
    through rather than re-fetched -- avoids a redundant lookup for the
    common case; fetched fresh here only when not supplied (e.g. a
    multi_table slot, where Layer 3's candidate dict already has it too,
    but a caller assembling from just a table_id can still get a
    complete context).

    `column_scores`, if given (Layer 3's own
    per-column similarity scoring for THIS table, keyed by column_name --
    `assemble()` below is what filters Layer 3's output down to this
    shape), is now actually threaded through instead of discarded. This
    module still deliberately returns ALL ai_eligible columns, not just
    Layer 3's top-K (a filter column genuinely unrelated to the
    question's main thrust, like a WHERE clause on `gender`, still needs
    to be offered) -- but scored columns are now sorted first (best match
    first, not alphabetical) and each carries its own `match_similarity`
    so the SQL-generating LLM can see WHICH columns Layer 3 actually
    thought were relevant, not an undifferentiated list. `low_confidence_
    columns` mirrors table-level `NO_MATCH_SIMILARITY` floor at
    the column level -- True when nothing scored met it, which
    render_prompt() turns into an explicit caution rather than silence."""
    conn_info = resolve_table_connection(table_id)
    columns = fetch_full_columns(table_id)
    col_names = [c["column_name"] for c in columns]
    distinct_values = fetch_distinct_values(table_id, col_names)
    # for a person cleared for classified data, and only if the workspace setting allows it, the
    # model is also told the classified columns' NAME and TYPE -- added AFTER the values were fetched, so no value,
    # description or sample of a classified column ever reaches the prompt
    import classified_access
    columns = list(columns) + classified_access.model_extra_columns(table_id, set(col_names))

    if compiled_summary is None:
        ctx_row = database.fetch_one(
            "SELECT compiled_summary FROM governed_context_table WHERE table_id = :id", {"id": table_id}
        )
        compiled_summary = ctx_row["compiled_summary"] if ctx_row else None

    # business rules -- also exposed here explicitly,
    # not just relied upon reaching Layer 3 via searchable_text
    # Layer 1 half). A dedicated field lets render_prompt() give rules
    # their own clearly-labeled section, rather than leaving them buried
    # inline in prose the way they appear in compiled_summary.
    active_rules = business_rules.list_rules_for_table(table_id)
    # the query writer reads the description WITHOUT the rule sentences governed_context puts there
    # for table search -- they read as standing filters ("Condition: status = 4"); the rules are shown once, below, in
    # their own block (used by the question / a definition only).
    compiled_summary = strip_rule_sentences(compiled_summary, active_rules)
    # a description compiled before named EVERY column; anything the model is not
    # offered here is cut out of it before the prompt is built
    compiled_summary = strip_unoffered_columns(compiled_summary, {c["column_name"] for c in columns
                                                                  if not c.get("classified")})

    column_scores = column_scores or {}
    annotated = []
    for c in columns:
        score = column_scores.get(c["column_name"])
        annotated.append({
            "column_name": c["column_name"],
            "searchable_text": c["searchable_text"],
            "distinct_values": distinct_values.get(c["column_name"]),  # None if not captured/eligible
            "match_similarity": round(score["similarity"], 4) if score else None,
            "exact_glossary_match": bool(score and score.get("exact_glossary_match")),
        })
    # Scored columns first (best match first), then everything Layer 3
    # never scored (still offered, just not ranked -- e.g. a plausible
    # filter column outside this question's main semantic thrust).
    annotated.sort(key=lambda c: (c["match_similarity"] is None, -(c["match_similarity"] or 0.0)))

    best_similarity = max((c["match_similarity"] for c in annotated if c["match_similarity"] is not None), default=None)
    low_confidence_columns = best_similarity is None or best_similarity < layer3_retrieval.NO_MATCH_SIMILARITY

    return {
        "table_id": table_id,
        "table_name": conn_info["table_name"],
        "connection_id": conn_info["connection_id"],
        "connection_name": conn_info["connection_name"],
        "dialect": conn_info["dialect"],
        "compiled_summary": compiled_summary,
        "business_rules": [
            {
                "rule_name": r["rule_name"], "glossary_term": r["glossary_term"],
                "glossary_id": r.get("glossary_id"),  # to find the term's synonyms
                "description": r.get("description"),
                "condition_text": business_rules.describe_conditions(r["conditions"]),
            }
            for r in active_rules
        ],
        "columns": annotated,
        "best_column_similarity": best_similarity,
        "low_confidence_columns": low_confidence_columns,
    }


# ---------------------------------------------------------------------------
# Confirmed join paths ("CONFIRMED status only")
# ---------------------------------------------------------------------------
ASK_JOIN_POLICIES = ("confirmed_and_suggested", "confirmed_only")


def ask_join_policy(tenant_id: str) -> str:
    """which relationships Ask may join on in this workspace; 'confirmed_and_suggested' unless set."""
    row = database.fetch_one("SELECT ask_join_policy FROM tenant_metadata WHERE tenant_id = :t", {"t": tenant_id})
    value = (row or {}).get("ask_join_policy")
    return value if value in ASK_JOIN_POLICIES else "confirmed_and_suggested"


def set_ask_join_policy(tenant_id: str, policy: str, actor: str) -> None:
    """sets it, and records who changed it and when (governance_audit_log)."""
    if policy not in ASK_JOIN_POLICIES:
        raise ValueError(f"Unknown setting {policy!r}; expected one of {', '.join(ASK_JOIN_POLICIES)}.")
    before = ask_join_policy(tenant_id)
    database.execute("UPDATE tenant_metadata SET ask_join_policy = :p WHERE tenant_id = :t", {"p": policy, "t": tenant_id})
    import json
    database.execute("INSERT INTO governance_audit_log (tenant_id, action, actor, details) VALUES (:t, 'ask_join_policy', "
                     ":u, :d)", {"t": tenant_id, "u": actor, "d": json.dumps({"from": before, "to": policy})})


def joins_among(tenant_id: str, table_ids: List[str]) -> List[Dict[str, Any]]:
    """the relationships Ask may join on among these tables, by the workspace's setting
    confirmed ones always, suggested ones too unless the workspace chose 'confirmed_only'. Each carries its "status"
    (confirmed / suggested). A rejected relationship never appears (join_confidence excludes it)."""
    allow_suggested = ask_join_policy(tenant_id) == "confirmed_and_suggested"
    joins, seen = [], set()
    for i in range(len(table_ids)):
        for j in range(i + 1, len(table_ids)):
            a, b = table_ids[i], table_ids[j]
            if a == b or (a, b) in seen:
                continue
            seen.add((a, b))
            jc = layer3_retrieval.join_confidence(tenant_id, a, b)
            if jc["status"] == "confirmed" or (allow_suggested and jc["status"] == "suggested"):
                joins.append({"table_a": a, "table_b": b, **jc})
    return joins


# (A1): at most this many tables in one answer, the question's own tables plus the bridges between them
MAX_JOIN_TABLES = 6


def bridge_tables(tenant_id: str, table_ids: List[str]) -> tuple:
    """the tables a question's tables need IN BETWEEN to be joined -- each chosen table is connected
    to the ones before it by the SHORTEST path over the relationships Ask may use (setting: confirmed, and
    suggested unless 'confirmed_only'; never a rejected one; never many-to-many -- totals would count rows twice), on
    the first table's connection. Returns ({bridge table id: {its join columns}}, reason): ({}, None) when the tables
    already connect directly or no path exists (the answer then declines as before); ({}, "too_many") when the path
    would pass MAX_JOIN_TABLES (the answer declines and says so)."""
    chosen = list(dict.fromkeys(t for t in table_ids if t))
    if len(chosen) < 2:
        return {}, None
    allow_suggested = ask_join_policy(tenant_id) == "confirmed_and_suggested"
    conn = database.fetch_one("SELECT connection_id FROM table_metadata WHERE table_id = :t", {"t": chosen[0]})
    if not conn:
        return {}, None
    edges = database.fetch_all(
        "SELECT r.source_table_id, r.source_column, r.target_table_id, r.target_column, r.is_reviewed, "
        "COALESCE(r.measured_cardinality, r.cardinality) AS card FROM table_relationship_metadata r "
        "JOIN table_metadata s ON s.table_id = r.source_table_id AND s.active_flag = TRUE "
        "JOIN table_metadata g ON g.table_id = r.target_table_id AND g.active_flag = TRUE "
        "WHERE r.tenant_id = :t AND r.active_flag = TRUE AND s.connection_id = :c AND g.connection_id = :c",
        {"t": tenant_id, "c": conn["connection_id"]})
    graph: Dict[str, List[tuple]] = {}
    for e in edges:
        if not (e["is_reviewed"] or allow_suggested):
            continue
        if (e["card"] or "").upper().replace(" ", "") in ("N:M", "M:N", "N:N", "M:M"):
            continue
        graph.setdefault(e["source_table_id"], []).append((e["target_table_id"], e["source_column"], e["target_column"]))
        graph.setdefault(e["target_table_id"], []).append((e["source_table_id"], e["target_column"], e["source_column"]))
    tree, bridges = {chosen[0]}, {}
    for goal in chosen[1:]:
        if goal in tree:
            continue
        prev, frontier, found = {t: None for t in tree}, list(tree), None
        while frontier and found is None:          # breadth first from everything already joined
            nxt = []
            for node in frontier:
                for other, my_col, other_col in graph.get(node, []):
                    if other not in prev:
                        prev[other] = (node, my_col, other_col)
                        if other == goal:
                            found = other
                            break
                        nxt.append(other)
                if found:
                    break
            frontier = nxt
        if found is None:
            return {}, None                         # no path: the answer declines as before
        node = found
        while prev[node] is not None:
            parent, parent_col, node_col = prev[node]
            for t, col in ((parent, parent_col), (node, node_col)):
                if t not in chosen:
                    bridges.setdefault(t, set()).add(col)
            tree.add(node)
            node = parent
        if len(tree | set(chosen)) > MAX_JOIN_TABLES:
            return {}, "too_many"                   # declined by Layer 5, with the reason
    return bridges, None


def confirmed_joins_among(tenant_id: str, table_ids: List[str]) -> List[Dict[str, Any]]:
    """Every CONFIRMED relationship among a set of tables -- reuses
    layer3_retrieval.join_confidence() directly rather than
    reimplementing the is_reviewed/active_flag mapping a second time
    (own correction to ROADMAP's "status" language
    still applies here unchanged), filtered down to status=="confirmed"
    only, explicit instruction -- a SUGGESTED
    relationship is a Layer 3 ranking signal, not something Layer 4
    should hand an LLM as if it were verified."""
    joins = []
    seen_pairs = set()
    for i in range(len(table_ids)):
        for j in range(i + 1, len(table_ids)):
            a, b = table_ids[i], table_ids[j]
            if a == b or (a, b) in seen_pairs:
                continue
            seen_pairs.add((a, b))
            jc = layer3_retrieval.join_confidence(tenant_id, a, b)
            if jc["status"] == "confirmed":
                joins.append({"table_a": a, "table_b": b, **jc})
    return joins


# ---------------------------------------------------------------------------
# Prompt rendering -- turns the structured context into actual text
# ---------------------------------------------------------------------------
def _render_column_line(col: Dict[str, Any]) -> str:
    line = f"  - {col['column_name']}: {col['searchable_text']}"
    if col.get("distinct_values"):
        line += f" [values: {', '.join(col['distinct_values'])}]"
    # surface Layer 3's own per-column semantic
    # match, when it scored one -- previously discarded entirely, which
    # is exactly what let a weakly-matched column (e.g. "sickleavehours"
    # for a "salary" question) look identical, to the SQL-generating LLM,
    # to a column that actually matched well.
    if col.get("match_similarity") is not None:
        tag = "exact glossary match" if col.get("exact_glossary_match") else f"semantic match: {col['match_similarity']:.2f}"
        line += f" ({tag})"
    return line


def _render_table_block(ctx: Dict[str, Any]) -> str:
    lines = [f"Table: {ctx['table_name']} (dialect: {ctx['dialect']})", ctx["compiled_summary"] or ""]
    if ctx.get("low_confidence_columns"):
        # mirrors table-level floor, at the
        # column level -- nothing in this table scored as a confident
        # match for the question. Explicit, not silent: gives the
        # SQL-generating LLM (and, downstream, layer5_execution.run())
        # an actual way to decline instead of guessing the closest-sounding
        # column, which is exactly what produced the "salary" ->
        # "sickleavehours" misroute this was built to close.
        lines.append(
            "CAUTION: no column below scored as a confident semantic match for this question's specific "
            "request. If none of these columns actually represent what was asked, do not guess -- respond "
            "with exactly NO_CONFIDENT_COLUMN instead of writing SQL."
        )
    lines.append("Columns:")
    lines += [_render_column_line(c) for c in ctx["columns"]]
    # a signed-off rule DEFINES its term; it is not a standing filter on the table. Only rules
    # whose term the question uses reach the writer (shown "as a definition, apply only if asked", the table's
    # other rules were still applied -- the condition of 68 of 74 remaining unasked-condition answers sat there).
    used = [r for r in (ctx.get("business_rules") or []) if r.get("used_in_question")]
    if used:
        lines.append("Business Rule definitions for terms this question uses (apply these EXACT conditions):")
        for r in used:
            lines.append(f"  - '{r['glossary_term']}' = {r['condition_text']}")
    return "\n".join(l for l in lines if l)


def strip_rule_sentences(summary: Optional[str], rules: List[Dict[str, Any]]) -> Optional[str]:
    """`summary` without the exact rule sentences governed_context.rule_sentence() wrote into it."""
    if not summary or not rules:
        return summary
    import governed_context  # local: Layer 4 needs only this one function from the compiler
    out = summary
    for r in rules:
        out = out.replace(governed_context.rule_sentence(r), "")
    return re.sub(r" {2,}", " ", out).strip()


def question_uses_term(question: str, term: str, synonyms: str, broad: Optional[set] = None) -> bool:
    """the question uses `term` when it contains the term or one of its confirmed synonyms as a
    WHOLE word or phrase (test); a broad one-word synonym is only a possible meaning, not a use."""
    hits = layer3_retrieval.vocabulary_for_question(
        question or "", [{"term": term or "", "synonyms": synonyms or "", "definition": "", "table_id": None}], broad=broad)
    return any(h.get("words") for h in hits)


def glossary_used_by_question(question: str, glossary_context: List[Dict[str, Any]],
                              broad: Optional[set] = None) -> List[Dict[str, Any]]:
    """the glossary definitions the SQL writer sees -- only terms the question uses. Layer 3 feeds
    this block from loose substring matches (broad words included), which put e.g. a "shipped" definition in front
    of a question that only said "orders"."""
    return [g for g in (glossary_context or []) if question_uses_term(question, g.get("term"), g.get("synonyms"), broad)]


def mark_rules_used(question: str, rules: List[Dict[str, Any]], broad: Optional[set] = None) -> List[Dict[str, Any]]:
    """copies of `rules` with used_in_question = True when the question uses the rule's term or one
    of its confirmed synonyms as a WHOLE word or phrase -- the same test vocabulary uses. A broad one-word
    synonym (`broad` = {(term lower, word lower)}) is only a POSSIBLE meaning, so it does not make a rule used.
    Each rule: {"glossary_term", "synonyms" (comma-separated, optional), ...}."""
    out = []
    for r in rules:
        term = r.get("glossary_term") or ""
        out.append({**r, "used_in_question": question_uses_term(question, term, r.get("synonyms"), broad)})
    return out


def _broad(tenant_id: str) -> set:
    import synonym_quality  # local: only needed when there is something to mark
    return synonym_quality.broad_synonyms_for(tenant_id, layer3_retrieval.fetch_glossary_terms(tenant_id))


def _glossary_for(tenant_id: str, question: str, glossary_context) -> List[Dict[str, Any]]:
    """the glossary-definitions block keeps only terms the question uses."""
    return glossary_used_by_question(question, glossary_context, _broad(tenant_id)) if glossary_context else []


def used_glossary_in_description(summary: Optional[str], by_column: Dict[Optional[str], List[Dict[str, Any]]],
                                 question: str, broad: Optional[set] = None) -> Optional[str]:
    """the table description with its glossary section rebuilt from only the terms the question uses
    The section is rebuilt with the compiler's own function; if the stored text does not contain exactly
    that section (stale or hand-edited), it is left alone rather than cut blindly."""
    import governed_context as gc
    if not summary:
        return summary
    table_level = by_column.get(None, []) or []
    column_level = [t for col, ts in by_column.items() if col is not None for t in ts]
    if not table_level and not column_level:
        return summary
    exact = gc._table_glossary_text(table_level, column_level)
    if exact not in summary:
        return summary
    def use(t):
        return question_uses_term(question, t.get("term"), t.get("synonyms"), broad)
    tl, cl = [t for t in table_level if use(t)], [t for t in column_level if use(t)]
    new = gc._table_glossary_text(tl, cl) if (tl or cl) else ""
    return re.sub(r" {2,}", " ", summary.replace(exact, new, 1)).strip()


def used_glossary_in_column(text: str, terms: List[Dict[str, Any]], question: str,
                            broad: Optional[set] = None) -> str:
    """a column's text with its " Glossary: ..." sentence rebuilt from only the terms the question
    uses; nothing when none is. Left alone if the text does not end with exactly the compiler's sentence."""
    import governed_context as gc
    terms = (terms or [])[:gc.GLOSSARY_MAX_TERMS_PER_COLUMN]
    if not terms or not text:
        return text
    exact = " Glossary: " + "; ".join(gc._format_glossary_entry(t) for t in terms) + "."
    if not text.endswith(exact):
        return text
    used = [t for t in terms if question_uses_term(question, t.get("term"), t.get("synonyms"), broad)]
    return text[:-len(exact)] + ((" Glossary: " + "; ".join(gc._format_glossary_entry(t) for t in used) + ".") if used else "")


def _use_glossary_text(tenant_id: str, question: str, ctx: Dict[str, Any]) -> None:
    """applies the two functions above to a built table context, in place."""
    import governed_context as gc
    if not ctx.get("table_id"):
        return
    by_column = gc._confirmed_glossary_for_table(tenant_id, ctx["table_id"])
    if not by_column:
        return
    broad = _broad(tenant_id)
    ctx["compiled_summary"] = used_glossary_in_description(ctx.get("compiled_summary"), by_column, question, broad)
    for c in ctx.get("columns") or []:
        c["searchable_text"] = used_glossary_in_column(c.get("searchable_text") or "", by_column.get(c["column_name"]),
                                                       question, broad)


def _mark_context_rules(tenant_id: str, question: str, ctx: Dict[str, Any]) -> None:
    """marks ctx["business_rules"] in place for this question (synonyms from the glossary; broad
    words from synonym_quality, the same source the answer check uses)."""
    rules = ctx.get("business_rules") or []
    if not rules:
        return
    ids = [r["glossary_id"] for r in rules if r.get("glossary_id")]
    syn = {row["glossary_id"]: row["synonyms"] for row in database.fetch_all(
        "SELECT glossary_id, synonyms FROM business_glossary WHERE tenant_id = :t AND glossary_id = ANY(:ids)",
        {"t": tenant_id, "ids": ids})} if ids else {}
    broad = _broad(tenant_id)
    ctx["business_rules"] = mark_rules_used(
        question, [{**r, "synonyms": syn.get(r.get("glossary_id")) or ""} for r in rules], broad)


def _render_glossary_block(glossary_context) -> str:
    """the pre-built glossary's own definitions, put in
    front of the model when it has to build an answer dynamically. Until
    this the SQL fallback saw a column TAGGED as a glossary match but never
    what the term actually MEANT, so "salary" reached the model with no
    bridge to "Employee Pay Rate". Empty context renders nothing at all --
    a prompt with no glossary hits is byte-identical to before."""
    if not glossary_context:
        return ""
    lines = ["Trusted business definitions (pre-built and human-reviewed -- use these to interpret the "
             "question's wording; prefer the mapped column over guessing):"]
    for g in glossary_context:
        line = f"  - '{g['term']}'"
        if g.get("definition"):
            line += f": {g['definition']}"
        if g.get("linked"):
            line += f"  [maps to: {', '.join(g['linked'])}]"
        lines.append(line)
    return "\n".join(lines) + "\n\n"


def render_prompt(assembled: Dict[str, Any]) -> str:
    mode = assembled["mode"]
    if mode == "metric_bypass":
        m = assembled["metric"]
        return (
            f"Question: {assembled['question']}\n\n"
            f"Answer using this pre-defined, human-confirmed metric -- do not derive it from raw columns:\n"
            f"Metric: {m['metric_name']}\n{m.get('searchable_text') or ''}\n"
        )
    if mode == "fact_bypass":
        # mirrors metric_bypass exactly -- a fact is
        # already a directly-answerable, precomputed statement
        # so the prompt is "here is the answer, present it," not "derive
        # an answer from this."
        f = assembled["fact"]
        return (
            f"Question: {assembled['question']}\n\n"
            f"Answer using this already-computed fact -- do not re-derive it from raw columns:\n"
            f"Fact: {f['fact_text']}\n"
        )
    if mode == "single_table":
        return (f"Question: {assembled['question']}\n\n" + _render_glossary_block(assembled.get("glossary_context"))
                + _render_table_block(assembled["table"]))
    if mode == "multi_table":
        parts = [f"Question: {assembled['question']}\n"]
        gb = _render_glossary_block(assembled.get("glossary_context"))
        if gb:
            parts.append(gb.rstrip("\n"))
        for slot in assembled["slots"]:
            parts.append(f"-- Slot ({slot['slot_type']}): {slot['slot_text']} --")
            parts.append(_render_table_block(slot["table"]))
        if assembled["joins"]:
            # by the table NAMES the query is written with (they used to be internal table ids), each
            # column on its own table, and the rules the executed query is checked against
            names = {s["table"]["table_id"]: s["table"]["table_name"] for s in assembled["slots"]}
            parts.append("\nJoin paths (join ONLY on these, written JOIN ... ON a.x = b.y; give every table "
                         "an alias and name every column with it, e.g. e.patient; no subqueries, no WITH; prefer a "
                         "confirmed path over a suggested one):")
            for j in assembled["joins"]:
                src = names.get(j.get("source_table_id"), j.get("source_table_id"))
                tgt = names.get(j.get("target_table_id"), j.get("target_table_id"))
                parts.append(f"  - {src}.{j.get('source_column')} = {tgt}.{j.get('target_column')} "
                             f"({j.get('cardinality') or 'cardinality unknown'}, {j.get('status') or 'confirmed'})")
        else:
            parts.append("\nNo join path exists between the selected tables -- do not guess one.")
        return "\n".join(parts)
    return f"Cannot assemble a prompt -- mode={mode}."


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------
def assemble(retrieval_result: Dict[str, Any], tenant_id: str, question: str) -> Dict[str, Any]:
    """
    Layer 4's entry point. Takes Layer 3's retrieve() output directly.
    Returns {"mode": ..., "prompt": "...", ...structured context...}.

    declined / no_confident_match pass through unchanged -- there is
    nothing to assemble when Layer 3 itself found nothing usable; Layer
    4 does not manufacture a fallback answer.
    """
    mode = retrieval_result.get("mode")

    if mode in ("declined", "no_confident_match"):
        # closest_facts (facts_only's "none covers this,
        # but here's what's close") carried through unchanged, same as reason.
        return {"mode": mode, "prompt": None,
               "reason": retrieval_result.get("reason", "No confident retrieval result to assemble."),
               "closest_facts": retrieval_result.get("closest_facts")}

    if mode == "metric_bypass":
        out = {"mode": mode, "question": question, "metric": retrieval_result["metric"]}
        out["prompt"] = render_prompt(out)
        return out

    if mode == "fact_bypass":
        # this is the actual fix -- Layer 4 literally
        # string-matched only "metric_bypass"/"single_table"/"multi_table"
        # before this, so fact_bypass would have fallen through to the
        # generic "Unrecognized Layer 3 mode" decline at the bottom of
        # this function even after Layer 3 itself started returning it.
        out = {"mode": mode, "question": question, "fact": retrieval_result["fact"]}
        out["prompt"] = render_prompt(out)
        return out

    if mode == "single_table":
        table = retrieval_result.get("table")
        if table is None:
            return {"mode": "declined", "prompt": None, "reason": "single_table mode with no table -- inconsistent Layer 3 output."}
        # Layer 3's own ranked column scores
        # (retrieval_result["columns"]) used to be dropped here entirely --
        # build_table_context() re-fetched an unscored, alphabetical list
        # instead. Scope Layer 3's scores down to just this table's columns
        # and thread them through.
        col_scores = {
            c["column_name"]: c for c in retrieval_result.get("columns", [])
            if c.get("table_id") == table["table_id"]
        }
        ctx = build_table_context(table["table_id"], compiled_summary=table.get("compiled_summary"), column_scores=col_scores)
        _mark_context_rules(tenant_id, question, ctx)
        _use_glossary_text(tenant_id, question, ctx)
        out = {"mode": mode, "question": question, "table": ctx,
               "glossary_context": _glossary_for(tenant_id, question, retrieval_result.get("glossary_context"))}
        out["prompt"] = render_prompt(out)
        return out

    if mode == "multi_table":
        slot_contexts = []
        table_ids = []
        for slot in retrieval_result.get("slots", []):
            if not slot.get("tables"):
                continue
            top = slot["tables"][0]
            col_scores = {
                c["column_name"]: c for c in slot.get("columns", [])
                if c.get("table_id") == top["table_id"]
            }
            ctx = build_table_context(top["table_id"], compiled_summary=top.get("compiled_summary"), column_scores=col_scores)
            _mark_context_rules(tenant_id, question, ctx)
            _use_glossary_text(tenant_id, question, ctx)
            slot_contexts.append({"slot_type": slot["slot_type"], "slot_text": slot["slot_text"], "table": ctx})
            table_ids.append(top["table_id"])
        # (A1): the tables on the path BETWEEN the chosen ones (a bridge such as encounters between
        # medications and payers) -- shortest paths over the relationships Ask may use, at most MAX_JOIN_TABLES in all
        bridges, path_note = bridge_tables(tenant_id, table_ids)
        for bid, keys in bridges.items():
            ctx = build_table_context(bid)
            ctx["columns"] = [c for c in ctx.get("columns", []) if c["column_name"] in keys]   # its join columns only
            ctx["bridge"] = True
            slot_contexts.append({"slot_type": "bridge", "slot_text": "joins the tables above (its join columns only)",
                                  "table": ctx})
            table_ids.append(bid)
        joins = joins_among(tenant_id, table_ids)
        out = {"mode": mode, "question": question, "slots": slot_contexts, "joins": joins,
               "bridges": [b for b in bridges], "path_note": path_note,
               "glossary_context": _glossary_for(tenant_id, question, retrieval_result.get("glossary_context"))}
        out["prompt"] = render_prompt(out)
        return out

    return {"mode": "declined", "prompt": None, "reason": f"Unrecognized Layer 3 mode: {mode!r}"}


# ---------------------------------------------------------------------------
# CLI -- convention, applied from the start this time
# (a real gap had to fix retroactively for layer3_retrieval.py).
# ---------------------------------------------------------------------------
import argparse
import sys


def _parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run Governed Context Layer 4 assembly for one question (calls Layer 3 first).")
    parser.add_argument("--tenant-id", required=True)
    parser.add_argument("--connection-id", default=None, help="Omit to search every ACTIVE connection under the tenant (DECISIONS.md #180).")
    parser.add_argument("--question", required=True)
    return parser.parse_args(argv)


def main(argv=None) -> int:
    args = _parse_args(argv)
    retrieval = layer3_retrieval.retrieve(args.tenant_id, args.connection_id, args.question)
    assembled = assemble(retrieval, args.tenant_id, args.question)
    print(json.dumps(assembled, indent=2, default=str))
    if assembled.get("prompt"):
        print("\n" + "=" * 60 + "\nRENDERED PROMPT\n" + "=" * 60)
        print(assembled["prompt"])
    return 0 if assembled.get("prompt") else 1


if __name__ == "__main__":
    sys.exit(main())
