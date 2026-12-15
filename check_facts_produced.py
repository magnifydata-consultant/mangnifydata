"""
check_facts_produced.py. Real gap: `Invoke-ScriptStep`
in run_implementation.ps1 marks a step "success" purely on process EXIT
CODE. `facts_layer.py --job profile/metric/analytical` all exit 0 whether
they created 500 facts or 0 -- so the orchestrator's state file can say
"already completed" for a step that produced NOTHING, and a later reset
(reset_metadata.py, or a raw DB wipe) that empties intelligence_fact
leaves that "success" sitting there forever, invisible, until someone
notices the table is empty by hand.

This is a VISIBILITY check, not a gate: it prints real counts and exits 2
(never 1 -- never a hard failure) when the total is 0, so a caller that
checks the return code can tell "ran, found nothing" apart from "ran,
found real facts" without parsing printed text.: the
exit code used to always be 0 regardless -- both orchestrators piped this
script's entire output to null (`| Out-Null` in the .ps1 version), so even
the PRINTED warning was never actually seen; the exit code is what fixed
that, not a louder print statement alone. Deliberately does not fail the
run -- a tenant can legitimately have zero eligible columns for some fact
types, and this script has no governance context of its own to tell
"legitimately zero" from "something's wrong." A human reading the log is
the actual judge; this makes sure they CAN see it, and now that the
orchestrators act on the exit code too, a genuinely empty result is
recorded as "success_empty" rather than indistinguishable "success."

Usage: python check_facts_produced.py --tenant-id <tenant>
"""
from __future__ import annotations

import argparse
import sys

import database


def counts(tenant_id: str):
    rows = database.fetch_all(
        "SELECT fact_type, fact_subtype, COUNT(*) AS n, "
        "COUNT(*) FILTER (WHERE is_reviewed) AS reviewed, "
        "COUNT(*) FILTER (WHERE embedding_vector IS NOT NULL) AS embedded "
        "FROM intelligence_fact WHERE tenant_id = :tid AND active_flag = TRUE "
        "GROUP BY 1, 2 ORDER BY 1, 2",
        {"tid": tenant_id},
    )
    total = sum(r["n"] for r in rows)
    return rows, total


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="Print real intelligence_fact counts (visibility, never fails the run).")
    p.add_argument("--tenant-id", required=True)
    args = p.parse_args(argv)

    rows, total = counts(args.tenant_id)
    print(f"\n=== intelligence_fact check for '{args.tenant_id}' ===")
    if total == 0:
        print("*** WARNING: 0 active facts of ANY type. ***")
        print("*** If facts were extracted before, this usually means either: ***")
        print("***   1) reset_metadata.py (or a manual reset) cleared the table since, and this")
        print("***      run's state file still thinks the extraction step already succeeded, or")
        print("***   2) governance approval (ai_eligible) was revoked on every relevant table/column, or")
        print("***   3) this is a genuinely fresh tenant and extraction hasn't produced anything yet ***")
        print("*** because nothing is AI-eligible/confirmed. Check governed_context_table/_column, ***")
        print("*** confirmed metrics, and this run's own log above for the actual counts each step reported. ***")
    else:
        for r in rows:
            flag = "" if r["reviewed"] == r["n"] else f"  ({r['n'] - r['reviewed']} awaiting review)"
            print(f"  {r['fact_type']:<12} {r['fact_subtype']:<16} {r['n']:>5} total, "
                  f"{r['embedded']:>5} embedded{flag}")
        print(f"  TOTAL: {total}")
    print("=== end check ===\n")
    # exit 2 (never 1 -- this still never counts as a
    # hard FAILURE the orchestrator retries or blocks on) when total == 0,
    # so a caller that actually looks at the return code -- unlike the
    # `| Out-Null` that was silently discarding this script's entire
    # output in both orchestrators until -- can tell "ran, found
    # nothing" apart from "ran, found real facts" without parsing text.
    return 2 if total == 0 else 0


if __name__ == "__main__":
    sys.exit(main())
