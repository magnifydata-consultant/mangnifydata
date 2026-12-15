"""
bind_reference_analyses.py -- DECISIONS.md #206/#207, Part 2 (binding half).
A ScriptStep in implementation_runner.STEPS, run alongside bind_reference_metrics.py,
after Round 2.

Unlike a metric, an analysis never CREATES anything: Job 3a
(facts_layer.extract_analytical_facts, #170) already enumerates every
structurally valid (dimension, measure) combination for a table and computes
count/sum/avg/min/max together in ONE Analytical Fact per combination. A
reference analysis says which of those combinations is business-relevant --
binding TAGS the existing fact (facts_layer.get_analytical_fact(), added for
this) as recommended and records which reference_analysis it came from. It
never computes a new fact and never re-opens review on one that already went
through it (principle #21: plug into the existing pool, don't add an
execution path).

If Job 3a hasn't produced the fact yet -- the column isn't eligible as a
dimension/measure, or Job 3a simply hasn't run for this table -- that is
reported as a gap, not treated as an error and not triggered automatically.

CLI:
  python bind_reference_analyses.py --tenant-id T [--connection-id C] [--dry-run]
"""
from __future__ import annotations

import argparse
import sys
from typing import Any, Dict, List, Optional

import database
import facts_layer
import reference_glossary
from bind_reference_metrics import confirmed_column_for_term


def plan_table(tenant_id: str, table: Dict[str, Any], analyses_by_pack: Dict[str, List[Dict[str, Any]]]) -> Dict[str, Any]:
    plan = {"table": table, "taggable": [], "skipped": []}
    packs = reference_glossary.effective_packs_for_table(tenant_id, table["table_id"])
    for pack_id in packs["pack_ids"]:
        for ra in analyses_by_pack.get(pack_id, []):
            dim_col = confirmed_column_for_term(tenant_id, table["table_id"], ra["dimension_term_id"])
            if dim_col is None:
                plan["skipped"].append({"ref_analysis_id": ra["ref_analysis_id"], "name": ra["name"],
                                        "reason": f"no confirmed link on this table for dimension {ra['dimension_term_id']}"})
                continue
            measure_col = None
            if ra["measure_term_id"] is not None:
                measure_col = confirmed_column_for_term(tenant_id, table["table_id"], ra["measure_term_id"])
                if measure_col is None:
                    plan["skipped"].append({"ref_analysis_id": ra["ref_analysis_id"], "name": ra["name"],
                                            "reason": f"no confirmed link on this table for measure {ra['measure_term_id']}"})
                    continue
            fact = facts_layer.get_analytical_fact(tenant_id, table["table_id"], dim_col, measure_col)
            if fact is None:
                plan["skipped"].append({"ref_analysis_id": ra["ref_analysis_id"], "name": ra["name"],
                                        "reason": f"no Analytical Fact yet for {dim_col}"
                                                  f"{'/' + measure_col if measure_col else ''} -- "
                                                  "run facts_layer.py --job analytical for this table, or the "
                                                  "column isn't currently eligible as a dimension/measure"})
                continue
            plan["taggable"].append({"reference_analysis": ra, "fact_id": fact["fact_id"],
                                     "dimension_column": dim_col, "measure_column": measure_col,
                                     "already_tagged_by": fact.get("reference_analysis_id")})
    return plan


def run(tenant_id: str, connection_id: Optional[str] = None, dry_run: bool = False) -> Dict[str, Any]:
    import link_reference_glossary  # local: reuse its table-scoping helper, not a second copy

    summary = {"tables": 0, "tagged": 0, "already_tagged": 0, "retagged_from_other": 0, "skipped": 0,
              "skip_reasons": [], "dry_run": dry_run}
    all_analyses = database.fetch_all(
        "SELECT * FROM reference_analysis WHERE active_flag = TRUE AND standard_status = 'standardized'")
    analyses_by_pack: Dict[str, List[Dict[str, Any]]] = {}
    for ra in all_analyses:
        analyses_by_pack.setdefault(ra["pack_id"], []).append(ra)
    if not analyses_by_pack:
        summary["skip_reasons"].append("no standardized reference analyses exist yet -- run suggest_reference_analyses.py first")
        return summary

    for table in link_reference_glossary._tables_in_scope(tenant_id, connection_id, None):
        plan = plan_table(tenant_id, table, analyses_by_pack)
        if not plan["taggable"] and not plan["skipped"]:
            continue
        summary["tables"] += 1
        for s in plan["skipped"]:
            summary["skipped"] += 1
            summary["skip_reasons"].append(f"{table['table_name']}: {s['name']} -- {s['reason']}")
        for t in plan["taggable"]:
            ra = t["reference_analysis"]
            if t["already_tagged_by"] == ra["ref_analysis_id"]:
                summary["already_tagged"] += 1
                continue
            if t["already_tagged_by"] is not None:
                summary["retagged_from_other"] += 1
            if not dry_run:
                database.execute(
                    "UPDATE intelligence_fact SET reference_analysis_id = :rid, recommended = TRUE WHERE fact_id = :fid",
                    {"rid": ra["ref_analysis_id"], "fid": t["fact_id"]})
            summary["tagged"] += 1
    return summary


def _parse_args(argv=None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Tag existing Analytical Facts as recommended per confirmed glossary links (DECISIONS.md #207).")
    p.add_argument("--tenant-id", required=True)
    p.add_argument("--connection-id", default=None)
    p.add_argument("--dry-run", action="store_true")
    return p.parse_args(argv)


def main(argv=None) -> int:
    a = _parse_args(argv)
    s = run(a.tenant_id, a.connection_id, dry_run=a.dry_run)
    print(f"{'DRY RUN -- ' if s['dry_run'] else ''}{s['tables']} table(s) considered: "
          f"{s['tagged']} fact(s) tagged recommended ({s['retagged_from_other']} re-tagged from a different analysis), "
          f"{s['already_tagged']} already tagged, {s['skipped']} skipped (no matching fact or link).")
    for r in s["skip_reasons"]:
        print(f"  {r}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
