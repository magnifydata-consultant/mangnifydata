"""
glossary_edit.py. The business edits its OWN signed-off glossary while the system runs -- no
re-implementation: answering reads glossary terms (and their synonyms) at the moment a question is asked
(layer3_retrieval.expand_with_glossary), so a new business word works on the very next question.

  * edit_term  -- change a term's definition and/or synonyms. The previous text is recorded in the journal (before /
                  after, who, when); nothing else about the term changes.
  * add_term   -- add a NEW term with synonyms, linked to a column (e.g. "Gender" -> employee.gender). A term whose
                  name already exists is never overwritten (semantic.add_glossary_term would replace its definition)
                  -- the caller is told to edit it instead.
Both go through the existing functions (semantic.update_glossary_term / add_glossary_term / confirm_glossary_term /
propose_glossary_mapping / confirm_glossary_mapping) and are journalled as the business's decisions.

Usage (backend):
    python glossary_edit.py list --tenant-id <t> [--search pay]
    python glossary_edit.py edit --tenant-id <t> --term "Average Current Pay Rate" --add-synonyms "salary, income" --actor <you>
    python glossary_edit.py add  --tenant-id <t> --term Gender --definition "..." --synonyms "male, female" \
                                 --table employee --column gender --connection-id <c> --actor <you>
"""
from __future__ import annotations

import argparse
import sys
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import database


def _clean_synonyms(text: Optional[str]) -> List[str]:
    seen, out = set(), []
    for s in str(text or "").split(","):
        s = " ".join(s.split()).strip().lower()
        if s and s not in seen and len(s) <= 80:
            seen.add(s); out.append(s)
    return out


def find_term(tenant_id: str, term: str) -> Optional[Dict[str, Any]]:
    r = database.fetch_one("SELECT * FROM business_glossary WHERE tenant_id = :t AND lower(term) = lower(:x)",
                           {"t": tenant_id, "x": term.strip()})
    return dict(r) if r else None


def list_terms(tenant_id: str, search: Optional[str] = None) -> List[Dict[str, Any]]:
    return [dict(r) for r in database.fetch_all(
        "SELECT g.glossary_id, g.term, g.definition, g.synonyms, g.is_reviewed, g.active_flag, "
        "(SELECT string_agg(t.table_name || coalesce('.' || m.column_name, ''), ', ') FROM glossary_term_mapping m "
        " JOIN table_metadata t USING (table_id) WHERE m.glossary_id = g.glossary_id AND m.status = 'confirmed') AS links "
        "FROM business_glossary g WHERE g.tenant_id = :t AND g.active_flag = TRUE "
        "AND (CAST(:s AS TEXT) IS NULL OR g.term ILIKE '%' || :s || '%' OR g.synonyms ILIKE '%' || :s || '%') "
        "ORDER BY g.term", {"t": tenant_id, "s": search})]


def _journal(tenant_id: str, actor: str, summary: str, details: Dict[str, Any], key: str) -> None:
    import engagement
    engagement.record(tenant_id, "decision", summary, source_key=f"glossary_edit:{key}:{datetime.now(timezone.utc).isoformat()}",
                      actor=actor, details=details)


def edit_term(tenant_id: str, glossary_id: str, actor: str, definition: Optional[str] = None,
              synonyms: Optional[str] = None, add_synonyms: Optional[str] = None) -> Dict[str, Any]:
    import semantic
    cur = database.fetch_one("SELECT * FROM business_glossary WHERE tenant_id = :t AND glossary_id = :g",
                             {"t": tenant_id, "g": glossary_id})
    if not cur:
        raise ValueError("no such glossary term in this workspace")
    changes: Dict[str, Any] = {}
    if definition is not None:
        d = " ".join(str(definition).split())
        if len(d) < 20:
            raise ValueError("a definition needs at least 20 characters -- one plain sentence")
        if d != (cur["definition"] or ""):
            changes["definition"] = d
    new_syn = None
    if synonyms is not None:
        new_syn = _clean_synonyms(synonyms)
    if add_synonyms:
        base = new_syn if new_syn is not None else _clean_synonyms(cur["synonyms"])
        new_syn = base + [s for s in _clean_synonyms(add_synonyms) if s not in base]
    if new_syn is not None and ", ".join(new_syn) != (cur["synonyms"] or ""):
        changes["synonyms"] = ", ".join(new_syn)
    if not changes:
        return {"changed": False, "term": cur["term"]}
    semantic.update_glossary_term(glossary_id, tenant_id, actor=actor, **changes)
    _journal(tenant_id, actor,
             f"Glossary term '{cur['term']}' edited by the business: "
             + "; ".join(f"{k} now \"{str(v)[:160]}\"" for k, v in changes.items()) + ".",
             {"glossary_id": glossary_id, "before": {k: cur.get(k) for k in changes}, "after": changes}, glossary_id)
    return {"changed": True, "term": cur["term"], "changes": changes}


def add_term(tenant_id: str, actor: str, term: str, definition: str, synonyms: Optional[str], connection_id: str,
             table_name: str, column_name: Optional[str] = None) -> Dict[str, Any]:
    import semantic
    term = " ".join(str(term or "").split())
    if not term:
        raise ValueError("a term needs a name")
    if find_term(tenant_id, term):
        raise ValueError(f"'{term}' already exists -- edit it instead (its definition is never overwritten)")
    d = " ".join(str(definition or "").split())
    if len(d) < 20:
        raise ValueError("a definition needs at least 20 characters -- one plain sentence")
    t = database.fetch_one("SELECT table_id FROM table_metadata WHERE tenant_id = :t AND connection_id = :c AND "
                           "lower(table_name) = lower(:n) AND active_flag = TRUE",
                           {"t": tenant_id, "c": connection_id, "n": table_name})
    if not t:
        raise ValueError(f"no table '{table_name}' in that connection")
    if column_name and not database.fetch_one(
            "SELECT 1 FROM column_metadata WHERE table_id = :x AND lower(column_name) = lower(:c)",
            {"x": t["table_id"], "c": column_name}):
        raise ValueError(f"no column '{column_name}' in {table_name}")
    syn = ", ".join(_clean_synonyms(synonyms))
    gid = semantic.add_glossary_term(tenant_id, term, d, synonyms=syn or None, related_table_id=t["table_id"],
                                     related_column_name=column_name or None,
                                     applies_to="column" if column_name else "table")
    semantic.confirm_glossary_term(gid, actor=actor)
    semantic.propose_glossary_mapping(tenant_id, gid, t["table_id"], column_name or None, source="human", confidence=1.0,
                                      reason="added by the business in the glossary editor", actor=actor)
    m = database.fetch_one("SELECT mapping_id, status FROM glossary_term_mapping WHERE tenant_id = :t AND glossary_id = :g",
                           {"t": tenant_id, "g": gid})
    if m and m["status"] == "pending":
        semantic.confirm_glossary_mapping(m["mapping_id"], tenant_id, actor=actor)
    where = f"{table_name}.{column_name}" if column_name else table_name
    _journal(tenant_id, actor, f"Glossary term '{term}' added by the business, linked to {where}"
             + (f" (synonyms: {syn})" if syn else "") + ".", {"glossary_id": gid, "link": where}, gid)
    return {"glossary_id": gid, "term": term, "link": where}


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="Edit the business glossary while the system runs (DECISIONS.md #320).")
    p.add_argument("cmd", choices=["list", "edit", "add"])
    p.add_argument("--tenant-id", required=True)
    p.add_argument("--search"); p.add_argument("--term"); p.add_argument("--definition")
    p.add_argument("--synonyms", help="edit: REPLACES the synonyms; add: the new term's synonyms (comma-separated)")
    p.add_argument("--add-synonyms", help="edit: ADDS these to the existing synonyms")
    p.add_argument("--connection-id"); p.add_argument("--table"); p.add_argument("--column")
    p.add_argument("--actor")
    a = p.parse_args(argv)
    try:
        if a.cmd == "list":
            for r in list_terms(a.tenant_id, a.search):
                print(f"{r['term']} | synonyms: {r['synonyms'] or '-'} | linked: {r['links'] or '-'}")
            return 0
        if not a.actor:
            p.error("--actor is required: every change records who made it")
        if a.cmd == "edit":
            t = find_term(a.tenant_id, a.term or "")
            if not t:
                print(f"NOT DONE: no term '{a.term}' (use list --search to find it)")
                return 1
            r = edit_term(a.tenant_id, t["glossary_id"], a.actor, definition=a.definition, synonyms=a.synonyms,
                          add_synonyms=a.add_synonyms)
            print(f"'{r['term']}': " + ("; ".join(f"{k} -> {v}" for k, v in r["changes"].items()) if r["changed"] else "nothing to change"))
            return 0
        r = add_term(a.tenant_id, a.actor, a.term or "", a.definition or "", a.synonyms, a.connection_id or "",
                     a.table or "", a.column)
        print(f"Added '{r['term']}', linked to {r['link']}.")
        return 0
    except ValueError as exc:
        print(f"NOT DONE: {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
