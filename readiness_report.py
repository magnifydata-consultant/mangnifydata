"""
readiness_report.py: SAR-17 part 2 -- one tenant assessment from evidence to document.

prepare(tenant, cutoff, by) -> (facts, tables, assessment_id)
  1. load the APPROVED rubric (readiness.load_rubric: refuses unapproved / altered / failing ones)
  2. collect the evidence as at the cut-off (readiness_evidence.collect)
  3. evaluate (readiness.evaluate -- pure)
  4. store the assessment ONCE, immutable (readiness_assessment), with cut-off and generation time apart
  5. turn it into the document's facts (one Derived result per dimension, scope counts, the assessment's fingerprint)
     and tables (overview with current vs target and gap, every condition, what to fix next, drill-down, scope)
Targets come only from the customer's answers to the four target questions; a gap is shown only when both
sides are established; a target this edition cannot assess is said so, naming the blocking condition.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

import database
import question_register
import readiness
import readiness_evidence
from doc_model import Fact

PILOT_NOTE = ("Pilot: the thresholds are MagnifyData's own choices and are being checked on real data before "
              "release (DECISIONS.md #482).")


def _target(answers: Dict[str, Any], dim: Dict[str, Any]) -> Optional[int]:
    tq = dim.get("target_question") or {}
    a = answers.get(tq.get("topic") or "")
    if not a or a["kind"] == "dont_know" or a["review_due"]:
        return None
    text = str(a.get("text") or "")
    return int(text.split()[-1]) if text.startswith("Level ") and text.split()[-1].isdigit() else None


def _target_text(answers, dim) -> str:
    tq = dim.get("target_question") or {}
    a = answers.get(tq.get("topic") or "")
    if not a:
        return "not set"
    if a["kind"] == "dont_know":
        return "not set (don't know)"
    if a["review_due"]:
        return "not set (the answer is due for review)"
    return str(a.get("text"))


def _gap(rubric, dim, d, answers) -> str:
    if not dim.get("assessed_in_v1"):
        return "--"
    tgt = _target(answers, dim)
    if tgt is None:
        return "Target not set"
    blocked = [r["id"] for r in d["conditions"] if r["level"] <= tgt and r["reasons"]["primary"] == "no_evidence_source"]
    if blocked:
        return f"Level {tgt} cannot be established in this edition ({', '.join(blocked)})"
    if d["level"] is None:
        return "Cannot be determined"
    return "Target reached" if d["level"] >= tgt else f"Level {d['level']} -> Level {tgt}"


def prepare(tenant_id: str, cutoff: datetime, now_iso: str, by: Optional[str] = None
            ) -> Tuple[Dict[str, Fact], Dict[str, List[Dict[str, Any]]], int]:
    rubric = readiness.load_rubric()
    ev = readiness_evidence.collect(tenant_id, cutoff)
    res = readiness.evaluate(rubric, ev["inputs"])
    fp_payload = {"scope": ev["scope"], "inputs": ev["inputs"], "results": res, "largely_empty": ev["largely_empty"]}
    fingerprint = hashlib.sha256(json.dumps(fp_payload, sort_keys=True, default=str).encode()).hexdigest()[:16]
    same = database.fetch_one("SELECT assessment_id, fingerprint FROM readiness_assessment WHERE tenant_id = :t "
                              "ORDER BY generated_at DESC, assessment_id DESC LIMIT 1", {"t": tenant_id})
    if same and same["fingerprint"] == fingerprint:   # unchanged evidence: the stored assessment stands
        aid = same["assessment_id"]
    else:
        from sqlalchemy import text
        with database.get_session() as conn:            # committed (fetch_one would not commit an INSERT)
            aid = conn.execute(text(
                "INSERT INTO readiness_assessment (tenant_id, evidence_cutoff_at, rubric_version, rubric_fingerprint, "
                "evaluator, fingerprint, scope, inputs, snapshot, results, generated_by) VALUES (:t, :cut, :rv, :rf, "
                ":ev, :fp, CAST(:sc AS jsonb), CAST(:i AS jsonb), CAST(:sn AS jsonb), CAST(:r AS jsonb), :by) "
                "RETURNING assessment_id"),
                {"t": tenant_id, "cut": cutoff, "rv": rubric["version"], "rf": rubric["fingerprint"]["value"],
                 "ev": res["evaluator"], "fp": fingerprint, "sc": json.dumps(ev["scope"], default=str),
                 "i": json.dumps(ev["inputs"], default=str), "sn": json.dumps({**ev["snapshot"], "largely_empty": ev["largely_empty"]}, default=str),
                 "r": json.dumps(res, default=str), "by": by}).scalar()
    answers = question_register.current_answers(tenant_id, None)
    dims = {d["id"]: d for d in rubric["dimensions"]}
    scope = {"tenant_id": tenant_id}
    src = {"table": "readiness_assessment", "key": {"assessment_id": aid}, "rules_version": rubric["version"]}
    facts: Dict[str, Fact] = {}
    for d in res["dimensions"]:
        facts[f"result_{d['dimension']}"] = Fact(
            fact_key=f"result_{d['dimension']}", value=d["status"], label="Derived", unit=None, scope=dict(scope),
            observed_at=now_iso, source=src,
            formula=f"O4 rubric {rubric['version']} ({rubric['fingerprint']['value'][:12]}...), evaluator "
                    f"{res['evaluator']}: strict cumulative levels (DECISIONS.md #472-#474)",
            input_fact_ids=[r["id"] for r in d["conditions"]] or ["no condition in this edition"])
    snap = ev["snapshot"]
    facts["scope_tables"] = Fact(fact_key="scope_tables", value=snap["tables"], label="Observed", unit="tables",
                                 scope=dict(scope), observed_at=now_iso, source={"table": "table_metadata",
                                                                               "key": {"tenant_id": tenant_id}})
    facts["scope_connections"] = Fact(fact_key="scope_connections", value=len(snap["sources"]), label="Observed",
                                      unit="source connections", scope=dict(scope), observed_at=now_iso,
                                      source={"table": "connection_metadata", "key": {"tenant_id": tenant_id}})
    facts["scope_fresh_profiles"] = Fact(fact_key="scope_fresh_profiles", value=snap["fresh_profiles"],
                                         label="Measured", unit="tables", scope=dict(scope), observed_at=now_iso,
                                         source={"table": "table_profile", "key": {"tenant_id": tenant_id},
                                                 "rules_version": "profiled within 30 days of the cut-off"})
    facts["assessment_fingerprint"] = Fact(
        fact_key="assessment_fingerprint", value=fingerprint, label="Derived", unit=None, scope=dict(scope),
        observed_at=now_iso, source=src, formula="SHA-256 over the scope, the evaluator's inputs and the results",
        input_fact_ids=["readiness_assessment"])

    overview, conds, fixes, drills, full = [], [], [], [], []
    for d in res["dimensions"]:
        dim = dims[d["dimension"]]
        b = d.get("blockers") or {}
        overview.append({"Dimension": d["name"], "Current result": d["status"],
                         "Target": _target_text(answers, dim) if dim.get("assessed_in_v1") else "--",
                         "Gap": _gap(rubric, dim, d, answers),
                         "Blocks the next level": "; ".join(
                             ([f"not met: {', '.join(b['not_met'])}"] if b.get("not_met") else [])
                             + ([f"not assessable: {', '.join(b['not_assessable'])}"] if b.get("not_assessable") else [])
                             + (["no condition introduced at that level is met"] if b.get("no_condition_met") else []))
                         or "--",
                         "Not applicable": ", ".join(d.get("not_applicable") or []) or "--"})
        for r in d["conditions"]:
            calc = r["calculation"]
            if calc["type"] == "fraction" and "denominator" not in calc:
                shown = "not computed"
            elif calc["type"] == "fraction":
                shown = (f"{calc['numerator']} of {calc['denominator']}"
                         + (f" ({calc['display_percent']}%)" if "display_percent" in calc else "")
                         + "; needs " + {">=": "at least", "<=": "at most", "==": "exactly"}[calc["operator"]]
                         + f" {calc['threshold']}")
            elif calc["type"] in ("at_least_one", "none"):
                shown = f"{calc.get('count')} found (population {calc.get('population')})"
            elif calc["type"] == "all_and_none":
                shown = f"{calc.get('all_numerator')} of {calc.get('all_denominator')} checked; {calc.get('none_count')} conflicts"
            else:
                shown = calc.get("predicate") or "--"
            conds.append({"Id": r["id"], "Dimension": d["name"], "Level": r["level"], "Condition": r["text"],
                          "Outcome": r["outcome"], "Calculation": shown,
                          "Reason": (r["reasons"]["primary"] + (" (+ " + ", ".join(r["reasons"]["additional"]) + ")"
                                                                if r["reasons"]["additional"] else ""))
                          if r["reasons"]["primary"] else "--"})
            if r["drill_down"]["total"]:
                drills.append({"Id": r["id"], "Items": r["drill_down"]["total"],
                               "First items": ", ".join(r["drill_down"]["shown"]),
                               "Complete list": "in section 7" if r["drill_down"]["total"] > 20 else "shown"})
                # the COMPLETE list belongs in the document (appendix and exports), deterministic order
                full.extend({"Id": r["id"], "No.": i + 1, "Item": item}
                            for i, item in enumerate(r.get("drill_down_all") or []))
        # what to fix next: the blockers of the next level, ordered by level then condition id
        nxt = b.get("level")
        for r in d["conditions"]:
            if nxt and r["level"] == nxt and r["recommendation"] and r["outcome"] in ("Not met", "Not assessable"):
                fixes.append({"Dimension": d["name"], "Condition": r["id"],
                              "Kind": {"practice": "Practice action", "evidence": "Evidence action",
                                       "limitation": "Edition limitation"}[r["recommendation"]["kind"]],
                              "Recommendation": r["recommendation"]["text"]})
    tables = {"readiness_overview": overview, "readiness_conditions": conds, "readiness_fix_next": fixes,
              "readiness_drill_down": drills, "readiness_scope": ev["scope"],
              "readiness_largely_empty": ev["largely_empty"], "readiness_drill_down_full": full}
    return facts, tables, aid
