"""
synonym_quality.py: which signed-off synonyms are too BROAD to be trusted as confirmed
meanings by the answer check.

tells the answer check that a signed-off word means its term "even where the word's everyday meaning is
different". That is right for a word chosen for its term ("earnings" for an average wage) and wrong for a common word
put on ONE term when it fits many ("price", "date", "type", "kind"): traced most of the rise in wrong answers to
such words. Deterministic, from this workspace's own names only -- no word list, nothing about any particular data:

A ONE-WORD synonym is broad when
  - the word occurs inside the name of ANOTHER table or of a column of another table in this workspace
    (it describes things elsewhere too -- "price" inside another table's "listprice"), or
  - another term also uses it (as a synonym or as a word of its name).
A term's own name and a synonym of two or more words are never broad by this test (a phrase is chosen for its term;
the subject check still judges it). A word that differs from its term's own words is NOT broad for that alone
that is purpose.

A broad word is not removed: it still helps the search find candidates, and the answer check sees it as a POSSIBLE
meaning ("may mean"), so it can no longer override the question's subject.
"""
from __future__ import annotations

import re
from typing import Any, Dict, Iterable, List, Set, Tuple

import database


def _synonyms(t: Dict[str, Any]) -> List[str]:
    raw = t.get("synonyms") or ""
    items = raw if isinstance(raw, list) else str(raw).split(",")
    return [s.strip().lower() for s in items if str(s).strip()]


def names_index(tenant_id: str) -> Dict[str, Set[str]]:
    """table_id -> {the table's own name, its column names} (lower case), for this workspace's active tables."""
    out: Dict[str, Set[str]] = {}
    for r in database.fetch_all(
            "SELECT t.table_id, lower(t.table_name) AS table_name, lower(c.column_name) AS column_name "
            "FROM table_metadata t LEFT JOIN column_metadata c ON c.table_id = t.table_id "
            "WHERE t.tenant_id = :t AND t.active_flag", {"t": tenant_id}):
        names = out.setdefault(r["table_id"], set())
        names.add(r["table_name"])
        if r["column_name"]:
            names.add(r["column_name"])
    return out


def broad_synonyms(terms: Iterable[Dict[str, Any]], names: Dict[str, Set[str]]) -> Set[Tuple[str, str]]:
    """{(term lower, synonym lower)} of the broad one-word synonyms among `terms` (glossary rows: term, synonyms,
    table_id). `names` = names_index(); a term listed once per linked column counts as one term."""
    terms = [t for t in terms if (t.get("term") or "").strip()]
    tables_of: Dict[str, Set[str]] = {}
    for t in terms:
        tables_of.setdefault(t["term"].strip().lower(), set()).add(t.get("table_id"))
    users: Dict[str, Set[str]] = {}  # a word -> the terms that use it (as a synonym or a word of the name)
    for t in terms:
        key = t["term"].strip().lower()
        for w in set(_synonyms(t)) | set(re.findall(r"[a-z0-9]+", key)):
            users.setdefault(w, set()).add(key)
    out: Set[Tuple[str, str]] = set()
    for t in terms:
        key = t["term"].strip().lower()
        own = tables_of[key]
        for syn in _synonyms(t):
            if " " in syn or syn == key:
                continue
            elsewhere = any(syn in n for tid, ns in names.items() if tid not in own for n in ns)
            if elsewhere or len(users.get(syn, ())) > 1:
                out.add((key, syn))
    return out


def broad_synonyms_for(tenant_id: str, glossary_terms: Iterable[Dict[str, Any]]) -> Set[Tuple[str, str]]:
    return broad_synonyms(glossary_terms, names_index(tenant_id))
