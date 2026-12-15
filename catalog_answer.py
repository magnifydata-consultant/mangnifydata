"""
catalog_answer.py. Catalog questions -- "what kind of details do you have for employees?",
"what data do you hold about products?", "which fields are there for vendors?" -- ask WHAT DATA EXISTS, not for a
number. Golden question was answered with an irrelevant fact (a list of department end dates), stated
confidently -- the one WRONG answer of the baseline.

Now Layer 5 recognises a catalog question FIRST and answers it from the governed semantic layer: the entity's
table (by its name and business name), and the columns AI may use, each with its business name and description.
Such a question is never answered with a fact (the guard). Nothing is invented: only what the semantic layer
holds, and only AI-eligible columns (governance unchanged).
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

import database

_CATALOG = re.compile(
    r"\bwhat\s+(kind|kinds|sort|sorts|type|types)\s+of\s+(details|data|information|info|fields|columns|attributes)\b"
    r"|\bwhat\s+(details|data|information|info|fields|columns|attributes)\s+(do|does|are|is|can)\b"
    r"|\bwhich\s+(details|data|information|fields|columns|attributes)\b"
    r"|\bwhat\s+do\s+(you|we)\s+(have|know|store|hold|keep|record)\s+(about|for|on)\b"
    r"|\b(list|show)\s+(the\s+)?(details|fields|columns|attributes)\s+(of|for|about)\b", re.I)
_STOP = {"what", "kind", "kinds", "sort", "type", "types", "of", "details", "data", "information", "info", "fields",
         "columns", "attributes", "do", "does", "you", "we", "have", "know", "store", "hold", "keep", "record", "about",
         "for", "on", "the", "a", "an", "are", "is", "can", "which", "list", "show", "there", "in", "our", "my", "any"}


def is_catalog_question(question: str) -> bool:
    return bool(_CATALOG.search(question or ""))


def _singular(w: str) -> str:
    for suf, rep in (("ies", "y"), ("ses", "s"), ("s", "")):
        if w.endswith(suf) and len(w) > len(suf) + 2:
            return w[: -len(suf)] + rep
    return w


def _entity_words(question: str) -> List[str]:
    return [_singular(w) for w in re.findall(r"[a-z][a-z0-9]+", (question or "").lower()) if w not in _STOP]


def find_entity_table(tenant_id: str, connection_id: Optional[str], question: str) -> Optional[Dict[str, Any]]:
    words = _entity_words(question)
    if not words:
        return None
    rows = database.fetch_all(
        "SELECT t.table_id, t.table_name, t.table_type, t.connection_id, s.business_name, "
        "coalesce(s.business_description, s.ai_business_description) AS description "
        "FROM table_metadata t JOIN governed_context_table g ON g.table_id = t.table_id AND g.ai_eligible = TRUE "
        "LEFT JOIN semantic_table_metadata s ON s.table_id = t.table_id "
        "WHERE t.tenant_id = :t AND t.active_flag = TRUE AND (CAST(:c AS TEXT) IS NULL OR t.connection_id = :c)",
        {"t": tenant_id, "c": connection_id})
    best, best_score = None, 0.0
    for r in rows:
        name = r["table_name"].lower()
        biz = [_singular(w) for w in re.findall(r"[a-z][a-z0-9]+", (r["business_name"] or "").lower())]
        score = 0.0
        for w in words:
            if w == name or w == _singular(name):
                score += 3
            elif w in biz:
                score += 2
            elif len(w) > 3 and w in name:
                score += 1
        if not score:
            continue
        score -= 0.5 if (r["table_type"] or "").lower() == "view" else 0  # the entity's own table before a view of it
        score -= len(name) / 1000.0  # the plainest name wins a tie (employee before employeepayhistory)
        if score > best_score:
            best, best_score = dict(r), score
    return best


def answer(tenant_id: str, connection_id: Optional[str], question: str) -> Dict[str, Any]:
    t = find_entity_table(tenant_id, connection_id, question)
    if not t:
        return {"status": "blocked", "mode": "catalog",
                "reason": "This asks what data exists, but I could not tell which subject you mean -- name it "
                          "(e.g. 'what details do you have for employees?')."}
    cols = [dict(r) for r in database.fetch_all(
        "SELECT g.column_name, s.business_name, coalesce(s.business_description, s.ai_business_description) AS description "
        "FROM governed_context_column g LEFT JOIN semantic_column_metadata s ON s.table_id = g.table_id "
        "AND s.column_name = g.column_name LEFT JOIN column_metadata c ON c.table_id = g.table_id "
        "AND c.column_name = g.column_name WHERE g.table_id = :x AND g.ai_eligible = TRUE "
        "ORDER BY c.ordinal_position NULLS LAST, g.column_name", {"x": t["table_id"]})]
    label = t["business_name"] or t["table_name"]
    def first_sentence(d):
        d = " ".join(str(d or "").split())
        return (d.split(". ")[0].rstrip(".") + ".") if d else ""
    lines = [f"{c['business_name'] or c['column_name']} -- {first_sentence(c['description'])}".rstrip(" -")
             for c in cols]
    text = (f"For {label}, the details available are: " + "; ".join(lines[:40]) +
            (f"; and {len(lines) - 40} more." if len(lines) > 40 else "."))
    return {"status": "success", "mode": "catalog",
            "catalog": {"table": t["table_name"], "business_name": label, "description": t["description"],
                        "columns": [{"name": c["column_name"], "business_name": c["business_name"],
                                     "description": c["description"]} for c in cols],
                        "answer": text}}
