"""
link_reference_glossary.py -- DECISIONS.md #197. Links discovered tables and
columns to the reference (pre-built) glossary of the domains assigned to them
(reference_glossary.py: connection packs, or a table's own packs, narrowest
wins). Every link it writes lands PENDING -- nothing it does is used for
answering until a person (or the LLM-mode reviewer) confirms it on the
"Glossary Mappings" sheet of the Bulk Review Template.

Candidates come from TWO sources, unified into one list per table
(DECISIONS.md #199):
  - the reference (pre-built) terms of the table's effective packs (#197);
  - the tenant's OWN confirmed glossary terms whose business_domain matches
    one of those same pack domains (semantic.get_workspace_glossary_
    candidates) -- a workspace term with no domain set is never a candidate
    for any table ("none" per #198's decision), and a term already adopted
    FROM a pack (reference_term_id set) is not duplicated as a second,
    workspace-flavoured candidate.
A workspace term needs `name_aliases`/`data_kind`/`applies_to` set (#199,
optional columns on business_glossary) to take part in the exact-match pass
and the type check; without them it defaults to 'any'/'column' like every
pre-#199 term, so it can still be found by wording or meaning.

Per table:
  1. Deterministic pass -- no LLM. A column (or table) whose physical name, or
     reviewed business name, matches exactly ONE reference term's name or
     name_alias, with a compatible data type, is proposed with source
     'deterministic'. Two or more exact matches are ambiguous: they go to
     step 3 as candidates instead of being guessed.
  2. Candidates for everything else -- up to 5 reference terms per column,
     type-compatible only, ranked by the better of:
       - lexical overlap (column name/business name/description tokens vs
         term/synonyms/aliases tokens), and
       - embedding similarity (the column's Layer 2 vector vs the reference
         term's cached vector), when the tenant has an embedding config and
         the column has been embedded.
  3. ONE LLM call per table (principle #4: the LLM chooses, code validates).
     It sees the table, each candidate column (name, type, business name/
     description, and a few real values ONLY if sample consent allows) and
     that column's candidate list, and returns
       {"links":[{"column","term_id"|"none","confidence","reason"}]}.
     Every answer is checked: the column must be one we asked about, the
     term id must be on THAT column's candidate list, confidence in 0..1.
     Anything else is dropped and counted. "none" is a normal answer.
  4. Write: adopt the reference term into the tenant glossary (semantic.
     adopt_reference_term) and propose a PENDING link.

Re-runs are cheap and idempotent: a column that already has any link to a
reference term from its packs (pending, confirmed OR rejected) is not sent
to the LLM again unless --force; with --force, rejected (term, column) pairs
are still excluded from its candidates. Rejections are never re-proposed.

Gates: llm_call_allowed(requires_samples=False) for the call itself; real
values are added only when sample_data_allowed() AND
llm_call_allowed(requires_samples=True). With LLM disabled, the
deterministic pass still runs.

CLI:
  python link_reference_glossary.py --tenant-id T [--connection-id C] [--table-id X]
         [--deterministic-only] [--no-embeddings] [--force] [--dry-run] [--yes]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import re
import sys
from typing import Any, Dict, List, Optional, Set, Tuple

import chat_llm
import database
import governance
import reference_glossary
import semantic

logger = logging.getLogger("byod.link_reference_glossary")

MAX_CANDIDATES = 5
CandidateKind = str  # "reference" | "workspace"
MIN_LEXICAL = 0.3
MIN_EMBEDDING = 0.35
DETERMINISTIC_CONFIDENCE = {"alias": 0.95, "term_name": 0.9, "business_name": 0.85}
SAMPLE_VALUES_PER_COLUMN = 5

_STOP = {"the", "a", "an", "of", "and", "or", "for", "to", "in", "on", "by", "id", "is", "flag", "date", "no", "num"}
_KIND_TYPES = {
    "numeric": ("int", "numeric", "decimal", "float", "double", "real", "money", "number", "serial"),
    "date": ("date", "time"),
    "text": ("char", "text", "string", "clob", "name", "xml"),
    "boolean": ("bool", "bit"),
}


# ---------------------------------------------------------------------------
# Pure helpers (unit-tested without a database)
# ---------------------------------------------------------------------------
def norm(name: Optional[str]) -> str:
    return re.sub(r"[^a-z0-9]", "", (name or "").lower())


def tokens(*texts: Optional[str]) -> Set[str]:
    out: Set[str] = set()
    for t in texts:
        if not t:
            continue
        t = re.sub(r"([a-z])([A-Z])", r"\1 \2", t)          # camelCase -> camel Case
        for tok in re.findall(r"[a-z]+|\d+", t.lower()):
            if len(tok) > 1 and tok not in _STOP:
                out.add(tok)
    return out


def split_csv(value: Optional[str]) -> List[str]:
    return [v.strip() for v in (value or "").split(",") if v.strip()]


def kind_compatible(data_kind: str, data_type: Optional[str], is_primary_key: bool = False) -> bool:
    if data_kind in (None, "any") or not data_type:
        return True
    dt = data_type.lower()
    if data_kind == "identifier":
        return not any(k in dt for k in _KIND_TYPES["date"] + _KIND_TYPES["boolean"])
    if data_kind == "boolean":
        return any(k in dt for k in _KIND_TYPES["boolean"]) or dt in ("tinyint", "smallint")
    return any(k in dt for k in _KIND_TYPES[data_kind])


def deterministic_match(name: str, business_name: Optional[str], terms: List[Dict[str, Any]]) -> Tuple[List[Tuple[Dict, str]], str]:
    """Every term that EXACTLY matches this physical/business name, with the
    kind of match. Returns (matches, reason_kind)."""
    n, bn = norm(name), norm(business_name)
    hits: List[Tuple[Dict, str]] = []
    for t in terms:
        if n and n in {norm(a) for a in split_csv(t.get("name_aliases"))}:
            hits.append((t, "alias"))
        elif n and n == norm(t["term"]):
            hits.append((t, "term_name"))
        elif bn and bn == norm(t["term"]):
            hits.append((t, "business_name"))
    return hits, ""


def _as_candidate(row: Dict[str, Any], kind: CandidateKind) -> Dict[str, Any]:
    """One shared shape for a reference-pack term and a workspace glossary
    term (DECISIONS.md #199), so deterministic_match/lexical_score/the LLM
    prompt never need to know which kind they're looking at. `cand_id` is
    what the LLM answers with and what parse_llm_links() validates against;
    `glossary_id` is set only for a workspace term (already exists, needs no
    adoption -- see _write() in run())."""
    return {"cand_id": row["ref_term_id"] if kind == "reference" else f"ws:{row['glossary_id']}",
           "kind": kind, "term": row["term"], "definition": row["definition"],
           "synonyms": row.get("synonyms"), "name_aliases": row.get("name_aliases"),
           "data_kind": row.get("data_kind") or "any", "applies_to": row.get("applies_to") or "column",
           "ref_term_id": row.get("ref_term_id"), "glossary_id": row.get("glossary_id")}


def lexical_score(col_tokens: Set[str], term: Dict[str, Any]) -> float:
    """Share of the COLUMN's own words that the term (name, synonyms,
    aliases) accounts for. Not Jaccard: a term with many synonyms would be
    penalised for being well described, and 'base compensation' vs
    'Employee Pay Rate' would score ~0.07 and never reach the LLM. This is
    only a candidate filter -- the LLM (validated) makes the actual choice."""
    term_tokens = tokens(term["term"], term.get("synonyms"), term.get("name_aliases"))
    if not col_tokens or not term_tokens:
        return 0.0
    return len(col_tokens & term_tokens) / len(col_tokens)


def parse_llm_links(raw: str, allowed: Dict[str, Set[str]]) -> Tuple[List[Dict[str, Any]], List[str]]:
    """Strict validation of the adjudication answer. `allowed` maps each column
    we asked about to the term ids on ITS candidate list. Returns
    (accepted links, reasons for every dropped item). DECISIONS.md #234:
    clarification requests are returned by parse_llm_decisions(); this keeps
    its original two-value contract."""
    links, _clarify, dropped = parse_llm_decisions(raw, allowed)
    return links, dropped


def parse_llm_decisions(raw: str, allowed: Dict[str, Set[str]]
                        ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[str]]:
    """DECISIONS.md #234: (links, clarification requests, dropped reasons).
    A clarification must name at least one of THAT column's candidates; its
    options are filtered to that list (an invented id never reaches a
    person as a choice), and it must carry a question."""
    text = (raw or "").strip()
    if text.startswith("```"):
        text = text.strip("`")
        if text.lower().startswith("json"):
            text = text[4:]
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return [], [], ["response was not valid JSON"]
    items = data.get("links") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return [], [], ["response has no 'links' list"]
    accepted, clarify, dropped, seen = [], [], [], set()
    for item in items:
        if not isinstance(item, dict):
            dropped.append("non-object item"); continue
        col, tid = item.get("column"), item.get("term_id")
        if col not in allowed:
            dropped.append(f"column '{col}' was not asked about"); continue
        if col in seen:
            dropped.append(f"column '{col}' answered twice"); continue
        seen.add(col)
        decision = str(item.get("decision") or "").strip().lower()
        if decision == "clarify" or tid == "clarify":
            opts = [o for o in (item.get("options") or []) if isinstance(o, str) and o in allowed[col]]
            question = str(item.get("question") or "").strip()
            if not opts:
                dropped.append(f"column '{col}': clarification named no candidate from its list"); continue
            if not question:
                dropped.append(f"column '{col}': clarification without a question"); continue
            clarify.append({"column": col, "options": list(dict.fromkeys(opts)), "question": question[:500],
                            "reason": str(item.get("reason") or "")[:500]})
            continue
        if decision == "none" or tid in (None, "none", ""):
            continue
        if tid not in allowed[col]:
            dropped.append(f"'{tid}' is not a candidate for column '{col}'"); continue
        try:
            conf = float(item.get("confidence"))
        except (TypeError, ValueError):
            dropped.append(f"column '{col}': confidence missing or not a number"); continue
        if not 0 <= conf <= 1:
            dropped.append(f"column '{col}': confidence {conf} outside 0..1"); continue
        accepted.append({"column": col, "term_id": tid, "confidence": conf,
                         "reason": str(item.get("reason") or "")[:300]})
    return accepted, clarify, dropped


# ---------------------------------------------------------------------------
# Database reads
# ---------------------------------------------------------------------------
def _tables_in_scope(tenant_id: str, connection_id: Optional[str], table_id: Optional[str]) -> List[Dict[str, Any]]:
    if connection_id:
        governance.require_active_connection(connection_id, tenant_id)
    return database.fetch_all(
        """
        SELECT t.table_id, t.table_name, t.connection_id, st.business_name, st.business_description, st.ai_business_description
        FROM table_metadata t
        JOIN connection_metadata c ON c.connection_id = t.connection_id AND c.active_flag = TRUE
        LEFT JOIN semantic_table_metadata st ON st.table_id = t.table_id
        WHERE t.tenant_id = :tid AND t.active_flag = TRUE
          AND (:cid IS NULL OR t.connection_id = :cid) AND (:xid IS NULL OR t.table_id = :xid)
        ORDER BY t.table_name
        """, {"tid": tenant_id, "cid": connection_id, "xid": table_id})


def _columns(table_id: str) -> List[Dict[str, Any]]:
    return database.fetch_all(
        """
        SELECT c.column_name, c.data_type, c.is_primary_key, sc.business_name,
               COALESCE(sc.business_description, sc.ai_business_description) AS description
        FROM column_metadata c
        LEFT JOIN semantic_column_metadata sc ON sc.table_id = c.table_id AND sc.column_name = c.column_name
        WHERE c.table_id = :t ORDER BY c.ordinal_position, c.column_name
        """, {"t": table_id})


def _existing_reference_links(table_id: str) -> List[Dict[str, Any]]:
    """Links (below) PLUS every (column, candidate) a clarification question
    has covered (DECISIONS.md #234): an open question makes the column
    decided (never asked twice), a 'none'/'skip' answer rejects its offered
    terms for that column (never offered again)."""
    import glossary_clarification
    return _existing_mapping_links(table_id) + glossary_clarification.decided_pairs(table_id)


def _existing_mapping_links(table_id: str) -> List[Dict[str, Any]]:
    """Every link THIS mechanism could have created for the table, from
    either candidate source (DECISIONS.md #199): `cand_id` matches
    `_as_candidate()`'s shape, so a plan's `linked_pairs`/`rejected_pairs`
    can be computed the same way regardless of kind. A link to a term with
    no `reference_term_id` and `source` still 'human' (a person linked it
    directly, never through this mechanism) is naturally excluded, since its
    cand_id (`ws:<glossary_id>`) simply won't match anything in a fresh
    candidate list unless that same term is ALSO domain-eligible -- and if
    it is, treating a human's own link as "already decided" is correct."""
    return database.fetch_all(
        """
        SELECT m.column_name, m.status,
               COALESCE(g.reference_term_id, 'ws:' || m.glossary_id) AS cand_id
        FROM glossary_term_mapping m JOIN business_glossary g ON g.glossary_id = m.glossary_id
        WHERE m.table_id = :t
        """, {"t": table_id})


# ---------------------------------------------------------------------------
# Embedding channel (optional)
# ---------------------------------------------------------------------------
def _embedding_similarities(tenant_id: str, table_id: str, terms: List[Dict[str, Any]],
                            embed_fn=None) -> Dict[Tuple[str, str], float]:
    """{(column_name, cand_id): cosine similarity}. Empty when the tenant has
    no embedding config or the table's columns aren't embedded yet -- lexical
    candidates still work, this channel only adds recall.

    DECISIONS.md #199: `terms` may mix reference-pack and workspace
    candidates; each kind is cached in its OWN table (reference_term_embedding
    is platform-wide and FK'd to reference_glossary_term; glossary_term_
    embedding is per-tenant and FK'd to business_glossary -- a workspace
    term's embedding can't live in the platform-wide table). Both queries key
    on the SAME `cand_id` shape (`t['ref_term_id']` / `f"ws:{glossary_id}"`)
    so the caller never needs to know which table a similarity came from."""
    import layer3_retrieval as l3
    config = l3.get_implementation_config(tenant_id)
    if not config or not terms:
        return {}
    has_vectors = database.fetch_one(
        "SELECT 1 FROM governed_context_column WHERE table_id = :t AND embedding_vector IS NOT NULL "
        "AND embedding_model = :m LIMIT 1", {"t": table_id, "m": config["model"]})
    if not has_vectors:
        return {}
    if embed_fn is None:
        import credential_security
        api_key = credential_security.decrypt_credential(config["credential"])
        embed_fn = lambda text: l3._embed_text(text, api_key, config["model"], config["dimensions"])[0]  # noqa: E731

    ref_terms = [t for t in terms if t["kind"] == "reference"]
    ws_terms = [t for t in terms if t["kind"] == "workspace"]
    sims: Dict[Tuple[str, str], float] = {}
    # (embedding table, FK column, its own id field, the terms of that kind)
    for table_name, fk_col, terms_of_kind in (
        ("reference_term_embedding", "ref_term_id", ref_terms),
        ("glossary_term_embedding", "glossary_id", ws_terms),
    ):
        if not terms_of_kind:
            continue
        real_id = {t["cand_id"]: t["ref_term_id" if fk_col == "ref_term_id" else "glossary_id"] for t in terms_of_kind}
        for t in terms_of_kind:
            text = f"{t['term']}: {t['definition']} Also called: {t.get('synonyms') or ''}"
            h = hashlib.sha256(text.encode("utf-8")).hexdigest()
            cached = database.fetch_one(
                f"SELECT text_hash FROM {table_name} WHERE {fk_col} = :r AND embedding_provider = :p "
                f"AND embedding_model = :m AND embedding_dimensions = :d",
                {"r": real_id[t["cand_id"]], "p": config["provider"], "m": config["model"], "d": config["dimensions"]})
            if cached and cached["text_hash"] == h:
                continue
            vec = embed_fn(text)
            database.execute(
                f"""
                INSERT INTO {table_name} ({fk_col}, embedding_provider, embedding_model, embedding_dimensions,
                                          text_hash, embedding_vector, updated_at)
                VALUES (:r, :p, :m, :d, :h, CAST(:v AS vector), now())
                ON CONFLICT ({fk_col}, embedding_provider, embedding_model, embedding_dimensions) DO UPDATE SET
                    text_hash = EXCLUDED.text_hash, embedding_vector = EXCLUDED.embedding_vector, updated_at = now()
                """, {"r": real_id[t["cand_id"]], "p": config["provider"], "m": config["model"],
                      "d": config["dimensions"], "h": h, "v": l3._vec_literal(vec)})
        rows = database.fetch_all(
            f"""
            SELECT c.column_name, e.{fk_col} AS real_id, 1 - (c.embedding_vector <=> e.embedding_vector) AS sim
            FROM governed_context_column c
            JOIN {table_name} e ON e.embedding_provider = :p AND e.embedding_model = :m
                 AND e.embedding_dimensions = :d AND e.{fk_col} = ANY(:ids)
            WHERE c.table_id = :t AND c.embedding_vector IS NOT NULL AND c.embedding_model = :m
            """, {"t": table_id, "p": config["provider"], "m": config["model"], "d": config["dimensions"],
                  "ids": list(real_id.values())})
        id_by_real = {v: k for k, v in real_id.items()}
        sims.update({(r["column_name"], id_by_real[r["real_id"]]): float(r["sim"]) for r in rows})
    return sims


# ---------------------------------------------------------------------------
# LLM adjudication
# ---------------------------------------------------------------------------
_SYSTEM = (
    "You link database columns to business glossary terms, using each column's name, type, business name, "
    "description (and example values when given) and the table's description. For each column listed, give "
    "exactly one decision:\n"
    "- \"link\": you are confident one term from THAT column's own candidate list is what the column holds. "
    "Give its term_id and a confidence 0..1.\n"
    "- \"none\": no candidate genuinely means what the column holds (a wrong link is worse than no link).\n"
    "- \"clarify\": the metadata is NOT enough to choose -- e.g. two candidates both fit, or the name/description "
    "is too cryptic to tell -- AND the choice matters for meaning. Do not guess. Give a short, specific question a "
    "business user could answer, the reason you can't decide, and the candidate term_ids the answer is between. "
    "Ask only when the answer would materially change what the column means; if a wrong choice would not matter "
    "or no candidate is plausible, answer \"none\" instead.\n"
    "Never invent ids and never use an id from another column's list. Respond with ONLY JSON, no prose: "
    "{\"links\": [{\"column\": \"<column name>\", \"decision\": \"link|none|clarify\", \"term_id\": \"<id, for link>\", "
    "\"confidence\": <0 to 1>, \"reason\": \"<one short sentence>\", \"question\": \"<for clarify>\", "
    "\"options\": [\"<candidate term ids, for clarify>\"]}]}"
)


def build_prompt(table: Dict[str, Any], cols: List[Dict[str, Any]], candidates: Dict[str, List[Dict[str, Any]]],
                 samples: Dict[str, List[str]]) -> str:
    lines = [f"Table: {table['table_name']}"
             + (f" ({table['business_name']})" if table.get("business_name") else "")]
    desc = table.get("business_description") or table.get("ai_business_description")
    if desc:
        lines.append(f"Table description: {desc}")
    lines.append("")
    by_name = {c["column_name"]: c for c in cols}
    for col_name, cands in candidates.items():
        c = by_name[col_name]
        head = f"Column '{col_name}' [type: {c.get('data_type') or 'unknown'}]"
        if c.get("business_name"):
            head += f" business name: {c['business_name']}."
        if c.get("description"):
            head += f" description: {c['description']}"
        lines.append(head)
        if samples.get(col_name):
            lines.append(f"  example values: {', '.join(samples[col_name])}")
        lines.append("  candidates:")
        for t in cands:
            syn = f" (also called: {t['synonyms']})" if t.get("synonyms") else ""
            lines.append(f"    - {t['cand_id']}: {t['term']} -- {t['definition']}{syn}")
        lines.append("")
    return "\n".join(lines)


def _samples(tenant_id: str, table_id: str, cols: List[Dict[str, Any]], names: List[str]) -> Dict[str, List[str]]:
    """Real values go to the LLM only through the SAME per-column gate every
    other LLM step uses -- description_generation.fetch_sample_context()
    (tenant sample consent + is_ai_usable(..., "description_generation"),
    #116) -- checked at call time, plus the LLM ceiling for sending samples
    (llm_call_allowed(requires_samples=True), #85). No second copy of the
    rule here to drift (principle #5 / #197)."""
    if not governance.llm_call_allowed(tenant_id, requires_samples=True):
        return {}
    import description_generation
    out: Dict[str, List[str]] = {}
    for name in names:
        values = description_generation.fetch_sample_context(tenant_id, table_id, name)
        if values:
            out[name] = [str(v)[:40] for v in values[:SAMPLE_VALUES_PER_COLUMN]]
    return out


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------
def plan_table(tenant_id: str, table: Dict[str, Any], use_embeddings: bool = True, force: bool = False,
               embed_fn=None) -> Dict[str, Any]:
    """Everything that can be decided WITHOUT the LLM: deterministic
    proposals, and the per-column candidate lists for the LLM call."""
    packs = reference_glossary.effective_packs_for_table(tenant_id, table["table_id"])
    domain_names = reference_glossary.effective_domain_names(packs["pack_ids"])
    # DECISIONS.md #199: candidates are the pack's reference terms PLUS the
    # tenant's own confirmed terms whose business_domain matches one of those
    # same domains (a term with no domain is never a candidate -- #198).
    terms = [_as_candidate(t, "reference") for t in reference_glossary.active_terms_for_packs(packs["pack_ids"])] \
          + [_as_candidate(t, "workspace") for t in semantic.get_workspace_glossary_candidates(tenant_id, domain_names)]
    plan = {"table": table, "packs": packs, "deterministic": [], "candidates": {}, "skipped_decided": 0,
            "ambiguous": 0, "columns": []}
    if not terms:
        return plan
    by_id = {t["cand_id"]: t for t in terms}
    existing = _existing_reference_links(table["table_id"])
    linked_pairs = {(e["column_name"], e["cand_id"]) for e in existing}
    rejected_pairs = {(e["column_name"], e["cand_id"]) for e in existing if e["status"] == "rejected"}
    decided_cols = {e["column_name"] for e in existing if e["cand_id"] in by_id}

    # table-level terms
    for t in terms:
        if t["applies_to"] != "table":
            continue
        if norm(table["table_name"]) in {norm(a) for a in split_csv(t.get("name_aliases"))} | {norm(t["term"])} \
                and (None, t["cand_id"]) not in linked_pairs:
            plan["deterministic"].append({"column": None, "term": t, "confidence": DETERMINISTIC_CONFIDENCE["alias"],
                                          "reason": f"table name '{table['table_name']}' matches '{t['term']}'"})

    cols = _columns(table["table_id"])
    plan["columns"] = cols
    col_terms = [t for t in terms if t["applies_to"] == "column"]
    sims = _embedding_similarities(tenant_id, table["table_id"], col_terms, embed_fn) if use_embeddings else {}
    for c in cols:
        name = c["column_name"]
        compatible = [t for t in col_terms if kind_compatible(t["data_kind"], c.get("data_type"), c.get("is_primary_key"))]
        hits, _ = deterministic_match(name, c.get("business_name"), compatible)
        hits = [(t, kind) for t, kind in hits if (name, t["cand_id"]) not in rejected_pairs]
        if len(hits) == 1:
            t, kind = hits[0]
            if (name, t["cand_id"]) not in linked_pairs:
                plan["deterministic"].append({"column": name, "term": t, "confidence": DETERMINISTIC_CONFIDENCE[kind],
                                              "reason": f"column name matches {kind.replace('_', ' ')} of '{t['term']}'"})
            continue
        if name in decided_cols and not force:
            plan["skipped_decided"] += 1
            continue
        if len(hits) > 1:
            plan["ambiguous"] += 1
        col_tok = tokens(name, c.get("business_name"), c.get("description"))
        scored = []
        for t in compatible:
            if (name, t["cand_id"]) in rejected_pairs or (name, t["cand_id"]) in linked_pairs:
                continue
            lex = lexical_score(col_tok, t)
            emb = sims.get((name, t["cand_id"]), 0.0)
            forced = any(t is h for h, _ in hits)  # ambiguous exact matches always make the list
            if forced or lex >= MIN_LEXICAL or emb >= MIN_EMBEDDING:
                scored.append((max(lex, emb) + (1.0 if forced else 0.0), t))
        scored.sort(key=lambda x: -x[0])
        if scored:
            plan["candidates"][name] = [t for _s, t in scored[:MAX_CANDIDATES]]
    return plan


def adjudicate(tenant_id: str, plan: Dict[str, Any]) -> Dict[str, Any]:
    table = plan["table"]
    samples = _samples(tenant_id, table["table_id"], plan["columns"], list(plan["candidates"]))
    prompt = build_prompt(table, plan["columns"], plan["candidates"], samples)
    # DECISIONS.md #269: briefed from the engagement journal, like Stage 3's describer -- the step's role plus what
    # has happened so far (the consultant's understanding, the description runs, earlier rejections)
    import engagement
    brief = engagement.briefing(tenant_id, "link_glossary", table.get("connection_id"))
    if brief:
        prompt = brief + "\n\n" + prompt
    result = chat_llm.call_chat(
        tenant_id, _SYSTEM, prompt, max_tokens=2500, temperature=0.0,  # #234: room for questions
        log_context={"purpose": "link_reference_glossary", "table_id": table["table_id"],
                     "context_manifest": {"packs": plan["packs"]["pack_ids"], "columns": len(plan["candidates"]),
                                          "candidates": sum(len(v) for v in plan["candidates"].values()),
                                          "sample_values": bool(samples), "engagement_briefing": bool(brief)}})
    allowed = {col: {t["cand_id"] for t in cands} for col, cands in plan["candidates"].items()}
    links, clarify, dropped = parse_llm_decisions(result.get("text", ""), allowed)
    return {"links": links, "clarify": clarify, "dropped": dropped, "tokens": result.get("tokens", 0),
            "cost": result.get("cost") or 0.0}


def run(tenant_id: str, connection_id: Optional[str] = None, table_id: Optional[str] = None,
        use_llm: bool = True, use_embeddings: bool = True, force: bool = False, dry_run: bool = False,
        yes: bool = False, actor: str = "system:link_reference_glossary", embed_fn=None) -> Dict[str, Any]:
    summary = {"tables": 0, "tables_without_domain": 0, "deterministic_proposed": 0, "llm_proposed": 0,
               "already_linked": 0, "skipped_decided_columns": 0, "ambiguous_columns": 0, "llm_calls": 0,
               "llm_dropped": [], "cost_usd": 0.0, "dry_run": dry_run, "proposals": [],
               "reference_terms_not_standardized": 0, "clarifications_asked": 0, "low_confidence_to_questions": 0}
    import glossary_clarification as gc
    if force and not dry_run:
        # a forced re-link asks afresh: withdraw what is still open for the tables in scope
        for t in _tables_in_scope(tenant_id, connection_id, table_id):
            gc.dismiss_open(tenant_id, t["table_id"], actor=actor)
    plans = []
    packs_in_scope = set()
    for table in _tables_in_scope(tenant_id, connection_id, table_id):
        plan = plan_table(tenant_id, table, use_embeddings=use_embeddings, force=force, embed_fn=embed_fn)
        if not plan["packs"]["pack_ids"]:
            summary["tables_without_domain"] += 1
            continue
        summary["tables"] += 1
        packs_in_scope.update(plan["packs"]["pack_ids"])
        summary["skipped_decided_columns"] += plan["skipped_decided"]
        summary["ambiguous_columns"] += plan["ambiguous"]
        plans.append(plan)

    # DECISIONS.md #203: only standardized reference terms are candidates --
    # say how many in the packs in scope are held back, never silently.
    summary["reference_terms_not_standardized"] = reference_glossary.unstandardized_term_count(sorted(packs_in_scope))
    llm_ok = use_llm and governance.llm_call_allowed(tenant_id, requires_samples=False)
    llm_tables = [p for p in plans if p["candidates"]] if llm_ok else []
    if use_llm and not llm_ok:
        summary["llm_skipped_reason"] = "LLM calls are disabled for this workspace (llm_mode) -- deterministic pass only"
    if llm_tables and not yes and not dry_run:
        answer = input(f"About to make {len(llm_tables)} LLM call(s). Type 'yes' to continue, anything else to skip them: ")
        if answer.strip().lower() != "yes":
            llm_tables = []
            summary["llm_skipped_reason"] = "declined at the confirmation prompt"

    def _write(table_id_: str, column: Optional[str], term: Dict[str, Any], source: str, conf: float, reason: str) -> None:
        summary["proposals"].append({"table_id": table_id_, "column": column, "term": term["term"],
                                     "cand_id": term["cand_id"], "kind": term["kind"], "source": source, "confidence": conf})
        if dry_run:
            return
        gid = term["glossary_id"] if term["kind"] == "workspace" else semantic.adopt_reference_term(
            tenant_id, term["ref_term_id"], actor=actor)
        if semantic.propose_glossary_mapping(tenant_id, gid, table_id_, column, source, conf, reason, actor=actor):
            summary["deterministic_proposed" if source == "deterministic" else "llm_proposed"] += 1
        else:
            summary["already_linked"] += 1

    for plan in plans:
        tid = plan["table"]["table_id"]
        for d in plan["deterministic"]:
            _write(tid, d["column"], d["term"], "deterministic", d["confidence"], d["reason"])
        if plan in llm_tables and not dry_run:
            try:
                outcome = adjudicate(tenant_id, plan)
            except Exception as exc:  # noqa: BLE001 -- one table's failure never blocks the rest
                logger.warning("LLM linking failed for %s: %s", tid, exc)
                summary["llm_dropped"].append(f"{plan['table']['table_name']}: call failed ({exc})")
                continue
            summary["llm_calls"] += 1
            summary["cost_usd"] += float(outcome["cost"] or 0)
            summary["llm_dropped"] += [f"{plan['table']['table_name']}: {d}" for d in outcome["dropped"]]
            cands = {t["cand_id"]: t for ts in plan["candidates"].values() for t in ts}
            tname = plan["table"]["table_name"]
            for link in outcome["links"]:
                if link["confidence"] < gc.CLARIFY_BELOW:
                    # DECISIONS.md #234: a low-confidence pick is a guess -- ask, never propose it
                    # (an automated reviewer could otherwise approve it in LLM mode).
                    col_cands = plan["candidates"][link["column"]]
                    ordered = [cands[link["term_id"]]] + [c for c in col_cands if c["cand_id"] != link["term_id"]]
                    if gc.record_question(tenant_id, tid, link["column"], ordered,
                                          reason=(f"The best match ('{cands[link['term_id']]['term']}') was only "
                                                  f"{link['confidence']:.0%} certain: {link['reason']}").strip(),
                                          question=gc.default_question(tname, link["column"]),
                                          proposed=cands[link["term_id"]], proposed_confidence=link["confidence"],
                                          source="low_confidence", actor=actor):
                        summary["low_confidence_to_questions"] += 1
                    continue
                _write(tid, link["column"], cands[link["term_id"]], "llm", link["confidence"], link["reason"])
            for q in outcome["clarify"]:
                opts = [cands[o] for o in q["options"]]
                others = [c for c in plan["candidates"][q["column"]] if c["cand_id"] not in q["options"]]
                if gc.record_question(tenant_id, tid, q["column"], opts + others, reason=q["reason"] or
                                      "The available metadata is not enough to choose between these terms.",
                                      question=q["question"], proposed=opts[0], source="llm", actor=actor):
                    summary["clarifications_asked"] += 1
    summary["cost_usd"] = round(summary["cost_usd"], 6)
    if not dry_run and summary["tables"]:
        import engagement
        engagement.link_event(tenant_id, summary, connection_id if not table_id else None, actor=actor)
    return summary


def _parse_args(argv=None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Link tables/columns to the reference glossary (all links land pending).")
    p.add_argument("--tenant-id", required=True)
    p.add_argument("--connection-id", default=None, help="Omit to cover every active connection.")
    p.add_argument("--table-id", default=None)
    p.add_argument("--deterministic-only", action="store_true", help="No LLM call at all.")
    p.add_argument("--no-embeddings", action="store_true", help="Lexical candidates only.")
    p.add_argument("--force", action="store_true", help="Re-adjudicate columns that already have a reference link.")
    p.add_argument("--dry-run", action="store_true", help="Show what would be proposed; write nothing, no LLM call.")
    p.add_argument("--yes", action="store_true", help="Skip the cost confirmation prompt.")
    p.add_argument("--actor", default="system:link_reference_glossary")
    return p.parse_args(argv)


def main(argv=None) -> int:
    a = _parse_args(argv)
    try:
        s = run(a.tenant_id, a.connection_id, a.table_id, use_llm=not a.deterministic_only,
                use_embeddings=not a.no_embeddings, force=a.force, dry_run=a.dry_run, yes=a.yes, actor=a.actor)
    except (ValueError, governance.ConnectionUnavailableError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    for p in s["proposals"]:
        where = f"{p['table_id']}" + (f".{p['column']}" if p["column"] else " (table)")
        print(f"  {'would propose' if s['dry_run'] else 'proposed'} [{p['source']}, {p['confidence']:.2f}] {where} -> {p['term']}")
    for d in s["llm_dropped"]:
        print(f"  dropped: {d}")
    print(json.dumps({k: v for k, v in s.items() if k not in ("proposals", "llm_dropped")}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
