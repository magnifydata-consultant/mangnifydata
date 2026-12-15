"""shape a SQL answer the way an analyst would -- computed by code, no model call.

Plain words: before, Ask showed at most 100 rows in whatever order the query happened to produce, said only "Found 100
rows" even when there were more, gave no total, and labelled every answer "masked". Now:
- a query that groups and counts / sums without saying how to sort is sorted largest first;
- MagnifyData reads up to FETCH_ROWS rows, shows the first SHOW_ROWS, and says "showing the first 100 of 121";
- a one-line summary over ALL rows read: how many, the total (counts and sums only), the median (typical), average,
  lowest and highest -- from the rows the person may see (masked values are not numbers and are left out);
- it says which columns were hidden for the person's role, or that nothing was.
"""
from __future__ import annotations

import re
import statistics
from decimal import Decimal
from typing import Any, Dict, List, Optional, Sequence, Tuple

from sqlglot import exp

SHOW_ROWS = 100
FETCH_ROWS = 10_000          # read to count and summarise; still bounded (one more is read to know if there are more)
_TOTALLED = (exp.Count, exp.Sum)


def _aggregate(e: exp.Expression) -> Optional[exp.Expression]:
    inner = e.this if isinstance(e, exp.Alias) else e
    return inner if isinstance(inner, exp.AggFunc) else None


def measure(sql_ast: exp.Select) -> Tuple[Optional[str], Optional[str]]:
    """(the result column name of the first aggregate in the SELECT list, its function: COUNT / SUM / AVG ...)."""
    for e in sql_ast.expressions:
        agg = _aggregate(e)
        if agg is not None:
            return e.alias_or_name, agg.key.upper()
    return None, None


def order_by_measure(sql_ast: exp.Select) -> Tuple[exp.Select, bool]:
    """Largest first when the query groups, aggregates and sets no order of its own. Returns (ast, ordered_by_us)."""
    if sql_ast.args.get("order") or not sql_ast.args.get("group"):
        return sql_ast, False
    for e in sql_ast.expressions:
        agg = _aggregate(e)
        if agg is None:
            continue
        key = exp.column(e.alias) if isinstance(e, exp.Alias) and e.alias else agg.copy()
        return sql_ast.order_by(exp.Ordered(this=key, desc=True), copy=False), True
    return sql_ast, False


def _num(v: Any) -> Optional[float]:
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float, Decimal)):
        return float(v)
    return None


def _fmt(x: float) -> str:
    if abs(x - round(x)) < 1e-9:
        return f"{int(round(x)):,}"
    return f"{x:,.2f}".rstrip("0").rstrip(".") if abs(x) >= 1 else f"{x:.4g}"


def _words(name: str) -> str:
    return re.sub(r"[_\-]+", " ", name or "").strip()


MIN_SUMMARY_ROWS = 3        # two rows are read at a glance -- a median of two is noise


def summary_values(columns: Sequence[str], rows: Sequence[Dict[str, Any]], measure_col: Optional[str],
                   func: Optional[str], complete: bool) -> Optional[Dict[str, Any]]:
    """the summary as NUMBERS (for the KPI cards), computed over every row read; None when there
    is nothing worth summarising. The page shows only these -- it never computes a statistic of its own."""
    if not rows or len(rows) < MIN_SUMMARY_ROWS or not measure_col or measure_col not in columns:
        return None
    pairs = [(r, _num(r.get(measure_col))) for r in rows]
    pairs = [(r, v) for r, v in pairs if v is not None]
    if len(pairs) < MIN_SUMMARY_ROWS:
        return None
    vals = [v for _, v in pairs]
    labels = [c for c in columns if c != measure_col]
    top_row = max(pairs, key=lambda p: p[1])[0]
    top_label = top_row.get(labels[0]) if len(labels) == 1 else None
    return {"rows": len(rows), "complete": complete, "measure": _words(measure_col), "function": func,
            "label_column": _words(labels[0]) if len(labels) == 1 else None,
            "total": sum(vals) if func in ("COUNT", "SUM") and complete else None,
            "median": statistics.median(vals), "average": statistics.fmean(vals),
            "lowest": min(vals), "highest": max(vals),
            "highest_label": None if top_label is None else str(top_label)}


def summarize(columns: Sequence[str], rows: Sequence[Dict[str, Any]], measure_col: Optional[str],
              func: Optional[str], complete: bool) -> Optional[str]:
    """One plain line over every row read, or None when there is nothing to summarise."""
    if summary_values(columns, rows, measure_col, func, complete) is None:
        return None
    vals = [v for v in (_num(r.get(measure_col)) for r in rows) if v is not None]
    labels = [c for c in columns if c != measure_col]
    what = f"{len(rows):,} rows" + (f", one per {_words(labels[0])}" if len(labels) == 1 else "")
    if not complete:
        what = f"More than {FETCH_ROWS:,} rows; the first {FETCH_ROWS:,}"
    parts = []
    if func in ("COUNT", "SUM") and complete:
        parts.append(f"{_fmt(sum(vals))} in total")
    parts.append(f"median {_fmt(statistics.median(vals))}")
    parts.append(f"average {_fmt(statistics.fmean(vals))}")
    parts.append(f"lowest {_fmt(min(vals))}, highest {_fmt(max(vals))}")
    return f"{what}. {_words(measure_col).capitalize()}: " + "; ".join(parts) + "."


def hidden_columns(before: Sequence[Dict[str, Any]], after: Sequence[Dict[str, Any]]) -> List[str]:
    """Columns whose values masking changed for this person (in result order)."""
    out: List[str] = []
    for b, a in zip(before, after):
        for c in a:
            if c not in out and a.get(c) != b.get(c):
                out.append(c)
    return out


def shape(columns: Sequence[str], raw_rows: Sequence[Dict[str, Any]], masked_rows: Sequence[Dict[str, Any]],
          sql_ast: exp.Select, ordered_by_us: bool) -> Dict[str, Any]:
    """The fields Ask adds to a successful SQL answer."""
    complete = len(masked_rows) <= FETCH_ROWS
    rows = list(masked_rows[:FETCH_ROWS])
    shown = rows[:SHOW_ROWS]
    m_col, func = measure(sql_ast)
    hidden = hidden_columns(raw_rows[:len(rows)], rows)
    order = ", largest first" if ordered_by_us else ""
    if not complete:
        note = f"Showing the first {len(shown):,} of more than {FETCH_ROWS:,} rows{order}."
    elif len(rows) > len(shown):
        note = f"Showing the first {len(shown):,} of {len(rows):,} rows{order}."
    else:
        note = f"{len(rows):,} row{'' if len(rows) == 1 else 's'}{order}."
    return {
        "rows": shown, "row_count": len(shown), "total_rows": len(rows) if complete else None,
        "truncated": len(rows) > len(shown) or not complete, "rows_note": note,
        "summary": summarize(columns, rows, m_col, func, complete),
        "summary_values": summary_values(columns, rows, m_col, func, complete),   # for the KPI cards
        "hidden_columns": hidden,
        "security_status": ("hidden for your role: " + ", ".join(_words(c) for c in hidden)) if hidden
        else "nothing hidden",
    }


def tables_in(sql_ast: exp.Select) -> List[str]:
    """The table names the query reads, in order of appearance (lower-case)."""
    out: List[str] = []
    for t in sql_ast.find_all(exp.Table):
        n = (t.name or "").lower()
        if n and n not in out:
            out.append(n)
    return out
