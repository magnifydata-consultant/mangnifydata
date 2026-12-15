"""
reference_metric_pack.py -- DECISIONS.md #206, Part 1 of 2.

Loads and reports on the "instruction set" (reference_pack_instructions) that
the future generator (Part 2, next session) will read alongside a pack's own
STANDARDIZED glossary terms (#203) to draft candidate reference metrics and
analyses. This module does NOT generate anything and does NOT call an LLM --
it is the loader/reporting half only, mirroring reference_glossary.py's own
split between "load platform content" and "link_reference_glossary.py does
the LLM work".

Idempotent the same way reference_glossary.py's load_pack() is: an
instructions load compares against what's already stored and reports
created/updated/unchanged rather than blindly overwriting.

reference_metric / reference_analysis rows themselves (once Part 2 writes
them) follow the exact same standard-gate pattern as reference_glossary_term
(#203): standard_status defaults 'pending', authored_content holds the input,
and a schema trigger resets standard_status to 'pending' on any outside edit.
This module's list_* functions are read-only reporting, useful today for
`--report` even with zero rows.

CLI:
  python reference_metric_pack.py load-instructions --pack hr --kind metric --file reference_pack_instructions/hr_metrics.md --version 1.0
  python reference_metric_pack.py show-instructions --pack hr --kind metric
  python reference_metric_pack.py report [--pack hr]
"""
from __future__ import annotations

import argparse
import sys
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import database

KINDS = ("metric", "analysis")


# ---------------------------------------------------------------------------
# Instructions
# ---------------------------------------------------------------------------
def load_instructions(pack_id: str, kind: str, text: str, version: str) -> Dict[str, str]:
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {KINDS}")
    if not database.fetch_one("SELECT 1 FROM reference_glossary_pack WHERE pack_id = :p", {"p": pack_id}):
        raise ValueError(f"reference pack '{pack_id}' not found -- load it first (reference_glossary.py load)")
    text = text.strip()
    existing = database.fetch_one(
        "SELECT instructions, version FROM reference_pack_instructions WHERE pack_id = :p AND kind = :k",
        {"p": pack_id, "k": kind})
    if existing and existing["instructions"] == text and existing["version"] == version:
        return {"result": "unchanged"}
    now = datetime.now(timezone.utc)
    database.execute(
        """
        INSERT INTO reference_pack_instructions (pack_id, kind, instructions, version, updated_at)
        VALUES (:p, :k, :text, :v, :now)
        ON CONFLICT (pack_id, kind) DO UPDATE SET
            instructions = EXCLUDED.instructions, version = EXCLUDED.version, updated_at = EXCLUDED.updated_at
        """, {"p": pack_id, "k": kind, "text": text, "v": version, "now": now})
    return {"result": "created" if existing is None else "updated"}


def load_instructions_file(pack_id: str, kind: str, path: str, version: str) -> Dict[str, str]:
    with open(path, encoding="utf-8") as f:
        return load_instructions(pack_id, kind, f.read(), version)


def get_instructions(pack_id: str, kind: str) -> Optional[Dict[str, Any]]:
    return database.fetch_one(
        "SELECT * FROM reference_pack_instructions WHERE pack_id = :p AND kind = :k", {"p": pack_id, "k": kind})


def list_instructions() -> List[Dict[str, Any]]:
    return database.fetch_all(
        """
        SELECT i.pack_id, p.domain, i.kind, i.version, length(i.instructions) AS chars, i.updated_at
        FROM reference_pack_instructions i JOIN reference_glossary_pack p ON p.pack_id = i.pack_id
        ORDER BY i.pack_id, i.kind
        """)


# ---------------------------------------------------------------------------
# Reporting (reference_metric / reference_analysis -- Part 2 writes rows)
# ---------------------------------------------------------------------------
def list_reference_metrics(pack_id: Optional[str] = None) -> List[Dict[str, Any]]:
    # DECISIONS.md #208: standardized_by shown so it's visible at a glance
    # which rows were written by an LLM (and which model) vs. deterministic
    # fixes -- the "mark" that keeps a future run from re-touching them.
    return database.fetch_all(
        "SELECT ref_metric_id, pack_id, name, standard_status, standardized_by, required_term_ids FROM reference_metric "
        "WHERE active_flag = TRUE AND (CAST(:p AS TEXT) IS NULL OR pack_id = :p) ORDER BY pack_id, name",
        {"p": pack_id})


def list_reference_analyses(pack_id: Optional[str] = None) -> List[Dict[str, Any]]:
    return database.fetch_all(
        "SELECT ref_analysis_id, pack_id, name, standard_status, standardized_by, dimension_term_id, measure_term_id "
        "FROM reference_analysis WHERE active_flag = TRUE AND (CAST(:p AS TEXT) IS NULL OR pack_id = :p) "
        "ORDER BY pack_id, name",
        {"p": pack_id})


def report(pack_id: Optional[str] = None) -> None:
    instr = list_instructions()
    if pack_id:
        instr = [i for i in instr if i["pack_id"] == pack_id]
    print("Instructions:")
    if not instr:
        print("  none loaded.")
    for i in instr:
        print(f"  {i['pack_id']:12s} {i['kind']:9s} v{i['version']}  ({i['chars']} chars, updated {i['updated_at']})")

    metrics = list_reference_metrics(pack_id)
    print(f"\nReference metrics: {len(metrics)}")
    for m in metrics:
        print(f"  {m['standard_status']:16s} {m['ref_metric_id']:30s} {m['name']}  (by {m.get('standardized_by') or 'n/a'})"
              f"  needs: {m['required_term_ids']}")

    analyses = list_reference_analyses(pack_id)
    print(f"\nReference analyses: {len(analyses)}")
    for a in analyses:
        measure = a["measure_term_id"] or "(count)"
        print(f"  {a['standard_status']:16s} {a['ref_analysis_id']:30s} {a['name']}  (by {a.get('standardized_by') or 'n/a'})"
              f"  {measure} by {a['dimension_term_id']}")

    if not metrics and not analyses:
        print("\nNo reference metrics or analyses yet -- Part 2 (the generator) is next-session work (DECISIONS.md #206).")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def content_readiness(pack_id: Optional[str] = None) -> List[Dict[str, Any]]:
    """DECISIONS.md #218: "is the glossary good enough to generate good
    metrics and analyses" -- checked empirically, not asserted. A different
    question from #203's standardization gate: a term can be a perfectly
    standardized, well-formed glossary entry and STILL be sitting unused by
    the metric/analysis layer, either because generation hasn't gotten to
    it yet or a run silently under-produced (#217). Mirrors #202's own
    glossary-coverage concept one layer up: not "does a column have a
    term", but "does a good term actually have a metric or analysis built
    from it yet".

    Per pack: how many STANDARDIZED numeric terms exist (candidate
    measures) vs. how many are referenced by at least one active reference
    metric's required_term_ids; and how many standardized terms overall
    (any data_kind -- a dimension can be text/identifier/date, not just
    numeric) are referenced as a dimension or measure by at least one
    active reference analysis.
    """
    packs = database.fetch_all(
        "SELECT pack_id FROM reference_glossary_pack WHERE active_flag = TRUE "
        "AND (CAST(:p AS TEXT) IS NULL OR pack_id = :p) ORDER BY pack_id", {"p": pack_id})
    out = []
    for p in packs:
        pid = p["pack_id"]
        numeric_ids = {r["ref_term_id"] for r in database.fetch_all(
            "SELECT ref_term_id FROM reference_glossary_term WHERE pack_id = :p AND active_flag = TRUE "
            "AND standard_status = 'standardized' AND data_kind = 'numeric'", {"p": pid})}
        all_std_ids = {r["ref_term_id"] for r in database.fetch_all(
            "SELECT ref_term_id FROM reference_glossary_term WHERE pack_id = :p AND active_flag = TRUE "
            "AND standard_status = 'standardized'", {"p": pid})}
        used_in_metric = {r["term_id"] for r in database.fetch_all(
            "SELECT DISTINCT unnest(required_term_ids) AS term_id FROM reference_metric "
            "WHERE pack_id = :p AND active_flag = TRUE", {"p": pid})}
        used_in_analysis = {r["term_id"] for r in database.fetch_all(
            "SELECT dimension_term_id AS term_id FROM reference_analysis WHERE pack_id = :p AND active_flag = TRUE "
            "UNION SELECT measure_term_id FROM reference_analysis "
            "WHERE pack_id = :p AND active_flag = TRUE AND measure_term_id IS NOT NULL", {"p": pid})}
        out.append({
            "pack_id": pid, "numeric_terms": len(numeric_ids),
            "numeric_used_in_metric": len(numeric_ids & used_in_metric),
            "unused_numeric_terms": sorted(numeric_ids - used_in_metric),
            "standardized_terms": len(all_std_ids), "used_in_analysis": len(all_std_ids & used_in_analysis),
        })
    return out


def print_content_readiness(pack_id: Optional[str] = None) -> None:
    for r in content_readiness(pack_id):
        if r["numeric_terms"] == 0 and r["standardized_terms"] == 0:
            continue
        m_pct = 100.0 * r["numeric_used_in_metric"] / r["numeric_terms"] if r["numeric_terms"] else 0.0
        a_pct = 100.0 * r["used_in_analysis"] / r["standardized_terms"] if r["standardized_terms"] else 0.0
        print(f"{r['pack_id']:24s} metrics: {r['numeric_used_in_metric']}/{r['numeric_terms']} numeric terms used "
             f"({m_pct:.0f}%)   analyses: {r['used_in_analysis']}/{r['standardized_terms']} standardized terms used ({a_pct:.0f}%)")
        if r["unused_numeric_terms"]:
            shown = ", ".join(r["unused_numeric_terms"][:15])
            more = f" ... and {len(r['unused_numeric_terms']) - 15} more" if len(r["unused_numeric_terms"]) > 15 else ""
            print(f"  numeric terms with NO metric yet: {shown}{more}")


def tenant_bound_report(tenant_id: str, pack_id: Optional[str] = None) -> Dict[str, List[Dict[str, Any]]]:
    """DECISIONS.md #222: "which of the pre-built metrics/analyses are
    actually bound" for a real tenant -- the metric/analysis counterpart
    to reference_glossary.adopted_terms_report(). Metrics come from
    metric_metadata WHERE metric_source='reference' (#207); analyses come
    from intelligence_fact WHERE reference_analysis_id IS NOT NULL (#207's
    tagging, not a new fact)."""
    metrics = database.fetch_all(
        """
        SELECT m.metric_id, m.metric_name, m.reference_metric_id, rm.pack_id, t.table_name,
               m.is_reviewed, m.ai_eligible, m.reviewed_by, m.reviewed_at
        FROM metric_metadata m
        JOIN reference_metric rm ON rm.ref_metric_id = m.reference_metric_id
        JOIN table_metadata t ON t.table_id = m.base_table_id
        WHERE m.tenant_id = :tid AND m.metric_source = 'reference' AND m.active_flag = TRUE
          AND (CAST(:pack AS TEXT) IS NULL OR rm.pack_id = :pack)
        ORDER BY rm.pack_id, m.metric_name
        """, {"tid": tenant_id, "pack": pack_id})
    analyses = database.fetch_all(
        """
        SELECT f.fact_id, f.reference_analysis_id, ra.pack_id, ra.name, t.table_name,
               f.is_reviewed, f.reviewed_by, f.reviewed_at
        FROM intelligence_fact f
        JOIN reference_analysis ra ON ra.ref_analysis_id = f.reference_analysis_id
        LEFT JOIN intelligence_fact_source s ON s.fact_id = f.fact_id AND s.role = 'profile_source'
        LEFT JOIN table_metadata t ON t.table_id = s.table_id
        WHERE f.tenant_id = :tid AND f.reference_analysis_id IS NOT NULL AND f.active_flag = TRUE
          AND (CAST(:pack AS TEXT) IS NULL OR ra.pack_id = :pack)
        ORDER BY ra.pack_id, ra.name
        """, {"tid": tenant_id, "pack": pack_id})
    return {"metrics": metrics, "analyses": analyses}


def print_tenant_bound_report(tenant_id: str, pack_id: Optional[str] = None) -> None:
    r = tenant_bound_report(tenant_id, pack_id)
    print(f"Bound reference metrics: {len(r['metrics'])}")
    for m in r["metrics"]:
        rev = "confirmed" if m["is_reviewed"] and m["ai_eligible"] else ("reviewed, not computable" if m["is_reviewed"] else "pending review")
        print(f"  {m['pack_id']:16s} {m['metric_name']:32s} -> {m['table_name']:24s} ({rev})")
    print(f"\nBound reference analyses (tagged as recommended on an existing fact): {len(r['analyses'])}")
    for a in r["analyses"]:
        rev = "reviewed" if a["is_reviewed"] else "pending review"
        print(f"  {a['pack_id']:16s} {a['name']:32s} -> {a['table_name'] or '?':24s} ({rev})")
    if not r["metrics"] and not r["analyses"]:
        print("\nNothing bound yet for this tenant -- run bind_reference_metrics.py / bind_reference_analyses.py "
             "(needs CONFIRMED glossary links first, #197).")


def _parse_args(argv=None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Reference metric/analysis instruction packs (DECISIONS.md #206, Part 1).")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("load-instructions")
    s.add_argument("--pack", required=True)
    s.add_argument("--kind", required=True, choices=KINDS)
    s.add_argument("--file", required=True)
    s.add_argument("--version", required=True)

    s = sub.add_parser("show-instructions")
    s.add_argument("--pack", required=True)
    s.add_argument("--kind", required=True, choices=KINDS)

    s = sub.add_parser("report")
    s.add_argument("--pack", default=None)

    s = sub.add_parser("readiness")
    s.add_argument("--pack", default=None)

    s = sub.add_parser("bound")
    s.add_argument("--tenant-id", required=True)
    s.add_argument("--pack", default=None)

    return p.parse_args(argv)


def main(argv=None) -> int:
    a = _parse_args(argv)
    if a.cmd == "load-instructions":
        result = load_instructions_file(a.pack, a.kind, a.file, a.version)
        print(f"{a.pack}/{a.kind}: {result['result']}")
    elif a.cmd == "show-instructions":
        row = get_instructions(a.pack, a.kind)
        if row is None:
            print(f"No instructions loaded for {a.pack}/{a.kind}.")
        else:
            print(f"{a.pack}/{a.kind} v{row['version']} (updated {row['updated_at']}):\n\n{row['instructions']}")
    elif a.cmd == "report":
        report(a.pack)
    elif a.cmd == "readiness":
        print_content_readiness(a.pack)
    elif a.cmd == "bound":
        print_tenant_bound_report(a.tenant_id, a.pack)
    return 0


if __name__ == "__main__":
    sys.exit(main())
