"""
test_llm_description_full.py -- reads real column metadata, calls a real
LLM, and can now WRITE the result back into
semantic_column_metadata.ai_business_description -- ONLY that field,
NEVER business_description (the human-authored field stays untouched,
per the existing "left for a human -- no safe auto-guess here"
convention this project already established). Default is still a dry
run; writing requires --write, explicitly, every time.

    docker compose exec -e OPENAI_API_KEY=$env:OPENAI_API_KEY app python test_llm_description_full.py --write

governed_context.py's source_hash was fixed
alongside this script -- it previously didn't track ai_business_
description changes at all, so writes made here would have been
silently invisible to governed_context_table/_column until that was
fixed. After running this with --write, re-run flow_controller.py to
actually recompile governed context with the new descriptions --
writing here does NOT itself touch governed_context_table/_column.

Pulls REAL, UNTRUNCATED column metadata straight from semantic_column_
metadata (business_name, semantic_type, data_role, pii_category, and the
existing rule-based business_description/ai_business_description) for
every column across a connection, and compares it against a real LLM
call. originally locked this METADATA ONLY, no sample
values -- completes own separately-designed
"description_generation" purpose (named back then, never built), so a
column now CAN have its real distinct values included, gated by the
same two-gate pattern every other sample-touching
operation in this codebase uses: tenant governance.sample_data_allowed()
PLUS this column's own description_generation approval, independently
of analytics/nl2sql/rag. See fetch_sample_context() below.

Deliberately reads from the live DB rather than any pasted/truncated
copy of this data seen earlier in conversation, so nothing here is lost
to a 150-character SQL preview truncation.

Uses only the Python standard library (urllib) for the OpenAI call --
no new dependency added to requirements.txt for what is still a
standalone script, not production code (see).
"""
import argparse
import json
import sys
import urllib.request
from typing import Optional

import database
import governance
import layer4_assembly  # reuses fetch_distinct_values() rather than reimplementing the DISTINCT ON query

MODEL = "gpt-4o-mini"
PRICE_IN_PER_1M = 0.15
PRICE_OUT_PER_1M = 0.60


def fetch_sample_context(tenant_id: str, table_id: str, column_name: str) -> Optional[list]:
    """
    the two-gate pattern, applied to a NEW purpose
    "description_generation" -- completing what originally designed
    but never built. Gate 1 (tenant): governance.sample_data_allowed()
    -- the corrected, llm_mode-independent axis, NOT
    llm_call_allowed(requires_samples=True) (that was own bug,
    now fixed). Gate 2 (column): governance.is_ai_usable(...,
    "description_generation") specifically -- deliberately its OWN
    purpose, not reused from analytics/nl2sql/rag, so approving a
    column for description generation doesn't silently also approve it
    for SQL generation or RAG, and vice versa.

    Returns None (not an empty list) when either gate fails or no
    values were ever captured -- callers must treat None and [] as
    genuinely different: None means "don't even mention samples were
    considered," [] would incorrectly imply "checked, found nothing."
    """
    if not governance.sample_data_allowed(tenant_id):
        return None
    if not governance.is_ai_usable(table_id, column_name, "description_generation"):
        return None
    values = layer4_assembly.fetch_distinct_values(table_id, [column_name])
    return values.get(column_name)  # None if this column has no captured distinct_values row


def fetch_columns(tenant_id: str, connection_id: str):
    """s.tags added, same fix as update_ai_layer.py's
    fetch_columns_needing_description() -- kept consistent between the
    two, since both feed the same generate_description()."""
    return database.fetch_all(
        """
        SELECT t.table_name, s.table_id, s.column_name, s.business_name,
               s.semantic_type, s.data_role, s.pii_category, s.tags,
               COALESCE(s.business_description, s.ai_business_description) AS existing_description
        FROM semantic_column_metadata s
        JOIN table_metadata t ON t.table_id = s.table_id
        WHERE s.tenant_id = :tid AND t.connection_id = :cid
        ORDER BY t.table_name, s.column_name
        """,
        {"tid": tenant_id, "cid": connection_id},
    )


def fetch_min_max(table_id: str, column_name: str) -> Optional[tuple]:
    """
    min_value/max_value are computed by profiling.py
    for every numeric column, and -- unlike distinct_values
    have NEVER been gated by anything, a real, named, pre-existing
    inconsistency flagged when was built and deliberately not
    retroactively fixed there. Wiring them into a prompt here does NOT
    add new gating either -- kept consistent with their already-
    established (if imperfect) ungated status, a deliberate scope
    choice, not an oversight. Returns None if never profiled (not "0",
    which would be a real, wrong value for some columns) or non-numeric.
    """
    rows = database.fetch_all(
        "SELECT DISTINCT ON (attribute_id) attribute_id, attribute_value FROM profiling_results "
        "WHERE table_id = :tid AND column_name = :col AND attribute_id IN ('min_value', 'max_value') "
        "ORDER BY attribute_id, profiled_at DESC",
        {"tid": table_id, "col": column_name},
    )
    values = {r["attribute_id"]: r["attribute_value"] for r in rows}
    if "min_value" not in values or "max_value" not in values:
        return None
    return (values["min_value"], values["max_value"])


def format_tags_simple(raw) -> str:
    """Own small copy, not importing governed_context.py's private
    _format_tags() cross-module -- precedent of each phase's
    calling code staying self-contained. Same defensive JSON-array-
    string parsing.

    made public (no leading underscore) once
    suggest_business_rules.py/suggest_glossary_terms.py needed the same
    formatting -- both already import this module for fetch_sample_
    context()/fetch_min_max(), so reusing this too (rather than a THIRD
    copy) is consistent with how those two are already shared, not a
    violation "no reaching into private helpers" rule, since
    it's no longer private."""
    if not raw:
        return ""
    try:
        tags = json.loads(raw) if isinstance(raw, str) else raw
        return ", ".join(str(t) for t in tags) if tags else ""
    except (json.JSONDecodeError, TypeError):
        return ""


def generate_description(api_key: str, col: dict) -> dict:
    """
    `col.get("sample_values")` -- populated by the
    caller via fetch_sample_context(), already gated -- is genuinely
    optional; every call site that doesn't set it behaves exactly as
    before (pure metadata, original default).

    Real design decision, not obvious, stated explicitly: whether the
    LLM gets to SEE real values (the two gates above) and whether its
    OUTPUT may ever QUOTE one verbatim are kept as two separate
    questions, not one. A generated description is PERSISTED, broadly-
    visible catalog text -- a materially different exposure surface
    than Layer 4's ephemeral SQL-generation prompt, where the
    same distinct_values only ever exist transiently for one query. So
    for a PII column, the "never quote an actual value" output
    instruction stays exactly as strict as original, UNCHANGED,
    even when samples were included as INPUT context -- the values may
    inform a more accurate description of the column's PURPOSE without
    ever being echoed into the stored text. For a non-PII column, no
    such restriction applies -- referencing a small category set (e.g.
    "individual, business, or non-profit") in the output is exactly the
    accuracy improvement this feature exists to provide.
    """
    pii_note = ""
    if col.get("pii_category"):
        pii_note = f" This column is classified as PII ({col['pii_category']}) -- describe its PURPOSE, never any actual value, even if example values are shown to you below."

    sample_note = ""
    if col.get("sample_values"):
        sample_note = f" Example values actually observed in this column: {', '.join(str(v) for v in col['sample_values'])}."

    # business_name/tags were BOTH already fetched
    # into `col` by the caller before this ever ran (business_name was;
    # tags now also is, per the fix above) but NEITHER ever reached the
    # prompt -- a human-curated short name/tag set is a materially
    # different, higher-quality signal than the raw column name alone,
    # since it's a distilled human judgment about what the column MEANS,
    # not just its identifier. min_max is the numeric-column counterpart
    # to sample_values -- distinct_values only ever gets captured for
    # LOW-cardinality columns; a high-cardinality numeric column (price,
    # length, cost) has no sample grounding at all without this.
    business_name_note = f" Human-given business name: '{col['business_name']}'." if col.get("business_name") else ""
    tags_text = format_tags_simple(col.get("tags"))
    tags_note = f" Existing tags: {tags_text}." if tags_text else ""
    minmax_note = ""
    if col.get("min_max"):
        lo, hi = col["min_max"]
        minmax_note = f" Observed range: {lo} to {hi}."

    prompt = (
        f"Column '{col['column_name']}' in table '{col['table_name']}'.{business_name_note} "
        f"Inferred type: {col.get('semantic_type') or 'unknown'}. "
        f"Data role: {col.get('data_role') or 'unknown'}.{tags_note}{minmax_note}{sample_note}{pii_note} "
        "Write ONE short, plain-English business-user-facing sentence describing what this column represents. "
        "Do not invent facts not implied by the name/type/role above."
    )

    body = {
        "model": MODEL,
        "messages": [
            {"role": "system", "content": "You write single-sentence, factual business descriptions of database columns from metadata alone."},
            {"role": "user", "content": prompt},
        ],
        "max_tokens": 60,
        "temperature": 0.3,
    }
    req = urllib.request.Request(
        "https://api.openai.com/v1/chat/completions",
        data=json.dumps(body).encode("utf-8"),
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        data = json.loads(resp.read().decode("utf-8"))

    text = data["choices"][0]["message"]["content"].strip()
    usage = data["usage"]
    cost = (usage["prompt_tokens"] / 1_000_000) * PRICE_IN_PER_1M + (usage["completion_tokens"] / 1_000_000) * PRICE_OUT_PER_1M
    return {"text": text, "tokens": usage["total_tokens"], "cost": cost}


def write_description(tenant_id: str, table_id: str, column_name: str, text: str) -> None:
    """ONLY ai_business_description (+ ai_description_source='llm').
    NEVER business_description -- that field is human-authored and this
    script must never touch it. Setting ai_description_source='llm' is
    what stops semantic.py's refresh_ai_suggestions() from silently
    overwriting this back to the heuristic template on the next routine
    pipeline run, a real bug found when exactly
    that was confirmed happening before this fix existed."""
    database.execute(
        "UPDATE semantic_column_metadata SET ai_business_description = :desc, ai_description_source = 'llm', updated_at = now() "
        "WHERE tenant_id = :tid AND table_id = :table_id AND column_name = :col",
        {"desc": text, "tid": tenant_id, "table_id": table_id, "col": column_name},
    )


def log_run_to_audit(tenant_id: str, connection_id: str, n_written: int, failures: int, total_tokens: int, cost: float) -> None:
    """Same governance_audit_log reuse as run_embeddings.py -- one place
    to see every cloud-LLM run's real cost, not two different logs."""
    database.execute(
        "INSERT INTO governance_audit_log (tenant_id, action, actor, details) VALUES (:tid, 'llm_description_run', 'system:test_llm_description_full', :details)",
        {
            "tid": tenant_id,
            "details": (
                f"connection_id={connection_id} model={MODEL} columns_written={n_written} "
                f"failures={failures} total_tokens={total_tokens} cost_usd={cost:.6f}"
            ),
        },
    )


def main():
    parser = argparse.ArgumentParser(description="Compare rule-based vs real LLM column descriptions (metadata only, read-only).")
    parser.add_argument("--tenant-id", required=True)
    parser.add_argument("--connection-id", required=True)
    parser.add_argument("--api-key", default=None, help="Falls back to OPENAI_API_KEY env var if omitted.")
    parser.add_argument("--limit", type=int, default=None, help="Only process the first N columns (for a quick partial test).")
    parser.add_argument("--write", action="store_true", help="Actually UPDATE semantic_column_metadata.ai_business_description. Default: dry run, prints only.")
    args = parser.parse_args()

    import os
    api_key = args.api_key or os.environ.get("OPENAI_API_KEY")
    if not api_key:
        print("No API key. Pass --api-key or set OPENAI_API_KEY.")
        sys.exit(1)

    # the tenant-level ceiling, checked BEFORE any cloud
    # call is made.: per-column governance for sample
    # augmented generation is now real -- see fetch_sample_context() and
    # its two-gate check, applied per column inside the loop below. This
    # tenant-level check alone is NOT sufficient for a column whose
    # description would include real sample values -- that additionally
    # needs governance.sample_data_allowed() and this column's own
    # description_generation approval, both checked separately per
    # column, not assumed from this one gate passing.
    if not governance.llm_call_allowed(args.tenant_id, requires_samples=False):
        print(f"Tenant '{args.tenant_id}' has llm_mode=DISABLED (or unset). Cloud LLM calls are not permitted.")
        print("Set tenant_metadata.llm_mode to 'METADATA_ONLY' or 'METADATA_AND_SAMPLES' to allow this.")
        sys.exit(1)

    columns = fetch_columns(args.tenant_id, args.connection_id)
    if args.limit:
        columns = columns[: args.limit]

    mode = "WRITE (will update ai_business_description for real)" if args.write else "DRY RUN (nothing written -- pass --write to persist)"
    print(f"{len(columns)} column(s) to process, connection={args.connection_id}, tenant={args.tenant_id}, model={MODEL}")
    print(f"Mode: {mode}\n")

    if args.write:
        confirm = input(f"About to overwrite ai_business_description for {len(columns)} column(s). Type 'yes' to continue: ")
        if confirm.strip().lower() != "yes":
            print("Aborted. Nothing written.")
            sys.exit(0)

    total_cost = 0.0
    total_tokens = 0
    failures = 0
    written = 0

    for i, col in enumerate(columns, 1):
        try:
            col["sample_values"] = fetch_sample_context(args.tenant_id, col["table_id"], col["column_name"])
            col["min_max"] = fetch_min_max(col["table_id"], col["column_name"])
            result = generate_description(api_key, col)
        except Exception as exc:
            print(f"[{i}/{len(columns)}] {col['table_name']}.{col['column_name']}: FAILED ({exc})")
            failures += 1
            continue

        total_cost += result["cost"]
        total_tokens += result["tokens"]
        print(f"[{i}/{len(columns)}] {col['table_name']}.{col['column_name']}")
        print(f"  existing (rule-based): {col['existing_description'] or '(none)'}")
        print(f"  new (LLM)            : {result['text']}")

        if args.write:
            write_description(args.tenant_id, col["table_id"], col["column_name"], result["text"])
            written += 1
            print("  -> written to ai_business_description")
        print()

    print("=" * 60)
    print(f"Done. {len(columns) - failures}/{len(columns)} succeeded, {failures} failed.")
    if args.write:
        print(f"{written} column(s) written to ai_business_description.")
        print("Nothing in governed_context_table/_column changes yet -- re-run flow_controller.py to recompile (DECISIONS.md #83's source_hash fix means this will now correctly pick up the change).")
        if written > 0:
            log_run_to_audit(args.tenant_id, args.connection_id, written, failures, total_tokens, total_cost)
            print("Logged to governance_audit_log (action='llm_description_run').")
    else:
        print("DRY RUN -- nothing was written. Re-run with --write to persist.")
    print(f"Total tokens: {total_tokens}   Total real cost: ${total_cost:.6f}")


if __name__ == "__main__":
    main()
