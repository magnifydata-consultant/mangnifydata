"""
description_generation.py -- reads real column metadata, calls a real
LLM, and can now WRITE the result back into
semantic_column_metadata.ai_business_description -- ONLY that field,
NEVER business_description (the human-authored field stays untouched,
per the existing "left for a human -- no safe auto-guess here"
convention this project already established). Default is still a dry
run; writing requires --write, explicitly, every time.

    docker compose exec app python description_generation.py --write

now calls chat_llm.call_chat(tenant_id, ...) instead
of its own duplicated urllib HTTP call -- completes the follow-up
chat_llm.py's own module docstring already named as deliberately
deferred when that module was introduced. Real behavior
change, not just deduplication: this script previously resolved its API
key via a raw --api-key flag / OPENAI_API_KEY env var, the only one of
the four suggestion scripts NOT already going through any tenant-scoped
config table. It now resolves through chat_llm.get_active_chat_config()
like the other three already did (via a different, older mechanism,
also consolidated in the same pass -- see suggest_metrics.py/suggest_
glossary_terms.py/suggest_business_rules.py) -- a tenant's configured
chat_provider_config if one is active, else the same implicit OpenAI/
gpt-4o-mini fallback this script always used, so an unconfigured tenant
sees identical behavior to before.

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
"""
import argparse
import json  # format_tags_simple() used json without importing it (NameError)
import sys
from typing import Optional

import business_rules
import chat_llm
import database
import governance
import layer4_assembly  # reuses fetch_distinct_values() rather than reimplementing the DISTINCT ON query
import metrics
import semantic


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
    two, since both feed the same generate_description().

    t.active_flag = TRUE added -- this query never
    filtered on the table's own active_flag at all (the other three
    suggestion scripts already did); found directly, not assumed, when
    checking why these scripts kept processing an inactive connection."""
    return database.fetch_all(
        """
        SELECT t.table_name, s.table_id, s.column_name, s.business_name,
               s.semantic_type, s.data_role, s.pii_category, s.tags,
               COALESCE(s.business_description, s.ai_business_description) AS existing_description
        FROM semantic_column_metadata s
        JOIN table_metadata t ON t.table_id = s.table_id
        WHERE s.tenant_id = :tid AND t.connection_id = :cid AND t.active_flag = TRUE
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


def generate_description(tenant_id: str, col: dict) -> dict:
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

    now calls chat_llm.call_chat(tenant_id, ...)
    instead of building/sending its own urllib request -- identical
    prompt content, identical model tier (chat_llm's fallback resolves
    to the exact same gpt-4o-mini this always used when no
    chat_provider_config is set up), only the HTTP/parsing/pricing
    plumbing moved.

    now also includes the table's CONFIRMED glossary
    terms, business rules, and metrics as context -- a real gap found
    directly by the user: this was the LEAST informed of the four
    suggestion/description scripts despite being about the most-reviewed
    thing (a column), never reading business_glossary/business_rule_
    metadata/metric_metadata at all before this. Logged via the new
    ai_prompt_log audit trail (log_context) -- purpose=
    'description_generation', context_manifest records exactly which
    sample values/glossary terms/rules/metrics were actually included,
    directly verifiable afterward.
    """
    glossary_terms = semantic.get_glossary_terms_for_table(tenant_id, col["table_id"])
    rules = business_rules.list_rules_for_table(col["table_id"])
    table_metrics = metrics.list_confirmed_metrics_for_table(tenant_id, col["table_id"])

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

    glossary_note = ""
    if glossary_terms:
        glossary_note = " Confirmed business terms for this table: " + "; ".join(
            f"{g['term']} ({g['definition']})" for g in glossary_terms
        ) + "."
    rules_note = ""
    if rules:
        rules_note = " Confirmed business rules for this table: " + "; ".join(r["rule_name"] for r in rules) + "."
    metrics_note = ""
    if table_metrics:
        metrics_note = " Confirmed metrics built on this table: " + "; ".join(m["metric_name"] for m in table_metrics) + "."

    # the consultant's understanding of the business, when it exists.
    import consultant
    business_note = consultant.business_context(tenant_id, col["table_id"], col["column_name"])
    business_note = f" {business_note}" if business_note else ""
    prompt = (
        f"Column '{col['column_name']}' in table '{col['table_name']}'.{business_name_note}{business_note} "
        f"Inferred type: {col.get('semantic_type') or 'unknown'}. "
        f"Data role: {col.get('data_role') or 'unknown'}.{tags_note}{minmax_note}{sample_note}{pii_note}"
        f"{glossary_note}{rules_note}{metrics_note} "
        "Write ONE short, plain-English business-user-facing sentence describing what this column represents. "
        "Do not invent facts not implied by the name/type/role above."
    )

    log_context = {
        "purpose": "description_generation", "table_id": col["table_id"], "column_name": col["column_name"],
        "context_manifest": {
            "business_name": bool(col.get("business_name")),
            "tags": tags_text or None,
            "min_max": list(col["min_max"]) if col.get("min_max") else None,
            "sample_values": col.get("sample_values"),
            "pii_category": col.get("pii_category"),
            "glossary_terms": [g["term"] for g in glossary_terms],
            "business_rules": [r["rule_name"] for r in rules],
            "confirmed_metrics": [m["metric_name"] for m in table_metrics],
            "business_context": bool(business_note),
        },
    }

    result = chat_llm.call_chat(
        tenant_id,
        "You write single-sentence, factual business descriptions of database columns from metadata alone.",
        prompt,
        max_tokens=60,
        temperature=0.3,
        log_context=log_context,
    )
    return {"text": result["text"], "tokens": result["tokens"], "cost": result["cost"], "model": result["model"]}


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


def log_run_to_audit(tenant_id: str, connection_id: str, model: str, n_written: int, failures: int, total_tokens: int, cost: float) -> None:
    """Same governance_audit_log reuse as run_embeddings.py -- one place
    to see every cloud-LLM run's real cost, not two different logs.
    `model` is now the ACTUAL model chat_llm.py's
    config resolved to (could differ from gpt-4o-mini if a tenant has
    configured a different chat_provider_config), not a fixed constant."""
    database.execute(
        "INSERT INTO governance_audit_log (tenant_id, action, actor, details) VALUES (:tid, 'llm_description_run', 'system:description_generation', :details)",
        {
            "tid": tenant_id,
            "details": (
                f"connection_id={connection_id} model={model} columns_written={n_written} "
                f"failures={failures} total_tokens={total_tokens} cost_usd={cost:.6f}"
            ),
        },
    )


def run(tenant_id: str, connection_id: str, limit: int = None, write: bool = False, skip_confirm: bool = False) -> tuple:
    """
    extracted from main() so it can be called once
    (explicit --connection-id) or in a loop (sweep mode, no
    --connection-id given) -- same shape suggest_metrics.py/suggest_
    glossary_terms.py/suggest_business_rules.py already had as run(),
    description_generation.py just never had one until now. Connection-
    active/llm_call_allowed checks stay in main() (checked once, whether
    single-connection or before the sweep starts iterating -- no reason
    to re-check llm_mode per connection in a sweep, tenant-level, not
    connection-level).

    Returns (written, failures, total_tokens, total_cost, cost_unknown, model_used).
    """
    columns = fetch_columns(tenant_id, connection_id)
    if limit:
        columns = columns[:limit]

    mode = "WRITE (will update ai_business_description for real)" if write else "DRY RUN (nothing written -- pass --write to persist)"
    print(f"{len(columns)} column(s) to process, connection={connection_id}, tenant={tenant_id}")
    print(f"Mode: {mode}\n")

    if write and not skip_confirm:
        confirm = input(f"About to overwrite ai_business_description for {len(columns)} column(s). Type 'yes' to continue: ")
        if confirm.strip().lower() != "yes":
            print("Aborted. Nothing written.")
            return 0, 0, 0, 0.0, False, None

    total_cost = 0.0
    cost_unknown = False
    total_tokens = 0
    failures = 0
    written = 0
    model_used = None

    for i, col in enumerate(columns, 1):
        try:
            col["sample_values"] = fetch_sample_context(tenant_id, col["table_id"], col["column_name"])
            col["min_max"] = fetch_min_max(col["table_id"], col["column_name"])
            result = generate_description(tenant_id, col)
        except Exception as exc:
            print(f"[{i}/{len(columns)}] {col['table_name']}.{col['column_name']}: FAILED ({exc})")
            failures += 1
            continue

        model_used = result["model"]
        if result["cost"] is None:
            cost_unknown = True  # unknown (provider, model) pricing -- not guessed as 0
        else:
            total_cost += result["cost"]
        total_tokens += result["tokens"]
        print(f"[{i}/{len(columns)}] {col['table_name']}.{col['column_name']}")
        print(f"  existing (rule-based): {col['existing_description'] or '(none)'}")
        print(f"  new (LLM)            : {result['text']}")

        if write:
            write_description(tenant_id, col["table_id"], col["column_name"], result["text"])
            written += 1
            print("  -> written to ai_business_description")
        print()

    print("=" * 60)
    print(f"Done. {len(columns) - failures}/{len(columns)} succeeded, {failures} failed.")
    if write:
        print(f"{written} column(s) written to ai_business_description.")
        print("Nothing in governed_context_table/_column changes yet -- re-run flow_controller.py to recompile (DECISIONS.md #83's source_hash fix means this will now correctly pick up the change).")
        if written > 0:
            log_run_to_audit(tenant_id, connection_id, model_used or "unknown", written, failures, total_tokens, total_cost)
            print("Logged to governance_audit_log (action='llm_description_run').")
    else:
        print("DRY RUN -- nothing was written. Re-run with --write to persist.")
    cost_note = " (some calls used a model with unknown pricing -- this total is a partial figure)" if cost_unknown else ""
    print(f"Total tokens: {total_tokens}   Total real cost: ${total_cost:.6f}{cost_note}   Model: {model_used or 'n/a'}")
    return written, failures, total_tokens, total_cost, cost_unknown, model_used


def main():
    parser = argparse.ArgumentParser(description="Compare rule-based vs real LLM column descriptions (metadata only, read-only).")
    parser.add_argument("--tenant-id", required=True)
    parser.add_argument("--connection-id", default=None, help="Omit to run for every active SOURCE connection under this tenant (DECISIONS.md #161).")
    parser.add_argument("--limit", type=int, default=None, help="Only process the first N columns per connection (for a quick partial test).")
    parser.add_argument("--write", action="store_true", help="Actually UPDATE semantic_column_metadata.ai_business_description. Default: dry run, prints only.")
    args = parser.parse_args()

    # no more --api-key/OPENAI_API_KEY handling here
    # chat_llm.call_chat() resolves the tenant's configured chat_
    # provider_config (or the same implicit OpenAI/gpt-4o-mini fallback
    # this script always used) internally, per call. A tenant with
    # nothing configured at all gets chat_llm's own clear RuntimeError
    # the first time a call is actually attempted, not a check here.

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

    if args.connection_id:
        # goes through governance.require_active_
        # connection() -- the shared choke point that replaces the
        # inline check added here.
        try:
            governance.require_active_connection(args.connection_id, args.tenant_id)
        except governance.ConnectionUnavailableError as exc:
            print(f"connection_id '{exc.connection_id}' {exc.reason} -- reactivate it first (Connections page, or the CLI).")
            sys.exit(1)
        run(args.tenant_id, args.connection_id, limit=args.limit, write=args.write)
        return

    # no --connection-id given -- sweep every active
    # SOURCE connection for this tenant. One confirmation up front for
    # --write, covering the whole sweep, not one prompt per connection.
    connections = governance.list_active_source_connections(args.tenant_id)
    if not connections:
        print(f"Tenant '{args.tenant_id}' has no active SOURCE connections.")
        return
    print(f"No --connection-id given -- running for all {len(connections)} active SOURCE connection(s): "
          f"{', '.join(c['connection_name'] for c in connections)}")
    if args.write:
        confirm = input(f"About to overwrite ai_business_description across {len(connections)} connection(s). Type 'yes' to continue: ")
        if confirm.strip().lower() != "yes":
            print("Aborted. Nothing written.")
            return

    grand_written = grand_failures = grand_tokens = 0
    grand_cost = 0.0
    for c in connections:
        print(f"\n{'#' * 60}\n# Connection: {c['connection_name']} ({c['connection_id']})\n{'#' * 60}")
        written, failures, tokens, cost, _cost_unknown, _model = run(
            args.tenant_id, c["connection_id"], limit=args.limit, write=args.write, skip_confirm=True,
        )
        grand_written += written; grand_failures += failures; grand_tokens += tokens; grand_cost += cost

    print(f"\n=== Swept {len(connections)} connection(s): {grand_written} written, {grand_failures} failed, "
          f"{grand_tokens} tokens, ${grand_cost:.6f} total ===")


if __name__ == "__main__":
    main()
