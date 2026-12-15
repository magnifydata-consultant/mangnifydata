"""
suggest_metrics.py. Proposes candidate metrics for
tables that have measure-role columns but no metric defined yet.
Metadata-only input (column names, types, business descriptions,
semantic data_role/aggregation_method already captured in
semantic_column_metadata) -- NEVER row counts, NEVER sample data, same
posture as every other LLM generator in this codebase.

Deliberately a SEPARATE script from update_ai_layer.py, not folded into
its Phase 1 -- update_ai_layer.py's whole point is refreshing AI content
for things that already exist; this one CREATES new metric_metadata
rows, a materially different and more consequential kind of write that
a person should invoke deliberately, not get as a surprise side effect
of "just refreshing descriptions."

Governance: same llm_call_allowed(tenant_id, requires_samples=False)
gate as every other cloud-LLM call in this codebase (applies
uniformly, not re-decided per feature). Suggestions are written with
is_reviewed=False, ai_eligible=False -- whole point:
an LLM-guessed metric definition must never be usable for Layer 3's
metric bypass (a HIGH-confidence, "skip everything else" match) until a
human confirms it via the /metrics page or metrics.py confirm_metric().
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
import metrics
import semantic
import description_generation as desc  # fetch_min_max()/format_tags_simple() only -- both ungated, NOT fetch_sample_context() -- "metrics never use samples" design is unchanged, min/max is aggregate stats, not a sample value


def fetch_tables_needing_metric_suggestions(tenant_id: str, connection_id: str) -> List[Dict[str, Any]]:
    """Tables with at least one measure-role column AND zero existing
    metrics (suggested, confirmed, or human-created) -- skip-aware, same
    shape as every other Phase 1 fetch_*_needing_*() function. Once a
    table has ANY metric, this script won't pile more suggestions onto
    it; further metrics for that table are a human/confirm_metric()
    decision from here on."""
    return database.fetch_all(
        """
        SELECT t.table_id, t.table_name,
               json_agg(json_build_object(
                   'column_name', s.column_name, 'business_name', s.business_name, 'tags', s.tags,
                   'business_description', COALESCE(s.business_description, s.ai_business_description),
                   'aggregation_method', s.aggregation_method, 'unit_of_measure', s.unit_of_measure
               )) AS measure_columns
        FROM table_metadata t
        JOIN semantic_column_metadata s ON s.table_id = t.table_id AND s.data_role = 'measure'
        WHERE t.tenant_id = :tid AND t.connection_id = :cid AND t.active_flag = TRUE
          -- DECISIONS.md #231: a metric that is inactive AND has no expression
          -- (pre-#231 suggestions, rejected as uncomputable) no longer blocks
          -- the table; any active metric, or any metric WITH an expression
          -- (including a human-rejected one), still does.
          AND NOT EXISTS (SELECT 1 FROM metric_metadata m WHERE m.base_table_id = t.table_id
                            AND (m.active_flag = TRUE OR COALESCE(m.sql_expression, '') <> ''))
        GROUP BY t.table_id, t.table_name
        ORDER BY t.table_name
        """,
        {"tid": tenant_id, "cid": connection_id},
    )


_SYSTEM_PROMPT = (
    "You propose candidate business metrics for a database table, from its measure-role "
    "columns alone. Respond with ONLY a JSON array (0 to 3 items), no prose, no markdown fence: "
    '[{"metric_name": "...", "business_description": "one sentence", '
    '"business_definition": "how it is computed, in words", "aggregation_method": "sum|avg|count|min|max", '
    '"measure_column": "<exactly one of the column names listed>", '
    '"unit_of_measure": "..."}]. Each metric is ONE aggregation over ONE listed column; the SQL is built '
    "from measure_column + aggregation_method in code, so both must be given. Propose 0 items if nothing here "
    "genuinely warrants a named business metric. Do not invent facts beyond the column metadata given."
)


def generate_metric_suggestions(tenant_id: str, table: Dict[str, Any]) -> Dict[str, Any]:
    """tags/min_max added to the prompt -- a softer
    benefit here than for business rules (an aggregation method doesn't
    need to know individual/range values the way a threshold condition
    does), stated honestly rather than oversold, but still real: a
    column's real range can help confirm a measure genuinely looks like
    a currency/price/count rather than e.g. a percentage or an id-like
    numeric, which affects whether SUM/AVG/COUNT is the sensible
    suggestion.

    now calls chat_llm.call_chat(tenant_id, ...)
    directly instead of this file's own _call_chat() -- removed, same
    consolidation as description_generation.py/suggest_glossary_terms.py/
    suggest_business_rules.py in the same pass.

    now also includes the table's CONFIRMED glossary
    terms and business rules as context -- a real gap found directly by
    the user: this function previously never read business_glossary/
    business_rule_metadata at all, despite metrics conceptually being
    downstream of confirmed business meaning (a "Revenue" metric should
    know a confirmed "Revenue" glossary term/rule already exists, not
    rediscover the concept from column names alone). Logged via the new
    ai_prompt_log audit trail (log_context) -- purpose='suggest_metrics',
    context_manifest records exactly which glossary terms/rules were
    actually included, directly verifiable afterward, not just inferable
    from reading this function."""
    glossary_terms = semantic.get_glossary_terms_for_table(tenant_id, table["table_id"])
    rules = business_rules.list_rules_for_table(table["table_id"])

    cols_desc = "; ".join(
        f"{c['column_name']}"
        + (f" ({c['business_name']})" if c.get("business_name") else "")
        + (f": {c['business_description']}" if c.get("business_description") else "")
        + (f" [tags: {desc.format_tags_simple(c.get('tags'))}]" if desc.format_tags_simple(c.get("tags")) else "")
        + (f" [range: {c['min_max'][0]} to {c['min_max'][1]}]" if c.get("min_max") else "")
        + (f" [suggested aggregation: {c['aggregation_method']}]" if c.get("aggregation_method") else "")
        + (f" [unit: {c['unit_of_measure']}]" if c.get("unit_of_measure") else "")
        for c in table["measure_columns"]
    )
    glossary_note = ""
    if glossary_terms:
        glossary_note = " Confirmed business terms for this table: " + "; ".join(
            f"{g['term']} ({g['definition']})" for g in glossary_terms
        ) + "."
    rules_note = ""
    if rules:
        rules_note = " Confirmed business rules for this table: " + "; ".join(
            f"{r['rule_name']} (for '{r['glossary_term']}')" for r in rules
        ) + "."
    prompt = f"Table '{table['table_name']}'. Measure-role columns: {cols_desc}.{glossary_note}{rules_note}"

    log_context = {
        "purpose": "suggest_metrics", "table_id": table["table_id"],
        "context_manifest": {
            "columns": [c["column_name"] for c in table["measure_columns"]],
            "tags_included_for": [c["column_name"] for c in table["measure_columns"] if desc.format_tags_simple(c.get("tags"))],
            "min_max_included_for": [c["column_name"] for c in table["measure_columns"] if c.get("min_max")],
            "glossary_terms": [g["term"] for g in glossary_terms],
            "business_rules": [r["rule_name"] for r in rules],
        },
    }
    return chat_llm.call_chat(tenant_id, _SYSTEM_PROMPT, prompt, max_tokens=300, temperature=0.2, log_context=log_context)


AGGREGATIONS = ("sum", "avg", "count", "min", "max")


def build_suggested_expression(suggestion: Dict[str, Any], table: Dict[str, Any], dialect: str) -> str:
    """turn a suggestion into a checked sql_expression.

    Before the model was never asked for one, so every suggested metric
    was saved with sql_expression NULL -- uncomputable, and rejected by the
    LLM reviewer as "expression is missing" (68 of 68 on real data).
    The model now names ONE of the table's measure columns and ONE
    aggregation; the expression is COMPOSED here (never model-written SQL,
    principle #4) and run through facts_layer.build_metric_sql() -- the same
    parser/structural check/validator that executes metrics and that
    bind_reference_metrics.py uses before binding. Raises ValueError with a
    plain reason when the suggestion can't become a valid expression."""
    import facts_layer
    agg = (suggestion.get("aggregation_method") or "").strip().lower()
    if agg not in AGGREGATIONS:
        raise ValueError(f"aggregation_method {suggestion.get('aggregation_method')!r} is not one of {', '.join(AGGREGATIONS)}")
    wanted = (suggestion.get("measure_column") or "").strip()
    if not wanted:
        raise ValueError("no measure_column given")
    # principle: an LLM-named column is checked against discovered
    # metadata -- and must be one of THIS table's measure columns, the only
    # ones the model was shown.
    by_lower = {c["column_name"].lower(): c["column_name"] for c in table["measure_columns"]}
    column = by_lower.get(wanted.lower())
    if column is None:
        raise ValueError(f"measure_column {wanted!r} is not one of this table's measure columns ({', '.join(sorted(by_lower.values()))})")
    ident = column if column.isidentifier() and column == column.lower() else '"' + column.replace('"', '""') + '"'
    expression = f"{agg.upper()}({ident})"
    try:
        _sql, referenced = facts_layer.build_metric_sql(expression, table["table_name"], dialect)
    except Exception as exc:  # MetricExpressionError or the validator's own error
        raise ValueError(f"expression {expression} failed the metric check: {exc}") from exc
    if {r.lower() for r in referenced} != {column.lower()}:
        raise ValueError(f"expression {expression} did not resolve to exactly column {column!r}")
    return expression


def _revive_uncomputable_metric(tenant_id: str, table: Dict[str, Any], name: str, suggestion: Dict[str, Any],
                                expression: str) -> str | None:
    """earlier suggestions were saved with no expression
    and rejected for exactly that reason. Their names are still taken,
    so a corrected re-suggestion would be skipped as a name collision. If an
    INACTIVE metric with NO expression exists for THIS table under the same
    name (or its table-disambiguated name), give it the checked expression
    and put it back to pending review instead. The row is kept, never
    deleted (principle #9), and nothing with an expression -- including a
    human rejection of a real formula -- is ever touched. Returns the name
    re-proposed, or None."""
    for candidate in (name, f"{name} ({table['table_name']})"):
        n = database.execute(
            """
            UPDATE metric_metadata
               SET sql_expression = :expr, aggregation_method = :agg,
                   business_description = COALESCE(:descr, business_description),
                   business_definition = COALESCE(:defn, business_definition),
                   unit_of_measure = COALESCE(:unit, unit_of_measure),
                   metric_source = 'llm', is_reviewed = FALSE, ai_eligible = FALSE, active_flag = TRUE,
                   reviewed_by = NULL, reviewed_at = NULL, updated_at = now()
             WHERE tenant_id = :tid AND base_table_id = :table AND metric_name = :name
               AND active_flag = FALSE AND COALESCE(sql_expression, '') = ''
            """,
            {"expr": expression, "agg": (suggestion.get("aggregation_method") or "").lower(),
             "descr": suggestion.get("business_description"), "defn": suggestion.get("business_definition"),
             "unit": suggestion.get("unit_of_measure"), "tid": tenant_id, "table": table["table_id"], "name": candidate})
        if n:
            return candidate
    return None


def _parse_suggestions(raw_text: str) -> List[Dict[str, Any]]:
    """Defensive JSON parse, same posture as every other parser in this
    codebase (_parse_tag_list(), layer3_retrieval._parse_slot_response()).
    Returns [] on any parse failure -- a bad response should skip this
    table silently, never crash the whole run."""
    cleaned = raw_text.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.strip("`")
        if cleaned.startswith("json"):
            cleaned = cleaned[4:].strip()
    try:
        parsed = json.loads(cleaned)
        if not isinstance(parsed, list):
            return []
        out = []
        for item in parsed:
            if isinstance(item, dict) and item.get("metric_name"):
                out.append(item)
        return out[:3]  # hard cap, matches the prompt's own "0 to 3 items"
    except (json.JSONDecodeError, TypeError, ValueError):
        return []


def run(tenant_id: str, connection_id: str, dry_run: bool = False, skip_confirm: bool = False) -> tuple:
    print("\n=== Metric suggestions (LLM, metadata-only, DECISIONS.md #106) ===")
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

    tables = fetch_tables_needing_metric_suggestions(tenant_id, connection_id)
    conn = database.fetch_one("SELECT type FROM connection_metadata WHERE connection_id = :c", {"c": connection_id})
    dialect = ((conn or {}).get("type") or "").lower()
    print(f"  {len(tables)} table(s) with measure columns and no existing metric.")
    if not tables:
        print("Nothing to do here. $0 spent.")
        return 0, 0.0
    if dry_run:
        print("--dry-run: not calling the API.")
        return 0, 0.0

    if not skip_confirm:
        confirm = input(f"About to make {len(tables)} LLM call(s) total. Type 'yes' to continue, anything else to skip: ")
        if confirm.strip().lower() != "yes":
            print("Skipped by user.")
            return 0, 0.0

    # no more manual config/api_key resolution here
    # chat_llm.call_chat() resolves the tenant's configured provider
    # internally, per call.

    total_cost, total_tokens, created, skipped, failures = 0.0, 0, 0, 0, 0
    no_expression = 0  # suggestions that couldn't become a checked expression
    cost_unknown = False
    for i, t in enumerate(tables, 1):
        try:
            # min_max attached here, not in the fetch
            # query -- json_agg can't reach into profiling_results in
            # the same query, so this is a per-table enrichment step,
            # same pattern the other two suggestion scripts use inline
            # in their own _fetch_candidate_columns().
            for c in t["measure_columns"]:
                c["min_max"] = desc.fetch_min_max(t["table_id"], c["column_name"])
            result = generate_metric_suggestions(tenant_id, t)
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

        table_created = 0
        for s in suggestions:
            try:
                expression = build_suggested_expression(s, t, dialect)
            except ValueError as exc:
                print(f"  [{i}/{len(tables)}] {t['table_name']}: not saved '{s.get('metric_name')}' -- {exc}")
                no_expression += 1
                continue
            # real collision hit on live data -- sibling
            # tables (date-partitioned payment_p2022_01..07; film/film_list/
            # nicer_but_slower_film_list) independently propose the SAME
            # metric name. UNIQUE(tenant_id, metric_name) is correct and
            # deliberately not loosened (see metrics.metric_name_exists()),
            # so this checks first and disambiguates with the table name
            # rather than letting the whole table's remaining suggestions
            # get aborted by one collision, or dumping a raw IntegrityError
            # traceback.
            name = s["metric_name"]
            revived = _revive_uncomputable_metric(tenant_id, t, name, s, expression)
            if revived:
                print(f"  [{i}/{len(tables)}] {t['table_name']}: re-proposed '{revived}' with {expression} "
                      f"(was rejected with no expression, DECISIONS.md #231)")
                created += 1
                table_created += 1
                continue
            if metrics.metric_name_exists(tenant_id, name):
                disambiguated = f"{name} ({t['table_name']})"
                if metrics.metric_name_exists(tenant_id, disambiguated):
                    print(f"  [{i}/{len(tables)}] {t['table_name']}: skipped '{name}' -- name already taken, even disambiguated")
                    skipped += 1
                    continue
                name = disambiguated
            try:
                metrics.create_metric(
                    tenant_id, name,
                    business_description=s.get("business_description"),
                    business_definition=s.get("business_definition"),
                    base_table_id=t["table_id"],
                    aggregation_method=s.get("aggregation_method"),
                    sql_expression=expression,  # checked above
                    unit_of_measure=s.get("unit_of_measure"),
                    ai_eligible=False, is_reviewed=False,  # never bypass-eligible until confirmed
                    metric_source="llm",  # was defaulting to 'human' (column)
                )
                created += 1
                table_created += 1
            except Exception as exc:
                print(f"  [{i}/{len(tables)}] {t['table_name']}: FAILED to save '{name}' ({exc})")
                failures += 1
        print(f"  [{i}/{len(tables)}] {t['table_name']}: {table_created}/{len(suggestions)} suggestion(s) saved")

    cost_note = " (some calls used a model with unknown pricing -- this total is a partial figure)" if cost_unknown else ""
    print(f"Done: {created} metric(s) suggested, {skipped} skipped (name collision), "
          f"{no_expression} not saved (no valid expression), {failures} failure(s), {total_tokens} tokens, ${total_cost:.6f}{cost_note}")
    print("Suggested metrics are NOT ai_eligible until confirmed -- review them on the /metrics page.")
    return created, total_cost


def _parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Propose candidate metrics for tables with measure columns (DECISIONS.md #106).")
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

    # no --connection-id given -- sweep every active
    # SOURCE connection for this tenant, same convention flow_
    # controller.py/review_template.py already use. briefly made
    # this required instead, an overcorrection caught directly by the
    # user right after -- this restores "can run on one connection OR
    # all of them," never a silent wrong default (original bug).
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
    print(f"\n=== Swept {len(connections)} connection(s): {total_created} total metric(s) suggested, ${total_cost:.6f} total ===")
    return 0


if __name__ == "__main__":
    sys.exit(main())
