"""
backfill_glossary_synonyms.py.

Fills `business_glossary.synonyms` for existing APPROVED terms that have
none, via the LLM. Not a new suggestion mechanism -- `suggest_glossary_
terms.py` already asks the LLM for synonyms up front (its own prompt
strengthened alongside this script, same entry). This is the catch-up
pass for terms that already exist without them: pre-`` terms created
before the prompt was strengthened, and any term the LLM happened to
answer `null` for even under the new instructions.

Why this matters at all, concretely: found that
"Employee Pay Rate" -- an approved, correctly-defined term -- had
`synonyms = NULL`, so a real question containing the word "salary" could
never match it via Layer 3's glossary-exact channel (`match_glossary_
terms()`, a deliberate literal substring match), even though the
right concept already existed, confirmed, in the glossary.

Tenant-scoped, not connection-scoped -- a glossary term's synonyms are a
property of the TERM, not of any one table (mirrors treatment of
"unmapped glossary terms" as legitimate tenant-level objects; a term can
also be mapped to more than one table, many-to-many model).

Safety / gating:
- Only APPROVED terms (is_reviewed=TRUE, active_flag=TRUE) -- a term
  still pending review has no business being enriched before a human has
  even looked at its definition.
- Only terms with NULL or blank synonyms -- idempotent, safe to re-run;
  a term someone already gave synonyms to (human or a prior LLM pass) is
  left alone, never overwritten.
- governance.llm_call_allowed(tenant_id, requires_samples=False) -- same
  gate every other cloud-LLM-calling script in this codebase checks
  first. requires_samples=False: this reads only the term's
  own name/definition/mapped table+column NAMES, never raw row values.
- Writes via semantic.update_glossary_term() -- the one real
  writer for a term's editable fields; deliberately does NOT touch
  is_reviewed/active_flag, matching that function's own contract (a
  term's review decision is a separate, explicit human act).
- Logged via chat_llm.call_chat(..., log_context=...) -- audit
  trail, same as every other suggestion/description script.

Usage:
    python backfill_glossary_synonyms.py --tenant-id <tenant>
    python backfill_glossary_synonyms.py --tenant-id <tenant> --dry-run
    python backfill_glossary_synonyms.py --tenant-id <tenant> --glossary-id gloss_xxx
"""
from __future__ import annotations

import argparse
import json
import sys
from typing import Any, Dict, List, Optional

import chat_llm
import database
import governance
import semantic

_SYSTEM_PROMPT = (
    "You propose synonyms for an existing, already-approved business glossary term. "
    "Respond with ONLY a JSON object, no prose, no markdown fence: "
    '{"synonyms": "comma-separated list, or null if genuinely none exist"}. '
    "Include every everyday word or phrase a real business user would actually type for this concept in a "
    "question -- plain, informal terms, not just formal restatements of the term's own name (e.g. 'fee' "
    "or 'charge' for a term named 'Service Charge Amount'; 'churn' for 'Customer Attrition Rate'). "
    "Do not invent a meaning beyond the definition given. Only answer null if no other real-world wording exists."
)


def fetch_terms_needing_synonyms(tenant_id: str, glossary_id: Optional[str] = None) -> List[Dict[str, Any]]:
    """Approved terms with NULL or blank synonyms, plus (for grounding)
    every table/column they're mapped to, if any -- an unmapped term
    (own orphaning finding) still gets synonyms from
    its definition alone, term+definition is enough context either way."""
    where_extra = "AND g.glossary_id = :gid" if glossary_id else ""
    rows = database.fetch_all(
        f"""
        SELECT g.glossary_id, g.term, g.definition, g.business_domain,
               (SELECT string_agg(t.table_name || COALESCE('.' || m.column_name, ''), ', ')
                  FROM glossary_term_mapping m JOIN table_metadata t ON t.table_id = m.table_id
                  WHERE m.glossary_id = g.glossary_id AND m.status = 'confirmed') AS mapped_to
        FROM business_glossary g
        WHERE g.tenant_id = :tid AND g.is_reviewed = TRUE AND g.active_flag = TRUE
          AND (g.synonyms IS NULL OR TRIM(g.synonyms) = '' OR LOWER(TRIM(g.synonyms)) = 'null')
          {where_extra}
        ORDER BY g.term
        """,
        {"tid": tenant_id, "gid": glossary_id},
    )
    return rows


def _parse_synonyms_response(raw_text: str) -> Optional[str]:
    text = raw_text.strip()
    if text.startswith("```"):
        text = text.strip("`")
        if text.lower().startswith("json"):
            text = text[4:].strip()
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return None
    syn = parsed.get("synonyms") if isinstance(parsed, dict) else None
    if not syn or str(syn).strip().lower() in ("null", "none", ""):
        return None
    return str(syn).strip()


def generate_synonyms(tenant_id: str, term_row: Dict[str, Any]) -> Dict[str, Any]:
    mapped_note = f" Mapped to: {term_row['mapped_to']}." if term_row.get("mapped_to") else ""
    domain_note = f" Business domain: {term_row['business_domain']}." if term_row.get("business_domain") else ""
    prompt = f"Term: '{term_row['term']}'. Definition: {term_row['definition']}.{mapped_note}{domain_note}"
    log_context = {
        "purpose": "backfill_glossary_synonyms", "table_id": None,
        "context_manifest": {"glossary_id": term_row["glossary_id"], "term": term_row["term"]},
    }
    return chat_llm.call_chat(tenant_id, _SYSTEM_PROMPT, prompt, max_tokens=150, temperature=0.2, log_context=log_context)


def backfill(tenant_id: str, glossary_id: Optional[str] = None, dry_run: bool = False, actor: Optional[str] = None) -> Dict[str, Any]:
    if not governance.llm_call_allowed(tenant_id, requires_samples=False):
        return {"status": "declined", "reason": "llm_mode is DISABLED for this tenant.", "processed": 0}

    terms = fetch_terms_needing_synonyms(tenant_id, glossary_id)
    print(f"{len(terms)} approved term(s) with no synonyms.")
    if not terms:
        return {"status": "success", "processed": 0, "filled": 0, "no_synonyms_found": 0, "failed": 0}

    filled = no_synonyms_found = failed = 0
    total_tokens = 0
    total_cost = 0.0
    for t in terms:
        if dry_run:
            print(f"  would process: '{t['term']}'" + (f" (mapped to {t['mapped_to']})" if t.get("mapped_to") else " (unmapped)"))
            continue
        try:
            result = generate_synonyms(tenant_id, t)
        except Exception as exc:  # noqa: BLE001 -- one term's failure must never block the rest (convention)
            print(f"  FAILED '{t['term']}': {exc}")
            failed += 1
            continue
        total_tokens += result.get("tokens") or 0
        total_cost += result.get("cost") or 0.0
        synonyms = _parse_synonyms_response(result["text"])
        if not synonyms:
            print(f"  no synonyms proposed for '{t['term']}' (LLM genuinely found none, or response unparseable).")
            no_synonyms_found += 1
            continue
        semantic.update_glossary_term(t["glossary_id"], tenant_id, actor=actor or "system:backfill_glossary_synonyms", synonyms=synonyms)
        print(f"  '{t['term']}' -> {synonyms}")
        filled += 1

    print(f"\nDone: {filled} filled, {no_synonyms_found} genuinely had none, {failed} failed. "
          f"~{total_tokens} tokens, ${total_cost:.6f}.")
    return {"status": "success", "processed": len(terms), "filled": filled,
            "no_synonyms_found": no_synonyms_found, "failed": failed,
            "total_tokens": total_tokens, "total_cost": round(total_cost, 6)}


def _parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Backfill missing synonyms for approved glossary terms via LLM.")
    parser.add_argument("--tenant-id", required=True)
    parser.add_argument("--glossary-id", default=None, help="Limit to one term (default: every approved term missing synonyms)")
    parser.add_argument("--dry-run", action="store_true", help="List terms that would be processed, without calling the LLM")
    parser.add_argument("--actor", default=None)
    return parser.parse_args(argv)


def main(argv=None) -> int:
    args = _parse_args(argv)
    result = backfill(args.tenant_id, args.glossary_id, args.dry_run, args.actor)
    return 0 if result["status"] == "success" else 1


if __name__ == "__main__":
    sys.exit(main())
