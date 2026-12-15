"""
fact_answer_check.py -- the "checked answer" step of facts-first routing.

Flow (caller = layer3/layer5): top-k candidate facts in the plausible band
-> one LLM call via chat_llm.call_chat() with build_messages() ->
parse_and_validate() -> accept only if every deterministic check passes.

The LLM may SELECT facts and PHRASE an answer. It may not compute: every
number in its answer must already appear in the cited facts (or the
question). Rounding a stated number is allowed (12.345 -> 12.3 / 12);
arithmetic is not (no sums, differences, percentages it derived itself).
Any failure -> not answerable -> fall through per answer_policy.

Pure module: no DB, no network.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Dict, List, Optional, Sequence

SYSTEM_PROMPT = (
    "You decide whether a question can be answered using ONLY the verified facts "
    "provided. Do not use outside knowledge. Do not calculate new numbers: you may "
    "only restate numbers that appear in the facts (rounding is fine; sums, "
    "differences, ratios or percentages you work out yourself are NOT allowed). "
    "If the facts do not fully answer the question, set answerable to false. "
    # a fact may say what it is about ("About:") -- a true fact about something else is no answer
    "A fact may say what it is about (About:). Set answerable to false when the facts are about a different thing "
    "than the question asks about. "
    'Respond with JSON only, no prose, no markdown: '
    '{"answerable": true|false, "fact_ids": ["..."], "answer": "..."}'
)

_NUM_RE = re.compile(r"(?<![\w.])-?\d[\d,]*(?:\.\d+)?(?![\w])")


@dataclass
class CandidateFact:
    fact_id: str
    text: str                      # fact_text
    value_json: Optional[str] = None   # fact_value serialized
    computed_at: Optional[str] = None
    similarity: Optional[float] = None
    subject: Optional[str] = None      # what the fact is about -- its table's business name + description


@dataclass
class CheckResult:
    accepted: bool
    reason: str
    answer: Optional[str] = None
    fact_ids: List[str] = field(default_factory=list)
    unsupported_numbers: List[str] = field(default_factory=list)


# what the business's own vocabulary means for this judgement. Shown only when a
# signed-off word appears in the question; the number check below is unchanged by it.
# a word marked "may mean" is a broad one (synonym_quality) -- a hint, not a confirmation;
# and every word, confirmed or not, holds only for a fact about the subject the question asks about.
VOCABULARY_RULE = (
    "A fact about a term listed above with \"=\" answers a question that uses one of that term's words, even where "
    "the word's everyday meaning is different -- this business has confirmed what its words mean. A word listed "
    "with \"may mean\" is a common word that also fits other things here: it is only a possible meaning. Either way "
    "the fact must be about the subject the question asks about. Still set answerable to false when the question "
    "asks for more than the facts give, such as a breakdown, a comparison or a period the facts do not cover."
)
_DEFINITION_CHARS = 300


def vocabulary_block(vocabulary: Optional[Sequence[Dict]]) -> str:
    """The \"business vocabulary\" section of the checked-answer prompt: each signed-off term whose
    words appear in the question, with those words and the term's definition. Empty when there is none."""
    lines = []
    for v in vocabulary or []:
        term = (v.get("term") or "").strip()
        if not term:
            continue
        words = ", ".join('"' + w + '"' for w in (v.get("words") or []) if w)
        possible = ", ".join('"' + w + '"' for w in (v.get("possible") or []) if w)
        d = (v.get("definition") or "").strip()
        d = (": " + (d if len(d) <= _DEFINITION_CHARS else d[:_DEFINITION_CHARS].rstrip() + "...")) if d else ""
        if words or not possible:
            lines.append((f"- {words} = the term \"{term}\"" if words else f"- the term \"{term}\"") + d)
        if possible:
            lines.append(f"- {possible} may mean the term \"{term}\"" + ("" if words else d))
    if not lines:
        return ""
    return ("Business vocabulary (confirmed by this business -- what the words in the question mean here):\n"
            + "\n".join(lines) + "\n" + VOCABULARY_RULE)


def build_messages(question: str, candidates: Sequence[CandidateFact],
                   vocabulary: Optional[Sequence[Dict]] = None) -> List[Dict[str, str]]:
    blocks = []
    for c in candidates:
        when = f" (computed {c.computed_at})" if c.computed_at else ""
        about = f"About: {c.subject}\n" if c.subject else ""
        blocks.append(f"[fact_id: {c.fact_id}]{when}\n{about}{c.text}")
    vocab = vocabulary_block(vocabulary)
    user = ("Question: " + question.strip() + ("\n\n" + vocab if vocab else "")
            + "\n\nVerified facts:\n\n" + "\n\n".join(blocks))
    return [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": user}]


def _to_dec(tok: str) -> Optional[Decimal]:
    try:
        return Decimal(tok.replace(",", ""))
    except InvalidOperation:
        return None


def extract_numbers(text: str) -> List[str]:
    return _NUM_RE.findall(text or "")


def _supported(ans_tok: str, pool: List[Decimal]) -> bool:
    a = _to_dec(ans_tok)
    if a is None:
        return True
    places = -a.as_tuple().exponent if a.as_tuple().exponent < 0 else 0
    q = Decimal(1).scaleb(-places)
    for p in pool:
        if p == a or p.quantize(q, rounding=ROUND_HALF_UP) == a:
            return True
        # integer answers may round in either direction of display (1,234.5 -> 1,235 or 1,234)
        if places == 0 and abs(p - a) < 1:
            return True
    return False


def _strip_fences(raw: str) -> str:
    s = raw.strip()
    s = re.sub(r"^```(?:json)?\s*", "", s)
    s = re.sub(r"\s*```$", "", s)
    return s.strip()


def parse_and_validate(raw: str, question: str,
                       candidates: Sequence[CandidateFact]) -> CheckResult:
    try:
        obj = json.loads(_strip_fences(raw))
    except (json.JSONDecodeError, TypeError):
        return CheckResult(False, "unparseable response")
    if not isinstance(obj, dict) or not isinstance(obj.get("answerable"), bool):
        return CheckResult(False, "missing boolean 'answerable'")
    if not obj["answerable"]:
        return CheckResult(False, "model judged not answerable")
    ids = obj.get("fact_ids")
    answer = obj.get("answer")
    if not isinstance(ids, list) or not ids or not all(isinstance(i, str) for i in ids):
        return CheckResult(False, "answerable but no fact_ids cited")
    if not isinstance(answer, str) or not answer.strip():
        return CheckResult(False, "answerable but empty answer")
    by_id = {c.fact_id: c for c in candidates}
    unknown = [i for i in ids if i not in by_id]
    if unknown:
        return CheckResult(False, f"cited fact_ids not among candidates: {unknown}")
    pool_text = question + "\n" + "\n".join(
        by_id[i].text + "\n" + (by_id[i].value_json or "") for i in ids)
    pool = [d for d in (_to_dec(t) for t in extract_numbers(pool_text)) if d is not None]
    bad = [t for t in extract_numbers(answer) if not _supported(t, pool)]
    if bad:
        return CheckResult(False, "answer contains numbers not in cited facts",
                           answer=answer, fact_ids=ids, unsupported_numbers=bad)
    return CheckResult(True, "ok", answer=answer.strip(), fact_ids=list(dict.fromkeys(ids)))
