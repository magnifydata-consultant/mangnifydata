"""
fact_eligibility.py -- is a low-cardinality column actually a CATEGORY?

Low cardinality alone is not enough. A long-text/XML column in a tiny table
(e.g. a résumé/document column in a 13-row table) passes the
<= 50 distinct test while every "value" is an entire document. That produced
~30k-token distinct_values facts (embedding failures) and sent whole résumés
to the embedding provider as "facts".

Two entry points, one per fact kind, sharing the same type/length rules
(convention -- Job 3a picks grouping keys from the same notion):

  distinct_values_eligible(...)  -- profile distinct_values facts
  grouping_key_eligible(...)     -- Job 3a analytical dimensions

All-unique columns: always a valid distinct_values list (a lookup's names
-- "what ship methods do we have?"); as a grouping key only when they're a
short text LABEL, never an identifier or date (see grouping_key_eligible).

Pure module; callers pass stats they already have from profiling, plus the
fetched values when available (checked post-fetch as the authoritative test).
"""
from __future__ import annotations

from typing import Iterable, Optional, Tuple

MAX_VALUE_CHARS = 200         # a category label longer than this isn't a label
MAX_TOTAL_CHARS = 6000        # whole distinct-values list; ~1.5-3k tokens
MAX_AVG_CHARS_IF_NO_MAX = 100 # when only avg length is known

# Types that are never categorical labels, whatever their cardinality.
_BLOCKED_TYPE_PREFIXES = (
    "xml", "json", "jsonb", "bytea", "binary", "varbinary", "blob", "longblob",
    "mediumblob", "image", "geometry", "geography", "hierarchyid", "tsvector",
    "uuid", "uniqueidentifier", "ntext", "longtext", "mediumtext", "clob",
)

Result = Tuple[bool, str]


def _type_blocked(data_type: Optional[str]) -> Optional[str]:
    if not data_type:
        return None
    t = data_type.strip().lower()
    for p in _BLOCKED_TYPE_PREFIXES:
        if t == p or t.startswith(p + "(") or t.startswith(p + " "):
            return f"data type '{data_type}' is not categorical"
    return None


def _length_blocked(max_len: Optional[float], avg_len: Optional[float]) -> Optional[str]:
    if max_len is not None and max_len > MAX_VALUE_CHARS:
        return f"max value length {int(max_len)} > {MAX_VALUE_CHARS}"
    if max_len is None and avg_len is not None and avg_len > MAX_AVG_CHARS_IF_NO_MAX:
        return f"avg value length {avg_len:.0f} > {MAX_AVG_CHARS_IF_NO_MAX}"
    return None


def distinct_values_eligible(data_type: Optional[str],
                             distinct_count: Optional[int],
                             max_length: Optional[float] = None,
                             avg_length: Optional[float] = None) -> Result:
    """Pre-fetch check from profiling stats. Cardinality ceiling is
    checked by the caller as before; this adds the category tests."""
    r = _type_blocked(data_type) or _length_blocked(max_length, avg_length)
    if r:
        return False, r
    if distinct_count is not None and distinct_count < 1:
        return False, "no non-null values"
    return True, "ok"


def distinct_values_list_ok(values: Iterable[object]) -> Result:
    """Post-fetch, authoritative check on the actual values."""
    vals = ["" if v is None else str(v) for v in values]
    if not vals:
        return False, "no values"
    longest = max(len(v) for v in vals)
    if longest > MAX_VALUE_CHARS:
        return False, f"a value is {longest} chars > {MAX_VALUE_CHARS}"
    total = sum(len(v) for v in vals)
    if total > MAX_TOTAL_CHARS:
        return False, f"values total {total} chars > {MAX_TOTAL_CHARS}"
    return True, "ok"


def grouping_key_eligible(data_type: Optional[str],
                          distinct_count: Optional[int],
                          row_count: Optional[int],
                          max_length: Optional[float] = None,
                          avg_length: Optional[float] = None,
                          is_primary_key: bool = False,
                          is_numeric: bool = False) -> Result:
    """Job 3a dimension check.

    All-unique columns (distinct == rows) split two ways -- refined on the
    first live run, where the first version of this rule would have
    retired a genuinely useful fact:
      - an IDENTIFIER (primary key, numeric id, date/timestamp) -> rejected:
        "rows per departmentid" is one row per group, pure noise;
      - a short text LABEL on a small lookup table (shipmethod.name) ->
        kept: "shipbase by ship method" reads as the lookup itself and
        answers "what's the base cost for overseas deluxe?".
    The cardinality ceiling (<= 50) already bounds how big such a
    lookup can be.
    """
    r = _type_blocked(data_type) or _length_blocked(max_length, avg_length)
    if r:
        return False, r
    if is_primary_key:
        return False, "primary key (one row per group)"
    if distinct_count is not None and distinct_count < 2:
        return False, "fewer than 2 distinct values (nothing to group)"
    all_unique = (distinct_count is not None and row_count is not None
                  and row_count > 1 and distinct_count >= row_count)
    if all_unique and (is_numeric or _is_temporal(data_type)):
        return False, "every row has its own value (identifier/date, one row per group)"
    return True, "ok"


def _is_temporal(data_type: Optional[str]) -> bool:
    t = (data_type or "").lower()
    return any(k in t for k in ("date", "time", "interval"))
