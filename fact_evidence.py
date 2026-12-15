"""
fact_evidence.py -- (phase 3f): what the column evidence means for the ANALYTICAL FACTS.

PURE COMPUTATION. The facts layer asks, per column:
  * measure_aggregates(kind) -- amounts, quantities and plain numbers keep count / total / average / min / max; rates
    and prices (non-additive) get count / average / min / max and NEVER a total; codes, ids, years, dates, labels,
    flags, free text and binary are never measures (None). A column without a stored verdict keeps the full list
    (the behaviour before).
  * dimension_allowed(kind) -- a key, free text or binary is never a grouping. A numeric column with few values MAY
    group (counts per value): people ask "salespeople by sales quota", "special offers per minimum quantity" -- the
    first measurement removed such groupings and lost those answers. Otherwise the facts layer's own rules
    decide as before.
  * comment_labels(comment, values) -- the database comment's code labels ("1 = Monthly, 2 = Biweekly"), kept only for
    codes the grouping actually has (padding, case, "1.0" and true / false matched), keyed by
    evidence_description.code_key.
"""
from __future__ import annotations

from typing import Any, Dict, Iterable, List, Optional

import evidence_description as ed

ALL = ["count", "sum", "avg", "min", "max"]
NON_ADDITIVE = ["count", "avg", "min", "max"]
_ADDITIVE_KINDS = {"amount", "quantity", "measure"}
_NON_ADDITIVE_KINDS = {"rate", "nonadditive"}
_NEVER_DIMENSION = {"key", "free_text", "binary"}


def measure_aggregates(kind: Optional[str]) -> Optional[List[str]]:
    if not kind:
        return list(ALL)
    if kind in _ADDITIVE_KINDS:
        return list(ALL)
    if kind in _NON_ADDITIVE_KINDS:
        return list(NON_ADDITIVE)
    return None


def dimension_allowed(kind: Optional[str]) -> bool:
    return not kind or kind not in _NEVER_DIMENSION


def comment_labels(comment: Optional[str], values: Iterable[Any]) -> Dict[str, str]:
    labels = ed.parse_code_labels(comment)
    if not labels:
        return {}
    seen = {ed.code_key(v) for v in values if v is not None}
    return {ed.code_key(c): lab for c, lab in labels.items() if ed.code_key(c) in seen}
