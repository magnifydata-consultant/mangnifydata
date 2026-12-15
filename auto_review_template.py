"""
auto_review_template.py. The LLM-driven counterpart
to a human opening review_template.xlsx in Excel and reviewing it row by
row. Reads an already-generated workbook (from `review_template.py
generate`), and for every genuinely PENDING row across the four
LLM-suggestion sheets (Glossary Terms / Business Rules / Metrics /
Analytical Facts) asks an LLM to judge that row's REAL content -- its
actual definition, condition, expression, or computed groups, not a
blanket approval -- and writes approve/reject into the `decision`
column. Also decides, per Tables/Columns row, whether to accept the
generated `ai_description` as the row's `business_description`
(`use_ai_description`).

Deliberately judgment-only: this script NEVER edits a row's content
fields (definition, conditions_json, sql_expression, etc.) -- only
`decision`/`use_ai_description`. Rewriting a business rule's condition
or a metric's SQL expression is a materially different, much riskier
kind of autonomy than approving or rejecting what a suggestion script
already proposed; that stays out of scope here on purpose.

Deliberately does NOT touch Round 1's AI-usage-approval fields
(ai_approved_analytics/nl2sql/rag) or table onboarding (`active`) --
those are a SECURITY POLICY decision (which data may an AI ever touch
at all), not a content-quality judgment about a specific suggestion, and
get a separate, explicit, auditable policy function
(`apply_governance_policy()`) instead of an LLM guessing column-by-
column which data should be exposed. Called by `run_implementation.ps1`
BEFORE this script, on Round 1's workbook specifically.

Writes the workbook back to the SAME path it was given (in place) -- AS IT GOES (every
SAVE_EVERY decided rows and after each sheet, atomically), and a run on a workbook it already partly decided skips
those rows, so an interrupted review resumes instead of starting over -- then
`review_template.py apply` reads it exactly as if a human had edited and
saved it -- no format difference, no special-casing on the apply side.

Never prompts the terminal for anything and never asks the calling
process a question -- every decision is written directly into the
workbook, with the LLM's own one-line reason printed/logged for the
audit trail. This is what makes the fully-autonomous branch of
`run_implementation.ps1` genuinely unattended.

Usage:
    python auto_review_template.py --file /app/review_workbooks/round2.xlsx --tenant-id <tenant>
    python auto_review_template.py --file ... --tenant-id ... --dry-run
"""
from __future__ import annotations

import argparse
import json
import sys
from typing import Any, Dict, List, Optional, Tuple

from openpyxl import load_workbook

import chat_llm
import governance

GLOSSARY_SHEET = "Glossary Terms"
RULES_SHEET = "Business Rules"
METRICS_SHEET = "Metrics"
FACTS_SHEET = "Analytical Facts"
MAPPINGS_SHEET = "Glossary Mappings"
TABLES_SHEET = "Tables"
COLUMNS_SHEET = "Columns"

# Every SOURCE-based governance/security field this script must never
# touch, named explicitly rather than relied on by omission -- if
# someone extends this script later, this list is the thing to check
# against, not a hope that nobody adds a write to the wrong column.
_NEVER_WRITE = {
    "ai_approved_analytics", "ai_approved_nl2sql", "ai_approved_rag",
    "active", "classification", "data_owner", "data_steward",
    "definition", "synonyms", "business_domain",           # Glossary content
    "rule_name", "description", "conditions_json",         # Rule content
    "metric_name", "business_description", "business_definition",
    "sql_expression", "aggregation_method", "unit_of_measure",  # Metric content
}


def _sheet_rows(ws) -> Tuple[Dict[str, int], List[List[Any]], int]:
    """Row 1 = headers (matches review_template.py's own layout exactly
    -- this script reads the same file that tool writes). Returns
    {header: 0-based column index}, the data rows as mutable lists (so
    edits can be written back cell by cell), and the sheet's first data
    row number (2, 1-indexed, for ws.cell() writes)."""
    headers = [c.value for c in next(ws.iter_rows(min_row=1, max_row=1))]
    idx = {h: i for i, h in enumerate(headers) if h is not None}
    rows = [list(r) for r in ws.iter_rows(min_row=2, values_only=True)]
    return idx, rows, 2


def _write_cell(ws, idx: Dict[str, int], row_num: int, field: str, value: Any) -> None:
    if field in _NEVER_WRITE:
        raise RuntimeError(f"Refusing to write protected field '{field}' -- this script only writes decision/use_ai_description.")
    ws.cell(row=row_num, column=idx[field] + 1).value = value


# the review SAVES AS IT GOES. It used to save once, at the very end, so an interruption
# (a restart, a killed process) lost every judgment made so far and the next run judged every row again. Now the
# workbook is written after every SAVE_EVERY decided rows and after each sheet, and a run on the same workbook skips
# the rows already decided -- an interrupted review resumes where it stopped.
SAVE_EVERY = 25


def _save_atomic(wb, file_path: str) -> None:
    """Write to a temporary file beside the workbook, then swap it in -- an interruption DURING a save leaves the
    previous good workbook, never a half-written one."""
    import os
    import tempfile
    folder = os.path.dirname(os.path.abspath(file_path))
    fd, tmp = tempfile.mkstemp(prefix=".autoreview_", suffix=".xlsx", dir=folder)
    os.close(fd)
    try:
        wb.save(tmp)
        os.replace(tmp, file_path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


class _Saver:
    def __init__(self, wb, file_path: str, dry_run: bool):
        self.wb, self.file_path, self.dry_run, self.pending = wb, file_path, dry_run, 0

    def row_done(self) -> None:
        if self.dry_run:
            return
        self.pending += 1
        if self.pending >= SAVE_EVERY:
            self.save()

    def save(self) -> None:
        if self.dry_run:
            return
        _save_atomic(self.wb, self.file_path)
        self.pending = 0


def _already_decided(row: List[Any], idx: Dict[str, int]) -> bool:
    """A decision already in the workbook -- this script's own from before an interruption, or a person's -- is
    never judged again or overwritten."""
    return "decision" in idx and row[idx["decision"]] not in (None, "")


def _record_decision(ws, idx: Dict[str, int], row_num: int, result: Dict[str, Any], dry_run: bool,
                     saver: Optional[_Saver]) -> None:
    if dry_run:
        return
    _write_cell(ws, idx, row_num, "decision", result["decision"])
    if "decision_reason" in idx:  # the reviewer's reason travels to the journal
        _write_cell(ws, idx, row_num, "decision_reason", (result.get("reason") or "")[:300] or None)
    if saver:
        saver.row_done()


def _ask_llm(tenant_id: str, system: str, user: str, purpose: str,
             manifest: Optional[Dict[str, Any]] = None, table_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """One shared call/parse pattern for every per-row judgment below.
    Returns None (never raises) on any failure -- a row this script
    can't judge is left with no decision (blank), which review_
    template.py's own apply() already treats as "no decision this
    upload," i.e. skipped, not silently approved or rejected."""
    try:
        result = chat_llm.call_chat(
            tenant_id, system, user, max_tokens=200, temperature=0.1,
            log_context={"purpose": purpose, "table_id": table_id,
                         "context_manifest": {"auto_review": True, **(manifest or {})}},
        )
        text = result["text"].strip()
        if text.startswith("```"):
            text = text.strip("`")
            if text.lower().startswith("json"):
                text = text[4:].strip()
        parsed = json.loads(text)
        if parsed.get("decision") not in ("approve", "reject"):
            return None
        return parsed
    except Exception as exc:  # noqa: BLE001 -- one row's judgment failing must never abort the sheet
        print(f"    [judgment failed, leaving blank] {exc}")
        return None


# ---------------------------------------------------------------------------
# Per-sheet judgment prompts -- each grounded in the row's REAL content,
# never a blanket approval. Kept deliberately conservative: reject on
# genuine doubt rather than approve, since a rejected suggestion is
# remembered and can be revisited, while a bad approval becomes live,
# retrievable content immediately.
# ---------------------------------------------------------------------------
_GLOSSARY_PROMPT = (
    "You are reviewing an LLM-suggested business glossary term before it becomes usable for question-answering. "
    "Approve only if the definition is accurate, specific, and genuinely useful as a piece of business vocabulary "
    "-- reject if it's vague, circular (just restates the term), duplicates an obvious existing concept, or the "
    "mapped table/column doesn't plausibly support the definition. "
    'Respond with ONLY JSON: {"decision": "approve"|"reject", "reason": "one short sentence"}.'
)

_RULE_PROMPT = (
    "You are reviewing an LLM-suggested business rule before it becomes usable for question-answering. "
    "Approve only if the conditions plausibly and correctly express the rule's stated name/description against "
    "the given table -- reject if the conditions look logically wrong, too permissive/restrictive for what's "
    "described, or reference something that doesn't match the description. "
    'Respond with ONLY JSON: {"decision": "approve"|"reject", "reason": "one short sentence"}.'
)

_METRIC_PROMPT = (
    "You are reviewing an LLM-suggested metric definition before it becomes usable for question-answering. "
    "Approve only if the SQL expression genuinely computes what the business definition describes -- reject if "
    "the expression doesn't match the definition, aggregates the wrong thing, or the definition itself is too "
    "vague to be a real metric. "
    'Respond with ONLY JSON: {"decision": "approve"|"reject", "reason": "one short sentence"}.'
)

_FACT_PROMPT = (
    "You are reviewing a precomputed analytical fact (a GROUP BY result) before it becomes usable for "
    "question-answering. The numbers are already correct -- your only judgment is whether this specific "
    "combination is worth keeping as a directly-answerable fact. Reject if the grouping column looks like it's "
    "really an identifier (near-unique, not a meaningful business category) that slipped through, or if the "
    "result is trivial/uninformative. Approve genuinely useful business breakdowns. "
    'Respond with ONLY JSON: {"decision": "approve"|"reject", "reason": "one short sentence"}.'
)

_DESCRIPTION_PROMPT = (
    "You are deciding whether an AI-generated description is accurate and complete enough to promote to the "
    "official business description for this table or column. Approve (accept) only if it is factually grounded "
    "in what was given and reads as genuinely useful; reject (don't accept) if it's generic, vague, or could be "
    "wrong. "
    'Respond with ONLY JSON: {"decision": "approve"|"reject", "reason": "one short sentence"}.'
)


def review_glossary(ws, tenant_id: str, dry_run: bool, saver: Optional["_Saver"] = None) -> Dict[str, int]:
    idx, rows, first_row = _sheet_rows(ws)
    counts = {"approved": 0, "rejected": 0, "skipped_not_pending": 0, "skipped_already_decided": 0,
              "no_judgment": 0}
    for i, row in enumerate(rows):
        row_num = first_row + i
        if row[idx["status"]] != "pending":
            counts["skipped_not_pending"] += 1
            continue
        if _already_decided(row, idx):  # decided before an interruption -- not judged again
            counts["skipped_already_decided"] += 1
            continue
        prompt = f"Term: '{row[idx['term']]}'. Definition: {row[idx['definition']]}. Mapped to: {row[idx.get('mapped_to', -1)] if 'mapped_to' in idx else 'n/a'}."
        result = _ask_llm(tenant_id, _GLOSSARY_PROMPT, prompt, "auto_review_glossary")
        if not result:
            counts["no_judgment"] += 1
            continue
        print(f"    '{row[idx['term']]}' -> {result['decision']} ({result.get('reason', '')})")
        _record_decision(ws, idx, row_num, result, dry_run, saver)
        counts["approved" if result["decision"] == "approve" else "rejected"] += 1
    return counts


def review_rules(ws, tenant_id: str, dry_run: bool, saver: Optional["_Saver"] = None) -> Dict[str, int]:
    idx, rows, first_row = _sheet_rows(ws)
    counts = {"approved": 0, "rejected": 0, "skipped_not_pending": 0, "skipped_already_decided": 0,
              "no_judgment": 0}
    for i, row in enumerate(rows):
        row_num = first_row + i
        if row[idx["status"]] != "pending":
            counts["skipped_not_pending"] += 1
            continue
        if _already_decided(row, idx):  # decided before an interruption -- not judged again
            counts["skipped_already_decided"] += 1
            continue
        prompt = (f"Rule: '{row[idx['rule_name']]}'. For term: '{row[idx['glossary_term']]}'. "
                   f"Table: {row[idx['table_name']]}. Description: {row[idx['description']]}. "
                   f"Conditions: {row[idx['conditions_readable']]}.")
        result = _ask_llm(tenant_id, _RULE_PROMPT, prompt, "auto_review_rules")
        if not result:
            counts["no_judgment"] += 1
            continue
        print(f"    '{row[idx['rule_name']]}' -> {result['decision']} ({result.get('reason', '')})")
        _record_decision(ws, idx, row_num, result, dry_run, saver)
        counts["approved" if result["decision"] == "approve" else "rejected"] += 1
    return counts


def review_metrics(ws, tenant_id: str, dry_run: bool, saver: Optional["_Saver"] = None) -> Dict[str, int]:
    idx, rows, first_row = _sheet_rows(ws)
    counts = {"approved": 0, "rejected": 0, "skipped_not_pending": 0, "skipped_already_decided": 0,
              "no_judgment": 0}
    for i, row in enumerate(rows):
        row_num = first_row + i
        if row[idx["status"]] != "pending":
            counts["skipped_not_pending"] += 1
            continue
        if _already_decided(row, idx):  # decided before an interruption -- not judged again
            counts["skipped_already_decided"] += 1
            continue
        prompt = (f"Metric: '{row[idx['metric_name']]}'. Table: {row[idx['base_table']]}. "
                   f"Definition: {row[idx['business_definition']]}. Expression: {row[idx['sql_expression']]}.")
        result = _ask_llm(tenant_id, _METRIC_PROMPT, prompt, "auto_review_metrics")
        if not result:
            counts["no_judgment"] += 1
            continue
        print(f"    '{row[idx['metric_name']]}' -> {result['decision']} ({result.get('reason', '')})")
        _record_decision(ws, idx, row_num, result, dry_run, saver)
        counts["approved" if result["decision"] == "approve" else "rejected"] += 1
    return counts


def review_facts(ws, tenant_id: str, dry_run: bool, saver: Optional["_Saver"] = None) -> Dict[str, int]:
    idx, rows, first_row = _sheet_rows(ws)
    counts = {"approved": 0, "rejected": 0, "skipped_not_pending": 0, "skipped_already_decided": 0,
              "no_judgment": 0}
    for i, row in enumerate(rows):
        row_num = first_row + i
        if row[idx["status"]] != "pending":
            counts["skipped_not_pending"] += 1
            continue
        if _already_decided(row, idx):  # decided before an interruption -- not judged again
            counts["skipped_already_decided"] += 1
            continue
        prompt = (f"Table: {row[idx['table_name']]}. Grouped by: {row[idx['group_by']]}. "
                   f"Measure: {row[idx['measure']] or '(row count only)'}. Computed answer: {row[idx['fact_text']]}.")
        brief = _briefing(tenant_id, "review_facts")
        result = _ask_llm(tenant_id, _FACT_PROMPT, (brief + "\n\n" if brief else "") + prompt, "auto_review_facts",
                          manifest={"engagement_briefing": bool(brief)})
        if not result:
            counts["no_judgment"] += 1
            continue
        label = f"{row[idx['table_name']]}.{row[idx['group_by']]}" + (f" x {row[idx['measure']]}" if row[idx['measure']] else "")
        print(f"    '{label}' -> {result['decision']} ({result.get('reason', '')})")
        _record_decision(ws, idx, row_num, result, dry_run, saver)
        counts["approved" if result["decision"] == "approve" else "rejected"] += 1
    return counts


_MAPPING_PROMPT = (
    "You are reviewing a proposed link between a business glossary term and a database table or column, before "
    "the link is used to answer business questions. Approve only if the column (or table) genuinely holds what the "
    "term's definition describes -- not merely something related or nearby (a 'discount amount' column is NOT "
    "'Service Charge Amount'). Reject on real doubt: a wrong link actively misleads answers, while a rejected one can "
    "simply be linked again later. When EVIDENCE is given (what the column and table hold), judge by it, not by "
    "how similar the names are (DECISIONS.md #271). "
    'Respond with ONLY JSON: {"decision": "approve"|"reject", "reason": "one short sentence"}.'
)


_BRIEF_CACHE: Dict[tuple, str] = {}


def _briefing(tenant_id: str, role: str) -> str:
    """the role + the workspace-wide journal briefing, built once per review run (not once per row)."""
    key = (tenant_id, role)
    if key not in _BRIEF_CACHE:
        import engagement
        _BRIEF_CACHE[key] = engagement.briefing(tenant_id, role, None)
    return _BRIEF_CACHE[key]


def _mapping_evidence(tenant_id: str, mapping_id: Any) -> Dict[str, Any]:
    """the descriptions (human first, else the consultant's), type and business name of the
    linked column (or table) and its table, plus the reviewer's briefing. Empty when the link is unknown."""
    import database
    import engagement
    m = database.fetch_one(
        "SELECT m.table_id, m.column_name, t.table_name, t.connection_id, st.business_name AS t_name, "
        "coalesce(st.business_description, st.ai_business_description) AS t_desc "
        "FROM glossary_term_mapping m JOIN table_metadata t ON t.table_id = m.table_id "
        "LEFT JOIN semantic_table_metadata st ON st.table_id = m.table_id "
        "WHERE m.mapping_id = :m AND m.tenant_id = :t", {"m": mapping_id, "t": tenant_id})
    if not m:
        return {}
    lines = [f"Table '{m['table_name']}'" + (f" ({m['t_name']})" if m["t_name"] else "")
             + (f": {m['t_desc']}" if m["t_desc"] else ": (no description)")]
    if m["column_name"]:
        c = database.fetch_one(
            "SELECT cm.data_type, sc.business_name, coalesce(sc.business_description, sc.ai_business_description) AS d "
            "FROM column_metadata cm LEFT JOIN semantic_column_metadata sc ON sc.table_id = cm.table_id "
            "AND sc.column_name = cm.column_name WHERE cm.table_id = :x AND cm.column_name = :c",
            {"x": m["table_id"], "c": m["column_name"]}) or {}
        lines.append(f"Column '{m['column_name']}' [type: {c.get('data_type') or 'unknown'}]"
                     + (f" ({c['business_name']})" if c.get("business_name") else "")
                     + (f": {c['d']}" if c.get("d") else ": (no description)"))
    return {"evidence": "\n".join(lines), "table_id": m["table_id"],
            "briefing": engagement.briefing(tenant_id, "review_glossary_mappings", m["connection_id"])}


def review_mappings(ws, tenant_id: str, dry_run: bool, saver: Optional["_Saver"] = None) -> Dict[str, int]:
    """judges each PENDING glossary link on its real
    content (term + definition vs table/column), never a blanket approval.
    Writes only the `decision` cell."""
    idx, rows, first_row = _sheet_rows(ws)
    counts = {"approved": 0, "rejected": 0, "skipped_not_pending": 0, "skipped_already_decided": 0,
              "no_judgment": 0}
    for i, row in enumerate(rows):
        row_num = first_row + i
        if row[idx["status"]] != "pending":
            counts["skipped_not_pending"] += 1
            continue
        if _already_decided(row, idx):  # decided before an interruption -- not judged again
            counts["skipped_already_decided"] += 1
            continue
        target = f"column '{row[idx['column_name']]}' of table '{row[idx['table_name']]}'" if row[idx["column_name"]] \
            else f"the whole table '{row[idx['table_name']]}'"
        prompt = (f"Proposed link: {target} -> glossary term '{row[idx['term']]}'. "
                  f"Term definition: {row[idx['definition']]}. Proposed by: {row[idx['proposed_by']]} "
                  f"(confidence {row[idx['confidence']]}). Proposer's reason: {row[idx['reason']] or 'n/a'}.")
        # the reviewer sees the EVIDENCE -- what the consultant established the column/table holds
        # (Stage 3), its type, and its role + the journal briefing. Before, it judged names alone, so an exact-name
        # match whose meaning differs from the term (a same-named column holding something else) passed.
        ev = _mapping_evidence(tenant_id, row[idx["mapping_id"]]) if "mapping_id" in idx else {}
        if ev.get("evidence"):
            prompt = f"{ev['briefing']}\n\n{prompt}\nEVIDENCE:\n{ev['evidence']}" if ev.get("briefing") \
                else f"{prompt}\nEVIDENCE:\n{ev['evidence']}"
        result = _ask_llm(tenant_id, _MAPPING_PROMPT, prompt, "auto_review_glossary_mappings",
                          manifest={"evidence": bool(ev.get("evidence")), "engagement_briefing": bool(ev.get("briefing"))},
                          table_id=ev.get("table_id"))
        if not result:
            counts["no_judgment"] += 1
            continue
        print(f"    {target} -> '{row[idx['term']]}': {result['decision']} ({result.get('reason', '')})")
        _record_decision(ws, idx, row_num, result, dry_run, saver)
        counts["approved" if result["decision"] == "approve" else "rejected"] += 1
    return counts


def review_ai_descriptions(ws, tenant_id: str, sheet_label: str, dry_run: bool,
                           saver: Optional["_Saver"] = None) -> Dict[str, int]:
    """Tables/Columns sheets have no `decision` column -- `use_ai_description`
    is its own BOOL field, always-applied (pattern), not suggestion
    review. A row with no ai_description, or one already carrying a typed
    business_description, is left alone (matches review_template.py's own
    "typed wins" rule -- no point judging a description nobody will use)."""
    idx, rows, first_row = _sheet_rows(ws)
    counts = {"accepted": 0, "left_blank": 0, "skipped_no_ai_text": 0, "skipped_already_typed": 0,
              "skipped_already_decided": 0, "no_judgment": 0}
    if "use_ai_description" not in idx or "ai_description" not in idx:
        return counts
    for i, row in enumerate(rows):
        row_num = first_row + i
        ai_text = row[idx["ai_description"]]
        if not ai_text:
            counts["skipped_no_ai_text"] += 1
            continue
        if row[idx["use_ai_description"]] not in (None, ""):  # decided before -- TRUE or FALSE
            counts["skipped_already_decided"] += 1
            continue
        exported = row[idx["_business_description_exported"]] if "_business_description_exported" in idx else row[idx.get("business_description", -1)]
        if exported:  # a human (or a prior accept) already put real text here -- don't second-guess it
            counts["skipped_already_typed"] += 1
            continue
        label = row[idx["table_name"]] if "table_name" in idx else row[idx.get("table_id", 0)]
        if "column_name" in idx:
            label = f"{label}.{row[idx['column_name']]}"
        brief = _briefing(tenant_id, "review_descriptions")
        result = _ask_llm(tenant_id, _DESCRIPTION_PROMPT,
                          (brief + "\n\n" if brief else "") + f"{sheet_label} '{label}'. AI description: {ai_text}",
                          "auto_review_descriptions", manifest={"engagement_briefing": bool(brief)})
        if not result:
            counts["no_judgment"] += 1
            continue
        accept = result["decision"] == "approve"
        print(f"    {sheet_label} '{label}' -> {'accept' if accept else 'leave for human'} ({result.get('reason', '')})")
        if not dry_run:
            # "leave for a human" is RECORDED as FALSE (apply reads FALSE exactly like a blank:
            # not accepted), so a resumed review does not judge the row again.
            _write_cell(ws, idx, row_num, "use_ai_description", bool(accept))
            if saver:
                saver.row_done()
        counts["accepted" if accept else "left_blank"] += 1
    return counts


def run(file_path: str, tenant_id: str, dry_run: bool = False) -> Dict[str, Any]:
    if not governance.llm_call_allowed(tenant_id, requires_samples=False):
        return {"status": "declined", "reason": "llm_mode is DISABLED for this tenant."}

    wb = load_workbook(file_path)
    summary: Dict[str, Any] = {"status": "success", "sheets": {}}
    saver = _Saver(wb, file_path, dry_run)  # saved as it goes, and after each sheet

    for sheet, label, review in (
            (GLOSSARY_SHEET, f"Reviewing '{GLOSSARY_SHEET}'...", lambda ws: review_glossary(ws, tenant_id, dry_run, saver)),
            (MAPPINGS_SHEET, f"Reviewing '{MAPPINGS_SHEET}'...", lambda ws: review_mappings(ws, tenant_id, dry_run, saver)),
            (RULES_SHEET, f"Reviewing '{RULES_SHEET}'...", lambda ws: review_rules(ws, tenant_id, dry_run, saver)),
            (METRICS_SHEET, f"Reviewing '{METRICS_SHEET}'...", lambda ws: review_metrics(ws, tenant_id, dry_run, saver)),
            (FACTS_SHEET, f"Reviewing '{FACTS_SHEET}'...", lambda ws: review_facts(ws, tenant_id, dry_run, saver)),
            (TABLES_SHEET, f"Reviewing '{TABLES_SHEET}' AI descriptions...",
             lambda ws: review_ai_descriptions(ws, tenant_id, "Table", dry_run, saver)),
            (COLUMNS_SHEET, f"Reviewing '{COLUMNS_SHEET}' AI descriptions...",
             lambda ws: review_ai_descriptions(ws, tenant_id, "Column", dry_run, saver))):
        if sheet in wb.sheetnames:
            print(label)
            summary["sheets"][sheet] = review(wb[sheet])
            saver.save()

    if not dry_run:
        saver.save()
        print(f"\nSaved decisions back to {file_path}")
    else:
        print("\n--dry-run: workbook NOT modified.")

    print(json.dumps(summary, indent=2))
    return summary


def _parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Autonomously review a review_template.xlsx workbook via LLM judgment (no prompts).")
    parser.add_argument("--file", required=True, help="Path to the generated .xlsx (edited in place).")
    parser.add_argument("--tenant-id", required=True)
    parser.add_argument("--dry-run", action="store_true", help="Print judgments; do not write them or save the file.")
    return parser.parse_args(argv)


def main(argv=None) -> int:
    args = _parse_args(argv)
    result = run(args.file, args.tenant_id, args.dry_run)
    return 0 if result["status"] == "success" else 1


if __name__ == "__main__":
    sys.exit(main())
