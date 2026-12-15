"""
standardize_reference_glossary.py -- DECISIONS.md #203. Brings every
reference (pre-built, platform-owned) glossary term to ONE platform standard
before any tenant can use it. Standalone: not part of the implementation
flow, because reference packs belong to no tenant and are prepared once for
every future implementation.

Nothing is rejected. A term either reaches the standard ('standardized',
and only then is it a linker candidate or adoptable) or is marked
'needs_attention' with its open issues listed, and is simply not used until
someone fixes it. The authored content is kept in `authored_content`; every
decision is logged, before and after, in `reference_standardization_log`.

How a term is standardized (principle #4: the LLM proposes, code validates):
  1. Deterministic normalization -- safe mechanical fixes: whitespace, Title
     Case names (acronyms kept), a definition that starts with a capital and
     ends with a period, lower-case de-duplicated synonyms, physical-looking
     synonyms moved to aliases, aliases normalised to snake_case plus the
     term's own snake_case and run-together forms, table terms -> data kind
     'any'.
  2. Standard checks (STANDARD below). Anything still failing that an LLM can
     fix (definition quality, too few everyday synonyms, an unspecified data
     kind, a synonym that is another term's name, an ambiguous alias) goes
     to ONE LLM call per batch of terms, which may only rewrite those fields
     -- never the term name, never applies_to.
  3. The LLM's answer is normalised and re-checked exactly like authored
     content. Passing -> 'standardized'. Still failing -> 'needs_attention'.
  Terms that pass after step 1 never reach the LLM.

The trigger in schema.sql sends any term whose content is later changed by
anything else (the loader, hand-written SQL, psql) back to 'pending'.

Concepts v2 (DECISIONS.md #322, GLOSSARY_STANDARD.md section 2): after the v1 steps every term's concept
fields -- concept_kind, system_aliases, signature, code_list, conditions, relationships -- are checked
(check_v2) and, where missing or failing, proposed by the LLM in batches (only the fields it is asked for;
a proposal that fails the standard is dropped and the field stays as it was). The v2 result is its own
status, concept_status ('complete' / 'needs_attention'), and NEVER changes standard_status: a term already
standardized under v1 keeps its v1 content and status exactly (no re-check, no LLM) -- the vocabulary uses
every term it used before. A pack whose content changed is raised to the next version (2.0 the first time).
`--dry-run` makes no calls, needs no credentials and prices the v2 step; `--no-v2` runs v1 only.

Improve, never worse (DECISIONS.md #323): a term already in use (standardized) is checked against TODAY's v1
standard too; its fixable shortfalls (e.g. fewer synonyms than the minimum) go to the LLM with the others, and a
proposal is applied only if the term then has strictly fewer issues and no new kind of issue -- otherwise it stays
exactly as it was. Its status stays standardized throughout. `--no-improve` leaves in-use terms alone.

LLM credentials: reference content belongs to no tenant, so there is no
tenant whose llm_mode applies to it (no tenant data is sent -- only
platform-authored pack text). `--credential-tenant` names whose Implementation
chat config pays for the call and where the prompt is logged (ai_prompt_log,
purpose 'standardize_reference_glossary'); use an internal platform tenant.

CLI:
  python standardize_reference_glossary.py --credential-tenant T [--pack hr ...] [--term-id hr:x]
         [--force] [--no-llm] [--dry-run] [--batch-size 8] [--v2-batch-size 4] [--no-v2] [--no-improve] [--yes]
  python standardize_reference_glossary.py --report [--pack hr]
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

import database

STANDARD_VERSION = "2.1"   # #322: v1 checks + the concept fields of GLOSSARY_STANDARD.md v2; #325: typical labels
V1_DATA_KINDS = ("numeric", "text", "date", "identifier", "boolean", "any")
# GLOSSARY_STANDARD.md 2.1 also allows number / integer / decimal / datetime / code (#322: schema widened to match)
DATA_KINDS = V1_DATA_KINDS + ("number", "integer", "decimal", "datetime", "code")
CONTENT_FIELDS = ("term", "definition", "synonyms", "name_aliases", "data_kind", "applies_to")

# The standard, as data: used by the checks AND quoted to the LLM, so the two
# can never describe different rules.
STANDARD = {
    "term_min": 3, "term_max": 60,
    "definition_min": 30, "definition_max": 400, "definition_max_sentences": 2,
    "definition_min_new_words": 1,     # at least one word beyond the term's own -- catches tautologies only
    "synonyms_min_column": 3, "synonyms_min_table": 1, "synonym_max_len": 40,
}
STANDARD_TEXT = (
    f"Platform glossary standard v{STANDARD_VERSION}:\n"
    f"- definition: 1 to {STANDARD['definition_max_sentences']} plain-English sentences, "
    f"{STANDARD['definition_min']}-{STANDARD['definition_max']} characters, starting with a capital and "
    "ending with a period. Say what the concept IS in business terms (and its unit or grain where that "
    "applies), so a business user and a database column can both be judged against it. Do not start with "
    "the term's own name, do not just restate the name, do not mention any specific company, product or database.\n"
    f"- synonyms: at least {STANDARD['synonyms_min_column']} (for a table-level term at least "
    f"{STANDARD['synonyms_min_table']}) everyday words or short phrases a business user would actually type "
    "in a question, lower case, never another term's name, never a physical column name. DECISIONS.md #222: "
    "include at least one SHORT, single-word or abbreviated colloquial version, not only multi-word formal "
    "restatements -- e.g. for 'Customer Attrition Rate', 'churn' matters as much as 'customer loss rate'; "
    "a real question is far more likely to use the short word than the formal one.\n"
    "- name_aliases: physical column/table names this concept commonly appears under in real databases, "
    "lower-case snake_case, only names that unambiguously mean THIS concept.\n"
    "- data_kind: one of numeric, text, date, identifier, boolean -- 'any' only for a table-level term.\n"
)

_ACRONYMS = {"id", "hr", "ytd", "mtd", "qtd", "kpi", "sku", "vat", "gl", "ap", "ar", "po", "fte", "pto", "roi",
             "cogs", "ebitda", "crm", "erp", "uom", "iso", "url", "api", "ssn", "tin", "ein", "usd", "bom"}
_STOP = {"a", "an", "the", "of", "for", "to", "and", "or", "in", "on", "at", "by", "is", "are", "be", "as",
         "with", "that", "this", "it", "its", "from", "which", "per", "each", "any", "all", "one", "who"}
_PHYSICAL_RE = re.compile(r"^[a-z0-9]+(_[a-z0-9]+)+$")


# ---------------------------------------------------------------------------
# Pure helpers (unit-tested)
# ---------------------------------------------------------------------------
def split_csv(value: Any) -> List[str]:
    if value is None:
        return []
    items = value if isinstance(value, list) else str(value).split(",")
    return [str(v).strip() for v in items if str(v).strip()]


def join_csv(items: List[str]) -> Optional[str]:
    return ", ".join(items) if items else None


def _words(text: str) -> List[str]:
    return re.findall(r"[a-z0-9]+", (text or "").lower())


def snake(text: str) -> str:
    return "_".join(_words(text))


def normalize_term_name(name: str) -> str:
    name = re.sub(r"\s+", " ", (name or "").replace("_", " ")).strip().rstrip(".:;,")
    if name and (name.islower() or name.isupper()):
        name = " ".join(w.upper() if w.lower() in _ACRONYMS else w.capitalize() for w in name.split(" "))
    return name


def normalize_definition(text: str) -> str:
    text = re.sub(r"\s+", " ", text or "").strip()
    if not text:
        return text
    text = text[0].upper() + text[1:]
    if text[-1] not in ".!?":
        text += "."
    return text


def normalize_alias(alias: str) -> str:
    a = re.sub(r"[\s\-\.]+", "_", alias.strip().lower())
    a = re.sub(r"[^a-z0-9_]", "", a)
    return re.sub(r"_+", "_", a).strip("_")


def normalize_content(c: Dict[str, Any]) -> Tuple[Dict[str, Any], List[Dict[str, str]]]:
    """Safe mechanical fixes only. Returns (new content, changes)."""
    out = dict(c)
    changes: List[Dict[str, str]] = []

    def _set(field: str, value: Any, why: str) -> None:
        if value != out.get(field):
            changes.append({"field": field, "from": out.get(field), "to": value, "why": why})
            out[field] = value

    _set("term", normalize_term_name(out.get("term") or ""), "name format")
    _set("definition", normalize_definition(out.get("definition") or ""), "definition format")
    out_kind = out.get("data_kind") or "any"
    applies = out.get("applies_to") or "column"
    _set("applies_to", applies, "default")
    if applies == "table" and out_kind != "any":
        out_kind = "any"
    _set("data_kind", out_kind, "table-level terms have no data kind")

    term_l = (out["term"] or "").lower()
    synonyms, moved = [], []
    for s in split_csv(out.get("synonyms")):
        s_l = re.sub(r"\s+", " ", s.lower())
        if _PHYSICAL_RE.match(s_l):
            moved.append(s_l)          # a physical name, not everyday wording
            continue
        if s_l != term_l and s_l not in synonyms:
            synonyms.append(s_l)
    _set("synonyms", join_csv(synonyms), "lower case, de-duplicated, physical names moved to aliases")

    aliases: List[str] = []
    for a in split_csv(out.get("name_aliases")) + moved + [snake(out["term"]), snake(out["term"]).replace("_", "")]:
        n = normalize_alias(a)
        if n and n not in aliases:
            aliases.append(n)
    _set("name_aliases", join_csv(aliases), "snake_case, de-duplicated, term's own physical forms added")
    return out, changes


def check_content(c: Dict[str, Any], others: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Every standard the term still misses. `others` = the other ACTIVE terms
    of the same pack. Each issue: {code, detail, llm_fixable}."""
    issues: List[Dict[str, Any]] = []

    def add(code: str, detail: str, llm_fixable: bool = True) -> None:
        issues.append({"code": code, "detail": detail, "llm_fixable": llm_fixable})

    term, definition = c.get("term") or "", c.get("definition") or ""
    if not STANDARD["term_min"] <= len(term) <= STANDARD["term_max"]:
        add("term_length", f"name must be {STANDARD['term_min']}-{STANDARD['term_max']} characters", False)
    if len(definition) < STANDARD["definition_min"]:
        add("definition_too_short", f"under {STANDARD['definition_min']} characters")
    if len(definition) > STANDARD["definition_max"]:
        add("definition_too_long", f"over {STANDARD['definition_max']} characters")
    if len(re.findall(r"[.!?](\s|$)", definition)) > STANDARD["definition_max_sentences"]:
        add("definition_too_many_sentences", f"more than {STANDARD['definition_max_sentences']} sentences")
    if term and re.match(rf"^\W*{re.escape(term.lower())}\b", definition.lower()):
        add("definition_starts_with_term", "starts by repeating the term's name")
    new_words = {w for w in _words(definition) if w not in _STOP} - set(_words(term))
    if len(new_words) < STANDARD["definition_min_new_words"]:
        add("definition_circular", "only restates the term's own words")

    synonyms = split_csv(c.get("synonyms"))
    need = STANDARD["synonyms_min_table"] if c.get("applies_to") == "table" else STANDARD["synonyms_min_column"]
    if len(synonyms) < need:
        add("synonyms_too_few", f"{len(synonyms)} everyday synonym(s), standard is at least {need}")
    long = [s for s in synonyms if len(s) > STANDARD["synonym_max_len"]]
    if long:
        add("synonym_too_long", f"too long to be everyday wording: {long}")
    if c.get("applies_to") == "column" and (c.get("data_kind") or "any") == "any":
        add("data_kind_unspecified", "a column-level term needs a data kind")
    if (c.get("data_kind") or "any") not in DATA_KINDS:
        add("data_kind_invalid", f"must be one of {DATA_KINDS}", False)

    other_names = {(o.get("term") or "").lower(): o for o in others}
    clash = [s for s in synonyms if s in other_names]
    if clash:
        add("synonym_is_other_term", f"synonym(s) {clash} are other terms' names in this pack")
    my_aliases = set(split_csv(c.get("name_aliases")))
    for o in others:
        shared = my_aliases & set(split_csv(o.get("name_aliases")))
        if shared:
            add("alias_ambiguous", f"alias(es) {sorted(shared)} also used by '{o.get('term')}' -- an exact "
                                   "match would be ambiguous")
        mine, theirs = set(_words(definition)) - _STOP, set(_words(o.get("definition") or "")) - _STOP
        if mine and theirs and len(mine & theirs) / len(mine | theirs) > 0.85:
            add("definition_duplicates_other", f"definition nearly identical to '{o.get('term')}'", False)
    return issues


def parse_llm_terms(text: str, asked: Dict[str, Dict[str, Any]]) -> Tuple[Dict[str, Dict[str, Any]], List[str]]:
    """Accept only answers for terms we asked about, with allowed fields and
    valid values. Returns ({ref_term_id: fields}, dropped reasons)."""
    cleaned = (text or "").strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.strip("`")
        cleaned = cleaned[4:] if cleaned.startswith("json") else cleaned
    try:
        data = json.loads(cleaned)
    except (json.JSONDecodeError, TypeError, ValueError):
        return {}, ["response was not valid JSON"]
    if isinstance(data, dict):
        data = data.get("terms", [])
    if not isinstance(data, list):
        return {}, ["response was not a JSON list"]
    out, dropped = {}, []
    for item in data:
        if not isinstance(item, dict) or item.get("ref_term_id") not in asked:
            dropped.append(f"unknown or missing ref_term_id: {item.get('ref_term_id') if isinstance(item, dict) else item!r}")
            continue
        rid = item["ref_term_id"]
        if rid in out:
            dropped.append(f"{rid}: answered twice")
            continue
        fields = {}
        if isinstance(item.get("definition"), str) and item["definition"].strip():
            fields["definition"] = item["definition"]
        if item.get("synonyms") is not None:
            fields["synonyms"] = join_csv(split_csv(item["synonyms"]))
        if item.get("name_aliases") is not None:
            fields["name_aliases"] = join_csv(split_csv(item["name_aliases"]))
        if item.get("data_kind") is not None:
            if item["data_kind"] in DATA_KINDS:
                fields["data_kind"] = item["data_kind"]
            else:
                dropped.append(f"{rid}: invalid data_kind {item['data_kind']!r} ignored")
        out[rid] = fields
    return out, dropped




# ---------------------------------------------------------------------------
# DECISIONS.md #322 / PACKS.md P5: concepts v2 (GLOSSARY_STANDARD.md section 2)
# ---------------------------------------------------------------------------
# The v2 fields of a concept, checked against the standard and -- for the existing terms -- proposed by the
# model where missing (principle #4: the model proposes, code validates). Kept apart from the v1 checks on
# purpose: a v2 result is its own status (concept_status) and NEVER changes standard_status, so no term the
# vocabulary uses today is taken away by the upgrade.
V2_FIELDS = ("concept_kind", "system_aliases", "signature", "code_list", "conditions", "relationships")
CONCEPT_KINDS = ("entity", "identifier", "attribute", "measure_basis", "code", "date", "amount", "quantity", "flag",
                 "text")
SYSTEMS = ("sap", "oracle", "dynamics", "salesforce", "other")
SIGNATURE_KEYS = ("data_types", "patterns", "examples", "length", "range", "unit", "distinct_ratio")
DISTINCT_RATIOS = ("low", "high", "unique")
RELATIONSHIP_TYPES = ("part_of", "kind_of", "belongs_to", "has_many", "same_as")
CONDITION_OPS = ("=", "<>", "in", "not_in", "is_null", "is_not_null", ">", ">=", "<", "<=")
_NO_VALUE_OPS = ("is_null", "is_not_null")
# which data kinds fit a concept kind (a mismatch means one of the two is wrong); kinds not listed fit any
_KIND_FITS = {
    "amount": {"numeric", "number", "integer", "decimal"},
    "quantity": {"numeric", "number", "integer", "decimal"},
    "measure_basis": {"numeric", "number", "integer", "decimal", "identifier"},
    "date": {"date", "datetime"},
    "flag": {"boolean", "code", "text", "numeric", "number", "integer"},
}
STANDARD_V2_TEXT = (
    "Concept fields (GLOSSARY_STANDARD.md v2):\n"
    f"- concept_kind: one of {', '.join(CONCEPT_KINDS)}. 'entity' is a table-level concept (a thing with its own "
    "records); every column-level concept is one of the others. 'code' and 'flag' concepts take a code_list.\n"
    f"- system_aliases: an object with any of the keys {', '.join(SYSTEMS)}, each a list of the field or table "
    "names this concept has in that business system. Only names you are confident of; omit a system you are not "
    "sure about. Never one customer's or one sample database's names.\n"
    f"- signature: how the DATA looks, with any of {', '.join(SIGNATURE_KEYS)}: data_types (database types), "
    "patterns (regular expressions over the values), examples (illustrative values, never real customer data), "
    "length {min,max}, range {min,max}, unit, distinct_ratio "
    f"({'/'.join(DISTINCT_RATIOS)}: low = a grouping, high = an identifier).\n"
    "- A concept whose values are one of a small set of states, types or categories (a status, a type, a priority, a "
    "category) is a 'code' concept -- never 'text'. 'text' is free wording (a description, a note, a name).\n"
    "- code_list (code / flag concepts), one of three forms (#325): (1) a short universal list with codes: "
    "[{code, label, synonyms, meaning}], codes as strings (e.g. yes/no); (2) TYPICAL LABELS when the values are "
    "the same idea everywhere but each system codes them differently: [{label, synonyms, meaning}] with no code "
    "(e.g. a purchase order status: Draft, Approved, Open, Received, Closed, Cancelled) -- each workspace maps its "
    "own codes to these labels later; (3) a reference to a large published standard: {\"standard\": \"ISO 4217\"} "
    "(the pattern and examples go in the signature). Never invent values a business would not recognise.\n"
    "- conditions (optional): standard business conditions built on this concept: [{name, definition, synonyms, "
    "rule: {concept, op, labels}}]; rule.concept is a concept id from the list given, op one of "
    f"{', '.join(CONDITION_OPS)}; a rule names concepts and labels, never column names.\n"
    "- relationships (optional): [{type, target}], type one of "
    f"{', '.join(RELATIONSHIP_TYPES)}, target a concept id from the list given and never this concept itself.\n"
)


def _clean_list(value: Any, lower: bool = False) -> List[str]:
    items = value if isinstance(value, list) else split_csv(value)
    out: List[str] = []
    for v in items:
        if isinstance(v, (dict, list)) or v is None:
            continue
        s = re.sub(r"\s+", " ", str(v)).strip()
        s = s.lower() if lower else s
        if s and s not in out:
            out.append(s)
    return out


def _as_json(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except (json.JSONDecodeError, ValueError):
            return value
    return value


def v2_of(row: Dict[str, Any], authored: bool = False) -> Dict[str, Any]:
    """The v2 fields of a row: as authored (authored_v2, once a run has recorded it) or as they are now."""
    if authored and row.get("authored_v2"):
        a = _as_json(row["authored_v2"])
        return {f: a.get(f) for f in V2_FIELDS}
    return {f: _as_json(row.get(f)) for f in V2_FIELDS}


def _normalize_code_items(items: Any) -> Any:
    if not isinstance(items, list):
        return items
    out = []
    for it in items:
        if not isinstance(it, dict):
            out.append(it)
            continue
        e = {"label": re.sub(r"\s+", " ", str(it.get("label") or "")).strip()}
        if it.get("code") is not None and str(it.get("code")).strip():   # #325: optional (typical labels)
            e = {"code": str(it["code"]).strip(), **e}
        syn = _clean_list(it.get("synonyms"), lower=True)
        if syn:
            e["synonyms"] = syn
        if it.get("meaning"):
            e["meaning"] = normalize_definition(str(it["meaning"]))
        out.append(e)
    return out


def normalize_v2(v2: Dict[str, Any]) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """Safe mechanical fixes to the v2 fields only. Returns (new v2, changes)."""
    out = {f: v2.get(f) for f in V2_FIELDS}
    changes: List[Dict[str, Any]] = []

    def _set(field: str, value: Any, why: str) -> None:
        if value != out.get(field):
            changes.append({"field": field, "from": out.get(field), "to": value, "why": why})
            out[field] = value

    if out["concept_kind"] is not None:
        _set("concept_kind", str(out["concept_kind"]).strip().lower().replace(" ", "_") or None, "concept kind format")
    sa = out["system_aliases"]
    if isinstance(sa, dict):
        norm: Dict[str, List[str]] = {}
        for k, v in sa.items():
            key = str(k).strip().lower()
            key = key if key in SYSTEMS else "other"
            for name in _clean_list(v):
                norm.setdefault(key, [])
                if name not in norm[key]:
                    norm[key].append(name)
        _set("system_aliases", norm or None, "system aliases: known systems, de-duplicated")
    sig = out["signature"]
    if isinstance(sig, dict):
        s2 = {k: sig[k] for k in SIGNATURE_KEYS if k in sig and sig[k] not in (None, "", [], {})}
        for k in ("data_types", "patterns", "examples"):
            if k in s2:
                s2[k] = _clean_list(s2[k], lower=(k == "data_types"))
        if isinstance(s2.get("distinct_ratio"), str):
            s2["distinct_ratio"] = s2["distinct_ratio"].strip().lower()
        _set("signature", s2 or None, "signature: known keys only")
    cl = out["code_list"]
    if isinstance(cl, dict) and isinstance(cl.get("standard"), str):     # #325: a published standard, by name
        _set("code_list", {"standard": re.sub(r"\s+", " ", cl["standard"]).strip()}, "code list format")
    elif isinstance(cl, dict):
        _set("code_list", {str(k).strip(): _normalize_code_items(v) for k, v in cl.items()} or None, "code list format")
    elif isinstance(cl, list):
        _set("code_list", _normalize_code_items(cl) or None, "code list format")
    conds = out["conditions"]
    if isinstance(conds, list):
        nc = []
        for c in conds:
            if not isinstance(c, dict):
                nc.append(c)
                continue
            rule = c.get("rule") if isinstance(c.get("rule"), dict) else c.get("rule")
            if isinstance(rule, dict):
                rule = {k: v for k, v in rule.items() if v is not None}
                if "op" in rule:
                    rule["op"] = str(rule["op"]).strip().lower()
                if "labels" in rule:
                    rule["labels"] = _clean_list(rule["labels"])
            e = {"name": normalize_term_name(str(c.get("name") or "")),
                 "definition": normalize_definition(str(c.get("definition") or "")),
                 "synonyms": _clean_list(c.get("synonyms"), lower=True), "rule": rule}
            nc.append(e)
        _set("conditions", nc or None, "conditions format")
    rels = out["relationships"]
    if isinstance(rels, list):
        nr, seen = [], set()
        for r in rels:
            if not isinstance(r, dict):
                nr.append(r)
                continue
            e = {"type": str(r.get("type") or "").strip().lower(), "target": str(r.get("target") or "").strip()}
            if (e["type"], e["target"]) not in seen:
                seen.add((e["type"], e["target"]))
                nr.append(e)
        _set("relationships", nr or None, "relationships: de-duplicated")
    return out, changes


def code_labels(code_list: Any) -> set:
    """Every label (lower case) of a code list, in either of its two shapes (2.3)."""
    if isinstance(code_list, dict) and "standard" in code_list:
        return set()
    lists = code_list.values() if isinstance(code_list, dict) else [code_list or []]
    return {str(i.get("label") or "").strip().lower() for lst in lists if isinstance(lst, list)
            for i in lst if isinstance(i, dict) and i.get("label")}


def _number(v: Any) -> bool:
    return v is None or (isinstance(v, (int, float)) and not isinstance(v, bool))


def check_v2(ref_term_id: str, content: Dict[str, Any], v2: Dict[str, Any], known_ids: set,
             labels_by_id: Dict[str, set]) -> List[Dict[str, Any]]:
    """Every rule of the v2 standard the concept still misses. `content` = its v1 fields, `known_ids` = every
    active concept id (any pack), `labels_by_id` = code-list labels per concept id. Each issue:
    {code, detail, field, llm_fixable}. Recommended fields that are simply absent are NOT issues (see v2_gaps)."""
    issues: List[Dict[str, Any]] = []

    def add(code: str, detail: str, field: str, fixable: bool = True) -> None:
        issues.append({"code": code, "detail": detail, "field": field, "llm_fixable": fixable})

    kind = v2.get("concept_kind")
    applies = content.get("applies_to") or "column"
    if not kind:
        add("concept_kind_missing", "every concept needs a concept_kind", "concept_kind")
    elif kind not in CONCEPT_KINDS:
        add("concept_kind_invalid", f"must be one of {CONCEPT_KINDS}", "concept_kind")
    else:
        if (applies == "table") != (kind == "entity"):
            add("concept_kind_mismatch", f"a {applies}-level concept cannot be '{kind}' ('entity' is exactly the "
                                         "table-level kind)", "concept_kind")
        fits = _KIND_FITS.get(kind)
        dk = content.get("data_kind") or "any"
        if fits and dk != "any" and dk not in fits:
            add("concept_kind_vs_data_kind", f"'{kind}' does not fit data kind '{dk}'", "concept_kind")
        if kind in ("code", "flag") and not v2.get("code_list"):
            add("code_list_missing", f"a '{kind}' concept needs a code_list with labels", "code_list")

    cl = v2.get("code_list")
    if cl is not None:
        bad = []
        if isinstance(cl, dict) and "standard" in cl:   # #325: a published standard by name
            if not isinstance(cl["standard"], str) or len(cl["standard"].strip()) < 3 or len(cl) != 1:
                bad.append("a standard reference is {\"standard\": \"<name>\"} only")
            lists = []
        else:
            lists = list(cl.values()) if isinstance(cl, dict) else [cl]
        for lst in lists:
            if not isinstance(lst, list) or not lst:
                bad.append("each code list must be a non-empty list")
                continue
            codes, labels = [], []
            for it in lst:
                if not isinstance(it, dict) or not it.get("label"):
                    bad.append("every value needs a label")   # #325: the code is optional (typical labels)
                    break
                if it.get("code"):
                    codes.append(it["code"])
                labels.append(it["label"].lower())
            if len(set(codes)) != len(codes):
                bad.append("duplicate codes")
            if len(set(labels)) != len(labels):
                bad.append("duplicate labels")
            if codes and len(codes) != len(labels):
                bad.append("either every value has a code or none has (typical labels)")
        if bad:
            add("code_list_invalid", "; ".join(sorted(set(bad))), "code_list")

    sa = v2.get("system_aliases")
    if sa is not None and (not isinstance(sa, dict) or any(k not in SYSTEMS or not isinstance(v, list) for k, v in sa.items())):
        add("system_aliases_invalid", f"an object with keys among {SYSTEMS}, each a list of names", "system_aliases")

    sig = v2.get("signature")
    if sig is not None:
        bad = []
        if not isinstance(sig, dict):
            bad.append("must be an object")
        else:
            for p in sig.get("patterns") or []:
                try:
                    re.compile(p)
                except re.error:
                    bad.append(f"pattern {p!r} is not a valid regular expression")
            if sig.get("distinct_ratio") is not None and sig["distinct_ratio"] not in DISTINCT_RATIOS:
                bad.append(f"distinct_ratio must be one of {DISTINCT_RATIOS}")
            for k in ("length", "range"):
                b = sig.get(k)
                if b is None:
                    continue
                if not isinstance(b, dict) or not _number(b.get("min")) or not _number(b.get("max")):
                    bad.append(f"{k} must be {{min, max}} numbers")
                elif b.get("min") is not None and b.get("max") is not None and b["min"] > b["max"]:
                    bad.append(f"{k} min is above max")
        if bad:
            add("signature_invalid", "; ".join(bad), "signature")

    conds = v2.get("conditions")
    if conds is not None:
        bad = []
        if not isinstance(conds, list):
            bad.append("must be a list")
        else:
            for c in conds:
                if not isinstance(c, dict):
                    bad.append("each condition must be an object"); continue
                nm = c.get("name") or "?"
                if len(c.get("definition") or "") < 20:
                    bad.append(f"'{nm}': a definition of at least 20 characters")
                rule = c.get("rule")
                if not isinstance(rule, dict):
                    bad.append(f"'{nm}': needs a rule"); continue
                tgt, op = rule.get("concept"), rule.get("op")
                if tgt not in known_ids:
                    bad.append(f"'{nm}': rule.concept {tgt!r} is not a known concept id")
                if op not in CONDITION_OPS:
                    bad.append(f"'{nm}': op {op!r} is not one of {CONDITION_OPS}")
                elif op not in _NO_VALUE_OPS and not rule.get("labels") and rule.get("value") is None:
                    bad.append(f"'{nm}': op '{op}' needs labels or a value")
                known = labels_by_id.get(tgt) or set()
                missing = [lb for lb in rule.get("labels") or [] if known and lb.lower() not in known]
                if missing:
                    bad.append(f"'{nm}': labels {missing} are not in {tgt}'s code list")
        if bad:
            add("condition_invalid", "; ".join(bad), "conditions")

    rels = v2.get("relationships")
    if rels is not None:
        bad = []
        if not isinstance(rels, list):
            bad.append("must be a list")
        else:
            for r in rels:
                if not isinstance(r, dict) or r.get("type") not in RELATIONSHIP_TYPES:
                    bad.append(f"type must be one of {RELATIONSHIP_TYPES}"); continue
                if r.get("target") == ref_term_id:
                    bad.append("a concept cannot relate to itself")
                elif r.get("target") not in known_ids:
                    bad.append(f"target {r.get('target')!r} is not a known concept id")
        if bad:
            add("relationship_invalid", "; ".join(sorted(set(bad))), "relationships")
    return issues


def v2_gaps(v2: Dict[str, Any]) -> List[str]:
    """Recommended / optional v2 fields still absent -- offered to the model to fill, never an issue. A concept
    with no kind yet (or a code / flag concept without one) is also offered code_list in the SAME call, since the
    need for a code list only appears once the kind is chosen."""
    gaps = [f for f in ("signature", "system_aliases", "conditions", "relationships") if v2.get(f) in (None, [], {})]
    if not v2.get("code_list") and (not v2.get("concept_kind") or v2.get("concept_kind") in ("code", "flag")):
        gaps.append("code_list")
    return gaps


def concept_brief(t: Dict[str, Any]) -> str:
    """DECISIONS.md #327: how a generator shows one term -- its id, name and data kind as before, plus (when the
    concept is v2) its concept kind and code-list labels, so a proposal sums amounts, counts entities and filters
    by real labels instead of aggregating a status."""
    extra = ""
    if t.get("concept_kind"):
        extra += f", {t['concept_kind']}"
    labels = sorted(code_labels(_as_json(t.get("code_list"))))
    if labels:
        extra += ", labels: " + "/".join(labels[:8]) + ("/..." if len(labels) > 8 else "")
    return f"{t['ref_term_id']} ({t['term']}, {t['data_kind']}{extra}): {t['definition']}"


def parse_llm_v2(text: str, asked: Dict[str, Dict[str, Any]]) -> Tuple[Dict[str, Dict[str, Any]], List[str]]:
    """Accept only answers for concepts we asked about, and only the v2 fields each was asked for."""
    cleaned = (text or "").strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.strip("`")
        cleaned = cleaned[4:] if cleaned.startswith("json") else cleaned
    try:
        data = json.loads(cleaned)
    except (json.JSONDecodeError, TypeError, ValueError):
        return {}, ["response was not valid JSON"]
    if isinstance(data, dict):
        data = data.get("concepts", data.get("terms", []))
    if not isinstance(data, list):
        return {}, ["response was not a JSON list"]
    out, dropped = {}, []
    for item in data:
        rid = item.get("ref_term_id") if isinstance(item, dict) else None
        if rid not in asked:
            dropped.append(f"unknown or missing ref_term_id: {rid!r}")
            continue
        if rid in out:
            dropped.append(f"{rid}: answered twice")
            continue
        allowed = asked[rid]["v2_allowed"]
        fields = {k: item[k] for k in V2_FIELDS if k in item and k in allowed and item[k] is not None}
        extra = [k for k in V2_FIELDS if k in item and k not in allowed]
        if extra:
            dropped.append(f"{rid}: fields not asked for ignored: {extra}")
        out[rid] = fields
    return out, dropped


# ---------------------------------------------------------------------------
# DB
# ---------------------------------------------------------------------------
def fetch_terms(pack_ids: Optional[List[str]], term_id: Optional[str], force: bool) -> List[Dict[str, Any]]:
    return database.fetch_all(
        """
        SELECT t.*, p.domain, p.pack_name FROM reference_glossary_term t
        JOIN reference_glossary_pack p ON p.pack_id = t.pack_id
        WHERE t.active_flag = TRUE
          AND (CAST(:packs AS TEXT[]) IS NULL OR t.pack_id = ANY(CAST(:packs AS TEXT[])))
          AND (CAST(:tid AS TEXT) IS NULL OR t.ref_term_id = :tid)
          AND (:force OR t.standard_status IN ('pending', 'needs_attention')
               OR t.concept_status IN ('pending', 'needs_attention')
               OR t.standard_version IS DISTINCT FROM :version)  -- #322: not yet at this standard
        ORDER BY t.pack_id, t.term
        """, {"packs": pack_ids or None, "tid": term_id, "force": force, "version": STANDARD_VERSION})


def concept_index() -> Tuple[set, Dict[str, set]]:
    """#322: every active concept id (any pack) and each one's code-list labels -- what conditions and
    relationships may point at."""
    rows = database.fetch_all("SELECT ref_term_id, code_list FROM reference_glossary_term WHERE active_flag = TRUE")
    return {r["ref_term_id"] for r in rows}, {r["ref_term_id"]: code_labels(_as_json(r["code_list"])) for r in rows}


def pack_peers(pack_id: str) -> List[Dict[str, Any]]:
    return database.fetch_all(
        "SELECT ref_term_id, term, definition, name_aliases FROM reference_glossary_term "
        "WHERE pack_id = :p AND active_flag = TRUE", {"p": pack_id})


def authored_of(row: Dict[str, Any]) -> Dict[str, Any]:
    """The content to standardize FROM. A 'pending' row's live content IS the
    newest authored input (the trigger resets to pending on any outside
    edit); a processed row starts again from what was authored."""
    if row["standard_status"] != "pending" and row.get("authored_content"):
        a = row["authored_content"]
        return json.loads(a) if isinstance(a, str) else dict(a)
    return {f: row.get(f) for f in CONTENT_FIELDS}


def _llm_batch(caller, pack: Dict[str, Any], items: List[Dict[str, Any]], peer_names: List[str]) -> Dict[str, Any]:
    system = (
        "You bring business glossary terms up to a platform standard. You may rewrite ONLY the fields listed "
        "in each term's issues, keep the term's meaning exactly (never broaden or narrow it), and never change "
        "the term's name. Respond with ONLY a JSON list, no prose, no markdown fence: "
        '[{"ref_term_id": "...", "definition": "...", "synonyms": ["..."], "name_aliases": ["..."], '
        '"data_kind": "numeric|text|date|identifier|boolean"}] -- omit a field you are not changing.\n\n'
        + STANDARD_TEXT
    )
    lines = [f"Domain: {pack['domain']} (pack '{pack['pack_name']}'). Other term names in this pack: "
             + ", ".join(peer_names) + "."]
    for it in items:
        c = it["content"]
        lines.append(json.dumps({
            "ref_term_id": it["ref_term_id"], "term": c["term"], "applies_to": c["applies_to"],
            "definition": c["definition"], "synonyms": split_csv(c["synonyms"]),
            "name_aliases": split_csv(c["name_aliases"]), "data_kind": c["data_kind"],
            "issues": [f"{i['code']}: {i['detail']}" for i in (it.get("improve") or it["issues"]) if i["llm_fixable"]],
        }))
    result = caller(
        # DECISIONS.md #218: 300 + 250/item was in the same too-tight range that silently truncated
        # suggest_reference_metrics.py/suggest_reference_analyses.py's calls (#217) -- a reasoning model's
        # budget covers invisible reasoning tokens too. Raised well clear of that risk; Luna's real cost
        # (#215) makes the difference a rounding error even at full batch_size.
        system, "\n".join(lines), max_tokens=max(4000, 1000 * len(items)), temperature=0.1,
        log_context={"purpose": "standardize_reference_glossary", "table_id": None,
                     "context_manifest": {"pack_id": pack["pack_id"], "standard_version": STANDARD_VERSION,
                                          "ref_term_ids": [it["ref_term_id"] for it in items]}})
    return result


def _write(row: Dict[str, Any], before: Dict[str, Any], after: Dict[str, Any], changes: List[Dict[str, Any]],
           issues: List[Dict[str, Any]], method: str, run_id: str, tokens: Optional[int], cost: Optional[float],
           v2_before: Optional[Dict[str, Any]] = None, v2_after: Optional[Dict[str, Any]] = None,
           v2_issues: Optional[List[Dict[str, Any]]] = None, keep_v1: bool = False,
           improved: bool = False) -> Tuple[str, str]:
    """Write one term. `keep_v1` (#322): a term already standardized under v1 keeps its v1 status exactly as it
    is -- only its v2 fields and v2 status are written. Returns (v1 outcome, v2 outcome)."""
    outcome = row["standard_status"] if keep_v1 else ("needs_attention" if issues else "standardized")
    v2_after = v2_after or {f: None for f in V2_FIELDS}
    concept = "needs_attention" if v2_issues else "complete"
    now = datetime.now(timezone.utc)
    database.execute(
        """
        UPDATE reference_glossary_term SET
            term = :term, definition = :definition, synonyms = :synonyms, name_aliases = :name_aliases,
            data_kind = :data_kind, applies_to = :applies_to,
            standard_status = :status, standard_version = :version, standardized_at = :now,
            standardized_by = CASE WHEN :keep AND NOT :improved THEN standardized_by ELSE :method END,
            standard_issues = CASE WHEN :keep THEN standard_issues ELSE CAST(:issues AS JSONB) END,
            authored_content = CASE WHEN :keep THEN authored_content ELSE
                byod_reference_term_authored(:a_term, :a_definition, :a_synonyms, :a_name_aliases, :a_data_kind,
                                             :a_applies_to) END,
            concept_kind = :concept_kind, system_aliases = CAST(:system_aliases AS JSONB),
            signature = CAST(:signature AS JSONB), code_list = CAST(:code_list AS JSONB),
            conditions = CAST(:conditions AS JSONB), relationships = CAST(:relationships AS JSONB),
            concept_status = :concept, concept_issues = CAST(:concept_issues AS JSONB),
            authored_v2 = CASE WHEN :record_authored THEN CAST(:authored_v2 AS JSONB) ELSE authored_v2 END,
            updated_at = :now
        WHERE ref_term_id = :id
        """,
        {**{f: after[f] for f in CONTENT_FIELDS}, **{f"a_{f}": before.get(f) for f in CONTENT_FIELDS},
         **{f: (json.dumps(v2_after[f]) if v2_after.get(f) is not None else None) for f in V2_FIELDS
            if f != "concept_kind"},
         "concept_kind": v2_after.get("concept_kind"), "keep": keep_v1, "improved": improved,
         "status": outcome, "version": STANDARD_VERSION, "now": now, "method": method,
         "issues": json.dumps(issues) if issues else None, "id": row["ref_term_id"],
         "concept": concept, "concept_issues": json.dumps(v2_issues) if v2_issues else None,
         "authored_v2": json.dumps(v2_before) if v2_before is not None else None,
         # #325: what was AUTHORED is recorded once -- the first time, or when an outside edit made it new input
         "record_authored": row.get("authored_v2") is None or row.get("concept_status") == "pending"})
    database.execute(
        """
        INSERT INTO reference_standardization_log (log_id, run_id, ref_term_id, standard_version, outcome, method,
            before_content, after_content, changes, issues, tokens, cost_usd, created_at, concept_outcome, concept_issues)
        VALUES (:lid, :run, :id, :version, :outcome, :method, CAST(:before AS JSONB), CAST(:after AS JSONB),
                CAST(:changes AS JSONB), CAST(:issues AS JSONB), :tokens, :cost, :now, :concept, CAST(:concept_issues AS JSONB))
        """,
        {"lid": f"stdlog_{uuid.uuid4().hex[:12]}", "run": run_id, "id": row["ref_term_id"], "version": STANDARD_VERSION,
         "outcome": outcome, "method": method, "before": json.dumps({**before, **(v2_before or {})}, default=str),
         "after": json.dumps({**{f: after[f] for f in CONTENT_FIELDS}, **v2_after}, default=str),
         "changes": json.dumps(changes, default=str), "issues": json.dumps(issues) if issues else None,
         "tokens": tokens, "cost": cost, "now": now, "concept": concept,
         "concept_issues": json.dumps(v2_issues) if v2_issues else None})
    return outcome, concept


def _llm_v2_batch(caller, pack: Dict[str, Any], items: List[Dict[str, Any]], pack_ids: List[str]) -> Dict[str, Any]:
    """#322: one call proposes the missing / failing v2 fields of a batch of concepts."""
    system = (
        "You complete business concepts in a pre-built industry glossary to a platform standard. For each concept "
        "return ONLY the fields listed under 'fill' for it; keep its meaning exactly; never change its name, "
        "definition or synonyms. Leave out anything you are not confident is a genuine industry standard -- an "
        "omitted field is better than a guessed one. Respond with ONLY a JSON list, no prose, no markdown fence: "
        '[{"ref_term_id": "...", "concept_kind": "...", "system_aliases": {...}, "signature": {...}, '
        '"code_list": [...], "conditions": [...], "relationships": [...]}] -- omit a field you do not fill.\n\n'
        + STANDARD_V2_TEXT)
    lines = [f"Domain: {pack['domain']} (pack '{pack['pack_name']}').",
             "Concept ids you may use as rule.concept or relationship targets: " + ", ".join(pack_ids) + "."]
    for it in items:
        c, v2 = it["content"], it["v2"]
        lines.append(json.dumps({
            "ref_term_id": it["ref_term_id"], "term": c["term"], "definition": c["definition"],
            "applies_to": c["applies_to"], "data_kind": c["data_kind"], "synonyms": split_csv(c["synonyms"]),
            "current": {f: v2.get(f) for f in V2_FIELDS if v2.get(f) is not None},
            "fill": sorted(it["v2_allowed"]),
            **({"review": "currently typed 'text': if its values are a small set of states / types / categories, "
                          "make it 'code' with a code_list; otherwise leave concept_kind out"} if it.get("review_kind") else {}),
            "issues": [f"{i['code']}: {i['detail']}" for i in it["v2_issues"] if i["llm_fixable"]],
        }, default=str))
    return caller(system, "\n".join(lines), max_tokens=max(6000, 1500 * len(items)), temperature=0.1,
                  log_context={"purpose": "standardize_reference_glossary_v2", "table_id": None,
                               "context_manifest": {"pack_id": pack["pack_id"], "standard_version": STANDARD_VERSION,
                                                    "ref_term_ids": [it["ref_term_id"] for it in items]}})


def bump_pack_version(version: Optional[str]) -> str:
    """#322 (GLOSSARY_STANDARD.md rule 6): a pack whose content changed gets a higher version -- the first time it
    reaches concepts v2 it becomes 2.0, later changes raise the minor number."""
    m = re.match(r"^\s*(\d+)(?:\.(\d+))?", version or "")
    major, minor = (int(m.group(1)), int(m.group(2) or 0)) if m else (0, 0)
    return "2.0" if major < 2 else f"{major}.{minor + 1}"


def estimate_v2(items: List[Dict[str, Any]], batch_size: int, pricing: Optional[Tuple[float, float]]) -> Dict[str, Any]:
    """#322: what a v2 run would cost, before any call: tokens counted from the real prompts (4 characters per
    token) plus an allowance per concept answered; priced when the model's price is known. Reasoning tokens of a
    reasoning model come on top and are not included."""
    out_per_term = 700
    by_pack: Dict[str, List[Dict[str, Any]]] = {}
    for it in items:
        by_pack.setdefault(it["row"]["pack_id"], []).append(it)
    calls, tok_in, tok_out = 0, 0, 0
    for pack_id, its in by_pack.items():
        ids = sorted({r["ref_term_id"] for r in pack_peers(pack_id)})
        for i in range(0, len(its), batch_size):
            batch = its[i:i + batch_size]
            captured = {}
            _llm_v2_batch(lambda sysm, user, **kw: captured.update(n=len(sysm) + len(user)) or {},
                          {"pack_id": pack_id, "domain": its[0]["row"]["domain"], "pack_name": its[0]["row"]["pack_name"]},
                          batch, ids)
            calls += 1
            tok_in += captured["n"] // 4
            tok_out += out_per_term * len(batch)
    cost = None if not pricing else round(tok_in / 1e6 * pricing[0] + tok_out / 1e6 * pricing[1], 4)
    return {"calls": calls, "concepts": len(items), "input_tokens": tok_in, "output_tokens": tok_out, "cost_usd": cost}


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------
def _apply_improvement(p: Dict[str, Any], fields: Dict[str, Any], method: str, summary: Dict[str, Any]) -> None:
    """#323 "improve, never worse" for an in-use term: take only the fields its shortfalls are about, normalised;
    apply them only if the term then has strictly fewer v1 issues and no new kind of issue."""
    allowed = _llm_allowed_fields(p["improve"])
    normalized, _ = normalize_content({**p["content"], **{k: v for k, v in fields.items() if k in allowed}})
    candidate = {**p["content"], **{k: normalized[k] for k in allowed}}
    old = check_content(p["content"], p["others"])
    new = check_content(candidate, p["others"])
    if not {i["code"] for i in new} <= {i["code"] for i in old} or len(new) >= len(old):
        summary["not_improved"] += 1
        summary["llm_dropped"].append(f"{p['ref_term_id']}: proposed {sorted(allowed)} not better -- kept as it was")
        return
    changed = [{"field": k, "from": p["content"].get(k), "to": candidate[k], "why": "llm, improvement (never worse)"}
               for k in allowed if candidate.get(k) != p["content"].get(k)]
    if not changed:
        summary["not_improved"] += 1
        return
    p["content"], p["changes"], p["improved"] = candidate, p["changes"] + changed, True
    p["improve"] = [i for i in new if i["llm_fixable"]]
    summary["improved"] += 1
    summary["llm_terms"] += 1


def estimate_v1(items: List[Dict[str, Any]], batch_size: int, pricing: Optional[Tuple[float, float]]) -> Dict[str, Any]:
    """#323: the v1 LLM step priced like the v2 one (prompts measured, 250 output tokens per term)."""
    by_pack: Dict[str, List[Dict[str, Any]]] = {}
    for it in items:
        by_pack.setdefault(it["row"]["pack_id"], []).append(it)
    calls, tok_in, tok_out = 0, 0, 0
    for pack_id, its in by_pack.items():
        names = sorted({r["term"] for r in pack_peers(pack_id)})
        pack = {"pack_id": pack_id, "domain": its[0]["row"]["domain"], "pack_name": its[0]["row"]["pack_name"]}
        for i in range(0, len(its), batch_size):
            captured: Dict[str, int] = {}
            _llm_batch(lambda sysm, user, **kw: captured.update(n=len(sysm) + len(user)) or {}, pack,
                       its[i:i + batch_size], names)
            calls += 1; tok_in += captured["n"] // 4; tok_out += 250 * len(its[i:i + batch_size])
    cost = None if not pricing else round(tok_in / 1e6 * pricing[0] + tok_out / 1e6 * pricing[1], 4)
    return {"calls": calls, "terms": len(items), "input_tokens": tok_in, "output_tokens": tok_out, "cost_usd": cost}


def _pricing(chat_llm, credential_tenant, api_key, model, provider) -> Optional[Tuple[float, float]]:
    """The model's known price (#119) for the dry-run estimate; None when unknown."""
    try:
        if api_key and model:
            return chat_llm.KNOWN_PRICING.get((provider, model))
        if credential_tenant:   # provider + model only -- no credential needed for an estimate
            row = database.fetch_one(
                "SELECT provider, model FROM chat_provider_config WHERE tenant_id = :t AND active_flag = TRUE "
                "ORDER BY updated_at DESC, created_at DESC LIMIT 1", {"t": credential_tenant})
            key = (row["provider"], row["model"]) if row else ("openai", chat_llm.DEFAULT_MODEL)
            return chat_llm.KNOWN_PRICING.get(key)
    except Exception:  # noqa: BLE001 -- an estimate never blocks a run
        return None
    return None


def run(credential_tenant: Optional[str] = None, pack_ids: Optional[List[str]] = None, term_id: Optional[str] = None,
        force: bool = False, use_llm: bool = True, dry_run: bool = False, batch_size: int = 8,
        yes: bool = False, api_key: Optional[str] = None, model: Optional[str] = None,
        provider: str = "openai", endpoint: Optional[str] = None, log_tenant_id: Optional[str] = None,
        reasoning_effort: Optional[str] = None, timeout: Optional[int] = None, with_v2: bool = True,
        v2_batch_size: int = 4, improve_in_use: bool = True) -> Dict[str, Any]:
    import chat_llm  # local: --no-llm and --report never need it
    caller = None
    pricing = _pricing(chat_llm, credential_tenant, api_key, model, provider)
    if use_llm and not dry_run:
        caller = chat_llm.resolve_caller(credential_tenant, api_key, model, provider,
                                         endpoint or chat_llm.DEFAULT_ENDPOINT,
                                         log_tenant_id=log_tenant_id, reasoning_effort=reasoning_effort,
                                         timeout=timeout)  # raises ValueError if neither given
    run_id = f"stdrun_{uuid.uuid4().hex[:10]}"
    summary = {"run_id": run_id, "checked": 0, "standardized": 0, "needs_attention": 0, "llm_calls": 0,
               "llm_terms": 0, "tokens": 0, "cost_usd": 0.0, "llm_dropped": [], "batches_truncated": [],
               "dry_run": dry_run, "terms": []}
    rows = fetch_terms(pack_ids, term_id, force)
    by_pack: Dict[str, List[Dict[str, Any]]] = {}
    for r in rows:
        by_pack.setdefault(r["pack_id"], []).append(r)

    # Plan every term first (no writes), so the LLM spend is known before it happens.
    plans = []
    known_ids, labels_by_id = concept_index()
    for pack_id, pack_rows in by_pack.items():
        peers = pack_peers(pack_id)
        for r in pack_rows:
            # DECISIONS.md #322: a term already standardized under v1 keeps its standardized status throughout --
            # it is in use. #323: its v1 content may still be IMPROVED, never made worse: today's v1 checks are run
            # on it, the fixable shortfalls go to the LLM, and a proposal is applied only if the term ends up with
            # strictly fewer issues and no new kind of issue. Otherwise it stays exactly as it was.
            keep_v1 = (not force) and r["standard_status"] == "standardized"
            others = [p for p in peers if p["ref_term_id"] != r["ref_term_id"]]
            improve: List[Dict[str, Any]] = []
            if keep_v1:
                before = {f: r.get(f) for f in CONTENT_FIELDS}
                content, changes, issues = dict(before), [], []
                if improve_in_use:
                    improve = [i for i in check_content(content, others) if i["llm_fixable"]]
            else:
                before = authored_of(r)
                content, changes = normalize_content(before)
                issues = check_content(content, others)
            # v2 starts from the LIVE v2 fields (#325 fix: starting from the recorded authored state threw away what
            # earlier runs had added and paid for it again); only --force starts over from what was authored
            v2_before = v2_of(r, authored=force)
            v2, v2_changes = normalize_v2(v2_before)
            v2_issues = check_v2(r["ref_term_id"], content, v2, known_ids, labels_by_id)
            plans.append({"row": r, "before": before, "content": content, "changes": changes + v2_changes,
                          "issues": issues, "others": others, "ref_term_id": r["ref_term_id"], "keep_v1": keep_v1,
                          "improve": improve, "improved": False,
                          "v2_before": v2_before, "v2": v2, "v2_issues": v2_issues})
    needs_llm = [p for p in plans if any(i["llm_fixable"] for i in p["issues"]) or p["improve"]]
    summary["checked"] = len(plans)
    summary["in_use_offered"] = sum(1 for p in plans if p["improve"])
    summary["improved"] = summary["not_improved"] = 0
    if dry_run and needs_llm:
        summary["v1_estimate"] = estimate_v1(needs_llm, batch_size, pricing)

    if needs_llm and use_llm and not yes and not dry_run:
        calls = sum((len([p for p in needs_llm if p["row"]["pack_id"] == pk]) + batch_size - 1) // batch_size
                    for pk in {p["row"]["pack_id"] for p in needs_llm})
        answer = input(f"{len(needs_llm)} term(s) need the LLM ({calls} call(s)), {summary['in_use_offered']} of them in-use "
                       "terms to improve. Type 'yes' to continue, anything else to skip (in-use terms stay as they "
                       "are, the others become needs_attention): ")
        use_llm = answer.strip().lower() == "yes"

    method_for: Dict[str, Tuple[str, Optional[int], Optional[float]]] = {}
    if needs_llm and use_llm and not dry_run:
        for pack_id in sorted({p["row"]["pack_id"] for p in needs_llm}):
            items = [p for p in needs_llm if p["row"]["pack_id"] == pack_id]
            peer_names = sorted({p["term"] for p in pack_peers(pack_id)})
            pack = {"pack_id": pack_id, "domain": items[0]["row"]["domain"], "pack_name": items[0]["row"]["pack_name"]}
            for i in range(0, len(items), batch_size):
                batch = items[i:i + batch_size]
                try:
                    result = _llm_batch(caller, pack, batch, peer_names)
                except Exception as exc:  # noqa: BLE001 -- one batch failing never blocks the rest
                    summary["llm_dropped"].append(f"{pack_id} batch {i // batch_size + 1}: call failed ({exc})")
                    continue
                summary["llm_calls"] += 1
                summary["tokens"] += result.get("tokens") or 0
                summary["cost_usd"] += float(result.get("cost") or 0)
                # DECISIONS.md #218: same visibility as suggest_reference_metrics.py/suggest_reference_analyses.py
                # (#217) -- a truncated batch (ran out of tokens before answering) must not look identical to
                # "the LLM reviewed these and made no changes" (both currently leave the batch's terms
                # needs_attention, but only one of those is actually informative about the term itself).
                if result.get("finish_reason") == "length" and not (result.get("text") or "").strip():
                    summary["batches_truncated"].append(f"{pack_id} batch {i // batch_size + 1}")
                    print(f"  {pack_id} batch {i // batch_size + 1}: LLM ran out of tokens before answering "
                         f"({result.get('reasoning_tokens') or '?'} reasoning token(s)) -- these terms are still "
                         f"needs_attention, NOT because the LLM reviewed and rejected them. Re-run with a higher "
                         f"--max-tokens.")
                    continue
                answers, dropped = parse_llm_terms(result.get("text", ""), {p["ref_term_id"]: p for p in batch})
                summary["llm_dropped"] += dropped
                method = f"llm:{result.get('provider')}/{result.get('model')}"
                share_tokens = (result.get("tokens") or 0) // max(len(batch), 1)
                share_cost = None if result.get("cost") is None else float(result["cost"]) / max(len(batch), 1)
                for p in batch:
                    fields = answers.get(p["ref_term_id"])
                    if not fields:
                        continue
                    if p["keep_v1"]:
                        _apply_improvement(p, fields, method, summary)
                        if p["improved"]:
                            method_for[p["ref_term_id"]] = (method, share_tokens, share_cost)
                        continue
                    allowed = _llm_allowed_fields(p["issues"])
                    proposed = {**p["content"], **{k: v for k, v in fields.items() if k in allowed}}
                    content, more = normalize_content(proposed)
                    llm_changes = [{"field": k, "from": p["content"].get(k), "to": content[k], "why": "llm, standard"}
                                   for k in allowed if content.get(k) != p["content"].get(k)]
                    p["content"], p["changes"] = content, p["changes"] + llm_changes
                    p["issues"] = check_content(content, p["others"])
                    method_for[p["ref_term_id"]] = (method, share_tokens, share_cost)
                    summary["llm_terms"] += 1

    # ---- v2 (#322): re-check against the final v1 content, then ask the model for what is missing / failing
    for p in plans:
        p["v2_issues"] = check_v2(p["ref_term_id"], p["content"], p["v2"], known_ids, labels_by_id)
        p["v2_allowed"] = {i["field"] for i in p["v2_issues"] if i["llm_fixable"]} | set(v2_gaps(p["v2"]))
        # #325: a concept typed 'text' under an earlier version gets ONE kind review -- a status / type / category
        # should be a code concept with typical labels; kept only if the result passes (never worse)
        p["review_kind"] = (p["v2"].get("concept_kind") == "text"
                            and p["row"].get("standard_version") not in (None, STANDARD_VERSION))
        if p["review_kind"]:
            p["v2_allowed"] |= {"concept_kind", "code_list", "conditions"}
    needs_v2 = [p for p in plans if p["v2_allowed"] and (not p["v2_issues"] or any(i["llm_fixable"] for i in p["v2_issues"]))]
    needs_v2 = [p for p in needs_v2 if p["v2_issues"] or p["row"].get("concept_status") != "complete" or force
                or p["review_kind"]]
    summary["v2_llm_terms"] = len(needs_v2) if (use_llm and with_v2 and not dry_run) else 0
    summary["v2_would_use_llm"] = len(needs_v2) if with_v2 else 0
    if dry_run and with_v2 and needs_v2:
        summary["v2_estimate"] = estimate_v2(needs_v2, v2_batch_size, pricing)
    if with_v2 and needs_v2 and use_llm and not dry_run:
        if not yes:
            est = estimate_v2(needs_v2, v2_batch_size, pricing)
            answer = input(f"{len(needs_v2)} concept(s) need the LLM for their v2 fields ({est['calls']} call(s), "
                           f"~{est['input_tokens'] + est['output_tokens']} tokens"
                           + (f", ~${est['cost_usd']}" if est['cost_usd'] is not None else "") +
                           "). Type 'yes' to continue, anything else to leave their v2 fields as they are: ")
            if answer.strip().lower() != "yes":
                needs_v2 = []
        for pack_id in sorted({p["row"]["pack_id"] for p in needs_v2}):
            items = [p for p in needs_v2 if p["row"]["pack_id"] == pack_id]
            ids = sorted({r["ref_term_id"] for r in pack_peers(pack_id)})
            pack = {"pack_id": pack_id, "domain": items[0]["row"]["domain"], "pack_name": items[0]["row"]["pack_name"]}
            for i in range(0, len(items), v2_batch_size):
                batch = items[i:i + v2_batch_size]
                try:
                    result = _llm_v2_batch(caller, pack, batch, ids)
                except Exception as exc:  # noqa: BLE001 -- one batch failing never blocks the rest
                    summary["llm_dropped"].append(f"{pack_id} v2 batch {i // v2_batch_size + 1}: call failed ({exc})")
                    continue
                summary["llm_calls"] += 1
                summary["tokens"] += result.get("tokens") or 0
                summary["cost_usd"] += float(result.get("cost") or 0)
                if result.get("finish_reason") == "length" and not (result.get("text") or "").strip():
                    summary["batches_truncated"].append(f"{pack_id} v2 batch {i // v2_batch_size + 1}")
                    continue
                answers, dropped = parse_llm_v2(result.get("text", ""), {p["ref_term_id"]: p for p in batch})
                summary["llm_dropped"] += dropped
                method = f"llm:{result.get('provider')}/{result.get('model')}"
                for p in batch:
                    fields = answers.get(p["ref_term_id"])
                    if not fields:
                        continue
                    proposed, more = normalize_v2({**p["v2"], **fields})
                    # a proposed field that fails its check is dropped and the field stays as it was -- the model
                    # never makes a concept worse than it was authored
                    trial = check_v2(p["ref_term_id"], p["content"], proposed, known_ids, labels_by_id)
                    bad_fields = {iss["field"] for iss in trial} - {iss["field"] for iss in p["v2_issues"]}
                    if p["review_kind"] and "code_list" in bad_fields:   # #325: a new kind only with a valid list
                        bad_fields |= {"concept_kind"}
                    for f in fields:
                        if f in bad_fields:
                            proposed[f] = p["v2"].get(f)
                            summary["llm_dropped"].append(f"{p['ref_term_id']}: proposed {f} failed the standard, not used")
                    changed = [{"field": f, "from": p["v2"].get(f), "to": proposed[f], "why": "llm, standard v2"}
                               for f in fields if proposed.get(f) != p["v2"].get(f)]
                    p["v2"], p["changes"] = proposed, p["changes"] + changed
                    p["v2_issues"] = check_v2(p["ref_term_id"], p["content"], p["v2"], known_ids, labels_by_id)
                    if changed:
                        prev = method_for.get(p["ref_term_id"], ("deterministic", None, None))[0]
                        method_for[p["ref_term_id"]] = (method if prev == "deterministic" else prev, None, None)
                    summary["v2_llm_answered"] = summary.get("v2_llm_answered", 0) + 1

    summary["would_use_llm"] = 0
    summary["complete"] = summary["concept_needs_attention"] = 0
    packs_changed: set = set()
    for p in plans:
        method, tokens, cost = method_for.get(p["ref_term_id"], ("deterministic", None, None))
        outcome = "needs_attention" if p["issues"] else "standardized"
        if dry_run and use_llm and any(i["llm_fixable"] for i in p["issues"]):
            outcome = "would_use_llm"   # a dry run never calls the LLM, so this isn't a verdict yet
        if p["keep_v1"]:
            outcome = "standardized"
        concept = "needs_attention" if p["v2_issues"] else "complete"
        if not dry_run:
            outcome, concept = _write(p["row"], p["before"], p["content"], p["changes"], p["issues"], method, run_id,
                                      tokens, cost, v2_before=p["v2_before"], v2_after=p["v2"],
                                      v2_issues=p["v2_issues"], keep_v1=p["keep_v1"], improved=p["improved"])
            if p["v2"] != v2_of(p["row"]) or any(c["field"] in CONTENT_FIELDS for c in p["changes"]):
                packs_changed.add(p["row"]["pack_id"])
        summary[outcome] += 1
        summary["complete" if concept == "complete" else "concept_needs_attention"] += 1
        summary["terms"].append({"ref_term_id": p["ref_term_id"], "outcome": outcome, "concept": concept,
                                 "method": method, "kept_v1": p["keep_v1"],
                                 "changed": [c["field"] for c in p["changes"]],
                                 "issues": [f"{i['code']}: {i['detail']}" for i in p["issues"]],
                                 "v2_issues": [f"{i['code']}: {i['detail']}" for i in p["v2_issues"]]})
    # GLOSSARY_STANDARD.md rule 6: a pack whose content changed is a new version
    summary["pack_versions"] = {}
    for pack_id in sorted(packs_changed):
        cur = database.fetch_one("SELECT version FROM reference_glossary_pack WHERE pack_id = :p", {"p": pack_id})
        new_v = bump_pack_version(cur["version"] if cur else None)
        database.execute("UPDATE reference_glossary_pack SET version = :v WHERE pack_id = :p", {"v": new_v, "p": pack_id})
        summary["pack_versions"][pack_id] = f"{cur['version'] if cur else '?'} -> {new_v}"
    summary["cost_usd"] = round(summary["cost_usd"], 6)
    return summary


def _llm_allowed_fields(issues: List[Dict[str, Any]]) -> set:
    """The LLM may only touch the fields its issues are about."""
    fields = set()
    for i in issues:
        code = i["code"]
        if code.startswith("definition_") and i["llm_fixable"]:
            fields.add("definition")
        elif code in ("synonyms_too_few", "synonym_too_long", "synonym_is_other_term"):
            fields.add("synonyms")
        elif code == "data_kind_unspecified":
            fields.add("data_kind")
        elif code == "alias_ambiguous":
            fields.add("name_aliases")
    return fields


def report(pack_ids: Optional[List[str]] = None) -> List[Dict[str, Any]]:
    return database.fetch_all(
        """
        SELECT pack_id, ref_term_id, term, standard_status, standard_version, standardized_by, standard_issues,
               concept_status, concept_issues, concept_kind,
               (system_aliases IS NOT NULL) AS has_system_aliases, (signature IS NOT NULL) AS has_signature,
               (code_list IS NOT NULL) AS has_code_list, (conditions IS NOT NULL) AS has_conditions,
               (relationships IS NOT NULL) AS has_relationships
        FROM reference_glossary_term
        WHERE active_flag = TRUE AND (CAST(:packs AS TEXT[]) IS NULL OR pack_id = ANY(CAST(:packs AS TEXT[])))
        ORDER BY pack_id, (standard_status = 'standardized'), term
        """, {"packs": pack_ids or None})


def _parse_args(argv=None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Bring reference glossary terms to the platform standard (DECISIONS.md #203).")
    p.add_argument("--credential-tenant", help="Tenant whose Implementation chat config pays for LLM calls (and logs them).")
    p.add_argument("--pack", action="append", help="Limit to a pack (repeatable). Default: every active pack.")
    p.add_argument("--term-id", help="Limit to one ref_term_id.")
    p.add_argument("--force", action="store_true", help="Re-standardize terms already standardized (from their authored content).")
    p.add_argument("--no-llm", action="store_true", help="Deterministic fixes only; terms that need more become needs_attention.")
    p.add_argument("--api-key", default=None, help="DECISIONS.md #208: call the LLM directly with this key, no tenant needed. Requires --model.")
    p.add_argument("--model", default=None, help="Model name, required alongside --api-key (e.g. gpt-4o for a stronger model than the tenant-config default).")
    p.add_argument("--provider", default="openai", help="Provider for --api-key (default openai). Any OpenAI-compatible /chat/completions endpoint works.")
    p.add_argument("--endpoint", default=None, help="Override endpoint for --api-key (default: OpenAI's).")
    p.add_argument("--log-tenant-id", default=None, help="an existing tenant to anchor the ai_prompt_log copy of each --api-key call to; omitted = not written there (the tool's own reference_standardization_log still records everything).")
    p.add_argument("--reasoning-effort", default=None, help="DECISIONS.md #212: for a reasoning model (none|low|medium|high|xhigh|max, model-defined) -- only sent when given. --api-key path only.")
    p.add_argument("--timeout", type=int, default=None, help="DECISIONS.md #219: seconds per LLM call. Defaults to 300 automatically when --reasoning-effort is given (60 otherwise) -- override for a slower model/provider.")
    p.add_argument("--dry-run", action="store_true", help="Show what would happen; no LLM calls, no writes.")
    p.add_argument("--batch-size", type=int, default=8, help="Terms per LLM call (default 8).")
    p.add_argument("--yes", action="store_true", help="Skip the confirmation prompt before LLM calls.")
    p.add_argument("--report", action="store_true", help="List every active term's standard status and exit.")
    p.add_argument("--no-v2", action="store_true", help="DECISIONS.md #322: v1 checks only; leave the concept (v2) fields alone.")
    p.add_argument("--v2-batch-size", type=int, default=4, help="Concepts per LLM call for the v2 fields (default 4).")
    p.add_argument("--verbose", action="store_true", help="DECISIONS.md #325: one line per term (default: only terms with open issues; a dry run prints the summary only).")
    p.add_argument("--no-improve", action="store_true", help="DECISIONS.md #323: leave in-use (standardized) terms' v1 content exactly as it is.")
    return p.parse_args(argv)


def main(argv=None) -> int:
    args = _parse_args(argv)
    if args.report:
        rows = report(args.pack)
        for r in rows:
            issues = _as_json(r["standard_issues"]) or []
            v2i = _as_json(r["concept_issues"]) or []
            print(f"{r['standard_status']:<16} v2 {r['concept_status']:<16} {r['ref_term_id']:<45} {r['term']}"
                  f"  ({r.get('concept_kind') or 'no kind'})"
                  + (f"  -- {'; '.join(i['code'] for i in issues + v2i)}" if issues or v2i else ""))
        print("\nPer pack (#322):")
        for pack_id in sorted({r["pack_id"] for r in rows}):
            pr = [r for r in rows if r["pack_id"] == pack_id]
            n = len(pr)
            peers = database.fetch_all("SELECT * FROM reference_glossary_term WHERE pack_id = :p AND active_flag = TRUE",
                                       {"p": pack_id})
            below = sum(1 for t in peers if t["standard_status"] == "standardized" and check_content(
                {f: t[f] for f in CONTENT_FIELDS}, [o for o in peers if o["ref_term_id"] != t["ref_term_id"]]))
            def c(key, val=True): return sum(1 for r in pr if r[key] == val)
            print(f"  {pack_id:<24} {n:>4} terms | usable (v1 standardized) {c('standard_status', 'standardized'):>4} | "
                  f"v2 complete {c('concept_status', 'complete'):>4}, needs attention {c('concept_status', 'needs_attention'):>3}, "
                  f"pending {c('concept_status', 'pending'):>3} | with signature {c('has_signature'):>4}, "
                  f"system aliases {c('has_system_aliases'):>4}, code list {c('has_code_list'):>3}, "
                  f"conditions {c('has_conditions'):>3}, relationships {c('has_relationships'):>3} | in use but below "
                  f"today's v1 checks {below:>3}")
        counts: Dict[str, int] = {}
        for r in rows:
            counts[r["standard_status"]] = counts.get(r["standard_status"], 0) + 1
        print(f"\n{len(rows)} active term(s): " + ", ".join(f"{v} {k}" for k, v in sorted(counts.items())))
        return 0
    try:
        s = run(args.credential_tenant, args.pack, args.term_id, force=args.force, use_llm=not args.no_llm,
                dry_run=args.dry_run, batch_size=max(1, args.batch_size), yes=args.yes,
                api_key=args.api_key, model=args.model, provider=args.provider, endpoint=args.endpoint,
                log_tenant_id=args.log_tenant_id, reasoning_effort=args.reasoning_effort, timeout=args.timeout,
                with_v2=not args.no_v2, v2_batch_size=max(1, args.v2_batch_size), improve_in_use=not args.no_improve)
    except ValueError as exc:
        print(f"Not run: {exc}")
        return 2
    for t in s["terms"]:
        open_issues = bool(t["issues"] or t["v2_issues"])
        if not args.verbose and (s["dry_run"] or not open_issues):   # #325: summary by default
            continue
        line = f"  {t['outcome']:<16} v2 {t['concept']:<16} {t['ref_term_id']:<45} via {t['method']}"
        if t["changed"]:
            line += f"  changed: {', '.join(sorted(set(t['changed'])))}"
        if t["issues"] or t["v2_issues"]:
            line += f"\n{'':20}open: {'; '.join(t['issues'] + t['v2_issues'])}"
        print(line)
    for d in s["llm_dropped"]:
        print(f"  dropped from LLM answer: {d}")
    if s["batches_truncated"]:
        print(f"TRUNCATED (ran out of tokens before answering, terms unchanged NOT reviewed-and-rejected): "
             f"{', '.join(s['batches_truncated'])}")
    print(f"\n{'DRY RUN -- nothing written. ' if s['dry_run'] else ''}Checked {s['checked']}: "
          f"{s['standardized']} standardized, {s['needs_attention']} need attention"
          + (f", {s['would_use_llm']} would go to the LLM" if s["dry_run"] else "") + ". "
          f"{s['llm_calls']} LLM call(s) covering {s['llm_terms']} term(s), {s['tokens']} tokens, ${s['cost_usd']:.6f}.")
    print(f"In-use terms (#323, improve never worse): {s['in_use_offered']} offered an improvement"
          + (f", {s['improved']} improved, {s['not_improved']} kept as they were" if not s["dry_run"] else "") + ".")
    e1 = s.get("v1_estimate")
    if e1:
        price = f"~${e1['cost_usd']}" if e1["cost_usd"] is not None else "price unknown for this model"
        print(f"The v1 step would make {e1['calls']} LLM call(s) for {e1['terms']} term(s): ~{e1['input_tokens']} input + "
              f"~{e1['output_tokens']} output tokens, {price}.")
    print(f"Concepts (v2, #322): {s['complete']} complete, {s['concept_needs_attention']} need attention.")
    est = s.get("v2_estimate")
    if est:
        price = f"~${est['cost_usd']}" if est["cost_usd"] is not None else "price unknown for this model"
        print(f"The v2 step would make {est['calls']} LLM call(s) for {est['concepts']} concept(s): ~{est['input_tokens']} "
              f"input + ~{est['output_tokens']} output tokens, {price} (a reasoning model's reasoning tokens come on top).")
    for pk, v in (s.get("pack_versions") or {}).items():
        print(f"Pack {pk}: version {v}")
    print("Only standardized terms are used by the vocabulary; only v2-complete concepts will feed the templates.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
