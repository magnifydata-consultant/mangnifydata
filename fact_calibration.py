"""
fact_calibration.py -- measure the facts-first hit rate and derive thresholds
from real similarity scores (F), instead of the 0.85/0.60 inherited
from metric matching.

Harness (caller = calibrate_facts.py CLI, once wired):
  1. For each approved, embedded fact: ask the chat LLM for N realistic
     questions it answers (build_question_messages / parse_questions).
     Plus a set of NEGATIVE questions no fact answers (off-topic, and
     questions that need a join) -- without them false bypasses are invisible.
  2. Embed each question; rank all candidate facts by cosine similarity
     (same query + governance filters Layer 3 uses).
  3. evaluate(samples, bypass, floor) -> report; suggest_thresholds(samples).

Pure module: no DB, no network.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence, Tuple

TARGET_BYPASS_PRECISION = 0.98   # direct answers (no adjudication) must almost never be wrong
TARGET_BAND_RECALL = 0.95        # adjudication band should admit 95% of answerable questions
TOP_K = 5


@dataclass
class Sample:
    question: str
    expected_fact_id: Optional[str]          # None = negative (no fact answers it)
    ranked: List[Tuple[str, float]]          # (fact_id, similarity), descending


def build_question_messages(descriptor: str, fact_text: str, n: int = 3) -> List[Dict[str, str]]:
    sys = ("Write realistic questions a business user would type that are answered "
           "exactly by the fact below. Vary wording; use everyday words, not column "
           "names. JSON array of strings only.")
    user = f"Fact description: {descriptor}\n\nFact content:\n{fact_text[:2000]}\n\nWrite {n} questions."
    return [{"role": "system", "content": sys}, {"role": "user", "content": user}]


def parse_questions(raw: str) -> List[str]:
    s = re.sub(r"^```(?:json)?\s*|\s*```$", "", (raw or "").strip())
    try:
        v = json.loads(s)
    except json.JSONDecodeError:
        return []
    return [q.strip() for q in v if isinstance(q, str) and q.strip()] if isinstance(v, list) else []


def _pct(xs: List[float], p: float) -> Optional[float]:
    if not xs:
        return None
    xs = sorted(xs)
    k = (len(xs) - 1) * p
    lo, hi = int(k), min(int(k) + 1, len(xs) - 1)
    return round(xs[lo] + (xs[hi] - xs[lo]) * (k - lo), 4)


def evaluate(samples: Sequence[Sample], bypass: float, floor: float, k: int = TOP_K) -> Dict:
    pos = [s for s in samples if s.expected_fact_id]
    neg = [s for s in samples if not s.expected_fact_id]
    r = {"n_positive": len(pos), "n_negative": len(neg), "bypass": bypass, "floor": floor}
    direct_ok = direct_wrong = band_has = band_missing = below = 0
    top1_hits = topk_hits = 0
    for s in pos:
        top = s.ranked[:k]
        ids = [f for f, _ in top]
        top1_hits += bool(ids) and ids[0] == s.expected_fact_id
        topk_hits += s.expected_fact_id in ids
        best = top[0][1] if top else 0.0
        if best >= bypass:
            direct_ok += ids[0] == s.expected_fact_id
            direct_wrong += ids[0] != s.expected_fact_id
        elif best >= floor:
            if s.expected_fact_id in [f for f, sim in top if sim >= floor]:
                band_has += 1
            else:
                band_missing += 1
        else:
            below += 1
    neg_bypass = sum(1 for s in neg if s.ranked and s.ranked[0][1] >= bypass)
    neg_band = sum(1 for s in neg if s.ranked and floor <= s.ranked[0][1] < bypass)
    n = max(len(pos), 1)
    r.update({
        "top1_accuracy": round(top1_hits / n, 4),
        f"top{k}_recall": round(topk_hits / n, 4),
        "direct_answer_rate": round((direct_ok + direct_wrong) / n, 4),
        "direct_answer_precision": round(direct_ok / max(direct_ok + direct_wrong, 1), 4),
        "reach_adjudication_with_right_fact": round(band_has / n, 4),
        "in_band_but_right_fact_missing": round(band_missing / n, 4),
        "below_floor_goes_to_sql": round(below / n, 4),
        # upper bound: assumes adjudication accepts every band case holding the right fact
        "fact_hit_rate_upper_bound": round((direct_ok + band_has) / n, 4),
        "negatives_wrongly_bypassed": neg_bypass,
        "negatives_sent_to_adjudication": neg_band,
        "correct_fact_similarity_p05_p50_p95": [
            _pct([dict(s.ranked).get(s.expected_fact_id, 0.0) for s in pos], p) for p in (0.05, 0.5, 0.95)],
        "negative_top1_similarity_p50_p95_max": [
            _pct([s.ranked[0][1] for s in neg if s.ranked], p) for p in (0.5, 0.95, 1.0)],
    })
    return r


def suggest_thresholds(samples: Sequence[Sample]) -> Dict:
    """bypass: lowest t whose direct answers (positives AND negatives) are
    >= TARGET_BYPASS_PRECISION correct. floor: the similarity admitting
    TARGET_BAND_RECALL of positives' correct fact into the top-k band."""
    pts = []  # (top1 sim, top1 correct?)
    for s in samples:
        if s.ranked:
            pts.append((s.ranked[0][1], bool(s.expected_fact_id) and s.ranked[0][0] == s.expected_fact_id))
    pts.sort(reverse=True)
    bypass, ok = None, 0
    for i, (sim, good) in enumerate(pts, 1):
        ok += good
        if ok / i >= TARGET_BYPASS_PRECISION:
            bypass = sim
    correct = [dict(s.ranked[:TOP_K]).get(s.expected_fact_id) for s in samples if s.expected_fact_id]
    correct = [c for c in correct if c is not None]
    floor = _pct(correct, 1 - TARGET_BAND_RECALL) if correct else None
    if bypass is not None and floor is not None and floor > bypass:
        floor = bypass
    return {"bypass": None if bypass is None else round(bypass, 4),
            "floor": floor,
            "note": ("bypass=None means no threshold reached the precision target: "
                     "route every match through the checked answer step")}
