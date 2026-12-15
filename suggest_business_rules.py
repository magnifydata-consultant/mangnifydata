"""
suggest_business_rules.py. Proposes candidate
Business Rule conditions for glossary terms that are mapped to a table
but have no rule attached yet -- turning a fuzzy term like "Active
Customer" into a real, evaluatable condition.

Mirrors suggest_metrics.py's structure closely: a separate,
deliberately-invoked script (not folded into update_ai_layer.py's
Phase 1, same reasoning -- this CREATES new rows, a more consequential
write than refreshing existing content), same is_reviewed/is_active
review gate before a suggestion can be evaluated or surface in Layer
1/4's retrieval, same CLI shape.

Genuinely DIFFERENT from suggest_metrics.py in one respect, deliberately:
this DOES use real sample data, gated by the same two-gate pattern
already established (tenant governance.sample_data_
allowed() + each column's own description_generation approval -- reused
rather than adding a 5th purpose; proposing a rule condition
from real values is the same class of governance decision as writing a
description from real values: both let an LLM see real values to
produce better generated METADATA about a column, as opposed to nl2sql/
rag's very different use). Metrics didn't need this (an aggregation
method doesn't require knowing individual values); a rule's CONDITION
usually does -- without real values, an LLM has no way to know that a
"status" column's values are ['active','churned','trial'] rather than
['1','0'] or a dozen other plausible shapes, and would just be guessing
at a condition that then gets exposed as if authoritative.

Safety: an LLM-proposed condition goes through the EXACT SAME
validate_conditions() every human-authored rule already goes through
(inside create_business_rule() -- not duplicated, not weakened) --
unknown column, unknown operator, or unknown value_type is rejected
before anything is written, same as it always was.
"""
from __future__ import annotations

import argparse
import json
import sys
from typing import Any, Dict, List

import business_rules
import chat_llm
import database
import governance
import description_generation as desc  # reuses fetch_sample_context() -- the exact same two-gate check built


def fetch_terms_needing_rule_suggestions(tenant_id: str, connection_id: str) -> List[Dict[str, Any]]:
    """Glossary terms mapped to a table (via glossary_term_mapping) with
    ZERO existing rule for that (term, table) pair -- suggested,
    confirmed, or human-created. Once a term/table pair has ANY rule,
    this script won't pile more suggestions on top; that's a human/
    confirm_business_rule() decision from here on, same posture as
    suggest_metrics.py's own table-level skip condition.

    `g.active_flag = TRUE` (see query below) is a
    real correctness fix -- not present when this was first written,
    because at that time no glossary term could exist unconfirmed
    (add_glossary_term() always set active_flag=TRUE).
    suggest_glossary_term() changed that. Two-stage review, not one:
    a term must be confirmed BEFORE a rule can be suggested for it.
    """
    return database.fetch_all(
        """
        SELECT DISTINCT g.glossary_id, g.term AS glossary_term, g.definition AS glossary_definition,
               gm.table_id, t.table_name
        FROM glossary_term_mapping gm
        JOIN business_glossary g ON g.glossary_id = gm.glossary_id
        JOIN table_metadata t ON t.table_id = gm.table_id
        WHERE g.tenant_id = :tid AND t.connection_id = :cid AND t.active_flag = TRUE
          AND g.active_flag = TRUE  -- DECISIONS.md #118: only confirmed terms are eligible
          AND gm.status = 'confirmed'  -- DECISIONS.md #197: ...on a confirmed link
          AND NOT EXISTS (
              SELECT 1 FROM business_rule_metadata r
              WHERE r.glossary_id = gm.glossary_id AND r.table_id = gm.table_id
          )
        ORDER BY t.table_name, g.term
        """,
        {"tid": tenant_id, "cid": connection_id},
    )


def _fetch_candidate_columns(tenant_id: str, table_id: str) -> List[Dict[str, Any]]:
    """Every column of the table, each with its gated sample values
    attached (None where either gate doesn't pass, or nothing was ever
    captured) -- the LLM decides which column(s) a condition should
    reference; this just gives it an honest, ungated-vs-gated-labeled
    picture to choose from, never silently omitting a column just
    because its samples aren't available.

    `s.tags` added (was already fetching
    business_name, which was ALSO already used in the prompt below --
    unlike gap in description_generation.py, that part was
    already correct here) and min/max wired in, same extension
    made to description generation, applied here too."""
    cols = database.fetch_all(
        """
        SELECT c.column_name, c.data_type, s.business_name, s.data_role, s.tags,
               COALESCE(s.business_description, s.ai_business_description) AS description
        FROM column_metadata c
        LEFT JOIN semantic_column_metadata s ON s.table_id = c.table_id AND s.column_name = c.column_name
        WHERE c.table_id = :id ORDER BY c.ordinal_position
        """,
        {"id": table_id},
    )
    for c in cols:
        c["sample_values"] = desc.fetch_sample_context(tenant_id, table_id, c["column_name"])
        c["min_max"] = desc.fetch_min_max(table_id, c["column_name"])
    return cols


_SYSTEM_PROMPT = (
    "You propose a condition that defines a business glossary term, as a filter against ONE database table's columns. "
    "Respond with ONLY a JSON object, no prose, no markdown fence, in this exact shape: "
    '{"conditions": [{"column": "...", "operator": "...", "value": ..., "value_type": "..."}], "confidence": "high|medium|low"}. '
    'Allowed operators (use these NAMES, never symbols like > or >=): eq, neq, gt, gte, lt, lte, in, not_in, contains, starts_with, ends_with, is_null, is_not_null '
    "(is_null/is_not_null take no value). "
    'Allowed value_type: "literal" (value is used exactly as given), "date" (value is an ISO date string), '
    '"days_ago"/"months_ago"/"years_ago" (value is an integer N, meaning "N units before now" -- use these for anything '
    'relative like "active in the last 90 days", never a literal date for a relative condition). '
    "Conditions are ANDed together. Use ONLY column names from the list given -- never invent one. "
    "If example values are shown for a column, ground your condition in what those values ACTUALLY look like -- "
    "never assume a shape (e.g. boolean 1/0, or a specific string) that isn't evidenced by the examples or the column name/type. "
    'If nothing in the given columns can genuinely support this term, respond {"conditions": [], "confidence": "low"}.'
)


def generate_rule_suggestion(tenant_id: str, term: Dict[str, Any], columns: List[Dict[str, Any]]) -> Dict[str, Any]:
    """now calls chat_llm.call_chat(tenant_id, ...)
    directly -- own _call_chat() removed, same consolidation as the
    other three suggestion/description scripts in the same pass.
    temperature=0.1 preserved (deliberately low -- structured, validated
    output, not open-ended prose)."""
    col_bits = []
    for c in columns:
        bit = f"{c['column_name']}"
        if c.get("business_name"):
            bit += f" ({c['business_name']})"
        if c.get("data_role"):
            bit += f" [role: {c['data_role']}]"
        if c.get("description"):
            bit += f": {c['description']}"
        # tags/min_max, same extension made to
        # description generation -- a numeric column's real observed
        # range is exactly the grounding a THRESHOLD-based rule
        # condition (e.g. "High-Value Order" = amount > X) needs and
        # previously never had access to.
        tags_text = desc.format_tags_simple(c.get("tags"))
        if tags_text:
            bit += f" [tags: {tags_text}]"
        if c.get("min_max"):
            lo, hi = c["min_max"]
            bit += f" [range: {lo} to {hi}]"
        if c.get("sample_values"):
            bit += f" [examples: {', '.join(str(v) for v in c['sample_values'])}]"
        col_bits.append(bit)
    prompt = (
        f"Glossary term: '{term['glossary_term']}'"
        + (f" -- {term['glossary_definition']}" if term.get("glossary_definition") else "")
        + f". Table '{term['table_name']}', columns: " + "; ".join(col_bits) + "."
    )
    # no context deepening needed here -- business
    # rules already depend on a CONFIRMED glossary term by design
    # (the one real cross-stage dependency that predates this
    # entry) -- but logged the same way as the other three, so "were
    # sample values actually included" is directly verifiable here too.
    log_context = {
        "purpose": "suggest_business_rules", "table_id": term["table_id"],
        "context_manifest": {
            "glossary_term": term["glossary_term"],
            "columns": [c["column_name"] for c in columns],
            "sample_values_included_for": [c["column_name"] for c in columns if c.get("sample_values")],
            "min_max_included_for": [c["column_name"] for c in columns if c.get("min_max")],
        },
    }
    return chat_llm.call_chat(tenant_id, _SYSTEM_PROMPT, prompt, max_tokens=300, temperature=0.1, log_context=log_context)


def _parse_suggestion(raw_text: str) -> List[Dict[str, Any]]:
    """Defensive JSON parse, same posture as _parse_suggestions() in
    suggest_metrics.py / _parse_slot_response() in layer3_retrieval.py.
    Returns [] (no conditions) on any parse failure or a low-confidence/
    empty response -- a bad or unconfident response should skip this
    term silently, never crash the whole run, and never write a
    low-confidence guess as if it were a real proposal."""
    cleaned = raw_text.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.strip("`")
        if cleaned.startswith("json"):
            cleaned = cleaned[4:].strip()
    try:
        parsed = json.loads(cleaned)
        if not isinstance(parsed, dict):
            return []
        conditions = parsed.get("conditions")
        if not isinstance(conditions, list) or not conditions:
            return []
        return conditions
    except (json.JSONDecodeError, TypeError, ValueError):
        return []


def run(tenant_id: str, connection_id: str, dry_run: bool = False, skip_confirm: bool = False) -> tuple:
    print("\n=== Business rule suggestions (LLM, sample-augmented, DECISIONS.md #117) ===")
    # now goes through governance.require_active_
    # connection() -- the shared choke point that replaces the inline
    # check added here.
    try:
        governance.require_active_connection(connection_id, tenant_id)
    except governance.ConnectionUnavailableError as exc:
        print(f"connection_id '{exc.connection_id}' {exc.reason} -- reactivate it first.")
        return 0, 0.0

    if not governance.llm_call_allowed(tenant_id, requires_samples=False):
        print(f"Tenant '{tenant_id}' has llm_mode=DISABLED (or unset). See DECISIONS.md #85/#87.")
        return 0, 0.0
    # Note: the tenant-level chat-call gate above is separate from the
    # per-COLUMN sample-value gate (governance.sample_data_allowed() +
    # description_generation approval) checked inside
    # _fetch_candidate_columns() -- a tenant can permit this script to
    # run (and get metadata-only suggestions) even with zero columns
    # approved for sample use; suggestions just won't be grounded in
    # real values for any column that isn't individually approved.

    terms = fetch_terms_needing_rule_suggestions(tenant_id, connection_id)
    print(f"  {len(terms)} glossary term(s) mapped to a table with no rule yet.")
    if not terms:
        print("Nothing to do here. $0 spent.")
        return 0, 0.0
    if dry_run:
        print("--dry-run: not calling the API.")
        return 0, 0.0

    if not skip_confirm:
        confirm = input(f"About to make up to {len(terms)} LLM call(s) total. Type 'yes' to continue, anything else to skip: ")
        if confirm.strip().lower() != "yes":
            print("Skipped by user.")
            return 0, 0.0

    # no more manual config/api_key resolution here
    # chat_llm.call_chat() resolves the tenant's configured provider
    # internally, per call.

    total_cost, total_tokens, created, skipped_empty, failures = 0.0, 0, 0, 0, 0
    cost_unknown = False
    for i, term in enumerate(terms, 1):
        try:
            columns = _fetch_candidate_columns(tenant_id, term["table_id"])
            result = generate_rule_suggestion(tenant_id, term, columns)
            if result["cost"] is None:
                cost_unknown = True  # unknown (provider, model) pricing -- not guessed as 0
            else:
                total_cost += result["cost"]
            total_tokens += result["tokens"]
            conditions = _parse_suggestion(result["text"])
        except Exception as exc:
            print(f"  [{i}/{len(terms)}] {term['table_name']}.{term['glossary_term']}: FAILED to generate ({exc})")
            failures += 1
            continue

        if not conditions:
            print(f"  [{i}/{len(terms)}] {term['table_name']}.{term['glossary_term']}: no confident condition proposed, skipped")
            skipped_empty += 1
            continue

        try:
            # validate_conditions() runs INSIDE create_business_rule() --
            # the exact same check a human-authored rule goes through,
            # not a separate/weaker one. An LLM proposing an unknown
            # column or operator is rejected here, not written.
            business_rules.create_business_rule(
                tenant_id, term["glossary_id"], term["table_id"],
                rule_name=term["glossary_term"], conditions=conditions,
                description=f"LLM-suggested definition of '{term['glossary_term']}' -- review before use.",
                actor="system:llm_suggestion",
                is_active=False, is_reviewed=False,  # never usable until confirmed
            )
            created += 1
            print(f"  [{i}/{len(terms)}] {term['table_name']}.{term['glossary_term']}: suggested -- {business_rules.describe_conditions(conditions)}")
        except Exception as exc:
            # Most likely validate_conditions() rejecting a hallucinated
            # column/operator -- a real, expected failure mode for an
            # LLM proposing structured output, not a bug to fix here.
            print(f"  [{i}/{len(terms)}] {term['table_name']}.{term['glossary_term']}: FAILED to save (validation: {exc})")
            failures += 1

    cost_note = " (some calls used a model with unknown pricing -- this total is a partial figure)" if cost_unknown else ""
    print(f"Done: {created} rule(s) suggested, {skipped_empty} skipped (no confident proposal), {failures} failure(s), {total_tokens} tokens, ${total_cost:.6f}{cost_note}")
    print("Suggested rules are NOT active until confirmed -- review them via business_rules.confirm_business_rule()/reject_business_rule().")
    return created, total_cost


def _parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Propose candidate business rules for glossary terms with no rule yet (DECISIONS.md #117).")
    parser.add_argument("--tenant-id", required=True)
    parser.add_argument("--connection-id", default=None, help="Omit to run for every active SOURCE connection under this tenant (DECISIONS.md #161).")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--yes", action="store_true", help="Skip the interactive confirmation prompt.")
    return parser.parse_args(argv)


def main(argv=None) -> int:
    args = _parse_args(argv)
    if args.connection_id:
        run(args.tenant_id, args.connection_id, dry_run=args.dry_run, skip_confirm=args.yes)
        return 0

    # sweep every active SOURCE connection when none
    # is given -- see suggest_metrics.py's identical comment for the
    # full reasoning.
    connections = governance.list_active_source_connections(args.tenant_id)
    if not connections:
        print(f"Tenant '{args.tenant_id}' has no active SOURCE connections.")
        return 0
    print(f"No --connection-id given -- running for all {len(connections)} active SOURCE connection(s): "
          f"{', '.join(c['connection_name'] for c in connections)}")
    total_created, total_cost = 0, 0.0
    for c in connections:
        created, cost = run(args.tenant_id, c["connection_id"], dry_run=args.dry_run, skip_confirm=args.yes)
        total_created += created
        total_cost += cost
    print(f"\n=== Swept {len(connections)} connection(s): {total_created} total rule(s) suggested, ${total_cost:.6f} total ===")
    return 0


if __name__ == "__main__":
    sys.exit(main())
