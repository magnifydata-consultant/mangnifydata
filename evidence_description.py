"""
evidence_description.py -- (phase 3d): descriptions built from EVIDENCE.

PURE COMPUTATION: `evidence_drafts.py` gathers the inputs; this module writes the draft. No model.

For a column, the draft is:
  1. the DATABASE'S OWN COMMENT first, when it SETTLES the description -- it says more than key boilerplate
     ("Primary key.", "Foreign key to X.", per the identifier phrases in settings) in at least `comment_min_words`
     words;
  2. then the facts the comment does not already state, each from evidence: what kind of column it is, what
     it refers to (a declared or confirmed relationship), how many rows are empty, its range, and -- for a code -- its
     values and their labels. How a measure is aggregated is EVIDENCE only (in `facts`), never text: the measurement
     showed "averaged, not summed" in a description overriding questions that asked for a total.
CODE LABELS ("H = High, M = Medium, L = Low") are read from the comment and CHECKED against the values profiling saw
(when the values may be used): a label for a code never seen is dropped and named; a value seen without a label is
named. VALUES appear only when the caller passes them (it applies the two gates: the workspace's sample-data consent
and the column's approval for description generation) and never for a personal-data column, whose range is not shown
either. At most `description_max_values` values are listed; otherwise only their count.

`facts` is the same evidence as labelled lines ({fact, strength: declared / measured / name}) for the AI describer
(digest). `settled` is used where no model writes (the template description); with a model, the model writes
every description from this evidence -- a comment used word for word lost its table's context in the measurement.
A comment that is ONLY code labels does not settle (it says what the codes mean, not what the column is): the model
writes the description and code adds any checked label it left out (`with_labels`).
"""
from __future__ import annotations

import re
from typing import Any, Dict, Iterable, List, Optional, Sequence

MAX_CHARS = 400                 # = table_describer.MAX_DESCRIPTION_CHARS (a test keeps them equal)

_KIND_TEXT = {
    "key": "Identifies each row.",
    "reference": "A reference to another table.",
    "date": "A date or time.",
    "flag": "A yes / no flag.",
    "code": "A code.",
    "year": "A year.",
    "rate": "A rate or percentage.",
    "nonadditive": "A value per row, such as a price or a balance.",
    "amount": "An amount of money.",
    "quantity": "A quantity.",
    "measure": "A number.",
    "label": "A name or label.",
    "free_text": "Free text.",
    "binary": "Binary data, such as a file or an image.",
}
_AGG_TEXT = {"SUM": "summed in totals", "AVG": "averaged, not summed"}


def _num(v: Any) -> Optional[float]:
    try:
        return None if v is None or v == "" else float(v)
    except (TypeError, ValueError):
        return None


def code_key(v: Any) -> str:
    """One spelling per code: padding and case ignored, a whole number written one way ("1.0" -> "1")."""
    s = str(v).strip().lower()
    if s in ("true", "t", "yes", "y"):
        return "1"
    if s in ("false", "f", "no", "n"):
        return "0"
    try:
        f = float(s)
        if f.is_integer():
            return str(int(f))
    except ValueError:
        pass
    return s


def parse_code_labels(comment: Optional[str]) -> Dict[str, str]:
    """{code: label} from a comment listing at least two "code = label" pairs, separated by commas or semicolons."""
    if not comment or "=" not in comment:
        return {}
    pairs = re.findall(r"(?:^|[\s,;:.(])([A-Za-z0-9_]{1,10})\s*=\s*([^=]+?)\s*"
                       r"(?=[,;.]\s*[A-Za-z0-9_]{1,10}\s*=|[.;]?\s*$)", comment.strip())
    out: Dict[str, str] = {}
    for code, label in pairs:
        label = label.strip().rstrip(".").strip()
        if label:
            out[code] = label
    return out if len(out) >= 2 else {}


def check_labels(labels: Dict[str, str], values: Optional[Sequence[Any]]) -> Dict[str, Any]:
    """Keep the labels whose code was seen; name the labelled codes not seen and the values seen without a label.
    Without values (not captured, or not allowed) the labels are kept as the database states them."""
    if values is None:
        return {"kept": dict(labels), "not_seen": [], "unlabelled": []}
    seen = {code_key(v): str(v).strip() for v in values}
    kept = {c: lab for c, lab in labels.items() if code_key(c) in seen}
    not_seen = [c for c in labels if code_key(c) not in seen]
    labelled = {code_key(c) for c in labels}
    unlabelled = [orig for k, orig in seen.items() if k not in labelled]
    return {"kept": kept, "not_seen": not_seen, "unlabelled": unlabelled}


def _sentences(text: str) -> List[str]:
    return [s.strip() for s in re.split(r"(?<=[.!?])\s+", text.strip()) if s.strip()]


def _is_boilerplate(sentence: str, phrases: Iterable[str]) -> bool:
    low = sentence.lower()
    return any(p and p.lower() in low for p in phrases)


def comment_settles(comment: Optional[str], phrases: Iterable[str], min_words: int) -> bool:
    """True when the comment describes the column: after dropping key-boilerplate sentences, at least `min_words`
    words remain."""
    if not comment or not comment.strip():
        return False
    phrases = list(phrases)
    rest = " ".join(s for s in _sentences(comment) if not _is_boilerplate(s, phrases))
    labels = parse_code_labels(rest)
    if labels:   # code labels alone say what the codes mean, not what the column is
        for code, label in labels.items():
            rest = re.sub(rf"(?:^|(?<=[\s,;:.(])){re.escape(code)}\s*=\s*{re.escape(label)}", " ", rest, count=1)
    return len(re.findall(r"[A-Za-z]{2,}", rest)) >= max(1, int(min_words or 1))


def _clip(text: str) -> str:
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) <= MAX_CHARS:
        return text
    cut = text[:MAX_CHARS]
    end = cut.rfind(". ")
    return (cut[:end + 1] if end > MAX_CHARS // 2 else cut[:MAX_CHARS - 1].rstrip() + "…")


def _sentence(s: str) -> str:
    s = s.strip()
    return s if s.endswith((".", "!", "?")) else s + "."


def _fmt(v: Any) -> str:
    f = _num(v)
    if f is None:
        return str(v)
    return f"{int(f):,}" if f.is_integer() else f"{f:,.2f}"


def _is_boolean(data_type: Optional[str]) -> bool:
    dt = (data_type or "").strip().lower()
    return dt.startswith("bool") or dt in ("bit", "bit(1)")


def _as_true_false(text: str, labels: Dict[str, str]) -> str:
    """In a TRUE / FALSE column, the comment's "1 = ..." / "0 = ..." become "true = ..." / "false = ..." -- a query
    must compare the column with true or false, never with 1 or 0 (a database rejects that)."""
    for code, word in (("1", "true"), ("0", "false")):
        if code in labels:
            text = re.sub(rf"(?:^|(?<=[\s,;:.(])){code}\s*=\s*", f"{word} = ", text, count=1)
    return text


def column_draft(c: Dict[str, Any], phrases: Iterable[str], settings: Dict[str, Any]) -> Dict[str, Any]:
    """One column's draft. `c`: column_name, data_type, comment, kind, aggregation_method, reference ("table.column"
    or None), rows, distinct, nulls, min_value, max_value, values (None = not allowed or not captured), pii."""
    phrases = list(phrases)
    max_values = int(_num(settings.get("description_max_values")) or 12)
    min_words = int(_num(settings.get("comment_min_words")) or 2)
    comment = (c.get("comment") or "").strip() or None
    kind, agg, pii = c.get("kind"), (c.get("aggregation_method") or "").upper(), bool(c.get("pii"))
    values = None if pii else c.get("values")
    facts: List[Dict[str, str]] = []
    if comment:
        facts.append({"fact": f"the database's comment: \"{comment}\"", "strength": "declared"})
    settled = comment_settles(comment, phrases, min_words)
    seen_tf = values is not None and len(values) > 0 and \
        {str(v).strip().lower() for v in values} <= {"true", "false", "t", "f"}
    boolean = _is_boolean(c.get("data_type")) or seen_tf          # a user-defined type can hold true / false too
    raw_labels = parse_code_labels(comment)
    tf = boolean and bool(raw_labels) and set(raw_labels) <= {"0", "1"}
    if boolean:
        facts.append({"fact": "stored as true / false" + (" (the comment's 1 = true, 0 = false)" if tf else ""),
                      "strength": "declared"})
    parts: List[str] = []
    if settled:
        text = " ".join(s for s in _sentences(comment) if not _is_boilerplate(s, phrases))
        parts.append(_sentence(_as_true_false(text, raw_labels) if tf else text))
    else:
        parts.append(_KIND_TEXT.get(kind or "", "A column."))
    said = " ".join(parts).lower()
    ref = c.get("reference")
    if ref:
        facts.append({"fact": f"refers to {ref}", "strength": "declared"})
        if ref.lower() not in said:
            parts.append(f"Refers to {ref}.")
    if kind:
        facts.append({"fact": f"kind: {kind}" + (f", {_AGG_TEXT[agg]}" if agg in _AGG_TEXT else ""),
                      "strength": "measured"})
    # (measured): aggregation is EVIDENCE for the describer, never a sentence of the description -- the SQL writer
    # reads descriptions, and "averaged, not summed" overrode questions that asked for a total
    labels = raw_labels
    check = check_labels(labels, values)
    kept = check["kept"]
    if tf:
        kept = {("true" if k == "1" else "false"): v for k, v in kept.items()}
    if check["not_seen"]:
        facts.append({"fact": f"the comment names code(s) not seen in the data: {', '.join(check['not_seen'])}",
                      "strength": "measured"})
    if labels and check["unlabelled"]:
        facts.append({"fact": f"value(s) seen without a label in the comment: {', '.join(check['unlabelled'])}",
                      "strength": "measured"})
    distinct = _num(c.get("distinct"))
    if values is not None:
        facts.append({"fact": f"values seen: {', '.join(str(v).strip() for v in list(values)[:max_values])}"
                              + (" ..." if len(values) > max_values else ""), "strength": "measured"})
    if kind in ("code", "flag", "label", "year") or labels:
        if kept and not settled:
            parts.append("Codes: " + ", ".join(f"{k} = {v}" for k, v in kept.items()) + ".")
        elif not labels and values is not None and len(values) == 1:
            parts.append(f"Only one value: {str(values[0]).strip()}.")
        elif not labels and values is not None and 0 < len(values) <= max_values:
            parts.append(f"One of {len(values)} values: " + ", ".join(str(v).strip() for v in values) + ".")
        elif not labels and distinct and distinct > 0:
            parts.append(f"{int(distinct):,} distinct values.")
    rows, nulls = _num(c.get("rows")), _num(c.get("nulls"))
    if rows and nulls:
        share = nulls / rows
        if share >= 0.01:
            parts.append(f"Empty in {share * 100:.0f}% of rows.")
            facts.append({"fact": f"empty in {share * 100:.0f}% of rows", "strength": "measured"})
    if not pii and kind in ("rate", "nonadditive", "amount", "quantity", "measure", "date", "year"):
        lo, hi = c.get("min_value"), c.get("max_value")
        if lo not in (None, "") and hi not in (None, ""):
            facts.append({"fact": f"range {lo} to {hi}", "strength": "measured"})
            if kind != "date":
                parts.append(f"From {_fmt(lo)} to {_fmt(hi)}.")
    return {"text": _clip(" ".join(p for p in parts if p)), "settled": settled, "labels": kept, "facts": facts}


def table_draft(t: Dict[str, Any], phrases: Iterable[str], settings: Dict[str, Any]) -> Dict[str, Any]:
    """One table's draft. `t`: table_name, comment, rows, key (list of column names), references (table names),
    duplicate_rows_except_key."""
    phrases = list(phrases)
    min_words = int(_num(settings.get("comment_min_words")) or 2)
    comment = (t.get("comment") or "").strip() or None
    settled = comment_settles(comment, phrases, min_words)
    facts: List[Dict[str, str]] = []
    parts: List[str] = []
    if comment:
        facts.append({"fact": f"the database's comment: \"{comment}\"", "strength": "declared"})
    if settled:
        parts.append(_sentence(comment))
    rows = _num(t.get("rows"))
    if rows is not None:
        key = t.get("key") or []
        parts.append(f"{int(rows):,} rows" + (f", each identified by {', '.join(key)}." if key else "."))
        facts.append({"fact": f"{int(rows):,} rows", "strength": "measured"})
    refs = [r for r in (t.get("references") or []) if r]
    if refs:
        parts.append("Refers to " + ", ".join(refs) + ".")
        facts.append({"fact": "refers to " + ", ".join(refs), "strength": "declared"})
    dk = _num(t.get("duplicate_rows_except_key"))
    if dk:
        parts.append(f"{int(dk):,} rows are identical except their key.")
        facts.append({"fact": f"{int(dk):,} rows identical except their key", "strength": "measured"})
    return {"text": _clip(" ".join(parts)), "settled": settled, "facts": facts}


def with_labels(text: str, labels: Dict[str, str]) -> str:
    """The text with every checked code label present: the missing ones are added as "Codes: ..." (within the
    limit)."""
    if not labels:
        return text
    low = (text or "").lower()
    missing = {c: lab for c, lab in labels.items() if lab.lower() not in low}
    if not missing:
        return text
    return _clip(f"{(text or '').rstrip()} Codes: " + ", ".join(f"{c} = {lab}" for c, lab in labels.items()) + ".")


def sql_facts(c: Dict[str, Any], draft: Dict[str, Any]) -> str:
    """the SQL writer's bracket of LABELLED FACTS for one column -- its database type (true / false
    above all), the checked code labels, what it refers to, its range and how often it is empty. FACTS ONLY, never
    advice (digest: the question's own words decide how to aggregate); nothing for personal data beyond the
    type. '' when there is nothing worth saying."""
    pii = bool(c.get("pii"))
    values = None if pii else c.get("values")
    seen_tf = values is not None and len(values) > 0 and \
        {str(v).strip().lower() for v in values} <= {"true", "false", "t", "f"}
    out: List[str] = []
    dt = (c.get("data_type") or "").strip().lower()
    if _is_boolean(dt) or seen_tf:
        out.append("[declared] stored as true / false")
    elif dt and dt not in ("domain", "null", "user-defined", "unknown"):
        out.append(f"[declared] type {dt}")
    labels = {} if pii else (draft or {}).get("labels") or {}
    if labels:
        out.append("[declared] codes: " + ", ".join(f"{k} = {v}" for k, v in labels.items()))
    if c.get("reference"):
        out.append(f"[declared] refers to {c['reference']}")
    lo, hi = c.get("min_value"), c.get("max_value")
    if not pii and lo not in (None, "") and hi not in (None, "") and \
            (c.get("kind") in ("rate", "nonadditive", "amount", "quantity", "measure", "year", "date")
             or _num(lo) is not None):
        out.append(f"[measured] {_fmt(lo) if _num(lo) is not None else lo} to {_fmt(hi) if _num(hi) is not None else hi}")
    rows, nulls = _num(c.get("rows")), _num(c.get("nulls"))
    if rows and nulls and nulls / rows >= 0.01:
        out.append(f"[measured] empty in {nulls / rows * 100:.0f}% of rows")
    return "; ".join(out)
