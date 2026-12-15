"""
apply_governance_policy.py. Round 1's automated
counterpart in the LLM-driven implementation flow: sets AI-usage
approval flags in bulk on an already-generated review_template.xlsx.

Deliberately NOT part of auto_review_template.py, and deliberately NOT
an LLM judgment call: which columns may ever be touched by an AI is a
SECURITY decision (this project is secure-by-default)
not a content-quality question an LLM should improvise per column. This
script applies one explicit, auditable, deterministic POLICY instead --
stated here in full, not hidden in a prompt:

    A column is approved for `ai_approved_analytics` and
    `ai_approved_nl2sql` when its `classification` is Public or Internal
    (i.e. NOT Confidential or Restricted).: it is ALSO
    approved for `ai_approved_description_generation` (a few REAL values may
    be shown to the AI -- descriptions, the consultant) under a STRICTER rule:
    only when it is approved above AND has no `pii_category` -- values are
    more sensitive than names and statistics, so personal data never shows
    its values, even with --include-restricted. Values still reach an AI only
    when the workspace also has sample-data consent. `ai_approved_rag` is left
    FALSE for everything (document/RAG retrieval isn't built yet --
    approving it would do nothing except leave a stale TRUE sitting
    around). A table's `active` (onboarding) flag is set TRUE for every
    discovered table -- this flow assumes full onboarding; narrow it
    by hand first if that's not what's wanted for a given run.

This is the same "policy over guesswork" posture established for
the retrieval-confidence floor and #4 established for governance itself
-- a security boundary should be a stated rule you can point to, not an
LLM's best guess repeated per row.

Usage:
    python apply_governance_policy.py --file /app/review_workbooks/round1.xlsx
    python apply_governance_policy.py --file ... --dry-run
    python apply_governance_policy.py --file ... --include-restricted   # override, rarely wanted
"""
from __future__ import annotations

import argparse
import sys
from typing import Any, Dict, List, Tuple

from openpyxl import load_workbook

import security

TABLES_SHEET = "Tables"
COLUMNS_SHEET = "Columns"
_SENSITIVE_CLASSIFICATIONS = {"Confidential", "Restricted"}


def _sheet_rows(ws) -> Tuple[Dict[str, int], List[List[Any]], int]:
    headers = [c.value for c in next(ws.iter_rows(min_row=1, max_row=1))]
    idx = {h: i for i, h in enumerate(headers) if h is not None}
    rows = [list(r) for r in ws.iter_rows(min_row=2, values_only=True)]
    return idx, rows, 2


def apply_policy(file_path: str, dry_run: bool = False, include_restricted: bool = False) -> Dict[str, int]:
    wb = load_workbook(file_path)
    counts = {"tables_onboarded": 0, "columns_approved": 0, "columns_left_restricted": 0,
              "values_allowed": 0, "values_withheld_pii": 0}

    if TABLES_SHEET in wb.sheetnames:
        ws = wb[TABLES_SHEET]
        idx, rows, first_row = _sheet_rows(ws)
        for i, row in enumerate(rows):
            row_num = first_row + i
            print(f"  onboard table: {row[idx.get('table_name', 0)]}")
            if not dry_run:
                ws.cell(row=row_num, column=idx["active"] + 1).value = True
            counts["tables_onboarded"] += 1

    if COLUMNS_SHEET in wb.sheetnames:
        ws = wb[COLUMNS_SHEET]
        idx, rows, first_row = _sheet_rows(ws)
        for i, row in enumerate(rows):
            row_num = first_row + i
            classification = row[idx.get("classification", -1)] if "classification" in idx else None
            # an unknown class value fails closed -- sensitive, left for a person to approve
            sensitive = security.effective_level(classification) in _SENSITIVE_CLASSIFICATIONS
            approve = include_restricted or not sensitive
            label = f"{row[idx.get('table_name', 0)]}.{row[idx.get('column_name', 0)]}"
            if approve:
                pii = str(row[idx["pii_category"]] or "").strip() if "pii_category" in idx else ""
                values_ok = not sensitive and not pii  # stricter than the approval itself
                print(f"  approve (analytics+nl2sql{'+values' if values_ok else ''}): {label} "
                      f"[{classification or 'unclassified'}{', PII: ' + pii if pii else ''}]")
                if not dry_run:
                    ws.cell(row=row_num, column=idx["ai_approved_analytics"] + 1).value = True
                    ws.cell(row=row_num, column=idx["ai_approved_nl2sql"] + 1).value = True
                    if "ai_approved_description_generation" in idx:
                        ws.cell(row=row_num, column=idx["ai_approved_description_generation"] + 1).value = values_ok
                counts["columns_approved"] += 1
                counts["values_allowed" if values_ok else "values_withheld_pii"] += 1
            else:
                print(f"  LEFT UNAPPROVED (sensitive): {label} [{classification}]")
                counts["columns_left_restricted"] += 1

    if not dry_run:
        wb.save(file_path)
        print(f"\nSaved policy decisions to {file_path}")
    else:
        print("\n--dry-run: workbook NOT modified.")
    print(counts)
    return counts


def _parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Apply the deterministic bulk AI-approval policy to a review_template.xlsx (Round 1).")
    parser.add_argument("--file", required=True)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--include-restricted", action="store_true", help="Also approve Confidential/Restricted columns -- rarely wanted, off by default.")
    return parser.parse_args(argv)


def main(argv=None) -> int:
    args = _parse_args(argv)
    apply_policy(args.file, args.dry_run, args.include_restricted)
    return 0


if __name__ == "__main__":
    sys.exit(main())
