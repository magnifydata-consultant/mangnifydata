"""
glossary_clarification.py.

When the reference-glossary linker (link_reference_glossary.py) cannot bind a
column or table to a pre-built term with confidence, it records a QUESTION
here instead of proposing a guess. The implementation run pauses on open
questions -- in human AND LLM mode -- and resumes once the answers come back
through the review template ("Glossary Clarifications" sheet).

A question is asked only when:
  - the LLM itself answers "clarify" (it judged the metadata insufficient and
    said what it needs to know), or
  - the LLM picked a term but with confidence below CLARIFY_BELOW -- code does
    not let a low-confidence pick become a proposal that an automated
    reviewer could then approve.

Answers (validated here, never trusted as free text):
  - an option key ("A", "B", ...) -> that term is linked, CONFIRMED, with the
    person as reviewer (their answer IS the review) -- nothing else to approve.
  - "none" -> none of the offered terms fit; nothing is linked, and the linker
    will not offer those terms for this column again.
  - "skip" -> the person can't say; nothing is linked, not asked again unless
    the linker is re-run with --force.

CLI:
  python glossary_clarification.py list  --tenant-id T [--all]
  python glossary_clarification.py answer --tenant-id T --id Q --answer A [--note ...] [--actor ...]
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

import audit
import database

CLARIFY_BELOW = 0.6          # an LLM pick below this becomes a question, not a proposal
MAX_OPTIONS = 5              # same bound as the linker's own candidate list
OPTION_KEYS = "ABCDE"
SPECIAL_ANSWERS = ("none", "skip")


def answer_format(n_options: int) -> str:
    keys = ", ".join(OPTION_KEYS[:n_options])
    return (f"Enter ONE of: {keys} (the matching term), 'none' (none of these fit), "
            f"or 'skip' (you can't tell). You may add your reason after it, e.g. 'A - because ...' (kept as a note).")


def build_options(candidates: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Candidates in the linker's shape -> the stored option list."""
    out = []
    for key, c in zip(OPTION_KEYS, candidates[:MAX_OPTIONS]):
        out.append({"key": key, "cand_id": c["cand_id"], "kind": c["kind"], "term": c["term"],
                    "definition": c.get("definition"), "ref_term_id": c.get("ref_term_id"),
                    "glossary_id": c.get("glossary_id")})
    return out


def default_question(table_name: str, column: Optional[str]) -> str:
    where = f"column '{table_name}.{column}'" if column else f"table '{table_name}'"
    return f"Which business term does the {where} represent?"


def record_question(tenant_id: str, table_id: str, column_name: Optional[str], candidates: List[Dict[str, Any]],
                    reason: str, question: str, proposed: Optional[Dict[str, Any]] = None,
                    proposed_confidence: Optional[float] = None, source: str = "llm",
                    actor: str = "system:link_reference_glossary") -> Optional[str]:
    """Record an OPEN question. Returns its id, or None if this table/column
    already has an open one (the unique index is the guard) or there is
    nothing to choose from."""
    options = build_options(candidates)
    if not options:
        return None
    qid = f"clq_{uuid.uuid4().hex[:12]}"
    n = database.execute(
        """
        INSERT INTO glossary_clarification (clarification_id, tenant_id, table_id, column_name, proposed_cand_id,
            proposed_term, proposed_confidence, options, reason, question, answer_format, source, asked_by)
        VALUES (:id, :tid, :x, :col, :pc, :pt, :conf, CAST(:opts AS JSONB), :reason, :q, :fmt, :src, :actor)
        ON CONFLICT (table_id, COALESCE(column_name, '')) WHERE status = 'open' DO NOTHING
        """,
        {"id": qid, "tid": tenant_id, "x": table_id, "col": column_name,
         "pc": proposed["cand_id"] if proposed else None, "pt": proposed["term"] if proposed else None,
         "conf": None if proposed_confidence is None else round(float(proposed_confidence), 3),
         "opts": json.dumps(options), "reason": (reason or "")[:600], "q": (question or "")[:600],
         "fmt": answer_format(len(options)), "src": source, "actor": actor})
    if not n:
        return None
    audit.log_event(tenant_id, "glossary_clarification_asked", actor, table_id=table_id, column_name=column_name,
                    details=f"{qid}: {question[:200]}")
    return qid


def _row(clarification_id: str) -> Optional[Dict[str, Any]]:
    r = database.fetch_one("SELECT * FROM glossary_clarification WHERE clarification_id = :id", {"id": clarification_id})
    if r is None:
        return None
    r = dict(r)
    if isinstance(r.get("options"), str):
        r["options"] = json.loads(r["options"])
    return r


def list_questions(tenant_id: str, status: Optional[str] = "open") -> List[Dict[str, Any]]:
    rows = database.fetch_all(
        """
        SELECT q.*, t.table_name, c.connection_name,
               COALESCE(sc.business_description, sc.ai_business_description) AS column_description,
               COALESCE(st.business_description, st.ai_business_description) AS table_description
        FROM glossary_clarification q
        JOIN table_metadata t ON t.table_id = q.table_id
        JOIN connection_metadata c ON c.connection_id = t.connection_id
        LEFT JOIN semantic_column_metadata sc ON sc.table_id = q.table_id AND sc.column_name = q.column_name
        LEFT JOIN semantic_table_metadata st ON st.table_id = q.table_id
        WHERE q.tenant_id = :tid AND (:st IS NULL OR q.status = :st)
        ORDER BY c.connection_name, t.table_name, q.column_name NULLS FIRST
        """, {"tid": tenant_id, "st": status})
    out = []
    for r in rows:
        r = dict(r)
        if isinstance(r.get("options"), str):
            r["options"] = json.loads(r["options"])
        out.append(r)
    return out


def open_count(tenant_id: str) -> int:
    return int(database.fetch_one("SELECT COUNT(*) AS n FROM glossary_clarification WHERE tenant_id = :t AND status = 'open'",
                                  {"t": tenant_id})["n"])


def options_text(options: List[Dict[str, Any]]) -> str:
    return "\n".join(f"{o['key']}) {o['term']} -- {o.get('definition') or ''}".rstrip(" -") for o in options)


_WITH_REASON = re.compile(r"^\s*([A-Za-z]|none|skip)\s*(?:[).:\-\u2013\u2014]|\s-\s)\s*(.*)$", re.IGNORECASE | re.DOTALL)


def split_answer(raw: Any) -> Tuple[str, Optional[str]]:
    """'A -- my reason' / 'B: ...' / 'C) ...' / 'none - ...' -> (the choice, the rest as a note).
    A plain letter, 'none' or 'skip' -> (it, None). Anything else is returned whole, so apply_answer() refuses it
    exactly as before -- an explanation with no option in front of it is never guessed into a choice."""
    a = str(raw or "").strip()
    m = _WITH_REASON.match(a)
    if m and (len(m.group(1)) == 1 or m.group(1).lower() in SPECIAL_ANSWERS):
        choice = m.group(1)
        rest = m.group(2).strip() or None
        return (choice.lower() if choice.lower() in SPECIAL_ANSWERS else choice.upper()), rest
    return (a.lower() if a.lower() in SPECIAL_ANSWERS else a.upper()), None


def normalize_answer(raw: Any) -> str:
    return split_answer(raw)[0]


def apply_answer(clarification_id: str, tenant_id: str, answer: Any, actor: Optional[str] = None,
                 note: Optional[str] = None) -> str:
    """Validate and apply one answer. Returns a plain-English result. Raises
    ValueError (nothing written) for an unknown question, another tenant's
    question, one already answered, or an answer that isn't a valid choice."""
    q = _row(clarification_id)
    if q is None or q["tenant_id"] != tenant_id:
        raise ValueError(f"clarification '{clarification_id}' not found for this workspace")
    if q["status"] != "open":
        raise ValueError(f"clarification '{clarification_id}' was already {q['status']}")
    a, reason = split_answer(answer)
    if reason and not note:
        note = reason  # the reason written after the letter is kept as the answer's note
    keys = {o["key"]: o for o in q["options"]}
    if a not in keys and a not in SPECIAL_ANSWERS:
        raise ValueError(f"answer {answer!r} is not one of {', '.join(list(keys) + list(SPECIAL_ANSWERS))}")
    where = f"{q['column_name'] or '(table)'}"
    if a in keys:
        import governance
        import semantic
        opt = keys[a]
        gid = opt.get("glossary_id") if opt["kind"] == "workspace" else \
            semantic.adopt_reference_term(tenant_id, opt["ref_term_id"], actor=actor or "user")
        governance.link_term_to_asset(tenant_id, gid, q["table_id"], q["column_name"], actor=actor or "user")
        result = f"linked {where} -> '{opt['term']}' (confirmed by your answer)"
    elif a == "none":
        result = f"{where}: none of the offered terms fit -- left unlinked; those terms won't be offered for it again"
    else:
        result = f"{where}: skipped -- left unlinked; not asked again unless linking is re-run with --force"
    database.execute(
        "UPDATE glossary_clarification SET status = 'applied', answer = :a, answer_note = :n, applied_result = :r, "
        "answered_by = :actor, answered_at = :now WHERE clarification_id = :id AND status = 'open'",
        {"a": a, "n": (note or None), "r": result, "actor": actor, "now": datetime.now(timezone.utc), "id": clarification_id})
    audit.log_event(tenant_id, "glossary_clarification_answered", actor or "unknown", table_id=q["table_id"],
                    column_name=q["column_name"], details=f"{clarification_id}: {a} -> {result}")
    import engagement  # the business's glossary answers are journalled, like the consultant's
    engagement.clarification_answer_event(tenant_id, dict(_row(clarification_id)))
    return result


def dismiss_open(tenant_id: str, table_id: Optional[str] = None, actor: str = "system") -> int:
    """Withdraw open questions (used by a --force re-link, which asks afresh)."""
    return database.execute(
        "UPDATE glossary_clarification SET status = 'dismissed', applied_result = 'withdrawn by a forced re-link', "
        "answered_by = :a, answered_at = now() WHERE tenant_id = :t AND status = 'open' AND (:x IS NULL OR table_id = :x)",
        {"t": tenant_id, "x": table_id, "a": actor})


def decided_pairs(table_id: str) -> List[Dict[str, Any]]:
    """For the linker's skip-tracking: every (column, cand_id) a question has
    covered. Open -> 'pending' (don't ask twice); answered none/skip ->
    'rejected' (don't offer again). A picked option already exists as a real
    confirmed link, so it needs no entry here."""
    rows = database.fetch_all("SELECT column_name, status, answer, options FROM glossary_clarification "
                              "WHERE table_id = :x AND status IN ('open', 'applied')", {"x": table_id})
    out = []
    for r in rows:
        opts = r["options"] if not isinstance(r["options"], str) else json.loads(r["options"])
        if r["status"] == "open":
            state = "pending"
        elif (r["answer"] or "") in SPECIAL_ANSWERS:
            state = "rejected"
        else:
            continue
        out += [{"column_name": r["column_name"], "status": state, "cand_id": o["cand_id"]} for o in opts]
    return out


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="Glossary clarification questions (DECISIONS.md #234).")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("list"); s.add_argument("--tenant-id", required=True); s.add_argument("--all", action="store_true")
    s = sub.add_parser("answer"); s.add_argument("--tenant-id", required=True); s.add_argument("--id", required=True)
    s.add_argument("--answer", required=True); s.add_argument("--note", default=None); s.add_argument("--actor", default="cli")
    a = p.parse_args(argv)
    if a.cmd == "list":
        rows = list_questions(a.tenant_id, None if a.all else "open")
        if not rows:
            print("No open glossary clarification questions." if not a.all else "No clarification questions.")
        for r in rows:
            print(f"[{r['clarification_id']}] {r['status']}  {r['table_name']}.{r['column_name'] or '(table)'}")
            print(f"  Q: {r['question']}\n  why: {r['reason']}")
            print("  " + options_text(r["options"]).replace("\n", "\n  "))
            if r.get("answer"):
                print(f"  answer: {r['answer']} -> {r.get('applied_result')}")
        return 0
    try:
        print(apply_answer(a.id, a.tenant_id, a.answer, actor=a.actor, note=a.note))
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
