"""
column_evidence.py -- (phase 3a): a column's TYPE, ROLE and AGGREGATION from EVIDENCE.

PURE COMPUTATION: no database, no files, no network, no model -- the caller (`evidence_roles.py`) gathers the
inputs and stores the verdict. Every word comes from the word lists passed in and every threshold from the settings
passed in (settings data): nothing here knows any particular database or language.

THE ORDER (fixed; the first rule that decides wins, every other signal is still recorded as evidence):

  1. Declared structure  -- the data type (date, boolean, money), a primary or unique key, a declared reference
                            (foreign key, either side), declared allowed values, a small declared integer range.
  2. Strong measurement  -- values only 0 / 1 (a flag); non-integer values only between 0 and 1 (a rate); a unique,
                            never-null whole number in a table big enough to mean it (a key) -- unless a measure
                            word says otherwise.
  3. Declared text       -- the source's own COMMENT, read with the same word lists ("foreign key", "percentage" ...).
  4. The name            -- the same word lists on the column name (identifier endings, year, price / rate, amount,
                            quantity, code words). A year name must also fit the year range when it was measured.
  5. Weak measurement    -- few distinct whole numbers over many rows (a code). Weaker than a name: "1-8" is a
                            quantity when the name says so.
  6. The type alone      -- any other number is a summed measure; text is a label, or free text when long.

Every verdict carries `basis` (the strength of the rule that decided: declared / measured / name / type) and
`evidence`, a list of {signal, strength, detail} -- what the consultant and the pages are shown (rule: settled
evidence goes to the AI labelled by strength).

The allowed values are those of the review lists (`review_template.DATA_ROLE_VALUES` / `AGGREGATION_METHOD_VALUES`).
"""
from __future__ import annotations

import re
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

RULES_VERSION = "3a.1"

WORD_LISTS = ("identifier_suffix", "identifier_phrase", "code", "nonadditive", "currency", "additive", "percentage", "year",
              "exception")
SETTING_NAMES = ("low_cardinality", "measured_min_rows", "key_min_rows", "code_max_ratio", "free_text_avg_length",
                 "year_min", "year_max")

_INT_TYPES = ("int", "serial")                      # integer, smallint, bigint, tinyint, mediumint, serial ...
_NUM_TYPES = ("numeric", "decimal", "number", "real", "double", "float", "money", "currency")
_DATE_TYPES = ("date", "time")                      # date, timestamp, datetime, time ...
_BOOL_TYPES = ("bool", "bit")
_MONEY_TYPES = ("money", "currency")
_UUID_TYPES = ("uuid", "uniqueidentifier")
_BINARY_TYPES = ("bytea", "blob", "binary", "image", "geometry", "geography")


# --------------------------------------------------------------------------------------------------------------
# small helpers
# --------------------------------------------------------------------------------------------------------------
def _type(data_type: Optional[str]) -> str:
    return (data_type or "").strip().lower()


def is_integer_type(data_type: Optional[str]) -> bool:
    dt = _type(data_type)
    if any(t in dt for t in _INT_TYPES) and "interval" not in dt and "point" not in dt:
        return True
    # NUMERIC(p, 0) / NUMBER(p) hold whole numbers only
    m = re.match(r"^(numeric|decimal|number)\s*\(\s*\d+\s*(?:,\s*0\s*)?\)$", dt)
    return bool(m)


def is_numeric_type(data_type: Optional[str]) -> bool:
    dt = _type(data_type)
    return is_integer_type(dt) or any(t in dt for t in _NUM_TYPES)


def is_date_type(data_type: Optional[str]) -> bool:
    dt = _type(data_type)
    return any(t in dt for t in _DATE_TYPES) and "interval" not in dt


def is_boolean_type(data_type: Optional[str]) -> bool:
    dt = _type(data_type)
    return dt.startswith("bool") or dt in ("bit", "bit(1)")


def _num(v: Any) -> Optional[float]:
    if v is None or v == "":
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def tokens(text: Optional[str]) -> List[str]:
    """Split a name or a comment into lower-case words: snake_case, camelCase, spaces and punctuation."""
    if not text:
        return []
    s = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", str(text))
    return [t for t in re.split(r"[^A-Za-z0-9]+", s.lower()) if t]


def _word_hit(toks: Sequence[str], words: Iterable[str], whole_only: bool = False,
              exceptions: Iterable[str] = ()) -> Optional[str]:
    """The first word of the list found in the tokens: a whole token, or (names only) a token that starts or ends
    with it -- joined lower-case names ("listprice", "fiscalyear") carry no separators. A token that starts or ends
    with an EXCEPTION word ("discount" is not a count) is matched whole only."""
    ws = [w.strip().lower() for w in words if w and w.strip()]
    ex = [e.strip().lower() for e in exceptions if e and e.strip()]
    for w in ws:
        if " " in w:
            continue
        for t in toks:
            if t == w:
                return w
            if whole_only or len(t) <= len(w) + 1 or not (t.endswith(w) or t.startswith(w)):
                continue
            if any(t == e or t.startswith(e) or t.endswith(e) for e in ex if w in e):
                continue
            return w
    return None


def _phrase_hit(text: Optional[str], phrases: Iterable[str]) -> Optional[str]:
    low = " ".join(tokens(text))
    for p in phrases:
        p = " ".join(tokens(p))
        if p and re.search(rf"(?:^| ){re.escape(p)}(?: |$)", low):
            return p
    return None


def _ident_suffix(name: str, toks: Sequence[str], suffixes: Iterable[str]) -> Optional[str]:
    """An identifier ending: the last token IS one ("customer_id"), or a joined name ends with one after at least
    two letters ("customerid")."""
    if not toks:
        return None
    last = toks[-1]
    for s in [x.strip().lower() for x in suffixes if x and x.strip()]:
        if last == s or (len(last) >= len(s) + 2 and last.endswith(s)):
            return s
    return None


# --------------------------------------------------------------------------------------------------------------
# check constraints -> allowed values / ranges (declared)
# --------------------------------------------------------------------------------------------------------------
_IDENT = r"[`\"\[]?([A-Za-z_][A-Za-z0-9_]*)[`\"\]]?"


def _clean_literal(x: str) -> str:
    x = x.strip()
    x = re.sub(r"^_[A-Za-z0-9]+(?=')", "", x)               # MySQL charset introducer: _utf8mb4'a'
    x = re.sub(r"::[A-Za-z ]+(\(\d+\))?$", "", x)           # PostgreSQL cast: 'M'::text, 1::integer
    x = x.strip().strip("()").strip()
    if len(x) >= 2 and x[0] == x[-1] and x[0] in "'\"":
        x = x[1:-1]
    return x


def parse_check_constraint(content: str, column_names: Sequence[str]) -> Dict[str, Dict[str, Any]]:
    """Read ONE column's allowed values or numeric range from a check constraint's text, as the engines print it
    (PostgreSQL `col = ANY (ARRAY[...])`, `(col >= a) AND (col <= b)`; MySQL `col in (...)`). Anything with OR, or
    naming more than one of the table's columns, is left alone -- it is a rule between columns, not a column's
    values. Returns {column: {"allowed_values": [...]}} or {column: {"declared_range": (lo, hi)}}, or {}."""
    if not content:
        return {}
    body = content.split(":", 1)[1] if re.match(r"^\s*[A-Za-z0-9_\-\.\"`]+\s*:", content) else content
    low = body.lower()
    if re.search(r"\bor\b", low):
        return {}
    cols = {c.lower(): c for c in column_names}
    named = {m.lower() for m in re.findall(r"[A-Za-z_][A-Za-z0-9_]*", body)} & set(cols)
    if len(named) != 1:
        return {}
    col = cols[named.pop()]
    m = re.search(r"=\s*any\s*\(\s*array\s*\[(.*?)\]", body, re.I | re.S)
    if m is None:
        m = re.search(r"\bin\s*\((.*?)\)\s*\)*\s*$", body, re.I | re.S)
    if m is not None:
        values = [_clean_literal(v) for v in re.split(r",(?=(?:[^']*'[^']*')*[^']*$)", m.group(1)) if v.strip()]
        return {col: {"allowed_values": values}} if values else {}
    lo = re.search(rf"{_IDENT}\)?\s*>=?\s*\(?'?(-?\d+(?:\.\d+)?)'?", body)
    hi = re.search(rf"{_IDENT}\)?\s*<=?\s*\(?'?(-?\d+(?:\.\d+)?)'?", body)
    if lo and hi and lo.group(1).lower() == col.lower() == hi.group(1).lower():
        return {col: {"declared_range": (float(lo.group(2)), float(hi.group(2)))}}
    return {}


# --------------------------------------------------------------------------------------------------------------
# the judge
# --------------------------------------------------------------------------------------------------------------
_VERDICT = {
    #  kind         semantic_type (None = from the data type)  data_role     aggregation
    "key":        ("identifier", "identifier", "NONE"),
    "reference":  ("identifier", "identifier", "NONE"),
    "date":       ("date", "timestamp", "NONE"),
    "flag":       (None, "dimension", "NONE"),
    "code":       (None, "dimension", "NONE"),
    "year":       ("numeric", "dimension", "NONE"),
    "rate":       ("percentage", "measure", "AVG"),
    "nonadditive": (None, "measure", "AVG"),
    "amount":     ("currency", "measure", "SUM"),
    "quantity":   ("numeric", "measure", "SUM"),
    "measure":    ("numeric", "measure", "SUM"),
    "label":      ("text", "dimension", "NONE"),
    "free_text":  ("text", "attribute", "NONE"),
    "binary":     ("text", "attribute", "NONE"),
}


def _base_type(data_type: Optional[str]) -> str:
    if is_date_type(data_type):
        return "date"
    return "numeric" if is_numeric_type(data_type) else "text"


def classify(column: Dict[str, Any], words: Dict[str, Sequence[str]], settings: Dict[str, Any]) -> Dict[str, Any]:
    """One column's verdict. `column` keys (all optional except column_name / data_type):
       column_name, data_type, is_primary_key, is_unique (a declared single-column unique key), fk_out (it declares a
       reference), referenced_by (another table's declared reference points at it), name_reference (a relationship
       suggested from names), comment, allowed_values, declared_range, row_count, distinct_count, null_count,
       min_value, max_value, avg_length.
    Returns {kind, semantic_type, data_role, aggregation_method, basis, evidence, rules_version}."""
    w = {k: list(words.get(k) or []) for k in WORD_LISTS}
    s = settings
    name = str(column.get("column_name") or "")
    dt = column.get("data_type")
    ntoks, ctoks = tokens(name), tokens(column.get("comment"))
    comment = column.get("comment")
    numeric, integer = is_numeric_type(dt), is_integer_type(dt)
    rows, distinct, nulls = _num(column.get("row_count")), _num(column.get("distinct_count")), _num(column.get("null_count"))
    mn, mx, avg_len = _num(column.get("min_value")), _num(column.get("max_value")), _num(column.get("avg_length"))
    low_card = int(_num(s.get("low_cardinality")) or 0)
    measured_min_rows = _num(s.get("measured_min_rows")) or 0
    key_min_rows = _num(s.get("key_min_rows")) or 0
    code_max_ratio = _num(s.get("code_max_ratio"))
    year_min, year_max = _num(s.get("year_min")), _num(s.get("year_max"))
    free_text_len = _num(s.get("free_text_avg_length"))

    ev: List[Dict[str, str]] = []

    def add(signal: str, strength: str, detail: str) -> None:
        ev.append({"signal": signal, "strength": strength, "detail": detail})

    # ---------- gather every signal (all are recorded, whichever decides) ----------
    if dt:
        add("data type", "declared", str(dt))
    if column.get("is_primary_key"):
        add("primary key", "declared", "part of the table's primary key")
    if column.get("is_unique"):
        add("unique key", "declared", "a declared unique key")
    if column.get("fk_out"):
        add("declared reference", "declared", "a foreign key from this column")
    if column.get("referenced_by"):
        add("referenced", "declared", "another table's foreign key points at this column")
    if column.get("name_reference"):
        add("suggested reference", "name", "a relationship suggested from the names")
    allowed = column.get("allowed_values")
    if allowed:
        add("allowed values", "declared", ", ".join(str(a) for a in list(allowed)[:12]))
    rng = column.get("declared_range")
    if rng:
        add("declared range", "declared", f"{rng[0]:g} to {rng[1]:g}")
    if comment:
        add("source comment", "declared", str(comment)[:200])
    profiled = rows is not None and distinct is not None
    if profiled:
        add("distinct values", "measured", f"{int(distinct)} of {int(rows)} rows"
            + (f", {int(nulls)} empty" if nulls else ""))
    if mn is not None and mx is not None:
        add("value range", "measured", f"{mn:g} to {mx:g}")
    if avg_len is not None and not numeric:
        add("text length", "measured", f"{avg_len:g} characters on average")

    c_ident = _phrase_hit(comment, w["identifier_phrase"])
    c_pct = _word_hit(ctoks, w["percentage"], whole_only=True)
    c_nonadd = _word_hit(ctoks, w["nonadditive"], whole_only=True)
    c_cur = _word_hit(ctoks, w["currency"], whole_only=True)
    c_add = _word_hit(ctoks, w["additive"], whole_only=True)
    n_ident = _ident_suffix(name, ntoks, w["identifier_suffix"])
    exc = w["exception"]
    n_year = _word_hit(ntoks, w["year"], exceptions=exc)
    n_pct = _word_hit(ntoks, w["percentage"], exceptions=exc)
    n_nonadd = _word_hit(ntoks, w["nonadditive"], exceptions=exc)
    n_cur = _word_hit(ntoks, w["currency"], exceptions=exc)
    n_add = _word_hit(ntoks, w["additive"], exceptions=exc)
    n_code = _word_hit(ntoks, w["code"], exceptions=exc)
    for hit, label, strength in ((c_ident, "comment names an identifier", "declared"),
                                 (c_pct or c_nonadd, "comment names a rate or average", "declared"),
                                 (c_cur, "comment names money", "declared"), (c_add, "comment names a quantity", "declared"),
                                 (n_ident, "name ends like an identifier", "name"), (n_year, "name says year", "name"),
                                 (n_pct or n_nonadd, "name says rate or average", "name"),
                                 (n_cur, "name says money", "name"), (n_add, "name says quantity", "name"),
                                 (n_code, "name says code", "name")):
        if hit:
            add(label, strength, hit)
    measure_word = bool(c_pct or c_nonadd or c_cur or c_add or n_pct or n_nonadd or n_cur or n_add)

    whole = integer or (numeric and mn is not None and mx is not None and float(mn).is_integer()
                        and float(mx).is_integer())

    def unique_now() -> bool:
        return profiled and rows > 1 and distinct >= rows and not nulls

    def verdict(kind: str, basis: str, semantic_type: Optional[str] = None) -> Dict[str, Any]:
        st, role, agg = _VERDICT[kind]
        st = semantic_type or st or _base_type(dt)
        if kind == "reference" and not numeric and not any(t in _type(dt) for t in _UUID_TYPES):
            role = "dimension"        # a text code pointing at a lookup ("currency code") is what people group by
        return {"kind": kind, "semantic_type": st, "data_role": role, "aggregation_method": agg, "basis": basis,
                "evidence": ev, "rules_version": RULES_VERSION}

    def money_type() -> Optional[str]:
        return "currency" if (any(t in _type(dt) for t in _MONEY_TYPES) or c_cur or n_cur) else None

    # ---------- 1. declared structure ----------
    if any(t in _type(dt) for t in _BINARY_TYPES):
        return verdict("binary", "declared")
    if is_date_type(dt):
        return verdict("date", "declared")
    if is_boolean_type(dt):
        return verdict("flag", "declared", "text")
    if column.get("fk_out"):
        return verdict("reference", "declared")
    if column.get("is_primary_key") or column.get("is_unique") or column.get("referenced_by"):
        return verdict("key", "declared")
    if allowed:
        vals = {str(a).strip().lower() for a in allowed}
        return verdict("flag" if vals <= {"0", "1", "true", "false"} and len(vals) <= 2 else "code", "declared")
    if rng and integer and low_card and (rng[1] - rng[0] + 1) <= low_card and not measure_word:
        return verdict("code", "declared")
    if any(t in _type(dt) for t in _MONEY_TYPES):
        return verdict("nonadditive" if (c_nonadd or n_nonadd) else "amount", "declared", "currency")
    if any(t in _type(dt) for t in _UUID_TYPES):
        return verdict("key" if unique_now() else "reference", "declared")

    # ---------- 2. strong measurement ----------
    if numeric and profiled and mn is not None and mx is not None:
        if distinct == 2 and mn == 0 and mx == 1 and not measure_word:
            return verdict("flag", "measured")
        if not integer and distinct > 2 and mn >= 0 and mx <= 1 and not (c_cur or n_cur):
            return verdict("rate", "measured", "percentage")
    if integer and unique_now() and rows >= key_min_rows and not measure_word:
        return verdict("key", "measured")

    # ---------- 3. the source's comment (declared text) ----------
    if c_ident and numeric:
        return verdict("key" if unique_now() else "reference", "declared")
    if numeric and (c_pct or c_nonadd):
        if c_pct:
            return verdict("rate", "declared", "percentage")
        return verdict("nonadditive", "declared", money_type() or "numeric")
    if numeric and c_cur:
        return verdict("amount", "declared")
    if numeric and c_add:
        return verdict("quantity", "declared")

    # ---------- 4. the name ----------
    if n_ident and (whole or not numeric) and not measure_word:
        if numeric or (avg_len is not None and avg_len <= 40) or avg_len is None:
            return verdict("key" if unique_now() else "reference", "name")
    if n_year and whole:
        fits = mn is None or mx is None or (year_min is not None and year_max is not None
                                            and year_min <= mn and mx <= year_max)
        if fits:
            return verdict("year", "name")
    if numeric and (n_pct or n_nonadd):
        if n_pct and not n_cur:
            return verdict("rate", "name", "percentage")
        return verdict("nonadditive", "name", money_type() or "numeric")
    if numeric and n_cur:
        return verdict("amount", "name")
    if numeric and n_add:
        return verdict("quantity", "name")
    if n_code and (integer or not numeric):
        return verdict("code", "name")

    # ---------- 5. weak measurement ----------
    if integer and profiled and low_card and rows >= measured_min_rows and 0 < distinct <= low_card \
            and (code_max_ratio is None or distinct / rows <= code_max_ratio):
        return verdict("code", "measured")

    # ---------- 6. the type alone ----------
    if numeric:
        return verdict("measure", "type")
    if avg_len is not None and free_text_len is not None and avg_len >= free_text_len:
        return verdict("free_text", "measured")
    return verdict("label", "type")


def describe_aggregation(aggregation_method: Optional[str]) -> str:
    """The plain words for a measure's aggregation, used by the template description."""
    return {"SUM": "typically summed", "AVG": "typically averaged, not summed", "COUNT": "typically counted",
            "MIN": "typically read as a minimum", "MAX": "typically read as a maximum"}.get(
        (aggregation_method or "").upper(), "not aggregated")
