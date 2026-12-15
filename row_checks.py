"""
row_checks.py -- (phase 3b): per table, DUPLICATE ROWS, rows IDENTICAL EXCEPT THEIR KEY, and an
order-independent CONTENT FINGERPRINT (with the change since the last run) -- plus the plan for reading every table of
a connection at the SAME moment.

PURE COMPUTATION: this module builds SQL text and reads answers; it opens nothing and imports nothing of the
product. `profiling.py` runs the queries inside its own read (each in a savepoint) and stores the result in
`table_profile`.

What it decides:
- EXACT duplicates are impossible when a declared primary or unique key exists, or a column was measured unique --
  then no query runs and the count is 0 with that reason.
- IDENTICAL EXCEPT THE KEY compares every comparable column that is not a key column: two people entered twice under
  two ids. Only when the key is a single column (a primary key of several columns IS the row's identity) and at
  least one other column is left.
- The FINGERPRINT is the sum of per-row hashes, so the same rows in any order give the same value; it is offered where
  the engine has a hash function written here (PostgreSQL and MySQL families) and said plainly elsewhere.
- Column types that cannot be compared for equality (json, xml, geometric, or a type discovery could not name) are
  left out of the duplicate checks and named in the notes; the fingerprint still covers them (it hashes each row's text).
- Above the row limit (a setting) nothing runs, and the notes say so with both numbers.

Consistent reads: `snapshot_plan(family)` gives the isolation level and the statements that start ONE read-only
snapshot transaction on engines that offer it (PostgreSQL family: REPEATABLE READ READ ONLY; MySQL family, InnoDB:
START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY), or None.
"""
from __future__ import annotations

import hashlib
import re
from typing import Any, Dict, List, Optional, Sequence, Set

_NOT_COMPARABLE = ("json", "xml", "geometry", "geography", "point", "line", "lseg", "box", "path", "polygon",
                   "circle", "tsvector", "tsquery", "txid_snapshot")


def comparable(data_type: Optional[str]) -> bool:
    """True when the engine can compare two values of this type for equality (DISTINCT works on it)."""
    dt = (data_type or "").strip().lower()
    if dt in ("", "null", "unknown", "user-defined", "nulltype"):
        return False                     # a type discovery could not name: never assume it can be compared
    if dt.startswith("jsonb"):
        return True
    base = re.split(r"[\s(\[]", dt, maxsplit=1)[0]
    return not any(base == t or base.startswith(t) for t in _NOT_COMPARABLE)


def snapshot_plan(family: str) -> Optional[Dict[str, Any]]:
    """How to read every table of one run at the same moment, or None when the engine does not offer it here."""
    if family == "postgresql":
        return {"isolation": "REPEATABLE READ", "statements": ["SET TRANSACTION READ ONLY"]}
    if family == "mysql":
        return {"isolation": "REPEATABLE READ", "statements": ["START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY"]}
    return None


def _fingerprint_sql(family: str, qualified: str, columns: Sequence[Dict[str, Any]]) -> Optional[str]:
    if family == "postgresql":
        return ("SELECT COUNT(*) AS n, COALESCE(SUM(('x' || substr(md5(r::text), 1, 15))::bit(60)::bigint::numeric), 0) "
                f"AS h FROM {qualified} AS r")
    if family == "mysql":
        parts = ", ".join(f"COALESCE(CAST({c['quoted']} AS CHAR), '\\\\N')" for c in columns)
        return ("SELECT COUNT(*) AS n, COALESCE(SUM(CAST(CONV(SUBSTRING(MD5(CONCAT_WS('|', "
                f"{parts})), 1, 15), 16, 10) AS DECIMAL(20, 0))), 0) AS h FROM {qualified}")
    return None


def _distinct_sql(qualified: str, quoted: Sequence[str]) -> str:
    return f"SELECT COUNT(*) AS n FROM (SELECT DISTINCT {', '.join(quoted)} FROM {qualified}) d"


def plan_checks(family: str, qualified: str, columns: Sequence[Dict[str, Any]], key_columns: Set[str],
                declared_key: bool, row_count: Optional[int], max_rows: Optional[float],
                multi_column_key: bool = False) -> Dict[str, Any]:
    """The queries to run for one table. `columns`: [{name, quoted, data_type}] in table order; `key_columns`: names of
    key columns (declared or measured); `declared_key`: a declared primary / unique key exists (exact duplicates are
    then impossible). Returns {queries: {distinct_all, distinct_except_key, fingerprint} (SQL or None),
    exact_duplicates (0 when known without a query, else None), exact_reason, key_used, notes}."""
    notes: List[str] = []
    out: Dict[str, Any] = {"queries": {"distinct_all": None, "distinct_except_key": None, "fingerprint": None},
                           "exact_duplicates": None, "exact_reason": None, "key_used": None, "notes": notes}
    if max_rows is not None and row_count is not None and row_count > max_rows:
        notes.append(f"Duplicate and change checks not run: the table has {row_count:,} rows, above the limit of "
                     f"{int(max_rows):,} (the row_checks_max_rows setting).")
        return out
    left_out = [c["name"] for c in columns if not comparable(c.get("data_type"))]
    if left_out:
        notes.append(f"Not compared for duplicates (their type cannot be compared): {', '.join(left_out)}.")
    usable = [c for c in columns if comparable(c.get("data_type"))]
    keys = [c for c in usable if c["name"] in key_columns]
    if declared_key or keys:
        out["exact_duplicates"] = 0
        out["exact_reason"] = ("a declared key forbids duplicate rows" if declared_key
                               else f"a unique column ({keys[0]['name']}) makes every row different")
        notes.append(f"No exact duplicates possible: {out['exact_reason']}.")
    elif usable:
        out["queries"]["distinct_all"] = _distinct_sql(qualified, [c["quoted"] for c in usable])
    others = [c for c in usable if c["name"] not in key_columns]
    if multi_column_key:
        # a key of several columns IS the row's identity (an order and its line, a person and a phone number):
        # leaving all of it out compares almost nothing, so "identical except the key" would mislead
        notes.append("Rows identical except their key are not counted: the primary key has several columns.")
    elif key_columns and others:
        out["key_used"] = ", ".join(c["name"] for c in columns if c["name"] in key_columns)
        out["queries"]["distinct_except_key"] = _distinct_sql(qualified, [c["quoted"] for c in others])
    fp = _fingerprint_sql(family, qualified, columns)
    if fp is None:
        notes.append("Content fingerprint not available yet for this database type.")
    out["queries"]["fingerprint"] = fp
    return out


def _int(v: Any) -> Optional[int]:
    try:
        return None if v is None else int(v)
    except (TypeError, ValueError):
        return None


def interpret(row_count: Optional[int], answers: Dict[str, Any], previous: Optional[Dict[str, Any]],
              exact_duplicates: Optional[int] = None) -> Dict[str, Any]:
    """Read the answers. `answers`: {distinct_all: n, distinct_except_key: n, fingerprint: {n, h}} (any missing);
    `previous`: the last stored {fingerprint, row_count} for this table, or None. Returns duplicate_rows,
    duplicate_rows_except_key, fingerprint (16 hex characters), changed (None on a first run or without a
    fingerprint), row_delta."""
    rows = _int(row_count)
    d_all, d_key = _int(answers.get("distinct_all")), _int(answers.get("distinct_except_key"))
    dup = exact_duplicates if exact_duplicates is not None else (rows - d_all if rows is not None and d_all is not None else None)
    dup_key = rows - d_key if rows is not None and d_key is not None else None
    fp_ans = answers.get("fingerprint") or None
    fingerprint = None
    if fp_ans and fp_ans.get("n") is not None and fp_ans.get("h") is not None:
        fingerprint = hashlib.sha256(f"{int(fp_ans['n'])}:{int(fp_ans['h'])}".encode()).hexdigest()[:16]
    prev_fp = (previous or {}).get("fingerprint")
    changed = None if not (fingerprint and prev_fp) else fingerprint != prev_fp
    prev_rows = _int((previous or {}).get("row_count"))
    delta = rows - prev_rows if rows is not None and prev_rows is not None else None
    return {"duplicate_rows": dup, "duplicate_rows_except_key": dup_key, "fingerprint": fingerprint,
            "changed": changed, "row_delta": delta}
