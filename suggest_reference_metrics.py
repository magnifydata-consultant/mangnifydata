"""
suggest_reference_metrics.py -- DECISIONS.md #206/#207, Part 2 (generation
half). Standalone platform-content tool, like standardize_reference_glossary.py
-- NOT a step in implementation_runner.STEPS. Reference metrics belong to no
tenant and are prepared once, reused by every future implementation.

For each pack: reads its STANDARDIZED terms (#203 -- an unstandardized term
is never shown, so a generated metric can never reference one) and its
metric instructions (reference_pack_instructions, kind='metric', #206). One
LLM call per pack proposes candidate metrics as EXPRESSION TEMPLATES over
term placeholders, e.g. "AVG({hr:employee_pay_rate})" -- never a real column
name; bind_reference_metrics.py fills those in per tenant table later.

Generation and standardization happen in the SAME pass (principle #4: the
LLM proposes, code validates), reusing the shared text-standard helpers from
standardize_reference_glossary.py so a metric's name/definition are judged
by the identical rules as a glossary term's. A candidate that fails is
'needs_attention' with its issues listed -- nothing is ever discarded
outright. Every EXISTING 'pending'/'needs_attention' reference_metric in
scope is also re-checked first (deterministically, or via LLM with --yes),
so a term edited via SQL that reset a downstream metric to pending (the
schema trigger, #206) gets fixed here too, not just brand-new metrics.

CLI:
  python suggest_reference_metrics.py --credential-tenant T [--pack hr ...]
         [--no-llm] [--dry-run] [--batch-size 8] [--yes]
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

import database
import reference_glossary
import reference_metric_pack
from standardize_reference_glossary import (
    STANDARD, concept_brief, normalize_term_name, normalize_definition, split_csv, join_csv,
)

STANDARD_VERSION = "1.0"
_PLACEHOLDER_RE = re.compile(r"\{([a-z0-9_]+:[a-z0-9_]+)\}")
CONTENT_FIELDS = ("name", "definition", "synonyms", "unit_of_measure", "expression_template", "required_term_ids")

METRIC_STANDARD_TEXT = (
    f"Platform reference-metric standard v{STANDARD_VERSION}:\n"
    f"- name: a short business metric name (3-80 chars), e.g. 'Average Service Charge'.\n"
    f"- definition: 1-{STANDARD['definition_max_sentences']} plain-English sentences, "
    f"{STANDARD['definition_min']}-{STANDARD['definition_max']} characters, capital start, ends with a period. "
    "Say what the metric measures in business terms, not just the metric's own name restated.\n"
    "- expression_template: ONE SQL aggregate expression using ONLY the term placeholders shown to you, exactly "
    "as written, e.g. 'AVG({hr:employee_pay_rate})' or a ratio like "
    "'SUM({sales:tax_amount}) / NULLIF(SUM({sales:order_subtotal}), 0)'. Every column reference must be inside "
    "an aggregate function (SUM, AVG, COUNT, MIN, MAX). No FROM, no WHERE, no subquery, no real column name -- "
    "placeholders only, and only placeholders from the list you were shown.\n"
    "- unit_of_measure: a short unit if one applies (e.g. 'USD', 'hours'), else null.\n"
)


def fetch_pending_metrics(pack_ids: Optional[List[str]], force: bool) -> List[Dict[str, Any]]:
    return database.fetch_all(
        "SELECT m.*, p.domain, p.pack_name FROM reference_metric m JOIN reference_glossary_pack p ON p.pack_id = m.pack_id "
        "WHERE m.active_flag = TRUE AND (CAST(:packs AS TEXT[]) IS NULL OR m.pack_id = ANY(CAST(:packs AS TEXT[]))) "
        "AND (:force OR m.standard_status IN ('pending', 'needs_attention')) ORDER BY m.pack_id, m.name",
        {"packs": pack_ids or None, "force": force})


def authored_of(row: Dict[str, Any]) -> Dict[str, Any]:
    if row["standard_status"] != "pending" and row.get("authored_content"):
        a = row["authored_content"]
        return json.loads(a) if isinstance(a, str) else dict(a)
    return {f: row.get(f) for f in CONTENT_FIELDS}


def extract_placeholders(expression_template: str) -> List[str]:
    """Derived from the template itself, never trusted from an LLM's own
    claimed list -- the same discipline #202 applied to LLM-named columns."""
    seen: List[str] = []
    for m in _PLACEHOLDER_RE.finditer(expression_template or ""):
        if m.group(1) not in seen:
            seen.append(m.group(1))
    return seen


def normalize_metric_content(c: Dict[str, Any]) -> Tuple[Dict[str, Any], List[Dict[str, str]]]:
    out = dict(c)
    changes: List[Dict[str, str]] = []

    def _set(field: str, value: Any, why: str) -> None:
        if value != out.get(field):
            changes.append({"field": field, "from": out.get(field), "to": value, "why": why})
            out[field] = value

    _set("name", normalize_term_name(out.get("name") or ""), "name format")
    _set("definition", normalize_definition(out.get("definition") or ""), "definition format")
    seen_syn, syn_list = set(), []
    for s in split_csv(out.get("synonyms")):
        sl = s.lower()
        if sl not in seen_syn:
            seen_syn.add(sl)
            syn_list.append(sl)
    _set("synonyms", join_csv(syn_list), "lower case, de-duplicated")
    unit = (out.get("unit_of_measure") or "").strip() or None
    _set("unit_of_measure", unit, "trimmed")
    expr = (out.get("expression_template") or "").strip()
    _set("expression_template", expr, "trimmed")
    placeholders = extract_placeholders(expr)
    _set("required_term_ids", placeholders, "derived from the template, not trusted from the caller")
    return out, changes


def check_metric_content(c: Dict[str, Any], standardized_ids: Dict[str, Dict[str, Any]],
                         others: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """others = the other ACTIVE reference_metric rows in the same pack."""
    issues: List[Dict[str, Any]] = []

    def add(code: str, detail: str, llm_fixable: bool = True) -> None:
        issues.append({"code": code, "detail": detail, "llm_fixable": llm_fixable})

    name, definition = c.get("name") or "", c.get("definition") or ""
    if not 3 <= len(name) <= 80:
        add("name_length", "name must be 3-80 characters", False)
    if len(definition) < STANDARD["definition_min"]:
        add("definition_too_short", f"under {STANDARD['definition_min']} characters")
    if len(definition) > STANDARD["definition_max"]:
        add("definition_too_long", f"over {STANDARD['definition_max']} characters")
    if len(re.findall(r"[.!?](\s|$)", definition)) > STANDARD["definition_max_sentences"]:
        add("definition_too_many_sentences", f"more than {STANDARD['definition_max_sentences']} sentences")
    if name and re.match(rf"^\W*{re.escape(name.lower())}\b", definition.lower()):
        add("definition_starts_with_name", "starts by repeating the metric's own name")

    terms = c.get("required_term_ids") or []
    if not terms:
        add("no_placeholders", "expression_template has no {ref_term_id} placeholder", False)
    unknown = [t for t in terms if t not in standardized_ids]
    if unknown:
        add("unknown_placeholder", f"placeholder(s) not among this pack's standardized terms: {unknown}", False)
    if not unknown and terms:
        try:
            import facts_layer
            synth = {t: f"col{i}" for i, t in enumerate(terms)}
            sql_with_synth = c["expression_template"]
            for t, s in synth.items():
                sql_with_synth = sql_with_synth.replace("{" + t + "}", s)
            facts_layer.build_metric_sql(sql_with_synth, "placeholder_table", "postgres")
        except Exception as exc:  # noqa: BLE001 -- MetricExpressionError or a parse failure, either way: an issue
            add("expression_invalid", str(exc), False)

    other_names = {(o.get("name") or "").lower() for o in others}
    if name.lower() in other_names:
        add("duplicate_name", "another metric in this pack already has this name", False)
    return issues


def parse_llm_metrics(text: str) -> List[Dict[str, Any]]:
    cleaned = (text or "").strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.strip("`")
        cleaned = cleaned[4:] if cleaned.startswith("json") else cleaned
    try:
        data = json.loads(cleaned)
    except (json.JSONDecodeError, TypeError, ValueError):
        return []
    if not isinstance(data, list):
        return []
    out = []
    for item in data:
        if isinstance(item, dict) and item.get("name") and item.get("definition") and item.get("expression_template"):
            out.append({k: item.get(k) for k in ("name", "definition", "synonyms", "unit_of_measure", "expression_template")})
    return out


def _generate(caller, pack: Dict[str, Any], instructions: str,
             terms: List[Dict[str, Any]], existing_names: List[str], max_tokens: int = 16000) -> Dict[str, Any]:
    system = (
        "You draft candidate reference business metrics for a domain pack, from its terms and a stated intent. "
        "Propose one metric per genuinely distinct, well-justified business question this pack's numeric terms "
        "support -- do not stop at a small round number and do not force a count; a rich pack with many numeric "
        "terms genuinely warrants many metrics. Respond with ONLY a JSON array, no prose, no markdown fence: "
        '[{"name": "...", "definition": "...", "synonyms": "comma-separated or null", '
        '"unit_of_measure": "... or null", "expression_template": "..."}]. '
        + METRIC_STANDARD_TEXT
        + "Do not repeat a metric name already listed as existing, and do not propose two metrics that are really "
          "the same business question under different names. Propose 0 items if nothing genuinely warrants a metric."
    )
    term_lines = "; ".join(concept_brief(t) for t in terms)   # DECISIONS.md #327: + concept kind and labels
    existing_note = f" Existing metrics in this pack, do not repeat: {', '.join(existing_names)}." if existing_names else ""
    user = f"Domain: {pack['domain']}.\n\nIntent:\n{instructions}\n\nAvailable terms: {term_lines}.{existing_note}"
    log_context = {"purpose": "suggest_reference_metrics", "table_id": None,
                   "context_manifest": {"pack_id": pack["pack_id"], "term_ids": [t["ref_term_id"] for t in terms]}}
    return caller(system, user, max_tokens=max_tokens, temperature=0.3, log_context=log_context)


def _write(ref_metric_id: str, pack_id: str, before: Dict[str, Any], after: Dict[str, Any],
          changes: List[Dict[str, Any]], issues: List[Dict[str, Any]], method: str, run_id: str,
          tokens: Optional[int], cost: Optional[float], is_new: bool) -> str:
    outcome = "needs_attention" if issues else "standardized"
    now = datetime.now(timezone.utc)
    values = {
        "id": ref_metric_id, "pack": pack_id, "name": after["name"], "definition": after["definition"],
        "synonyms": after["synonyms"], "unit": after["unit_of_measure"], "expr": after["expression_template"],
        "terms": after["required_term_ids"], "status": outcome, "version": STANDARD_VERSION, "now": now,
        "method": method, "issues": json.dumps(issues) if issues else None,
        "a_name": before.get("name"), "a_def": before.get("definition"), "a_syn": before.get("synonyms"),
        "a_unit": before.get("unit_of_measure"), "a_expr": before.get("expression_template"),
        "a_terms": before.get("required_term_ids") or [],
    }
    if is_new:
        database.execute(
            """
            INSERT INTO reference_metric (ref_metric_id, pack_id, name, definition, synonyms, unit_of_measure,
                expression_template, required_term_ids, standard_status, standard_version, standardized_at,
                standardized_by, standard_issues, authored_content)
            VALUES (:id, :pack, :name, :definition, :synonyms, :unit, :expr, :terms, :status, :version, :now,
                :method, CAST(:issues AS JSONB),
                byod_reference_metric_authored(:a_name, :a_def, :a_syn, :a_unit, :a_expr, :a_terms))
            ON CONFLICT (pack_id, name) DO NOTHING
            """, values)
    else:
        database.execute(
            """
            UPDATE reference_metric SET name = :name, definition = :definition, synonyms = :synonyms,
                unit_of_measure = :unit, expression_template = :expr, required_term_ids = :terms,
                standard_status = :status, standard_version = :version, standardized_at = :now,
                standardized_by = :method, standard_issues = CAST(:issues AS JSONB), updated_at = :now,
                authored_content = byod_reference_metric_authored(:a_name, :a_def, :a_syn, :a_unit, :a_expr, :a_terms)
            WHERE ref_metric_id = :id
            """, values)
    database.execute(
        """
        INSERT INTO reference_standardization_log (log_id, run_id, ref_metric_id, standard_version, outcome, method,
            before_content, after_content, changes, issues, tokens, cost_usd, created_at)
        VALUES (:lid, :run, :id, :version, :outcome, :method, CAST(:before AS JSONB), CAST(:after AS JSONB),
                CAST(:changes AS JSONB), CAST(:issues AS JSONB), :tokens, :cost, :now)
        """,
        {"lid": f"stdlog_{uuid.uuid4().hex[:12]}", "run": run_id, "id": ref_metric_id, "version": STANDARD_VERSION,
         "outcome": outcome, "method": method, "before": json.dumps(before),
         "after": json.dumps({k: after[k] for k in CONTENT_FIELDS}), "changes": json.dumps(changes),
         "issues": json.dumps(issues) if issues else None, "tokens": tokens, "cost": cost, "now": now})
    return outcome


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")[:60]


def run(credential_tenant: Optional[str] = None, pack_ids: Optional[List[str]] = None, force: bool = False,
       use_llm: bool = True, dry_run: bool = False, yes: bool = False, api_key: Optional[str] = None,
       model: Optional[str] = None, provider: str = "openai", endpoint: Optional[str] = None,
       log_tenant_id: Optional[str] = None, reasoning_effort: Optional[str] = None,
       max_tokens: int = 16000, timeout: Optional[int] = None) -> Dict[str, Any]:
    # DECISIONS.md #217/#218: 1800 was too small a budget for a reasoning model at higher effort -- a
    # reasoning model's max_tokens/max_completion_tokens covers its INVISIBLE reasoning tokens too, and
    # 4 of 5 real packs burned the whole 1800-token budget thinking, with zero tokens left to write the
    # answer (confirmed live: real, non-zero token spend, finish_reason='length', empty response_text).
    # Raised again to 16000 (#218) once the SEPARATE "0 to 8 items" cap was also removed from the prompt
    # -- a real pack can now legitimately warrant 20-30+ candidates, which needs real room to write, not
    # just to think. Luna's real cost (#215) makes 16000 tokens a rounding error; --max-tokens overrides
    # it either way for a model with different needs.
    import chat_llm
    caller = None
    if use_llm:
        caller = chat_llm.resolve_caller(credential_tenant, api_key, model, provider,
                                         endpoint or chat_llm.DEFAULT_ENDPOINT, log_tenant_id=log_tenant_id,
                                         reasoning_effort=reasoning_effort, timeout=timeout)
    run_id = f"genrun_{uuid.uuid4().hex[:10]}"
    summary = {"run_id": run_id, "existing_rechecked": 0, "generated": 0, "standardized": 0, "needs_attention": 0,
              "llm_calls": 0, "tokens": 0, "cost_usd": 0.0, "dry_run": dry_run, "packs_skipped_no_instructions": [],
              "packs_truncated": []}

    packs = database.fetch_all(
        "SELECT pack_id, domain, pack_name FROM reference_glossary_pack WHERE active_flag = TRUE "
        "AND (CAST(:packs AS TEXT[]) IS NULL OR pack_id = ANY(CAST(:packs AS TEXT[])))", {"packs": pack_ids or None})

    # Pass 1: re-check every existing pending/needs_attention metric in scope,
    # deterministically -- catches one reset by the schema trigger (#206)
    # after an authored-content edit, without needing a fresh LLM proposal.
    for row in fetch_pending_metrics(pack_ids, force):
        standardized_ids = {t["ref_term_id"]: t for t in reference_glossary.active_terms_for_packs([row["pack_id"]])}
        others = database.fetch_all(
            "SELECT name FROM reference_metric WHERE pack_id = :p AND ref_metric_id <> :id AND active_flag = TRUE",
            {"p": row["pack_id"], "id": row["ref_metric_id"]})
        before = authored_of(row)
        content, changes = normalize_metric_content(before)
        issues = check_metric_content(content, standardized_ids, others)
        summary["existing_rechecked"] += 1
        if not dry_run:
            outcome = _write(row["ref_metric_id"], row["pack_id"], before, content, changes, issues,
                             "deterministic", run_id, None, None, is_new=False)
            summary[outcome] += 1

    if dry_run:
        return summary

    for pack in packs:
        instr = reference_metric_pack.get_instructions(pack["pack_id"], "metric")
        if not instr:
            summary["packs_skipped_no_instructions"].append(pack["pack_id"])
            continue
        if not use_llm:
            continue
        terms = reference_glossary.active_terms_for_packs([pack["pack_id"]])
        if not terms:
            continue
        existing_names = [r["name"] for r in database.fetch_all(
            "SELECT name FROM reference_metric WHERE pack_id = :p AND active_flag = TRUE", {"p": pack["pack_id"]})]
        if not yes and not dry_run:
            answer = input(f"About to make 1 LLM call for pack '{pack['pack_id']}'. Type 'yes' to continue, "
                           "anything else to skip: ")
            if answer.strip().lower() != "yes":
                continue
        try:
            result = _generate(caller, pack, instr["instructions"], terms, existing_names, max_tokens=max_tokens)
        except Exception as exc:  # noqa: BLE001 -- one pack's call failing never blocks another
            print(f"  {pack['pack_id']}: LLM call failed ({exc})")
            continue
        summary["llm_calls"] += 1
        summary["tokens"] += result.get("tokens") or 0
        summary["cost_usd"] += float(result.get("cost") or 0)
        # DECISIONS.md #217: a reasoning model can spend its whole token budget on invisible reasoning
        # and return empty text with finish_reason='length' -- indistinguishable from a considered "zero
        # candidates" unless checked explicitly. Reported by name, not folded into a silent 0.
        if result.get("finish_reason") == "length" and not (result.get("text") or "").strip():
            summary["packs_truncated"].append(pack["pack_id"])
            print(f"  {pack['pack_id']}: LLM ran out of tokens before answering (finish_reason='length', "
                 f"{result.get('reasoning_tokens') or '?'} reasoning token(s)) -- 0 candidates, NOT because "
                 f"none were warranted. Re-run with a higher --max-tokens.")
            continue
        method = f"llm:{result.get('provider')}/{result.get('model')}"
        candidates = parse_llm_metrics(result.get("text", ""))
        standardized_ids = {t["ref_term_id"]: t for t in terms}
        seen_names_this_run = set()
        for cand in candidates:
            content, changes = normalize_metric_content(cand)
            if content["name"].lower() in seen_names_this_run:
                continue  # a duplicate within the same reply -- silently keep the first
            seen_names_this_run.add(content["name"].lower())
            others = database.fetch_all(
                "SELECT name FROM reference_metric WHERE pack_id = :p AND active_flag = TRUE", {"p": pack["pack_id"]})
            issues = check_metric_content(content, standardized_ids, others)
            ref_metric_id = f"{pack['pack_id']}:{_slug(content['name'])}"
            existing_row = database.fetch_one(
                "SELECT 1 FROM reference_metric WHERE ref_metric_id = :id", {"id": ref_metric_id})
            before = {**{f: None for f in CONTENT_FIELDS}, **cand, "required_term_ids": content["required_term_ids"]}
            outcome = _write(ref_metric_id, pack["pack_id"], before, content,
                             changes, issues, method, run_id, None, None, is_new=(existing_row is None))
            summary["generated"] += 1
            summary[outcome] += 1
    summary["cost_usd"] = round(summary["cost_usd"], 6)
    return summary


def _parse_args(argv=None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Generate + standardize reference metric templates (DECISIONS.md #206/#207).")
    p.add_argument("--credential-tenant")
    p.add_argument("--pack", action="append", help="Limit to a pack (repeatable). Default: every active pack with instructions loaded.")
    p.add_argument("--force", action="store_true")
    p.add_argument("--no-llm", action="store_true")
    p.add_argument("--api-key", default=None, help="DECISIONS.md #208: call the LLM directly with this key, no tenant needed. Requires --model.")
    p.add_argument("--model", default=None, help="Model name, required alongside --api-key.")
    p.add_argument("--provider", default="openai")
    p.add_argument("--endpoint", default=None)
    p.add_argument("--log-tenant-id", default=None, help="an existing tenant to anchor the ai_prompt_log copy of each --api-key call to; omitted = not written there (the tool's own reference_standardization_log still records everything).")
    p.add_argument("--reasoning-effort", default=None, help="DECISIONS.md #212: for a reasoning model. --api-key path only.")
    p.add_argument("--max-tokens", type=int, default=16000, help="Budget per generation call, includes a reasoning model's invisible reasoning tokens (DECISIONS.md #217/#218). Raise this if packs come back truncated.")
    p.add_argument("--timeout", type=int, default=None, help="DECISIONS.md #219: seconds per LLM call. Defaults to 300 automatically when --reasoning-effort is given (60 otherwise) -- a large pack's full term list can genuinely take a while.")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--yes", action="store_true")
    return p.parse_args(argv)


def main(argv=None) -> int:
    a = _parse_args(argv)
    try:
        s = run(a.credential_tenant, a.pack, force=a.force, use_llm=not a.no_llm, dry_run=a.dry_run, yes=a.yes,
                api_key=a.api_key, model=a.model, provider=a.provider, endpoint=a.endpoint,
                log_tenant_id=a.log_tenant_id, reasoning_effort=a.reasoning_effort, max_tokens=a.max_tokens,
                timeout=a.timeout)
    except ValueError as exc:
        print(f"Not run: {exc}")
        return 2
    print(f"Re-checked {s['existing_rechecked']} existing pending/needs_attention metric(s). "
          f"{'DRY RUN -- no LLM calls, no writes.' if s['dry_run'] else ''}")
    if not s["dry_run"]:
        print(f"Generated {s['generated']} candidate(s) across {s['llm_calls']} LLM call(s): "
              f"{s['standardized']} standardized, {s['needs_attention']} need attention, "
              f"{s['tokens']} tokens, ${s['cost_usd']:.6f}")
        if s["packs_skipped_no_instructions"]:
            print(f"Skipped (no metric instructions loaded): {', '.join(s['packs_skipped_no_instructions'])}")
        if s["packs_truncated"]:
            print(f"TRUNCATED (ran out of tokens before answering, NOT zero by choice): {', '.join(s['packs_truncated'])}")
    print("Only standardized reference metrics are used by bind_reference_metrics.py.")
    if not s["dry_run"]:
        import reference_metric_pack
        reference_metric_pack.print_content_readiness(a.pack[0] if a.pack and len(a.pack) == 1 else None)
    return 0


if __name__ == "__main__":
    sys.exit(main())
