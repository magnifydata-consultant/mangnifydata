"""
suggest_glossary_terms.py. Proposes candidate
business glossary terms by reading a table's schema (and, where
governance allows, real sample values) -- the upstream step that feeds
suggest_business_rules.py real candidates to work with, closing
the loop the person asked for directly: "the whole glossary should be
created with help of LLM... business_rules.py will populate both
tables [business_glossary + glossary_term_mapping]... approval is on
human but populate is all good to go."

Mirrors suggest_metrics.py / suggest_business_rules.py
structurally: a separate, deliberately-invoked script (not folded into
update_ai_layer.py's Phase 1, same reasoning -- this CREATES new rows,
a materially more consequential write than refreshing existing
content), same review-gate-before-use posture, same CLI shape.

Genuinely NEW relative to both of those: shows the LLM 2-3 already-
CONFIRMED glossary terms (if any exist, any table) as style/quality
examples -- "we can read other examples," requested directly -- so
suggestions stay consistent with whatever vocabulary a tenant has
already approved, rather than each table's suggestions inventing its
own unrelated style.

Sample data: reuses fetch_sample_context() and its
description_generation purpose, same deliberate reuse-not-a-5th-purpose
decision already made and explained -- proposing a glossary term's
DEFINITION from real values is the same class of governance decision as
writing a column description from real values.

coverage-aware. Since the reference-glossary
linker runs first, in the same step, and that ordering was meant to let
this script build on what the packs already cover. It never did: the prompt
only ever saw 3 tenant-wide "style example" terms, so it re-proposed
concepts for columns a pack term already covered (two competing terms on
one column), and it spent its 0-3 terms per table without knowing which
columns still had nothing. Now each table's prompt lists which columns are
already covered (pending or confirmed link, term not rejected) and which
are not, and the reply is checked in code: a term for a covered column, or
for a column that doesn't exist on the table, is dropped and counted. A
table whose every column is covered AND already has a whole-table term is
skipped with no LLM call. A per-connection coverage figure is printed at
the end, so "which columns have no glossary term" is visible, not inferred.

Safety: suggest_glossary_term() (semantic.py) is the only writer
-- inserts term_source='llm', is_reviewed=FALSE, active_flag=FALSE,
collision-safe via ON CONFLICT DO NOTHING (not disambiguation
a glossary term is meant to be one canonical piece of vocabulary per
tenant, so a name collision is skipped, not renamed). A term must be
confirmed via semantic.confirm_glossary_term() before
suggest_business_rules.py will even consider it (added that
active_flag filter there too) -- two separate review gates, term then
rule, not one.
"""
from __future__ import annotations

import argparse
import json
import sys
from typing import Any, Dict, List

import chat_llm
import database
import governance
import semantic
import description_generation as desc  # reuses fetch_sample_context() -- two-gate check, not reimplemented


def fetch_tables_for_glossary_suggestions(tenant_id: str, connection_id: str) -> List[Dict[str, Any]]:
    """Every active table in the connection -- deliberately NOT scoped
    to "tables with zero terms yet" the way suggest_metrics.py skips a
    table once it has any metric. One table can genuinely warrant
    several distinct glossary terms (a customer table might reasonably
    have "Active Customer," "VIP Customer," "New Customer" all defined
    against it), so per-table skip-once-populated doesn't fit here.
    Real, named limitation instead: re-running this script can propose
    a semantically-duplicate term worded differently -- the UNIQUE
    (tenant_id, term) collision check only catches an EXACT name match,
    not a near-duplicate. Not solved here; a human reviewing suggestions
    is the actual check for that, same as any other suggestion in this
    codebase."""
    return database.fetch_all(
        """
        SELECT t.table_id, t.table_name, st.business_name, st.business_domain,
               COALESCE(st.business_description, st.ai_business_description) AS table_description
        FROM table_metadata t
        LEFT JOIN semantic_table_metadata st ON st.table_id = t.table_id
        WHERE t.tenant_id = :tid AND t.connection_id = :cid AND t.active_flag = TRUE
        ORDER BY t.table_name
        """,
        {"tid": tenant_id, "cid": connection_id},
    )


def _fetch_candidate_columns(tenant_id: str, table_id: str) -> List[Dict[str, Any]]:
    """Same helper as suggest_business_rules.py -- deliberately not
    imported from there (that module is itself a leaf script, not a
    library other scripts should reach into; precedent of each
    phase staying self-contained).

    s.tags + min/max added, same extension applied
    identically to suggest_business_rules.py -- both scripts should stay
    consistent with each other, not just individually improved."""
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


def fetch_example_terms(tenant_id: str, limit: int = 3) -> List[Dict[str, Any]]:
    """"we can read other examples" -- already
    CONFIRMED terms (is_reviewed=TRUE, any source, any table) shown to
    the LLM as few-shot style/quality examples, so suggestions across
    different tables converge on one consistent vocabulary style rather
    than each table inventing its own. Empty list (not an error) when a
    tenant has none yet -- the very first suggestion run for a tenant
    has nothing to learn from, and that's fine, not a failure state."""
    return database.fetch_all(
        "SELECT term, definition FROM business_glossary WHERE tenant_id = :tid AND is_reviewed = TRUE "
        "ORDER BY updated_at DESC LIMIT :lim",
        {"tid": tenant_id, "lim": limit},
    )


def fetch_table_coverage(table_id: str) -> Dict[str, Any]:
    """what the glossary already says about this table,
    from every source (reference pack, the tenant's own terms, earlier LLM
    suggestions, a person's link).

    A column counts as COVERED when it has a link that is pending or
    confirmed, to a term that has not been rejected -- pending counts, so
    that a pack link awaiting Round 2 review isn't duplicated by a second,
    differently-named LLM term in the same run. If the reviewer rejects that
    link, the column is uncovered again and the next run of this script
    fills it. Rejected links/terms are returned separately so the LLM is told
    not to propose them again.
    """
    rows = database.fetch_all(
        """
        SELECT m.column_name, m.status, g.term,
               (g.is_reviewed AND NOT g.active_flag) AS term_rejected
        FROM glossary_term_mapping m
        JOIN business_glossary g ON g.glossary_id = m.glossary_id
        WHERE m.table_id = :t
        ORDER BY m.column_name NULLS FIRST, g.term
        """,
        {"t": table_id},
    )
    columns: Dict[str, List[str]] = {}
    table_terms: List[str] = []
    rejected: List[str] = []
    for r in rows:
        live = r["status"] in ("pending", "confirmed") and not r["term_rejected"]
        if not live:
            if r["term"] not in rejected:
                rejected.append(r["term"])
            continue
        if r["column_name"] is None:
            table_terms.append(r["term"])
        else:
            columns.setdefault(r["column_name"], []).append(r["term"])
    return {"columns": columns, "table_terms": table_terms, "rejected": rejected}


def _coverage_note(columns: List[Dict[str, Any]], coverage: Dict[str, Any]) -> str:
    covered = coverage["columns"]
    bits = []
    if covered:
        pairs = "; ".join(f"{c} -> {', '.join(repr(t) for t in ts)}" for c, ts in covered.items())
        bits.append(f" Columns ALREADY covered by a glossary term (propose nothing for these, and do not "
                    f"restate these concepts under another name): {pairs}.")
    if coverage["table_terms"]:
        bits.append(" Whole-table terms already present: " + ", ".join(repr(t) for t in coverage["table_terms"]) + ".")
    uncovered = [c["column_name"] for c in columns if c["column_name"] not in covered]
    if covered or coverage["table_terms"]:
        bits.append(" Columns with NO glossary term yet (focus here): "
                    + (", ".join(uncovered) if uncovered else "none") + ".")
    if coverage["rejected"]:
        bits.append(" Previously rejected for this table, never propose again: "
                    + ", ".join(repr(t) for t in coverage["rejected"]) + ".")
    return "".join(bits)


def validate_suggestions(suggestions: List[Dict[str, Any]], table_id: str,
                         coverage: Dict[str, Any]) -> tuple:
    """(principle #4: the LLM proposes, code validates).
    Returns (kept, dropped_reasons). column_name is normalised to the real
    discovered spelling; a column that doesn't exist, or one already covered,
    is dropped; a re-proposal of a rejected term name is dropped."""
    import metadata  # local: keep this leaf script's import surface unchanged for the UI
    kept, dropped = [], []
    rejected = {t.lower() for t in coverage["rejected"]}
    covered_lower = {c.lower(): ts for c, ts in coverage["columns"].items()}
    taken_columns = set()
    for s in suggestions:
        col = s.get("column_name")
        if isinstance(col, str) and col.strip().lower() in ("", "null", "none"):
            col = None
        if s["term"].strip().lower() in rejected:
            dropped.append(f"'{s['term']}': previously rejected for this table")
            continue
        if col is not None:
            real = metadata.resolve_column_name(table_id, col)
            if real is None:
                dropped.append(f"'{s['term']}': column '{col}' does not exist on this table")
                continue
            if real.lower() in covered_lower:
                dropped.append(f"'{s['term']}': column '{real}' is already covered by "
                               + ", ".join(repr(t) for t in covered_lower[real.lower()]))
                continue
            if real in taken_columns:
                dropped.append(f"'{s['term']}': a second term for '{real}' in the same reply")
                continue
            taken_columns.add(real)
            col = real
        kept.append({**s, "column_name": col})
    return kept, dropped


_SYSTEM_PROMPT = (
    "You propose candidate business glossary terms for a database table, from its columns. "
    "A glossary term names and defines a business concept (e.g. 'Active Customer', 'High-Value Order') that "
    "can later become a precise, evaluatable filter condition against this table's data -- so definitions should "
    "be concrete enough to eventually express as a condition, not just a vague description. "
    "Respond with ONLY a JSON array (0 to 3 items), no prose, no markdown fence: "
    '[{"term": "...", "definition": "one or two sentences", "synonyms": "comma-separated or null", '
    '"column_name": "the single most relevant column, or null if the term is about the whole table"}]. '
    "Synonyms matter as much as the definition: include every everyday word or phrase a real business user "
    "would actually type for this concept in a question -- plain, informal terms (e.g. 'fee' or 'charge' for "
    "a term named 'Service Charge Amount', 'churn' for 'Customer Attrition Rate'), not just formal "
    "restatements of the term itself. Include at least one SHORT, single-word colloquial version specifically -- "
    "a real question is far more likely to use the short word than a formal restatement. Only use 'null' for "
    "synonyms if genuinely no other wording exists. "
    "If example values are shown for a column, ground the definition in what those values actually look like. "
    "column_name must be exactly one of the column names listed, or null. "
    "If you are told some columns are already covered by glossary terms, propose terms only for the columns "
    "without one (or for a whole-table concept not already present) -- never a second name for a concept "
    "that is already covered. "
    "Propose 0 items if nothing here genuinely warrants a named business term. "
    "Do not invent facts beyond the column metadata given. Do not repeat a term already shown to you as an example."
)


def generate_glossary_suggestions(tenant_id: str, table: Dict[str, Any], columns: List[Dict[str, Any]], examples: List[Dict[str, Any]],
                                  coverage: Dict[str, Any] = None) -> Dict[str, Any]:
    """now calls chat_llm.call_chat(tenant_id, ...)
    directly -- own _call_chat() removed, same consolidation as the
    other three suggestion/description scripts in the same pass."""
    col_bits = []
    for c in columns:
        bit = f"{c['column_name']}"
        if c.get("business_name"):
            bit += f" ({c['business_name']})"
        if c.get("data_role"):
            bit += f" [role: {c['data_role']}]"
        if c.get("description"):
            bit += f": {c['description']}"
        # tags/min_max -- same extension
        # made to description generation and suggest_business_rules.py.
        tags_text = desc.format_tags_simple(c.get("tags"))
        if tags_text:
            bit += f" [tags: {tags_text}]"
        if c.get("min_max"):
            lo, hi = c["min_max"]
            bit += f" [range: {lo} to {hi}]"
        if c.get("sample_values"):
            bit += f" [examples: {', '.join(str(v) for v in c['sample_values'])}]"
        col_bits.append(bit)

    example_bits = "; ".join(f"'{e['term']}' = {e['definition']}" for e in examples if e.get("definition"))
    example_note = f" Existing approved terms, for style reference only, do not repeat: {example_bits}." if example_bits else ""

    table_note = f" Table description: {table['table_description']}." if table.get("table_description") else ""
    prompt = (
        f"Table '{table['table_name']}'.{table_note} Columns: " + "; ".join(col_bits) + f".{example_note}"
        + (_coverage_note(columns, coverage) if coverage else "")
    )
    # no context DEEPENING needed here -- glossary is
    # the foundational stage everything else confirms against, nothing
    # upstream to consume yet -- but logged the same way as the other
    # three, so "were sample values actually included" is directly
    # verifiable here too, not just inferable from reading this function.
    log_context = {
        "purpose": "suggest_glossary_terms", "table_id": table["table_id"],
        "context_manifest": {
            "columns": [c["column_name"] for c in columns],
            "sample_values_included_for": [c["column_name"] for c in columns if c.get("sample_values")],
            "min_max_included_for": [c["column_name"] for c in columns if c.get("min_max")],
            "example_terms_shown": [e["term"] for e in examples],
            # what the prompt was told is already covered
            "covered_columns": sorted((coverage or {}).get("columns", {}).keys()),
            "table_terms_present": (coverage or {}).get("table_terms", []),
        },
    }
    return chat_llm.call_chat(tenant_id, _SYSTEM_PROMPT, prompt, max_tokens=400, temperature=0.2, log_context=log_context)


def _parse_suggestions(raw_text: str) -> List[Dict[str, Any]]:
    """Defensive JSON parse, same posture as every other parser in this
    codebase. Returns [] on any parse failure -- a bad response should
    skip this table silently, never crash the whole run."""
    cleaned = raw_text.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.strip("`")
        if cleaned.startswith("json"):
            cleaned = cleaned[4:].strip()
    try:
        parsed = json.loads(cleaned)
        if not isinstance(parsed, list):
            return []
        out = [item for item in parsed if isinstance(item, dict) and item.get("term") and item.get("definition")]
        return out[:3]
    except (json.JSONDecodeError, TypeError, ValueError):
        return []


def run(tenant_id: str, connection_id: str, dry_run: bool = False, skip_confirm: bool = False) -> tuple:
    print("\n=== Glossary term suggestions (LLM, sample-augmented, DECISIONS.md #118) ===")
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

    tables = fetch_tables_for_glossary_suggestions(tenant_id, connection_id)
    print(f"  {len(tables)} active table(s) in this connection.")
    if not tables:
        print("Nothing to do here. $0 spent.")
        return 0, 0.0
    if dry_run:
        print("--dry-run: not calling the API.")
        return 0, 0.0

    if not skip_confirm:
        confirm = input(f"About to make up to {len(tables)} LLM call(s) total. Type 'yes' to continue, anything else to skip: ")
        if confirm.strip().lower() != "yes":
            print("Skipped by user.")
            return 0, 0.0

    # no more manual config/api_key resolution here
    # chat_llm.call_chat() resolves the tenant's configured provider
    # internally, per call.
    examples = fetch_example_terms(tenant_id)
    print(f"  {len(examples)} already-confirmed term(s) used as style examples." if examples else "  No existing confirmed terms yet -- first run for this tenant.")

    total_cost, total_tokens, created, skipped_collision, skipped_empty, failures = 0.0, 0, 0, 0, 0, 0
    skipped_covered_tables, dropped_total = 0, 0
    cost_unknown = False
    for i, t in enumerate(tables, 1):
        # read coverage fresh per table (the linker ran just
        # before this, and earlier tables in this loop may have added terms).
        coverage = fetch_table_coverage(t["table_id"])
        try:
            columns = _fetch_candidate_columns(tenant_id, t["table_id"])
            if columns and coverage["table_terms"] and all(c["column_name"] in coverage["columns"] for c in columns):
                skipped_covered_tables += 1
                print(f"  [{i}/{len(tables)}] {t['table_name']}: every column already has a glossary term -- skipped, no LLM call")
                continue
            result = generate_glossary_suggestions(tenant_id, t, columns, examples, coverage)
            if result["cost"] is None:
                cost_unknown = True  # unknown (provider, model) pricing -- not guessed as 0
            else:
                total_cost += result["cost"]
            total_tokens += result["tokens"]
            suggestions = _parse_suggestions(result["text"])
        except Exception as exc:
            print(f"  [{i}/{len(tables)}] {t['table_name']}: FAILED to generate ({exc})")
            failures += 1
            continue

        suggestions, dropped = validate_suggestions(suggestions, t["table_id"], coverage)
        for d in dropped:
            dropped_total += 1
            print(f"  [{i}/{len(tables)}] {t['table_name']}: dropped {d}")
        if not suggestions:
            skipped_empty += 1
            print(f"  [{i}/{len(tables)}] {t['table_name']}: no terms proposed")
            continue

        table_created = 0
        for s in suggestions:
            try:
                gid = semantic.suggest_glossary_term(
                    tenant_id, s["term"], s["definition"], t["table_id"],
                    column_name=s.get("column_name"), synonyms=s.get("synonyms"),
                    actor="system:llm_suggestion",
                )
            except ValueError as exc:  # the writer's own column check -- never abort the run
                dropped_total += 1
                print(f"  [{i}/{len(tables)}] {t['table_name']}: dropped '{s['term']}' ({exc})")
                continue
            if gid is None:
                skipped_collision += 1
                print(f"  [{i}/{len(tables)}] {t['table_name']}: skipped '{s['term']}' -- name already taken")
                continue
            created += 1
            table_created += 1
        print(f"  [{i}/{len(tables)}] {t['table_name']}: {table_created}/{len(suggestions)} term(s) saved")

    cost_note = " (some calls used a model with unknown pricing -- this total is a partial figure)" if cost_unknown else ""
    print(f"Done: {created} term(s) suggested, {skipped_collision} skipped (name collision), {dropped_total} dropped by validation, "
          f"{skipped_empty} table(s) with no proposal, {skipped_covered_tables} table(s) already fully covered, "
          f"{failures} failure(s), {total_tokens} tokens, ${total_cost:.6f}{cost_note}")
    print_coverage(tenant_id, connection_id)
    print("Suggested terms are NOT active until confirmed -- review via semantic.confirm_glossary_term()/reject_glossary_term().")
    return created, total_cost


def connection_coverage(tenant_id: str, connection_id: str) -> Dict[str, Any]:
    """how many active columns in this connection have at
    least one live glossary term (pending or confirmed link, term not
    rejected), and which don't. Same definition as fetch_table_coverage()."""
    rows = database.fetch_all(
        """
        SELECT t.table_name, c.column_name,
               EXISTS (SELECT 1 FROM glossary_term_mapping m
                       JOIN business_glossary g ON g.glossary_id = m.glossary_id
                       WHERE m.table_id = c.table_id AND m.column_name = c.column_name
                         AND m.status IN ('pending', 'confirmed')
                         AND NOT (g.is_reviewed AND NOT g.active_flag)) AS covered
        FROM table_metadata t JOIN column_metadata c ON c.table_id = t.table_id
        WHERE t.tenant_id = :tid AND t.connection_id = :cid AND t.active_flag = TRUE
        ORDER BY t.table_name, c.ordinal_position
        """,
        {"tid": tenant_id, "cid": connection_id},
    )
    uncovered = [f"{r['table_name']}.{r['column_name']}" for r in rows if not r["covered"]]
    return {"columns": len(rows), "covered": len(rows) - len(uncovered), "uncovered": uncovered}


def print_coverage(tenant_id: str, connection_id: str) -> None:
    cov = connection_coverage(tenant_id, connection_id)
    if not cov["columns"]:
        return
    pct = 100.0 * cov["covered"] / cov["columns"]
    print(f"Glossary coverage: {cov['covered']}/{cov['columns']} column(s) ({pct:.0f}%) have a glossary term "
          f"(pending or confirmed). Not every column needs one -- keys and audit dates usually don't; a column "
          f"without a term is still described by its business name and description.")
    if cov["uncovered"]:
        shown = ", ".join(cov["uncovered"][:25])
        more = f" ... and {len(cov['uncovered']) - 25} more" if len(cov["uncovered"]) > 25 else ""
        print(f"  Without a term: {shown}{more}")


def _parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Propose candidate glossary terms by reading schema + gated sample data (DECISIONS.md #118).")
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
    print(f"\n=== Swept {len(connections)} connection(s): {total_created} total term(s) suggested, ${total_cost:.6f} total ===")
    return 0


if __name__ == "__main__":
    sys.exit(main())
