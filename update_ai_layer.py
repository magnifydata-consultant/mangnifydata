"""
update_ai_layer.py -- single, unified entry point replacing three
separate manual steps (description_generation.py --write,
flow_controller.py, run_embeddings.py) with one script, correct order
enforced, and REAL skip logic at every stage so a re-run never re-spends
on work already done.

    docker compose exec app python update_ai_layer.py

Phase 1's own _call_chat() (tags/table descriptions
metric descriptions/metric tags) now calls chat_llm.call_chat(tenant_id,
...) instead of its own duplicated urllib request -- same consolidation
already did for description_generation.py/suggest_metrics.py
suggest_glossary_terms.py/suggest_business_rules.py, named in chat_llm.py's
own docstring as the same deferred follow-up. Real fix alongside the
consolidation, not just cleanup: this script's own call into desc.
generate_description() (line ~403) was passing a raw api_key where
had already changed that function to expect tenant_id -- a real
regression introduced and never caught, since nothing exercises
update_ai_layer.py's Phase 1 in a test. Fixed here, verified live.
Phase 3 (embeddings) is UNCHANGED -- chat_llm.py is chat-completions
only, embeddings are a genuinely different API surface with their own
existing, correct machinery in run_embeddings.py.

Three phases, in order, each with its own skip logic -- nothing here
duplicates the underlying logic, it calls straight into the same
functions the three original scripts already used:

1. DESCRIPTIONS -- generates an LLM description ONLY for columns that
   don't already have one (ai_description_source != 'llm'). This closes
   a real gap in the original description_generation.py: re-running
   IT would call the LLM again for every column regardless of whether
   it already had a real LLM description -- pure wasted spend. Fixed
   here by filtering at the query level, not just documenting the risk.

2. RECOMPILE -- calls governed_context.compile_table_context() directly
   per table (no subprocess, no flow_controller.py's full discovery/
   ingestion/profiling/DQ pass -- this only needs the compile step,
   which already has its own source_hash skip logic).

3. EMBEDDINGS -- reuses run_embeddings.py's existing fetch_pending/
   embed_batch/write_embeddings functions directly (imported, not
   copied), already skip-aware via source_hash/provider/model/
   dimensions comparison.

Gated by tenant_metadata.llm_mode, same as both original
scripts -- Phase 1 (the only phase that calls a cloud LLM for text
generation) is skipped entirely if llm_mode=DISABLED. Phase 3 (embeddings)
has its own separate llm_mode check inside run_embeddings.get_active_provider_config's
caller path already.

--skip-descriptions runs only Phase 2+3 (e.g. if you only changed
something else upstream and want context/embeddings to catch up,
without touching the LLM at all).
"""
import argparse
import json
import sys
import time
from typing import Optional

import chat_llm
import credential_security
import database
import governance
import governed_context
import run_embeddings
import description_generation as desc


def _parse_tag_list(raw_text: str) -> list:
    """LLMs sometimes wrap JSON in a ```json fence despite instructions
    not to -- strip that defensively rather than fail the whole call."""
    cleaned = raw_text.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.strip("`")
        if cleaned.startswith("json"):
            cleaned = cleaned[4:].strip()
    try:
        tags = json.loads(cleaned)
        if isinstance(tags, list):
            return [str(t).strip() for t in tags if str(t).strip()][:5]
    except (json.JSONDecodeError, ValueError):
        pass
    return [t.strip() for t in cleaned.replace("[", "").replace("]", "").replace('"', "").split(",") if t.strip()][:5]


def fetch_columns_needing_tags(tenant_id: str, connection_id: str):
    return database.fetch_all(
        """
        SELECT t.table_name, s.table_id, s.column_name, s.business_name, s.semantic_type, s.data_role, s.pii_category
        FROM semantic_column_metadata s JOIN table_metadata t ON t.table_id = s.table_id
        WHERE s.tenant_id = :tid AND t.connection_id = :cid AND s.ai_tags_source != 'llm'
        ORDER BY t.table_name, s.column_name
        """,
        {"tid": tenant_id, "cid": connection_id},
    )


def generate_column_tags(tenant_id: str, col: dict) -> dict:
    """METADATA ONLY -- same constraint as desc.generate_description()."""
    prompt = (
        f"Column '{col['column_name']}' in table '{col['table_name']}'. Type: {col.get('semantic_type') or 'unknown'}. "
        f"Role: {col.get('data_role') or 'unknown'}."
        f"{' PII category: ' + col['pii_category'] + '.' if col.get('pii_category') else ''} "
        "Respond with ONLY a JSON array of 2-5 short, lowercase, hyphenated business tags for this column -- "
        "nothing else, no markdown, no explanation."
    )
    return chat_llm.call_chat(tenant_id, "You output ONLY a JSON array of short tags, nothing else.", prompt, max_tokens=80, temperature=0.3)


def write_column_tags(tenant_id: str, table_id: str, column_name: str, tags: list) -> None:
    database.execute(
        "UPDATE semantic_column_metadata SET ai_tags = :tags, ai_tags_source = 'llm', updated_at = now() "
        "WHERE tenant_id = :tid AND table_id = :table_id AND column_name = :col",
        {"tags": json.dumps(tags), "tid": tenant_id, "table_id": table_id, "col": column_name},
    )


def fetch_tables_needing_description(tenant_id: str, connection_id: str):
    return database.fetch_all(
        """
        SELECT t.table_id, t.table_name, st.business_name, st.business_domain,
               COUNT(c.column_name) AS column_count,
               COUNT(*) FILTER (WHERE s.pii_category IS NOT NULL OR s.sensitivity_class = 'PII') AS pii_count
        FROM table_metadata t
        JOIN semantic_table_metadata st ON st.table_id = t.table_id
        LEFT JOIN column_metadata c ON c.table_id = t.table_id
        LEFT JOIN semantic_column_metadata s ON s.table_id = c.table_id AND s.column_name = c.column_name
        WHERE t.tenant_id = :tid AND t.connection_id = :cid AND st.ai_description_source != 'llm'
        GROUP BY t.table_id, t.table_name, st.business_name, st.business_domain
        ORDER BY t.table_name
        """,
        {"tid": tenant_id, "cid": connection_id},
    )


def fetch_table_sample_context(tenant_id: str, table_id: str) -> Optional[str]:
    """
    table-level counterpart to
    desc.fetch_sample_context() -- deliberately REUSES that function per
    column rather than reimplementing the two-gate check, so a column's
    description_generation approval means the same thing whether it's
    being described on its own or rolled up into its table's
    description. Only columns that individually pass BOTH gates
    contribute -- a table with some approved and some unapproved
    columns still gets a partial, honest picture, never all-or-nothing.
    Returns None (not "") when nothing qualifies, matching
    fetch_sample_context()'s own None-vs-empty convention.
    """
    columns = database.fetch_all(
        "SELECT column_name FROM column_metadata WHERE table_id = :id ORDER BY ordinal_position", {"id": table_id}
    )
    bits = []
    for c in columns:
        values = desc.fetch_sample_context(tenant_id, table_id, c["column_name"])
        if values:
            bits.append(f"{c['column_name']}: {'/'.join(str(v) for v in values)}")
    return "; ".join(bits) if bits else None


def generate_table_description(tenant_id: str, table: dict) -> dict:
    """
    originally locked this METADATA ONLY.
    `table.get("sample_context")` -- populated by the caller via
    fetch_table_sample_context(), already gated per column -- is
    genuinely optional; a call site that doesn't set it behaves exactly
    as before. No PII-specific output restriction needed here the way
    generate_description() (column-level) has one -- only APPROVED,
    non-excluded columns ever contribute to sample_context in the first
    place (the per-column gate already filters what reaches this
    function), so there's nothing further to withhold at the output
    stage that wasn't already withheld at the input stage.
    """
    domain_note = f" Business domain: {table['business_domain']}." if table.get("business_domain") else ""
    sample_note = f" Some columns' observed values: {table['sample_context']}." if table.get("sample_context") else ""
    # the consultant's understanding of the business, when it exists.
    import consultant
    business_note = consultant.business_context(tenant_id, table["table_id"]) if table.get("table_id") else ""
    business_note = f" {business_note}" if business_note else ""
    prompt = (
        f"Table '{table['table_name']}' has {table['column_count']} column(s), "
        f"{table['pii_count']} of which are classified as PII.{domain_note}{sample_note}{business_note} "
        "Write ONE short, plain-English business-user-facing sentence describing what this table likely represents. "
        "Do not invent specific facts beyond what's implied by the name/column count/PII count above."
    )
    return chat_llm.call_chat(tenant_id, "You write single-sentence, factual business descriptions of database tables from metadata alone.", prompt, max_tokens=60, temperature=0.3)


def write_table_description(tenant_id: str, table_id: str, text: str) -> None:
    database.execute(
        "UPDATE semantic_table_metadata SET ai_business_description = :desc, ai_description_source = 'llm', updated_at = now() "
        "WHERE tenant_id = :tid AND table_id = :table_id",
        {"desc": text, "tid": tenant_id, "table_id": table_id},
    )


def fetch_tables_needing_tags(tenant_id: str, connection_id: str):
    return database.fetch_all(
        """
        SELECT t.table_id, t.table_name, st.business_name, st.business_domain,
               COUNT(c.column_name) AS column_count,
               COUNT(*) FILTER (WHERE s.pii_category IS NOT NULL OR s.sensitivity_class = 'PII') AS pii_count
        FROM table_metadata t
        JOIN semantic_table_metadata st ON st.table_id = t.table_id
        LEFT JOIN column_metadata c ON c.table_id = t.table_id
        LEFT JOIN semantic_column_metadata s ON s.table_id = c.table_id AND s.column_name = c.column_name
        WHERE t.tenant_id = :tid AND t.connection_id = :cid AND st.ai_tags_source != 'llm'
        GROUP BY t.table_id, t.table_name, st.business_name, st.business_domain
        ORDER BY t.table_name
        """,
        {"tid": tenant_id, "cid": connection_id},
    )


def generate_table_tags(tenant_id: str, table: dict) -> dict:
    domain_note = f" Business domain: {table['business_domain']}." if table.get("business_domain") else ""
    prompt = (
        f"Table '{table['table_name']}' has {table['column_count']} column(s), "
        f"{table['pii_count']} of which are classified as PII.{domain_note} "
        "Respond with ONLY a JSON array of 2-5 short, lowercase, hyphenated business tags for this table -- "
        "nothing else, no markdown, no explanation."
    )
    return chat_llm.call_chat(tenant_id, "You output ONLY a JSON array of short tags, nothing else.", prompt, max_tokens=80, temperature=0.3)


def write_table_tags(tenant_id: str, table_id: str, tags: list) -> None:
    database.execute(
        "UPDATE semantic_table_metadata SET ai_tags = :tags, ai_tags_source = 'llm', updated_at = now() "
        "WHERE tenant_id = :tid AND table_id = :table_id",
        {"tags": json.dumps(tags), "tid": tenant_id, "table_id": table_id},
    )


def fetch_metrics_needing_description(tenant_id: str, connection_id: str):
    """metric analog of fetch_tables_needing_description().
    Scoped to the connection via base_table_id (metric_metadata has no
    direct connection_id/table_id of its own, same scoping metrics.py/
    run_embeddings.py already use). Only active metrics -- no point
    spending an LLM call describing a deactivated one."""
    return database.fetch_all(
        """
        SELECT m.metric_id, m.metric_name, m.business_domain, m.aggregation_method,
               m.unit_of_measure, m.business_definition, m.sql_expression, t.table_name AS base_table_name
        FROM metric_metadata m
        LEFT JOIN table_metadata t ON t.table_id = m.base_table_id
        WHERE m.tenant_id = :tid AND m.active_flag = TRUE AND m.ai_description_source != 'llm'
          AND m.base_table_id IN (SELECT table_id FROM table_metadata WHERE connection_id = :cid)
        ORDER BY m.metric_name
        """,
        {"tid": tenant_id, "cid": connection_id},
    )


def generate_metric_description(tenant_id: str, metric: dict) -> dict:
    """METADATA ONLY -- metric name, domain, aggregation method, unit,
    definition/sql_expression (already human-authored structure, not
    sample data), base table name. Same posture as
    generate_table_description(): never row counts, never sample data."""
    domain_note = f" Business domain: {metric['business_domain']}." if metric.get("business_domain") else ""
    agg_note = f" Aggregated via {metric['aggregation_method']}." if metric.get("aggregation_method") else ""
    unit_note = f" Measured in {metric['unit_of_measure']}." if metric.get("unit_of_measure") else ""
    definition_note = metric.get("business_definition") or metric.get("sql_expression") or "no formal definition given"
    prompt = (
        f"Metric '{metric['metric_name']}', based on table '{metric.get('base_table_name') or 'unspecified'}'."
        f"{domain_note}{agg_note}{unit_note} Definition: {definition_note}. "
        "Write ONE short, plain-English business-user-facing sentence describing what this metric means and why "
        "someone would look at it. Do not invent specific facts beyond what's implied above."
    )
    return chat_llm.call_chat(
        tenant_id, "You write single-sentence, factual business descriptions of business metrics from metadata alone.",
        prompt, max_tokens=60, temperature=0.3,
    )


def write_metric_description(tenant_id: str, metric_id: str, text: str) -> None:
    database.execute(
        "UPDATE metric_metadata SET ai_business_description = :desc, ai_description_source = 'llm', updated_at = now() "
        "WHERE tenant_id = :tid AND metric_id = :metric_id",
        {"desc": text, "tid": tenant_id, "metric_id": metric_id},
    )


def fetch_metrics_needing_tags(tenant_id: str, connection_id: str):
    return database.fetch_all(
        """
        SELECT m.metric_id, m.metric_name, m.business_domain, m.aggregation_method,
               m.unit_of_measure, m.business_definition, m.sql_expression, t.table_name AS base_table_name
        FROM metric_metadata m
        LEFT JOIN table_metadata t ON t.table_id = m.base_table_id
        WHERE m.tenant_id = :tid AND m.active_flag = TRUE AND m.ai_tags_source != 'llm'
          AND m.base_table_id IN (SELECT table_id FROM table_metadata WHERE connection_id = :cid)
        ORDER BY m.metric_name
        """,
        {"tid": tenant_id, "cid": connection_id},
    )


def generate_metric_tags(tenant_id: str, metric: dict) -> dict:
    domain_note = f" Business domain: {metric['business_domain']}." if metric.get("business_domain") else ""
    prompt = (
        f"Metric '{metric['metric_name']}', based on table '{metric.get('base_table_name') or 'unspecified'}'."
        f"{domain_note} "
        "Respond with ONLY a JSON array of 2-5 short, lowercase, hyphenated business tags for this metric -- "
        "nothing else, no markdown, no explanation."
    )
    return chat_llm.call_chat(tenant_id, "You output ONLY a JSON array of short tags, nothing else.", prompt, max_tokens=80, temperature=0.3)


def write_metric_tags(tenant_id: str, metric_id: str, tags: list) -> None:
    database.execute(
        "UPDATE metric_metadata SET ai_tags = :tags, ai_tags_source = 'llm', updated_at = now() "
        "WHERE tenant_id = :tid AND metric_id = :metric_id",
        {"tags": json.dumps(tags), "tid": tenant_id, "metric_id": metric_id},
    )


def fetch_columns_needing_description(tenant_id: str, connection_id: str):
    """Same shape as description_generation.py's fetch_columns(), plus
    the one filter that script was missing: skip anything already
    ai_description_source='llm'.

    `s.tags` added -- was never selected here at all,
    meaning a human-set tag could never reach generate_description()'s
    prompt even in principle, unlike business_name (fetched but
    separately confirmed unused until this same entry)."""
    return database.fetch_all(
        """
        SELECT t.table_name, s.table_id, s.column_name, s.business_name,
               s.semantic_type, s.data_role, s.pii_category, s.tags,
               COALESCE(s.business_description, s.ai_business_description) AS existing_description
        FROM semantic_column_metadata s
        JOIN table_metadata t ON t.table_id = s.table_id
        WHERE s.tenant_id = :tid AND t.connection_id = :cid
          AND s.ai_description_source != 'llm'
        ORDER BY t.table_name, s.column_name
        """,
        {"tid": tenant_id, "cid": connection_id},
    )


RETRY_PAUSE_SECONDS = 5


def _whole_table_failed(r: dict, w: dict) -> bool:
    """nothing at all came back for a table that asked for something, and the call reported a problem."""
    asked = bool(w["col_desc"] or w["col_tags"] or w["desc"] or w["tags"])
    got = bool(r["col_desc"] or r["col_tags"] or r["table_desc"] or r["table_tags"])
    return asked and not got and bool(r.get("errors"))


def phase1_descriptions(tenant_id: str, connection_id: str, dry_run: bool, skip_confirm: bool = False) -> tuple:
    """skip_confirm=True is for programmatic callers (e.g. the UI's
    /ai-layer/run route) where input() would hang forever waiting on a
    terminal that doesn't exist in a web request -- the UI's own submit
    button IS the confirmation in that case. CLI usage (main(), below)
    always leaves this False -- interactive confirmation unchanged.

    covers all FOUR ai_-content fields now, not just
    column descriptions -- column tags, table descriptions, and table
    tags each get their own independent skip-aware fetch/generate/write
    pass, using the same ai_description_source/ai_tags_source provenance
    fields refresh_ai_suggestions() also respects (semantic.py fix).

    metric description/tags added as a FIFTH and
    SIXTH pass, same skip-aware shape -- metric_metadata's own
    ai_description_source/ai_tags_source use 'human' instead of
    'heuristic' as the non-LLM default (metrics have no automatic
    heuristic generator; a person always typed the baseline), but the
    generation/write/skip mechanics are otherwise identical.

    `api_key` parameter REMOVED -- every generator
    this phase calls now resolves its own provider/credential via
    chat_llm.call_chat(tenant_id, ...) internally, same as four
    scripts. Real regression fixed here too: this function's call into
    desc.generate_description() was still passing a raw api_key where
    had already changed that function's first parameter to expect
    tenant_id -- introduced and never caught (nothing exercises
    this file's Phase 1), found by actually re-reading every caller of
    a function whose signature changed, same discipline own fix
    to run_embeddings.log_run_to_audit()'s call site already used.
    """
    print("\n=== Phase 1: AI content (descriptions + tags, table + column + metric level) ===")
    cols_needing_desc = fetch_columns_needing_description(tenant_id, connection_id)
    cols_needing_tags = fetch_columns_needing_tags(tenant_id, connection_id)
    tables_needing_desc = fetch_tables_needing_description(tenant_id, connection_id)
    tables_needing_tags = fetch_tables_needing_tags(tenant_id, connection_id)
    metrics_needing_desc = fetch_metrics_needing_description(tenant_id, connection_id)
    metrics_needing_tags = fetch_metrics_needing_tags(tenant_id, connection_id)
    total_items = (len(cols_needing_desc) + len(cols_needing_tags) + len(tables_needing_desc)
                   + len(tables_needing_tags) + len(metrics_needing_desc) + len(metrics_needing_tags))
    # tables and their columns are described per TABLE, one call each (wide tables in chunks)
    import table_describer
    by_table: dict = {}

    def _slot(tid: str, name: str) -> dict:
        return by_table.setdefault(tid, {"table_id": tid, "table_name": name, "col_desc": {}, "col_tags": {},
                                         "desc": None, "tags": None})
    for col in cols_needing_desc:
        _slot(col["table_id"], col["table_name"])["col_desc"][col["column_name"]] = col
    for col in cols_needing_tags:
        _slot(col["table_id"], col["table_name"])["col_tags"][col["column_name"]] = col
    for t in tables_needing_desc:
        _slot(t["table_id"], t["table_name"])["desc"] = t
    for t in tables_needing_tags:
        _slot(t["table_id"], t["table_name"])["tags"] = t
    batch_calls = sum(max(1, -(-len(set(w["col_desc"]) | set(w["col_tags"])) // table_describer.CHUNK_COLUMNS))
                      for w in by_table.values())
    total_calls = batch_calls + len(metrics_needing_desc) + len(metrics_needing_tags)

    print(f"  {len(cols_needing_desc)} column description(s), {len(cols_needing_tags)} column tag set(s), "
          f"{len(tables_needing_desc)} table description(s), {len(tables_needing_tags)} table tag set(s), "
          f"{len(metrics_needing_desc)} metric description(s), {len(metrics_needing_tags)} metric tag set(s) needed "
          f"-- about {total_calls} LLM call(s) (#244: one per table, not per item).")
    if total_items == 0:
        print("Nothing to do here -- everything already has LLM content. $0 spent.")
        return 0, 0.0
    if dry_run:
        print("--dry-run: not calling the API.")
        return total_items, 0.0

    if not skip_confirm and not sys.stdin.isatty():
        # nobody is there to answer. input() used to read an empty line from the pipeline and
        # print "Phase 1 skipped by user." -- so EVERY pipeline run (describe_schema, ai_layer_full) silently
        # generated NO descriptions and still reported success. Now that is an error, never a quiet skip.
        print(f"ERROR: about to make about {total_calls} LLM call(s), but nobody can confirm (not an interactive "
              f"terminal). Pass --yes to run unattended.")
        sys.exit(3)
    if not skip_confirm:
        confirm = input(f"About to make about {total_calls} LLM call(s) ({total_items} item(s); tables and their columns "
                        f"are described one table per call). Type 'yes' to continue, anything else to skip Phase 1: ")
        if confirm.strip().lower() != "yes":
            print("Phase 1 skipped by user.")
            return 0, 0.0

    total_cost, total_tokens, written, failures = 0.0, 0, 0, 0
    cost_unknown = False
    model_used = None

    def _add_cost(result: dict) -> None:
        nonlocal total_cost, total_tokens, cost_unknown, model_used
        model_used = result.get("model") or model_used
        if result["cost"] is None:
            cost_unknown = True  # unknown (provider, model) pricing -- not guessed as 0
        else:
            total_cost += result["cost"]
        total_tokens += result["tokens"]

    # ONE call per table (description + tags for the table and every column that needs
    # them). Whatever the batch did not answer falls back to the old single-item call, so nothing is left out.
    def _col_desc_single(col):
        col["sample_values"] = desc.fetch_sample_context(tenant_id, col["table_id"], col["column_name"])
        col["min_max"] = desc.fetch_min_max(col["table_id"], col["column_name"])
        result = desc.generate_description(tenant_id, col)
        desc.write_description(tenant_id, col["table_id"], col["column_name"], result["text"])
        return result

    def _col_tags_single(col):
        result = generate_column_tags(tenant_id, col)
        write_column_tags(tenant_id, col["table_id"], col["column_name"], _parse_tag_list(result["text"]))
        return result

    def _table_desc_single(t):
        t["sample_context"] = fetch_table_sample_context(tenant_id, t["table_id"])
        result = generate_table_description(tenant_id, t)
        write_table_description(tenant_id, t["table_id"], result["text"])
        return result

    def _table_tags_single(t):
        result = generate_table_tags(tenant_id, t)
        write_table_tags(tenant_id, t["table_id"], _parse_tag_list(result["text"]))
        return result

    batch_written = fallback_written = retries = 0
    ordered = sorted(by_table.values(), key=lambda w: w["table_name"])
    for i, w in enumerate(ordered, 1):
        table_row = w["desc"] or w["tags"] or {"table_id": w["table_id"], "table_name": w["table_name"]}
        def _attempt():
            try:
                return table_describer.describe_table(tenant_id, table_row, set(w["col_desc"]), set(w["col_tags"]),
                                                      bool(w["desc"]), bool(w["tags"]))
            except Exception as exc:  # noqa: BLE001 -- everything falls back per item below
                return {"col_desc": {}, "col_tags": {}, "table_desc": None, "table_tags": None, "tokens": 0, "cost": 0.0,
                        "cost_unknown": False, "model": None, "errors": [str(exc)],
                        "missing": {"col_desc": set(w["col_desc"]), "col_tags": set(w["col_tags"]),
                                    "table_desc": bool(w["desc"]), "table_tags": bool(w["tags"])}}

        r = _attempt()
        retried = False
        if _whole_table_failed(r, w):
            # (built in): a WHOLE-table failure (a timeout, an unreadable answer) is retried
            # ONCE before the per-item fallback -- that fallback costs ~2 calls per column. A partial answer is not
            # retried: its few gaps go straight to the single-item fallback, as before.
            print(f"  [{w['table_name']}] the per-table call failed ({'; '.join(r['errors'])[:160]}) -- retrying once")
            first = r
            time.sleep(RETRY_PAUSE_SECONDS)
            r = _attempt()
            retried = True
            r["tokens"] += first["tokens"]
            r["cost"] = (r["cost"] or 0.0) + (first["cost"] or 0.0)
            r["cost_unknown"] = r["cost_unknown"] or first["cost_unknown"]
            retries += 1
        total_tokens += r["tokens"]
        total_cost += r["cost"]
        cost_unknown = cost_unknown or r["cost_unknown"]
        model_used = r["model"] or model_used
        here = 0
        for name, text in r["col_desc"].items():
            desc.write_description(tenant_id, w["table_id"], name, text); here += 1
        for name, tags in r["col_tags"].items():
            write_column_tags(tenant_id, w["table_id"], name, tags); here += 1
        if r["table_desc"]:
            write_table_description(tenant_id, w["table_id"], r["table_desc"]); here += 1
        if r["table_tags"]:
            write_table_tags(tenant_id, w["table_id"], r["table_tags"]); here += 1
        written += here; batch_written += here
        fallbacks = ([(_col_desc_single, w["col_desc"][c], f"col-desc {c}") for c in sorted(r["missing"]["col_desc"])]
                     + [(_col_tags_single, w["col_tags"][c], f"col-tags {c}") for c in sorted(r["missing"]["col_tags"])]
                     + ([(_table_desc_single, w["desc"], "table-desc")] if r["missing"]["table_desc"] else [])
                     + ([(_table_tags_single, w["tags"], "table-tags")] if r["missing"]["table_tags"] else []))
        for fn, item, label in fallbacks:
            try:
                _add_cost(fn(item)); written += 1; fallback_written += 1
            except Exception as exc:
                print(f"  [{w['table_name']}] {label}: FAILED ({exc})")
                failures += 1
        note = f", {len(fallbacks)} by single-item fallback" if fallbacks else ""
        if retried:
            note = " (after one retry)" + note
        errs = f" (batch problem: {'; '.join(r['errors'])[:200]})" if r["errors"] else ""
        print(f"  [{i}/{len(ordered)}] {w['table_name']}: {here} written in one call{note}{errs}")
    if ordered:
        print(f"  tables + columns: {batch_written} written by per-table calls, {fallback_written} by fallback"
              + (f", {retries} table(s) retried once" if retries else ""))

    for i, m in enumerate(metrics_needing_desc, 1):
        try:
            result = generate_metric_description(tenant_id, m)
            write_metric_description(tenant_id, m["metric_id"], result["text"])
            _add_cost(result); written += 1
        except Exception as exc:
            print(f"  [metric-desc {i}/{len(metrics_needing_desc)}] {m['metric_name']}: FAILED ({exc})")
            failures += 1
        print(f"  metric descriptions: {i}/{len(metrics_needing_desc)}")

    for i, m in enumerate(metrics_needing_tags, 1):
        try:
            result = generate_metric_tags(tenant_id, m)
            write_metric_tags(tenant_id, m["metric_id"], _parse_tag_list(result["text"]))
            _add_cost(result); written += 1
        except Exception as exc:
            print(f"  [metric-tags {i}/{len(metrics_needing_tags)}] {m['metric_name']}: FAILED ({exc})")
            failures += 1
        print(f"  metric tags: {i}/{len(metrics_needing_tags)}")

    if written > 0:
        desc.log_run_to_audit(tenant_id, connection_id, model_used or "unknown", written, failures, total_tokens, total_cost)
    if written or failures:
        # the engagement journal records what this description run actually did, with numbers
        import engagement
        engagement.describe_event(
            tenant_id, connection_id, written=written, batch_written=batch_written, fallback_written=fallback_written,
            failures=failures, tables=len(by_table),
            columns=len({(w["table_id"], c) for w in by_table.values() for c in list(w["col_desc"]) + list(w["col_tags"])}),
            calls=len(ordered) + retries, tokens=total_tokens, cost=None if cost_unknown else total_cost, retries=retries)
    cost_note = " (some calls used a model with unknown pricing -- this total is a partial figure)" if cost_unknown else ""
    print(f"Phase 1 done: {written} written, {failures} failed, {total_tokens} tokens, ${total_cost:.6f}{cost_note}")
    return written, total_cost


def phase2_recompile(tenant_id: str, connection_id: str) -> int:
    print("\n=== Phase 2: Recompile governed context (free -- no LLM call, pure SQL/Python) ===")
    tables = database.fetch_all(
        "SELECT table_id FROM table_metadata WHERE tenant_id = :tid AND connection_id = :cid AND active_flag = TRUE",
        {"tid": tenant_id, "cid": connection_id},
    )
    compiled = 0
    metrics_compiled = 0
    for t in tables:
        result = governed_context.compile_table_context(t["table_id"])
        if result.get("compiled"):
            compiled += 1
        # this script duplicates asset_building.py's
        # sweep logic rather than calling into it (see module docstring),
        # so compile_metrics_for_table() hook -- wired into
        # asset_building.py's _maybe_compile_context() -- never fired
        # here. Real gap, found on the first actual live run of this
        # script after shipped (zero metric-related output where
        # there should have been some). Added here too, same call.
        metric_results = governed_context.compile_metrics_for_table(t["table_id"])
        metrics_compiled += sum(1 for r in metric_results if r.get("compiled"))
    print(f"Phase 2 done: {compiled}/{len(tables)} table(s) actually recompiled (rest unchanged, skipped via source_hash). "
          f"{metrics_compiled} metric(s) recompiled.")
    return compiled


def phase3_embeddings(tenant_id: str, connection_id: str, dry_run: bool) -> tuple:
    print("\n=== Phase 3: Embeddings (skips anything whose source_hash/provider/model/dimensions already match) ===")
    config = run_embeddings.get_active_provider_config(tenant_id)
    provider, model, dimensions = config["provider"], config["model"], config["dimensions"]
    api_key = credential_security.decrypt_credential(config["credential"])
    print(f"Provider config: {provider}/{model}, dimensions={dimensions}")

    n_tables, tok_tables = run_embeddings.run_for_table(
        "governed_context_table", "governed_context_table", "context_id",
        tenant_id, connection_id, provider, model, dimensions, api_key, dry_run,
    )
    n_cols, tok_cols = run_embeddings.run_for_table(
        "governed_context_column", "governed_context_column", "context_column_id",
        tenant_id, connection_id, provider, model, dimensions, api_key, dry_run,
    )
    # same real gap as Phase 2 above -- this script
    # duplicates run_embeddings.py's own main() rather than calling it,
    # so third (metric_metadata) source was missing here even
    # though run_embeddings.main() itself already had it. Added directly.
    n_metrics, tok_metrics = run_embeddings.run_for_table(
        "governed_context_metric (metric_metadata)", "metric_metadata", "metric_id",
        tenant_id, connection_id, provider, model, dimensions, api_key, dry_run,
    )
    # same duplication risk already found once
    # intelligence_fact (the real prerequisite for Layer 3's fact_bypass)
    # added here directly too, not assumed covered because run_
    # embeddings.py has it.
    n_facts, tok_facts = run_embeddings.run_for_table(
        "intelligence_fact", "intelligence_fact", "fact_id",
        tenant_id, connection_id, provider, model, dimensions, api_key, dry_run,
    )
    total_tokens = tok_tables + tok_cols + tok_metrics + tok_facts
    cost = (total_tokens / 1_000_000) * run_embeddings.PRICE_PER_1M.get(model, 0)
    if not dry_run and total_tokens > 0:
        # log_run_to_audit()'s signature gained
        # n_facts -- this call site updated together with it, same
        # discipline own fix to this exact call site already used
        # (re-read every caller of a changed signature, not just the
        # one that obviously needed editing).
        run_embeddings.log_run_to_audit(tenant_id, connection_id, provider, model, n_tables, n_cols, n_metrics, n_facts, total_tokens, cost)
    print(f"Phase 3 done: {n_tables} table(s), {n_cols} column(s), {n_metrics} metric(s), {n_facts} fact(s) embedded, {total_tokens} tokens, ${cost:.6f}")
    return total_tokens, cost


def get_decrypted_api_key(tenant_id: str) -> str:
    """Resolves the tenant's active embedding_provider_config and decrypts
    its stored credential -- used by Phase 3 (embeddings), which is
    chat_llm.py's-scope-only NOT covered (embeddings are a different API
    surface).: Phase 1 (descriptions/tags) no longer
    uses this -- it resolves its own provider via chat_llm.call_chat()
    internally now. Left in place for any external caller (e.g. the
    UI's /ai-layer/run route) that still wants a raw decrypted key for
    something outside chat_llm.py's scope."""
    config = run_embeddings.get_active_provider_config(tenant_id)
    return credential_security.decrypt_credential(config["credential"])


def run_for_connection(tenant_id: str, connection_id: str, dry_run: bool, skip_descriptions: bool,
                       compile_only: bool = False, yes: bool = False) -> None:
    """extracted from main() so it can run once
    (explicit --connection-id) or in a sweep loop (none given) -- same
    restructure as description_generation.py's new run(). Assumes the
    connection-active and llm_call_allowed checks already happened in
    main(), once, before this is called (per-connection or per-sweep,
    not re-checked here).

    compile_only runs Phase 2 alone -- no LLM, no
    embeddings, no cost. Used by the pipeline's `compile_governed_context`
    step right after Round 1, so every fact job finds governed_context_
    table/_column populated (their ai_eligible gate) on a fresh or wiped
    tenant. Embeddings follow later in ai_layer_full/re_embed as before."""
    if compile_only:
        if dry_run:
            print("\n=== Phase 2 only: SKIPPED (--dry-run) ===")
        else:
            phase2_recompile(tenant_id, connection_id)
        return
    if not skip_descriptions:
        phase1_descriptions(tenant_id, connection_id, dry_run, skip_confirm=yes)
    else:
        print("\n=== Phase 1: SKIPPED (--skip-descriptions) ===")

    if not dry_run:
        phase2_recompile(tenant_id, connection_id)
    else:
        print("\n=== Phase 2: SKIPPED (--dry-run -- compile has no dry-run mode of its own) ===")

    phase3_embeddings(tenant_id, connection_id, dry_run)


def main():
    parser = argparse.ArgumentParser(description="Unified: descriptions -> recompile -> embeddings, all skip-aware.")
    parser.add_argument("--tenant-id", required=True)
    parser.add_argument("--connection-id", default=None, help="Omit to run for every active SOURCE connection under this tenant (DECISIONS.md #161).")
    parser.add_argument("--dry-run", action="store_true", help="Show what each phase would do; call/write nothing.")
    parser.add_argument("--skip-descriptions", action="store_true", help="Run only Phase 2+3 -- no LLM description calls at all.")
    parser.add_argument("--yes", action="store_true",
                        help="Do not ask before the Phase 1 model calls -- for unattended runs (DECISIONS.md #267).")
    parser.add_argument("--compile-only", action="store_true",
                        help="Run only Phase 2 (recompile governed context): no LLM, no embeddings (DECISIONS.md #231).")
    args = parser.parse_args()
    if args.compile_only:
        args.skip_descriptions = True  # Phase 1 never runs, so the llm_mode gate below doesn't apply

    # no more OPENAI_API_KEY/os.environ handling here
    # Phase 1 resolves its own provider via chat_llm.call_chat() per call.

    if not args.skip_descriptions:
        if not governance.llm_call_allowed(args.tenant_id, requires_samples=False):
            print(f"Tenant '{args.tenant_id}' has llm_mode=DISABLED (or unset). See DECISIONS.md #85/#87. "
                  f"Pass --skip-descriptions to run Phase 2+3 only, or enable llm_mode first.")
            sys.exit(1)

    if args.connection_id:
        # goes through governance.require_active_
        # connection() -- the shared choke point that replaces the
        # inline check originally added here.
        try:
            governance.require_active_connection(args.connection_id, args.tenant_id)
        except governance.ConnectionUnavailableError as exc:
            print(f"connection_id '{exc.connection_id}' {exc.reason} -- reactivate it first (Connections page, or the CLI).")
            sys.exit(1)
        run_for_connection(args.tenant_id, args.connection_id, args.dry_run, args.skip_descriptions, args.compile_only,
                           yes=args.yes)
        print("\n" + "=" * 60)
        print("DRY RUN complete -- nothing was called or written." if args.dry_run else "All phases complete.")
        return

    # no --connection-id given -- sweep every active
    # SOURCE connection for this tenant.
    connections = governance.list_active_source_connections(args.tenant_id)
    if not connections:
        print(f"Tenant '{args.tenant_id}' has no active SOURCE connections.")
        return
    print(f"No --connection-id given -- running for all {len(connections)} active SOURCE connection(s): "
          f"{', '.join(c['connection_name'] for c in connections)}")
    for c in connections:
        print(f"\n{'#' * 60}\n# Connection: {c['connection_name']} ({c['connection_id']})\n{'#' * 60}")
        run_for_connection(args.tenant_id, c["connection_id"], args.dry_run, args.skip_descriptions, args.compile_only,
                           yes=args.yes)

    print("\n" + "=" * 60)
    print(f"Swept {len(connections)} connection(s). " +
          ("DRY RUN complete -- nothing was called or written." if args.dry_run else "All phases complete for all connections."))


if __name__ == "__main__":
    main()
