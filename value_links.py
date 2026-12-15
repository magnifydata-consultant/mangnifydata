"""
value_links.py -- (phase 3c): relationships found by MATCHING VALUES inside one connection.

PURE COMPUTATION: no database, no files, no network. `find_value_links.py` gathers the inputs, runs the one
counting query inside the source database (counts only -- no value ever leaves it) and stores the proposals.

The rules:
  * A link points AT A KEY (guard 1): a column whose values are each found in another table's single-column key
    (declared primary / unique key, or measured unique and never empty). Overlap into an ordinary column is no link.
  * WHOLE NUMBERS need a shared name stem (guard 2): small integers overlap by chance everywhere, so an integer column
    is compared with an integer key only when its stem equals the key's or ends with it ("billtoaddress" -> "address",
    "parentcategory" -> "category"; never "productmodel" -> "product").
  * SERIAL KEYS agree only by name (guard 3): one table's own whole-number key matching another table's own
    whole-number key (1..n against 1..n) is accepted only when both stems are the same -- one table then extends the
    other one-to-one; otherwise it is chance.
  * Text is compared ignoring case and surrounding spaces; the key needs enough distinct values (a setting) so that a
    handful of short codes cannot match by chance; long free text is never compared.
  * A link is proposed when enough of the column's distinct values, or of its rows, are found in the key (settings).
  * CHAINS: when the column also matches a key that itself points at the farther key, the direct link to the farther
    one is explained by the path and dropped.
  * WHAT IS ALREADY KNOWN WINS: a column that already points somewhere (declared, suggested, confirmed or rejected) is
    not given a second target; a pair whose reverse is known is not proposed; a key that already points -- directly
    or through other keys -- back at the column is not proposed as its target (the reverse of a known link, or two
    siblings of the same parent).
  * VIEWS are left out on both sides: their values come from the tables they read, so they match those tables by
    construction.
  * ONE DIRECTION for a one-to-one pair: the side with more distinct values is the target.
  * A DECLARED key (primary or unique) beats a column that is only measured unique: when a column matches both,
    the measured one is dropped (a link table's column can be unique by accident).
  * TEXT needs the distinct-value share (a few common short codes can cover most rows by chance).
Every threshold and the identifier endings come from the caller (settings data).
"""
from __future__ import annotations

import re
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

_INT = ("int", "serial")
_TEXT = ("char", "text", "string", "varchar", "nvarchar", "clob")
_UUID = ("uuid", "uniqueidentifier")
_NEVER = ("interval", "point", "json", "xml", "bytea", "blob", "binary", "date", "time", "bool", "bit", "numeric",
          "decimal", "float", "double", "real", "money", "number", "geometry", "geography")
FREE_TEXT_LENGTH = 64           # average characters from which a text column is prose, not an identifier


def _dt(data_type: Optional[str]) -> str:
    return (data_type or "").strip().lower()


def kind(data_type: Optional[str]) -> Optional[str]:
    """'int', 'text' or 'uuid' for a column whose values can identify a row; None otherwise."""
    dt = _dt(data_type)
    if not dt or dt in ("null", "unknown"):
        return None
    if any(t in dt for t in _UUID):
        return "uuid"
    if any(t in dt for t in _INT) and "point" not in dt and "interval" not in dt:
        return "int"
    if any(n in dt for n in _NEVER):
        return None
    if any(t in dt for t in _TEXT):
        return "text"
    return None


def matchable(data_type: Optional[str]) -> bool:
    return kind(data_type) is not None


def _tokens(name: str) -> List[str]:
    s = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", name or "")
    return [t for t in re.split(r"[^A-Za-z0-9]+", s.lower()) if t]


def _singular(word: str) -> str:
    if word.endswith("ies") and len(word) > 4:
        return word[:-3] + "y"
    if word.endswith("s") and not word.endswith("ss") and len(word) > 3:
        return word[:-1]
    return word


def _abbreviates(word: str, table_name: str) -> bool:
    """is `word` a short abbreviation of the column's OWN table -- one to three letters, starting
    with the table's first letter, in the table name's order ("o" orders, "ps" partsupp, "l" lineitem)?"""
    t = "".join(_tokens(table_name))
    if not (1 <= len(word) <= 3 and word.isalpha() and t and word[0] == t[0]):
        return False
    pos = 0
    for ch in word:
        pos = t.find(ch, pos) + 1
        if pos == 0:
            return False
    return True


def stem(column_name: str, table_name: str, id_suffixes: Iterable[str]) -> str:
    """The thing a column identifies: its name without an identifier ending ("customer_id", "CustomerID",
    "customerid" -> "customer"); a column that IS only the ending ("id") stands for its table, made singular."""
    suffixes = sorted({s.strip().lower() for s in id_suffixes if s and s.strip()}, key=len, reverse=True)
    toks = _tokens(column_name)
    if len(toks) >= 2 and _abbreviates(toks[0], table_name):
        toks = toks[1:]          # "o_custkey" in orders is "custkey" (TPC-H's naming)
    if toks and toks[-1] in suffixes:
        toks = toks[:-1]
    joined = "".join(toks)
    if toks == [] or not joined:
        return _singular("".join(_tokens(table_name)))
    for s in suffixes:
        if joined.endswith(s) and len(joined) - len(s) >= 2:
            return joined[: -len(s)]
    return joined


def _stems_agree(source_stem: str, target_stem: str, minimum: int) -> bool:
    if len(target_stem) < minimum:
        return source_stem == target_stem
    return source_stem == target_stem or source_stem.endswith(target_stem)


def _num(v: Any) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def candidate_pairs(columns: Sequence[Dict[str, Any]], known: Set[Tuple[str, str, str, str]],
                    settings: Dict[str, Any], id_suffixes: Iterable[str]) -> List[Tuple[int, int]]:
    """The (source index, key index) pairs worth counting. `columns`: [{i, table_id, table_name, name, data_type,
    rows, distinct, nulls, is_key, own_key, avg_length}]; `known`: (source_table_id, source_column, target_table_id,
    target_column) already related in any state (declared, suggested, proposed, confirmed or rejected)."""
    stem_min = int(_num(settings.get("value_link_stem_min")) or 3)
    min_text = _num(settings.get("value_link_min_text_distinct"))
    usable = [c for c in columns if kind(c.get("data_type")) and not c.get("is_view") and
              not (kind(c.get("data_type")) == "text" and _num(c.get("avg_length")) > FREE_TEXT_LENGTH)
              and _num(c.get("distinct")) >= 1]
    related = {(st, sc) for st, sc, _, _ in known}
    stems = {c["i"]: stem(c["name"], c["table_name"], id_suffixes) for c in usable}
    keys = [c for c in usable if c.get("is_key")]
    pairs: List[Tuple[int, int]] = []
    for a in usable:
        ka = kind(a["data_type"])
        if (a["table_id"], a["name"]) in related:
            continue                                                           # already points somewhere
        for b in keys:
            if a["i"] == b["i"] or (a["table_id"] == b["table_id"] and a["name"] == b["name"]):
                continue
            if kind(b["data_type"]) != ka:
                continue
            if (a["table_id"], a["name"], b["table_id"], b["name"]) in known or \
                    (b["table_id"], b["name"], a["table_id"], a["name"]) in known:
                continue
            if ka == "int":
                if not _stems_agree(stems[a["i"]], stems[b["i"]], stem_min):
                    continue                                                   # guard 2
                if a.get("own_key") and b.get("own_key") and stems[a["i"]] != stems[b["i"]]:
                    continue                                                   # guard 3
            elif ka == "text" and _num(b.get("distinct")) < min_text:
                continue
            pairs.append((a["i"], b["i"]))
    return pairs


def _expr(family: str, c: Dict[str, Any]) -> str:
    cast = "TEXT" if family == "postgresql" else "CHAR"
    if kind(c["data_type"]) == "text":
        return f"LOWER(TRIM({c['quoted']}))"
    return f"CAST({c['quoted']} AS {cast})"


def counting_sql(family: str, columns: Sequence[Dict[str, Any]], pairs: Sequence[Tuple[int, int]]) -> Optional[str]:
    """ONE statement (so every table is counted at the same moment) returning rows (kind, a, b, x, y):
    kind 't' = a source column's distinct values x and non-empty rows y; kind 'm' = how many of source a's distinct
    values x, and of its rows y, are found in key b. None on an engine this module has no SQL for yet."""
    if family not in ("postgresql", "mysql") or not pairs:
        return None
    by_i = {c["i"]: c for c in columns}
    sources = sorted({a for a, _ in pairs})
    targets = sorted({b for _, b in pairs})
    s_parts = [f"SELECT {i} AS c, {_expr(family, by_i[i])} AS v, COUNT(*) AS n FROM {by_i[i]['qualified']} "
               f"WHERE {by_i[i]['quoted']} IS NOT NULL GROUP BY {_expr(family, by_i[i])}" for i in sources]
    k_parts = [f"SELECT DISTINCT {i} AS c, {_expr(family, by_i[i])} AS v FROM {by_i[i]['qualified']} "
               f"WHERE {by_i[i]['quoted']} IS NOT NULL" for i in targets]
    p_parts = [f"SELECT {a} AS a, {b} AS b" for a, b in pairs]
    return (
        f"WITH s AS ({' UNION ALL '.join(s_parts)}), "
        f"k AS ({' UNION ALL '.join(k_parts)}), "
        f"p AS ({' UNION ALL '.join(p_parts)}) "
        "SELECT 't' AS kind, s.c AS a, NULL AS b, COUNT(*) AS x, SUM(s.n) AS y FROM s WHERE s.v <> '' GROUP BY s.c "
        "UNION ALL "
        "SELECT 'm' AS kind, p.a, p.b, COUNT(*) AS x, SUM(s.n) AS y FROM p JOIN s ON s.c = p.a "
        "JOIN k ON k.c = p.b AND k.v = s.v WHERE s.v <> '' GROUP BY p.a, p.b"
    )


def timeout_statements(family: str, seconds: Optional[float]) -> List[str]:
    """Statements that stop the counting query after `seconds` (run inside its transaction)."""
    if not seconds:
        return []
    if family == "postgresql":
        return [f"SET LOCAL statement_timeout = '{int(seconds)}s'"]
    if family == "mysql":
        return [f"SET SESSION MAX_EXECUTION_TIME = {int(seconds) * 1000}"]
    return []


def _pct(x: float) -> str:
    return f"{x * 100:.0f}%"


def evaluate(columns: Sequence[Dict[str, Any]], pairs: Sequence[Tuple[int, int]], counts: Sequence[Dict[str, Any]],
             settings: Dict[str, Any], id_suffixes: Iterable[str],
             known: Sequence[Tuple[str, str, str, str]]) -> List[Dict[str, Any]]:
    """Read the counts into proposals: [{source_table_id, source_column, target_table_id, target_column,
    cardinality ('N:1' or '1:1'), distinct_share, row_share, matched_distinct, distinct, matched_rows, rows,
    evidence}] -- strongest first."""
    by_i = {c["i"]: c for c in columns}
    min_d = _num(settings.get("value_link_min_distinct_share"))
    min_r = _num(settings.get("value_link_min_row_share"))
    totals = {int(r["a"]): (_num(r["x"]), _num(r["y"])) for r in counts if r["kind"] == "t"}
    stems = {c["i"]: stem(c["name"], c["table_name"], id_suffixes) for c in columns}
    passed: List[Dict[str, Any]] = []
    allowed = set(pairs)
    for r in counts:
        if r["kind"] != "m":
            continue
        a, b = int(r["a"]), int(r["b"])
        if (a, b) not in allowed or a not in totals:
            continue
        A, B = by_i[a], by_i[b]
        if kind(A["data_type"]) == "int" and A.get("own_key") and B.get("own_key") and stems[a] != stems[b]:
            continue                                                           # guard 3, also here
        d_all, r_all = totals[a]
        d_m, r_m = _num(r["x"]), _num(r["y"])
        ds = d_m / d_all if d_all else 0.0
        rs = r_m / r_all if r_all else 0.0
        if kind(A["data_type"]) == "text":
            if ds < min_d:
                continue                                                       # text: the distinct share decides
        elif not (ds >= min_d or rs >= min_r):
            continue
        unique = _num(A.get("distinct")) >= _num(A.get("rows")) > 0 and not _num(A.get("nulls"))
        card = "1:1" if unique else "N:1"
        evidence = (f"{int(d_m):,} of {int(d_all):,} distinct values ({_pct(rs)} of rows) are found in "
                    f"{B['table_name']}.{B['name']}" + (" (ignoring case)" if kind(A["data_type"]) == "text" else "")
                    + ("; each value appears once (one-to-one)" if card == "1:1" else ""))
        passed.append({"a": a, "b": b, "source_table_id": A["table_id"], "source_column": A["name"],
                       "target_table_id": B["table_id"], "target_column": B["name"], "cardinality": card,
                       "distinct_share": ds, "row_share": rs, "matched_distinct": int(d_m), "distinct": int(d_all),
                       "matched_rows": int(r_m), "rows": int(r_all), "evidence": evidence})
    # a declared key beats a column that is only MEASURED unique (a link table's column can be unique by accident)
    declared_targets = {(p["source_table_id"], p["source_column"]) for p in passed if by_i[p["b"]].get("declared_key")}
    passed = [p for p in passed if by_i[p["b"]].get("declared_key")
              or (p["source_table_id"], p["source_column"]) not in declared_targets]
    # what already points where (known links, then the new ones)
    points: Dict[Tuple[str, str], List[Tuple[str, str]]] = {}
    for s_t, s_c, t_t, t_c in known:
        points.setdefault((s_t, s_c), []).append((t_t, t_c))
    known_points = {k: list(v) for k, v in points.items()}
    for p in passed:
        points.setdefault((p["source_table_id"], p["source_column"]), []).append(
            (p["target_table_id"], p["target_column"]))

    def reaches(start: Tuple[str, str], goal: Tuple[str, str], skip: Optional[Tuple[str, str]] = None,
                graph: Optional[Dict[Tuple[str, str], List[Tuple[str, str]]]] = None) -> bool:
        graph = points if graph is None else graph
        todo, seen = [start], set()
        while todo:
            cur = todo.pop()
            for nxt in graph.get(cur, []):
                if (cur, nxt) == skip:
                    continue
                if nxt == goal:
                    return True
                if nxt not in seen:
                    seen.add(nxt)
                    todo.append(nxt)
        return False

    out = []
    for p in passed:
        src, tgt = (p["source_table_id"], p["source_column"]), (p["target_table_id"], p["target_column"])
        if reaches(tgt, src, graph=known_points):
            continue                       # the key already points back at the column: a reverse or a sibling
        if reaches(src, tgt, skip=(src, tgt)):
            continue                       # a path through another key explains it (a chain)
        out.append(p)
    # one direction for a one-to-one pair: the side with more distinct values is the target
    pair_of = {((p["source_table_id"], p["source_column"]), (p["target_table_id"], p["target_column"])): p for p in out}
    keep = []
    for (src, tgt), p in pair_of.items():
        rev = pair_of.get((tgt, src))
        if rev is not None:
            mine = (_num(by_i_target_distinct(columns, tgt)), 1 if _is_own(columns, tgt) else 0, tgt)
            theirs = (_num(by_i_target_distinct(columns, src)), 1 if _is_own(columns, src) else 0, src)
            if mine < theirs:
                continue
        keep.append(p)
    out = keep
    out.sort(key=lambda p: (-p["distinct_share"], -p["row_share"], p["source_table_id"], p["source_column"]))
    for p in out:
        p.pop("a"), p.pop("b")
    return out


def by_i_target_distinct(columns: Sequence[Dict[str, Any]], ref: Tuple[str, str]) -> float:
    for c in columns:
        if (c["table_id"], c["name"]) == ref:
            return _num(c.get("distinct"))
    return 0.0


def _is_own(columns: Sequence[Dict[str, Any]], ref: Tuple[str, str]) -> bool:
    return any((c["table_id"], c["name"]) == ref and c.get("own_key") for c in columns)
