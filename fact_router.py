"""
fact_router.py -- the single place the facts-first answer policy is decided.

Answer sources, in order: metric values (Job 2), facts (profile Job 1 +
analytical Job 3a), then -- only if policy allows -- SQL against tables.

  decide(policy, metric, facts, thresholds) -> Route

Candidates arrive ALREADY filtered for governance and freshness
by Layer 3; this module never re-derives eligibility.

Policies (tenant setting):
  facts_only (DEPLOYMENT DEFAULT) direct -> checked answer -> decline
               (never generates or runs SQL against a source connection)
  facts_first  direct -> checked answer -> SQL
  sql_first    legacy: direct bypass only, everything else to SQL

the safe-by-default policy is facts_only, not
facts_first. Free-form LLM-generated single-table SQL is where the
unresolved schema-qualification bug lives
still open) -- a wrong-schema question shouldn't be able to reach that
path until a tenant deliberately turns it on. A confirmed metric's
value CAN still be recomputed live under facts_only when stale
that path executes the metric's own human-confirmed, validated
expression, not free-text LLM SQL, and is a fundamentally different
(and already safe) code path.

Reuses existing modes (principle): a direct fact is `fact_bypass`
(match="direct"), a checked answer is `fact_bypass` (match="adjudicated"),
a metric is `metric_bypass`. No new execution path.

Pure module.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import List, Optional

POLICIES = ("facts_first", "facts_only", "sql_first")
DEFAULT_POLICY = "facts_only"  # safe by default -- no SQL against source data unless a tenant opts in
# Placeholders until calibration (fact_calibration.suggest_thresholds) sets real values.
DEFAULT_BYPASS = 0.85
DEFAULT_FLOOR = 0.45
RECOMMENDED_PREFERENCE = 0.02  # how close a recommended fact must be to the best to be preferred


@dataclass
class Match:
    kind: str            # "metric" | "fact"
    id: str
    similarity: float
    recommended: bool = False   # a fact tagged by a pre-built reference analysis


@dataclass
class Thresholds:
    fact_bypass: Optional[float] = DEFAULT_BYPASS   # None = never answer directly; always check
    fact_floor: float = DEFAULT_FLOOR
    metric_bypass: float = 0.85


@dataclass
class Route:
    action: str                       # direct_metric | direct_fact | adjudicate | sql | decline
    mode: Optional[str] = None        # metric_bypass | fact_bypass | single_table/multi_table (caller)
    match: Optional[str] = None       # direct | adjudicated
    chosen: Optional[Match] = None
    candidates: List[Match] = field(default_factory=list)
    log_fact_miss: bool = False
    reason: str = ""


def normalize_policy(p: Optional[str]) -> str:
    return p if p in POLICIES else DEFAULT_POLICY


def _preferred_order(facts: List[Match], bypass: Optional[float]) -> List[Match]:
    """pre-built (reference-analysis-tagged, "recommended")
    facts are the trusted layer -- when one is essentially as good a match
    as the best candidate (within RECOMMENDED_PREFERENCE), it goes first.
    Until this, `recommended` (set by bind_reference_analyses.py) was
    never read anywhere in retrieval, so tagging a fact changed nothing
    about which answer a person got.

    Two guards, so this can only ever ADD trust, never subtract behaviour:
    - it never overrides a clearly better match (outside the tolerance);
    - it never demotes a DIRECT hit: if the best candidate clears the
      bypass threshold and the recommended one doesn't, the best stays on
      top -- a previously direct answer must not become a slower checked
      one just because a near-tie carries a tag.
    The reported `similarity` is never altered; only the ORDER is."""
    ordered = sorted(facts, key=lambda m: m.similarity, reverse=True)
    if not ordered:
        return ordered
    best = ordered[0]
    pool = [m for m in ordered if best.similarity - m.similarity <= RECOMMENDED_PREFERENCE]
    rec = next((m for m in pool if m.recommended), None)
    if rec is None or rec is best:
        return ordered
    if bypass is not None and best.similarity >= bypass and rec.similarity < bypass:
        return ordered
    return [rec] + [m for m in ordered if m is not rec]


def decide(policy: Optional[str], metric: Optional[Match], facts: List[Match],
           th: Optional[Thresholds] = None) -> Route:
    policy = normalize_policy(policy)
    th = th or Thresholds()
    facts = _preferred_order(facts, th.fact_bypass)
    top = facts[0] if facts else None

    metric_ok = metric is not None and metric.similarity >= th.metric_bypass
    fact_ok = top is not None and th.fact_bypass is not None and top.similarity >= th.fact_bypass
    if metric_ok and (not fact_ok or metric.similarity >= top.similarity):
        return Route("direct_metric", "metric_bypass", "direct", metric, facts,
                     reason=f"metric {metric.similarity:.3f} >= {th.metric_bypass}")
    if fact_ok:
        return Route("direct_fact", "fact_bypass", "direct", top, facts,
                     reason=f"fact {top.similarity:.3f} >= {th.fact_bypass}")

    band = [m for m in facts if m.similarity >= th.fact_floor]
    if policy != "sql_first" and band:
        return Route("adjudicate", "fact_bypass", "adjudicated", None, band,
                     reason=f"{len(band)} fact(s) >= floor {th.fact_floor}")
    return fallback(policy, facts, "no fact at or above floor" if not band else "sql_first policy")


def fallback(policy: str, facts: List[Match], why: str) -> Route:
    """After a failed/declined checked answer, or when nothing reached the floor."""
    policy = normalize_policy(policy)
    if policy == "facts_only":
        return Route("decline", None, None, None, facts[:5], log_fact_miss=True,
                     reason=f"facts_only: {why}")
    return Route("sql", None, None, None, facts[:5], log_fact_miss=True,
                 reason=f"{policy}: {why}")
