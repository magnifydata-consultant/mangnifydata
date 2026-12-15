"""(part 4): a short sentence for an answer the system computed with a query.

Until now a SQL-path answer reached the person only as a table headed by the query's own aliases ("count", "sum"),
while a fact answer was a checked sentence. Here the chat model writes one or two sentences from the result rows, and
the sentence is shown ONLY if every number in it appears in the result or the question -- the fact path's rule
using fact_answer_check's own number reading. Otherwise nothing is shown and the table stands alone; a failed call never
breaks the answer.

Gates: at most MAX_ROWS rows (a long list is a table, not a sentence), and the tenant must allow data values to reach
the model (governance.llm_call_allowed(requires_samples=True) -- result rows are data values, the same exposure as the
fact check's). Rows are the MASKED rows the person sees."""
from __future__ import annotations

import json
import re
from decimal import Decimal
from typing import Any, Dict, List, Sequence, Tuple

import chat_llm
import governance
import fact_answer_check as fac

MAX_ROWS = 20

_SYSTEM = (
    "You state the answer to a business question in one or two plain sentences, using ONLY the query result given. "
    "Use everyday business words for what was counted or measured -- never a column alias such as 'count' or 'sum'. "
    "Copy every number exactly as it appears in the result (you may round a decimal to 2 places and add thousands "
    "separators). Do not add numbers, dates or facts that are not in the result. If the result is empty, say that "
    "nothing was found. Answer with the sentences only.")


def _pool(rows: Sequence[Dict[str, Any]], question: str) -> List[Decimal]:
    text = json.dumps(list(rows), default=str) + " " + (question or "")
    # dates come as "2014-06-30T00:00:00" -- split the T and read day / month / year as plain
    # numbers (the "-" is a separator, not a sign); a share (0.0312) may be stated as a percentage (3.12)
    text = re.sub(r"(\d)T(\d)", r"\1 \2", text)
    out = []
    for tok in fac.extract_numbers(text):
        d = fac._to_dec(tok)
        if d is not None:
            out.extend([d, abs(d), d * 100])
    return out


def check(sentence: str, question: str, rows: Sequence[Dict[str, Any]]) -> Tuple[bool, str]:
    """Every number in `sentence` must come from the rows or the question (equal, or the same value rounded)."""
    if not sentence or not sentence.strip():
        return False, "empty sentence"
    pool = _pool(rows, question)
    bad = [t for t in fac.extract_numbers(sentence) if not fac._supported(t, pool)]
    if bad:
        return False, "numbers not in the result: " + ", ".join(bad[:5])
    return True, ""


def phrase(tenant_id: str, question: str, columns: Sequence[str], rows: Sequence[Dict[str, Any]],
           table_name: str) -> Dict[str, Any]:
    """{"answer": str | None, "checked": bool, "reason": str, "cost": float}. Never raises."""
    out = {"answer": None, "checked": False, "reason": "", "cost": 0.0}
    import chat_llm
    if chat_llm.measuring():                                # a measurement grades the rows only
        out["reason"] = "measuring a model: no sentence"
        return out
    if rows is None or len(rows) > MAX_ROWS:
        out["reason"] = f"more than {MAX_ROWS} rows: shown as a table only"
        return out
    if not governance.llm_call_allowed(tenant_id, requires_samples=True):
        out["reason"] = "answer sentences need llm_mode METADATA_AND_SAMPLES (result rows are data values)"
        return out
    user = (f"Question: {question}\nAnswered from the table: {table_name}\nColumns: {', '.join(columns or [])}\n"
            f"Result rows (JSON): {json.dumps(list(rows), default=str)[:6000]}")
    try:
        res = chat_llm.call_chat(tenant_id, _SYSTEM, user, max_tokens=160, temperature=0.0,
                                 log_context={"purpose": "sql_answer_sentence", "table_id": None, "column_name": None,
                                              "context_manifest": {"table": table_name, "row_count": len(rows)}})
    except Exception as exc:  # noqa: BLE001 -- the table still answers; the call's own text goes to the log only
        import public_errors
        out["reason"] = public_errors.public_message("The answer sentence could not be written.", exc)
        return out
    out["cost"] = res.get("cost") or 0.0
    sentence = (res.get("text") or "").strip()
    ok, why = check(sentence, question, rows)
    if ok:
        out.update(answer=sentence, checked=True)
    else:
        out["reason"] = why
    return out
