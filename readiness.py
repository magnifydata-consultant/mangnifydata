"""
readiness.py: SAR-17 part 1 -- the approved O4 rubric's LOADER and the EVALUATOR (pure).

  load_rubric() reads doc_templates/rubric/O4-rubric-v1.2.json (v1.0, v1.1 kept as history) and REFUSES it (RubricRejected, a plain
                         sentence) unless: its schema checks pass (C), its content fingerprint recomputes to the
                         stored value (A: SHA-256 over the canonical payload, every top-level key except
                         fingerprint / approval / change_log), it is marked approved by a named person, and the
                         approval names exactly that fingerprint.
  evaluate(rubric, ev)   PURE: the evidence observed at the cut-off (one input per condition, made by the collectors of
                         part 2) -> one result per dimension and per condition, by the approved rules only:
                         typed calculations with exact fractions, the ten reason codes with the rubric's
                         precedence, Type A / B / not population-based, strict cumulative ordered levels
                         with "a level needs a Met condition introduced at that level", fixed-text
                         recommendations with {count} {items} {window_days} {qr} substituted, a deterministic
                         drill-down (first 20 + total). NO overall score, level or label exists anywhere.
                         No model, no I/O.
  engine_capability() the capability map (F4): supported / unsupported / unknown per engine and version.

Condition inputs (``ev[condition_id]``), by measure type -- every input may carry ``reasons`` (reason codes that make
the condition Not assessable), ``evidence`` (provenance records, passed through) and ``items`` (the drill-down: the
population members that kept it from being met):
  fraction                {numerator, denominator, complete}   complete=False on a Type B empty population means the
                                                                 emptiness is not verified
  at_least_one / none     {count, population}
  all_and_none            {all_numerator, all_denominator, none_count}
  declaration             {state: answered | unanswered | review_due, qr, answer}
  declaration_per_source  {sources: [{id, state, qr}]}
  not_assessable_in_edition  (no input needed)
"""
from __future__ import annotations

import hashlib
import json
import re
import os
from fractions import Fraction
from typing import Any, Dict, List, Optional

HERE = os.path.dirname(os.path.abspath(__file__))
RUBRIC_PATH = os.path.join(HERE, "doc_templates", "rubric", "O4-rubric-v1.2.json")   # (v1.1; v1.0)
CAPABILITY_PATH = os.path.join(HERE, "doc_templates", "rubric", "engine_capabilities.json")
EVALUATOR_VERSION = "1.1"   # a count of 1 takes the singular noun in the rubric's fixed text
OUTCOMES = ("Met", "Not met", "Not assessable", "Not applicable")
MEASURES = ("fraction", "at_least_one", "none", "all_and_none", "declaration", "declaration_per_source",
            "not_assessable_in_edition")
PAGE_ITEMS = 20


class RubricRejected(Exception):
    """The rubric cannot be used: SAR-17 stays blocked (the message says why, in plain words)."""


def canonical_fingerprint(rubric: Dict[str, Any]) -> str:
    payload = {k: v for k, v in rubric.items() if k not in ("fingerprint", "approval", "change_log")}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":"),
                                     ensure_ascii=False).encode("utf-8")).hexdigest()


def evaluator_fingerprint() -> str:
    """The evaluator's own fingerprint: its version and the SHA-256 of this file (clarification 4)."""
    with open(os.path.abspath(__file__), "rb") as f:
        return f"{EVALUATOR_VERSION}+{hashlib.sha256(f.read()).hexdigest()[:16]}"


# ------------------------------------------------------------------ loading (C: the generation service checks)

def _schema_problems(r: Dict[str, Any]) -> List[str]:
    out = []
    for k in ("rubric_id", "version", "assessment", "dimensions", "freshness", "reason_codes", "reason_precedence",
              "conditions", "fingerprint", "approval"):
        if k not in r:
            out.append(f"the rubric has no '{k}'")
    if out:
        return out
    codes = set(r["reason_codes"])
    if len(codes) != 10 or set(r["reason_precedence"]) != codes:
        out.append("the reason codes and their precedence do not match")
    dims = {d["id"]: d for d in r["dimensions"]}
    if len(dims) != 9 or sum(1 for d in r["dimensions"] if d.get("assessed_in_v1")) != 4:
        out.append("the rubric must have nine dimensions, four of them assessed")
    ids = [c.get("id") for c in r["conditions"]]
    if len(ids) != len(set(ids)):
        out.append("two conditions share an id")
    for c in r["conditions"]:
        cid = c.get("id", "?")
        if c.get("dimension") not in dims or not dims[c["dimension"]].get("assessed_in_v1"):
            out.append(f"{cid} belongs to no assessed dimension")
        if c.get("level") not in (1, 2, 3):
            out.append(f"{cid} has no level 1-3")
        if c.get("population_type") not in ("A", "B", "none"):
            out.append(f"{cid} has no population type")
        m = c.get("measure") or {}
        if m.get("type") not in MEASURES:
            out.append(f"{cid} has an unknown measure")
        if m.get("type") == "fraction":
            try:
                Fraction(m["threshold"])
                assert m["operator"] in (">=", "<=", "==")
            except Exception:
                out.append(f"{cid} has no valid threshold")
        for e in c.get("evidence") or []:
            if e.get("freshness") not in r["freshness"]:
                out.append(f"{cid} names an unknown freshness class")
        if not set((c.get("recommendation") or {}).get("evidence") or {}) <= codes:
            out.append(f"{cid} keys a recommendation by an unknown reason code")
    for d in dims:
        if dims[d].get("assessed_in_v1"):
            for lvl in (1, 2, 3):
                if not any(c["dimension"] == d and c["level"] == lvl and c["population_type"] == "A"
                           for c in r["conditions"]):
                    out.append(f"{d} level {lvl} introduces no Type A condition")
    return out


def load_rubric(path: str = RUBRIC_PATH) -> Dict[str, Any]:
    try:
        with open(path, encoding="utf-8") as f:
            r = json.load(f)
    except (OSError, ValueError) as e:
        raise RubricRejected(f"The readiness rubric cannot be read ({e.__class__.__name__}).")
    problems = _schema_problems(r)
    if problems:
        raise RubricRejected("The readiness rubric fails its checks: " + "; ".join(problems[:5]) + ".")
    fp = canonical_fingerprint(r)
    if fp != r["fingerprint"].get("value"):
        raise RubricRejected("The readiness rubric was changed after its fingerprint was taken; it needs a new "
                             "version and a new approval.")
    a = r["approval"] or {}
    if a.get("status") != "approved" or not a.get("approved_by") or not a.get("approved_at"):
        raise RubricRejected("The readiness rubric is not approved by a named Product Owner.")
    if a.get("fingerprint_approved") != fp:
        raise RubricRejected("The approval names different content than this rubric holds.")
    return r


def engine_capability(engine: Optional[str], version: Optional[str] = None,
                      path: str = CAPABILITY_PATH) -> Dict[str, str]:
    """{metadata: supported | unsupported | unknown} for an engine (family) and version; unknown when unlisted."""
    with open(path, encoding="utf-8") as f:
        cap = json.load(f)
    keys = cap["metadata"]
    rows = cap["engines"].get((engine or "").lower(), {})
    found = rows.get(version or "") or rows.get("*") or {}
    return {k: found.get(k, "unknown") for k in keys}


# ------------------------------------------------------------------ evaluation (pure)

def _primary(rubric: Dict[str, Any], reasons: List[str]) -> List[str]:
    order = rubric["reason_precedence"]
    uniq = sorted(set(reasons), key=order.index)
    return uniq


def _items(inp: Dict[str, Any]) -> Dict[str, Any]:
    items = sorted({str(x) for x in (inp.get("items") or [])})
    return {"total": len(items), "shown": items[:PAGE_ITEMS], "all": items}


# the rubric's approved text is NOT changed (its fingerprint stays); when the count filled in is 1,
# the plural noun right after {count} (one adjective may stand between) is written in the singular -- grammar only.
_SINGULAR = {"tables": "table", "columns": "column", "connections": "connection", "sources": "source",
             "rules": "rule", "questions": "question", "values": "value", "rows": "row", "relationships": "relationship"}
_ONE = re.compile(r"\{count\}((?: [a-z]+(?:-[a-z]+)*)?) (" + "|".join(_SINGULAR) + r")\b")


def _rec(rubric: Dict[str, Any], c: Dict[str, Any], kind: str, code: Optional[str], inp: Dict[str, Any],
         drill: Dict[str, Any]) -> Optional[str]:
    """Fixed text from the rubric, only {count} {items} {window_days} {qr} filled in -- never written here."""
    rec = c["recommendation"]
    text = rec.get("practice") if kind == "practice" else rec.get("limitation") if kind == "limitation" \
        else (rec.get("evidence") or {}).get(code or "")
    if not text:
        return None
    windows = [rubric["freshness"][e["freshness"]].get("window_days") for e in c.get("evidence") or []]
    window = next((w for w in windows if w), "")
    count = inp.get("count_for_text", drill["total"])
    if str(count) == "1":
        text = _ONE.sub(lambda m: f"{{count}}{m.group(1)} {_SINGULAR[m.group(2)]}", text)
    return (text.replace("{count}", str(count)).replace("{items}", ", ".join(drill["shown"]) or "none listed")
            .replace("{window_days}", str(window)).replace("{qr}", str(inp.get("qr") or "the register question")))


def evaluate_condition(rubric: Dict[str, Any], c: Dict[str, Any], inp: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    inp = dict(inp or {})
    m = c["measure"]
    t = m["type"]
    reasons = list(inp.get("reasons") or [])
    calc: Dict[str, Any] = {"type": t}
    if t == "fraction" and "denominator" in inp:   # the numbers stay visible even when the condition is not assessable
        calc.update(numerator=int(inp.get("numerator", 0)), denominator=int(inp["denominator"]),
                    threshold=m["threshold"], operator=m["operator"], population=m.get("population"))
    outcome = None
    if t == "not_assessable_in_edition":
        reasons, outcome = ["no_evidence_source"], "Not assessable"
    elif not inp:   # no input at all is missing evidence -- never a zero, never Met, never Level 0
        reasons, outcome = ["missing_measurement"], "Not assessable"
    elif reasons:
        outcome = "Not assessable"
    elif t == "fraction":
        num, den = int(inp.get("numerator", 0)), int(inp.get("denominator", 0))
        calc.update(numerator=num, denominator=den, threshold=m["threshold"], operator=m["operator"],
                    population=m.get("population"))
        if den == 0:
            if c["population_type"] == "A":
                reasons, outcome = ["empty_population_type_a"], "Not assessable"
            elif c["population_type"] == "B" and inp.get("complete"):
                reasons, outcome = ["not_applicable_verified_empty"], "Not applicable"
            else:
                reasons, outcome = ["incomplete_evidence_type_b"], "Not assessable"
        else:
            val, thr = Fraction(num, den), Fraction(m["threshold"])
            ok = val >= thr if m["operator"] == ">=" else val <= thr if m["operator"] == "<=" else val == thr
            calc["display_percent"] = round(float(val) * 100, 1)   # for reading only; never decides
            outcome = "Met" if ok else "Not met"
    elif t in ("at_least_one", "none"):
        cnt, pop = int(inp.get("count", 0)), inp.get("population")
        calc.update(count=cnt, population=pop)
        if pop == 0 and c["population_type"] == "A":
            reasons, outcome = ["empty_population_type_a"], "Not assessable"
        elif pop == 0 and c["population_type"] == "B":
            if inp.get("complete"):
                reasons, outcome = ["not_applicable_verified_empty"], "Not applicable"
            else:
                reasons, outcome = ["incomplete_evidence_type_b"], "Not assessable"
        else:
            outcome = ("Met" if cnt >= 1 else "Not met") if t == "at_least_one" else ("Met" if cnt == 0 else "Not met")
    elif t == "all_and_none":
        an, ad, nc = int(inp.get("all_numerator", 0)), int(inp.get("all_denominator", 0)), int(inp.get("none_count", 0))
        calc.update(all_numerator=an, all_denominator=ad, none_count=nc)
        if ad == 0:
            reasons, outcome = ["empty_population_type_a"], "Not assessable"
        else:
            outcome = "Met" if an == ad and nc == 0 else "Not met"
    elif t == "declaration":
        state = inp.get("state") or "unanswered"
        calc.update(predicate=f"declaration {state}", qr=inp.get("qr"))
        if state == "answered":
            outcome = "Met"
        else:
            reasons, outcome = ["declaration_review_due" if state == "review_due" else "declaration_unanswered"], \
                "Not assessable"
    elif t == "declaration_per_source":
        srcs = sorted(inp.get("sources") or [], key=lambda x: str(x.get("id")))
        calc.update(predicate="every source declared", sources=len(srcs))
        if not srcs:
            reasons, outcome = ["missing_measurement"], "Not assessable"
        else:
            missing = [s for s in srcs if s.get("state") != "answered"]
            if not missing:
                outcome = "Met"
            else:
                inp["items"] = [s["id"] for s in missing]
                inp["qr"] = ", ".join(sorted({str(s.get("qr")) for s in missing if s.get("qr")}))
                reasons = ["declaration_review_due" if all(s.get("state") == "review_due" for s in missing)
                           else "declaration_unanswered"]
                outcome = "Not assessable"
    drill = _items(inp)
    ordered = _primary(rubric, reasons) if reasons else []
    primary = ordered[0] if ordered else None
    if outcome == "Not met":
        rec_kind, rec = "practice", _rec(rubric, c, "practice", None, inp, drill)
    elif primary == "no_evidence_source":
        rec_kind, rec = "limitation", _rec(rubric, c, "limitation", None, inp, drill)
    elif outcome in ("Not assessable",):
        rec_kind, rec = "evidence", _rec(rubric, c, "evidence", primary, inp, drill)
    else:
        rec_kind, rec = None, None
    explanation = None
    if primary:
        explanation = rubric["reason_codes"][primary] + (f" {rec}" if rec else "")
    return {"id": c["id"], "dimension": c["dimension"], "level": c["level"], "rubric_version": rubric["version"],
            "text": c["text"], "population_type": c["population_type"], "outcome": outcome,
            "calculation": calc, "reasons": {"primary": primary, "additional": ordered[1:]},
            "explanation": explanation, "recommendation": {"kind": rec_kind, "text": rec} if rec else None,
            "drill_down": {"total": drill["total"], "shown": drill["shown"]}, "drill_down_all": drill["all"],
            "evidence": list(inp.get("evidence") or [])}


def _dimension(rubric: Dict[str, Any], dim: Dict[str, Any], results: List[Dict[str, Any]]) -> Dict[str, Any]:
    """strict, cumulative, ordered evaluation + safeguard 2."""
    if not dim.get("assessed_in_v1"):
        return {"dimension": dim["id"], "name": dim["name"], "status": rubric["assessment"]["statuses"]
                ["unsupported_dimension"], "level": None, "next_level": None, "blockers": None,
                "not_applicable": [], "conditions": []}
    by_level = {lvl: [r for r in results if r["level"] == lvl] for lvl in (1, 2, 3)}
    reached, status, blockers = 0, None, None
    for lvl in (1, 2, 3):
        rs = by_level[lvl]
        not_met = [r["id"] for r in rs if r["outcome"] == "Not met"]
        not_ass = [r["id"] for r in rs if r["outcome"] == "Not assessable"]
        any_met = any(r["outcome"] == "Met" for r in rs)
        if lvl == 1 and not_met:
            reached, status = 0, None
            blockers = {"level": 1, "not_met": not_met, "not_assessable": not_ass}
            break
        if not_met or not_ass or not any_met:
            if lvl == 1:
                status = "Not assessed: the evidence cannot establish Level 1"
                reached = None
            blockers = {"level": lvl, "not_met": not_met, "not_assessable": not_ass,
                        "no_condition_met": not any_met and not not_met and not not_ass}
            break
        reached = lvl
    names = rubric["assessment"]["levels"]
    level_name = None if reached is None else f"Level {reached} -- {names[str(reached)]}"
    return {"dimension": dim["id"], "name": dim["name"], "status": status or level_name, "level": reached,
            "next_level": (blockers or {}).get("level"), "blockers": blockers,
            "not_applicable": [r["id"] for r in results if r["outcome"] == "Not applicable"],
            "conditions": results}


def evaluate(rubric: Dict[str, Any], evidence: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
    """The whole assessment for one tenant -- per dimension and per condition; deliberately NO overall result."""
    out_dims = []
    for dim in rubric["dimensions"]:
        conds = [c for c in rubric["conditions"] if c["dimension"] == dim["id"]]
        conds.sort(key=lambda c: (c["level"], c["id"]))
        results = [evaluate_condition(rubric, c, evidence.get(c["id"])) for c in conds]
        out_dims.append(_dimension(rubric, dim, results))
    return {"rubric_id": rubric["rubric_id"], "rubric_version": rubric["version"],
            "rubric_fingerprint": rubric["fingerprint"]["value"], "evaluator": evaluator_fingerprint(),
            "dimensions": out_dims}
