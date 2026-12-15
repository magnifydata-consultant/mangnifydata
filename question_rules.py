"""
question_rules.py -- (Phase 2 Block 3; the design is
point 4 and B). Turns the vocabulary draft (Block 2) into what the
business actually sees:

  * DRAFTS TO CONFIRM IN BULK stay in `vocabulary_draft` -- they are signed off
    together on one page (Block 4) and are NOT asked one by one;
  * only REAL QUESTIONS become questions (table `consultant_question`, the same
    page, workbook, answers, journal and "don't know" as the consultant's own):
      - a formula that failed on the source            (high impact)
      - a measure/condition without a proper definition (high)
      - a definition its formula does not implement    (high)
      - a CONFLICT between a confirmed answer and the source's own evidence --
        shown ONCE to reconfirm (a new question only because the evidence is
        new; never the same question twice)            (high)
      - a dimension that does not group / has one value (low)
  * MOST IMPORTANT FIRST: every question gets a rank (measures > conditions >
    dimensions; failures and conflicts first; tables the business's query
    history uses most count more); `open_questions()` lists high impact first;
  * ONLY IMPORTANT QUESTIONS PAUSE: a LOW-impact question is created already
    ASSUMED on its best guess (kept as assumed, confirmable later at sign-off)
    -- so it never holds a run up;
  * NEVER TWICE: each question carries a fingerprint of the issue AND the
    evidence behind it; the same fingerprint is never raised again, whatever
    its status;
  * best guess given with every question; answers by letter, letter + reason,
    own words, or "don't know" (consultant.answer_question);
  * PROGRESS: "N of M important questions answered".
Every raise is journalled with its numbers; the conflict finder reads
its role + the briefing.

Usage:
    python question_rules.py raise    --tenant-id <t> [--connection-id <c>] --yes
    python question_rules.py progress --tenant-id <t>
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import database
import governance

REQUIRED = ("consultant_question", "vocabulary_draft", "source_evidence", "engagement_journal")
KIND_WEIGHT = {"measure": 30, "condition": 20, "dimension": 10}
ISSUE_WEIGHT = {"check_failed": 50, "needs_definition": 45, "conflict": 45, "definition_mismatch": 40, "dimension_conflict": 8,
                "not_a_grouping": 5, "single_value": 3}
HIGH = {"check_failed", "needs_definition", "conflict", "definition_mismatch"}

CONFLICT_SYSTEM = (
    "You compare what the business CONFIRMED with what the source database says about the same column or table "
    "(its comments, check constraints, allowed values, view definitions). Report ONLY real contradictions -- where "
    "both cannot be true (e.g. the business said a weight is in kilograms, the database comment says pounds). "
    "Differences in wording, extra detail, or evidence that is merely silent are NOT contradictions. Respond with "
    "ONLY JSON: {\"conflicts\": [{\"pair\": <number>, \"answer_says\": \"...\", \"source_says\": \"...\", "
    "\"why\": \"one sentence\"}]} -- an empty list when there is none."
)


def _fp(*parts: Any) -> str:
    return hashlib.sha1("|".join(str(p or "") for p in parts).encode("utf-8"), usedforsecurity=False).hexdigest()[:20]


def _usage(tenant_id: str, connection_id: str) -> Dict[str, float]:
    """Table usage from the business's query history (Block 1) -- more use, more important."""
    return {r["table_name"]: float(r["weight"] or 0) for r in database.fetch_all(
        "SELECT table_name, weight FROM source_evidence WHERE tenant_id = :t AND connection_id = :c "
        "AND kind = 'table_usage' AND table_name IS NOT NULL", {"t": tenant_id, "c": connection_id})}


def _rank(kind: str, issue: str, table: Optional[str], usage: Dict[str, float]) -> float:
    top = max(usage.values()) if usage else 0
    return KIND_WEIGHT.get(kind, 0) + ISSUE_WEIGHT.get(issue, 0) + (10 * usage.get(table or "", 0) / top if top else 0)


# ---------------------------------------------------------------------------
# Questions from the draft (code only)
# ---------------------------------------------------------------------------
_CURRENT_ONLY = re.compile(r"\b(only|just)\b[^.;]{0,40}\b(latest|current|most recent)\b|\b(latest|current|most recent)\b"
                          r"[^.;]{0,40}\bonly\b|\bsnapshot\b|\bholds? (only )?the (latest|current)\b", re.I)
_CITES_EVIDENCE = re.compile(r"\b(comments?|check constraints?|constraints?|view definition|documentation|"
                             r"the database (says|describes|documents))\b", re.I)


def current_only_tables(tenant_id: str, connection_id: str) -> set:
    """(gap): tables the business CONFIRMED hold only current / latest rows (its own answers)."""
    out = set()
    for a in database.fetch_all(
            "SELECT subject, answer_text FROM consultant_question WHERE tenant_id = :t AND connection_id = :c "
            "AND status = 'answered' AND subject IS NOT NULL", {"t": tenant_id, "c": connection_id}):
        if _CURRENT_ONLY.search(a["answer_text"] or ""):
            out.add(a["subject"].split(".")[0].lower())
    return out


def draft_questions(tenant_id: str, connection_id: str) -> List[Dict[str, Any]]:
    import vocabulary
    lookups = vocabulary.referenced_tables(tenant_id)
    current_only = current_only_tables(tenant_id, connection_id)
    out = []
    for d in database.fetch_all("SELECT * FROM vocabulary_draft WHERE tenant_id = :t AND connection_id = :c",
                                {"t": tenant_id, "c": connection_id}):
        import vocabulary
        issues = []
        if d["status"] in ("check_failed", "needs_definition"):
            issues.append(d["status"])
        # the flags are re-evaluated with the CURRENT rules on the stored draft -- an improved check applies
        # without paying for a new draft
        issues += vocabulary.flags_for({**dict(d), "referenced_table": (d.get("table_name") or "").lower() in lookups,
                                         "current_only_table": (d.get("table_name") or "").lower() in current_only})
        where = f"{d['table_name']}.{d['column_name']}" if d.get("column_name") else d.get("table_name")
        for issue in issues:
            q = _question_for(d, issue)
            if not q:
                continue
            q.update({"subject": where, "draft_ref": f"{d['kind']}:{d['term']}", "issue": issue, "kind": d["kind"],
                      "table": d.get("table_name"),
                      "evidence_key": _fp(connection_id, "vocabulary", issue, d["kind"], d["term"],
                                          d.get("check_error") or d.get("check_result"), d.get("definition"))})
            out.append(q)
    return out


def _question_for(d: Dict[str, Any], issue: str) -> Optional[Dict[str, Any]]:
    t, kind = d["term"], d["kind"]
    res = {}
    try:
        res = json.loads(d.get("check_result") or "{}")
    except ValueError:
        pass
    if issue == "check_failed":
        return {"question": f"The formula for '{t}' fails on your database ({(d.get('check_error') or '')[:160]}). "
                            f"How should '{t}' be calculated?",
                "why": "a measure that cannot run cannot answer any question",
                "options": [f"Drop '{t}' -- it is not needed", "I will describe the right calculation (write it in the answer)"],
                "best_guess": "A"}
    if issue == "needs_definition":
        return {"question": f"What exactly does '{t}' mean for your business? (It has no usable definition yet.)",
                "why": "every term needs a definition a person who has never seen the database can understand",
                "options": [], "best_guess": None}
    if issue == "definition_mismatch":
        return {"question": f"'{t}' is described as \"{(d.get('definition') or '')[:220]}\", but it is calculated over "
                            f"EVERY record, not only the latest one per item. Which is right?",
                "why": "the description and the calculation must say the same thing, or answers will be wrong",
                "options": ["Only the latest record per item should count (fix the calculation)",
                            "Every record should count (fix the description)",
                            "Both are right -- each record already holds the latest value"],
                "best_guess": "A"}
    if issue == "not_a_grouping":
        return {"question": f"'{t}' has a different value for almost every record ({res.get('value')} values in "
                            f"{res.get('rows_used')} records), so it cannot group anything. Keep it as a way to group?",
                "why": "a grouping with one value per record makes reports useless",
                "options": [f"No -- '{t}' is an identifier, not a grouping", f"Yes -- keep '{t}' (I will say how it groups)"],
                "best_guess": "A"}
    if issue == "single_value":
        return {"question": f"'{t}' has only one value in your data today. Keep it as a way to group?",
                "why": "it groups nothing today, but may once other values appear",
                "options": [f"Keep '{t}' -- other values can appear", f"Drop '{t}'"],
                "best_guess": "A"}
    return None


# ---------------------------------------------------------------------------
# Conflicts: a confirmed answer vs the source's own evidence (one model call)
# ---------------------------------------------------------------------------
def conflict_pairs(tenant_id: str, connection_id: str) -> List[Dict[str, Any]]:
    """(confirmed answer, evidence about the SAME table/column) pairs -- only where both exist."""
    ev: Dict[str, List[str]] = {}
    for e in database.fetch_all(
            "SELECT table_name, column_name, kind, content FROM source_evidence WHERE tenant_id = :t AND connection_id = :c "
            "AND provided_by IS NULL AND kind IN ('column_comment', 'table_comment', 'check_constraint', 'allowed_values', "
            "'view_definition') AND table_name IS NOT NULL", {"t": tenant_id, "c": connection_id}):
        key = f"{e['table_name']}.{e['column_name']}" if e["column_name"] else e["table_name"]
        ev.setdefault(key.lower(), []).append(f"{e['kind'].replace('_', ' ')}: {e['content'][:300]}")
        if e["kind"] == "check_constraint":  # a table-level CHECK usually concerns a column of that table
            ev.setdefault(e["table_name"].lower(), []).append(f"check constraint: {e['content'][:300]}")
    pairs = []
    for a in database.fetch_all(
            "SELECT question_id, subject, question, answer_text FROM consultant_question WHERE tenant_id = :t AND "
            "connection_id = :c AND status = 'answered' AND subject IS NOT NULL AND topic <> 'conflict'",
            {"t": tenant_id, "c": connection_id}):
        if _CITES_EVIDENCE.search(a["question"] or ""):
            continue  # (gap): the business already ruled on the source's own evidence in this very answer
        subj = a["subject"].lower()
        items = ev.get(subj, []) + ([x for x in ev.get(subj.split(".")[0], []) if subj.split(".")[-1] in x.lower()]
                                   if "." in subj else [])
        items = sorted(set(items))  # a stable order -- the fingerprint must not depend on row order
        if items:
            pairs.append({**a, "evidence": items[:6]})
    return pairs


def draft_pairs(tenant_id: str, connection_id: str, ev: Optional[Dict[str, List[str]]] = None) -> List[Dict[str, Any]]:
    """(the DRAFT's definition of an item, the source's evidence about the same column) -- a definition the model
    wrote can contradict the database even when no confirmed answer does (a unit, a meaning or a code list stated one
    way in the draft and another way in the column's own comment)."""
    ev = ev if ev is not None else _evidence_map(tenant_id, connection_id)
    out = []
    for d in database.fetch_all("SELECT kind, term, definition, table_name, column_name FROM vocabulary_draft "
                                "WHERE tenant_id = :t AND connection_id = :c AND column_name IS NOT NULL "
                                "AND definition IS NOT NULL", {"t": tenant_id, "c": connection_id}):
        items = sorted(set(ev.get(f"{d['table_name']}.{d['column_name']}".lower(), [])))  # stable order
        if items:
            out.append({"draft": True, "kind": d["kind"], "term": d["term"],
                        "subject": f"{d['table_name']}.{d['column_name']}", "question": f"definition of '{d['term']}'",
                        "answer_text": d["definition"], "question_id": f"draft:{d['kind']}:{d['term']}",
                        "evidence": items[:6]})
    return out


def _evidence_map(tenant_id: str, connection_id: str) -> Dict[str, List[str]]:
    ev: Dict[str, List[str]] = {}
    for e in database.fetch_all(
            "SELECT table_name, column_name, kind, content FROM source_evidence WHERE tenant_id = :t AND connection_id = :c "
            "AND provided_by IS NULL AND kind IN ('column_comment', 'table_comment', 'check_constraint', 'allowed_values', "
            "'view_definition') AND table_name IS NOT NULL", {"t": tenant_id, "c": connection_id}):
        key = f"{e['table_name']}.{e['column_name']}" if e["column_name"] else e["table_name"]
        ev.setdefault(key.lower(), []).append(f"{e['kind'].replace('_', ' ')}: {e['content'][:300]}")
    return ev


def find_conflicts(tenant_id: str, connection_id: str, call=None) -> List[Dict[str, Any]]:
    import consultant
    import engagement
    pairs = conflict_pairs(tenant_id, connection_id) + draft_pairs(tenant_id, connection_id)
    if not pairs:
        return []
    brief = engagement.briefing(tenant_id, "question_rules", connection_id)
    lines = []
    for i, p in enumerate(pairs, 1):
        who = "the draft vocabulary defines it as" if p.get("draft") else "the business confirmed"
        lines.append(f"PAIR {i} -- {p['subject']}\n  question: {p['question']}\n  {who}: "
                     f"{p['answer_text']}\n  the source says:\n    " + "\n    ".join(p["evidence"]))
    s = consultant.settings()
    call = call or consultant._caller(tenant_id, s)
    result = call(CONFLICT_SYSTEM, (brief + "\n\n" if brief else "") + "\n\n".join(lines), max_tokens=s["max_tokens"],
                  temperature=0.0, log_context={"purpose": "question_rules_conflicts", "table_id": None,
                                                "context_manifest": {"connection_id": connection_id, "pairs": len(pairs),
                                                                     "engagement_briefing": bool(brief)}})
    got = consultant._parse(result.get("text", "")).get("conflicts") or []
    out = []
    for c in got:
        try:
            p = pairs[int(c.get("pair")) - 1]
        except (TypeError, ValueError, IndexError):
            continue  # code decides: only a pair that was actually offered
        out.append({"subject": p["subject"], "answer_id": p["question_id"], "draft": bool(p.get("draft")),
                    "term": p.get("term"), "draft_kind": p.get("kind"),
                    # the fingerprint uses the STORED texts, never the model's wording -- a second run that
                    # phrases the same conflict differently must not ask it again
                    "raw_answer": p["answer_text"], "raw_evidence": "; ".join(p["evidence"]),
                    "answer_says": str(c.get("answer_says") or p["answer_text"])[:300],
                    "source_says": str(c.get("source_says") or "; ".join(p["evidence"]))[:300],
                    "why": str(c.get("why") or "")[:300], "cost": result.get("cost")})
    return out


def conflict_question(c: Dict[str, Any], connection_id: str) -> Dict[str, Any]:
    if c.get("draft"):  # the draft's own definition vs the database -- the draft is not confirmed, so the
        # database is the better guess (authority: confirmed answers > evidence > what was drafted)
        return {"question": f"The draft defines '{c['term']}' as \"{c['answer_says']}\", but the database itself says "
                            f"\"{c['source_says']}\". Which is right?",
                "why": c["why"] or "the definition must match what the data really holds",
                "options": ["The database is right (correct the definition)", "The definition is right",
                            "Both, in different cases (explain in the answer)"],
                "best_guess": "A", "subject": c["subject"], "draft_ref": f"{c['draft_kind']}:{c['term']}",
                "issue": "conflict" if c["draft_kind"] in ("measure", "condition") else "dimension_conflict",
                "kind": c["draft_kind"], "table": c["subject"].split(".")[0],
                "evidence_key": _fp(connection_id, "draft_conflict", c["term"], c["raw_answer"], c["raw_evidence"])}
    return {"question": f"About {c['subject']}: you confirmed \"{c['answer_says']}\", but the database itself says "
                        f"\"{c['source_says']}\". Which is right?",
            "why": c["why"] or "both cannot be true, and every answer about it depends on which is",
            "options": ["My earlier answer is right", "The database is right", "Both, in different cases (explain in the answer)"],
            "best_guess": "A",  # authority order: a confirmed answer outranks evidence until the business says otherwise
            # the question carries the answer it challenges ("answer:<question_id>")
            "subject": c["subject"], "draft_ref": f"answer:{c['answer_id']}", "issue": "conflict", "kind": "measure",
            "table": c["subject"].split(".")[0],
            "evidence_key": _fp(connection_id, "conflict", c["answer_id"], c.get("raw_evidence") or c["source_says"])}


# ---------------------------------------------------------------------------
# Raise: rank, never twice, low impact assumed at once, journal
# ---------------------------------------------------------------------------
def _insert(tenant_id: str, connection_id: str, q: Dict[str, Any], usage: Dict[str, float]) -> Optional[str]:
    if database.fetch_one("SELECT 1 FROM consultant_question WHERE tenant_id = :t AND evidence_key = :k",
                          {"t": tenant_id, "k": q["evidence_key"]}):
        return None  # never twice -- whatever became of it
    if q["issue"] == "conflict" and str(q.get("draft_ref") or "").startswith("answer:") and database.fetch_one(
            "SELECT 1 FROM consultant_question WHERE tenant_id = :t AND connection_id = :c AND topic = 'conflict' "
            "AND status IN ('answered', 'assumed') AND (draft_ref = :r OR (draft_ref IS NULL AND subject = :s))",
            {"t": tenant_id, "c": connection_id, "r": q["draft_ref"], "s": q.get("subject")}):
        return None  # the business already settled a conflict about this answer -- never ask it again
    if q["issue"] in ("conflict", "dimension_conflict") and database.fetch_one(
            "SELECT 1 FROM consultant_question WHERE tenant_id = :t AND connection_id = :c AND topic = 'conflict' "
            "AND status = 'open' AND subject = :s AND coalesce(draft_ref, '') = coalesce(:r, '')",
            {"t": tenant_id, "c": connection_id, "s": q.get("subject"), "r": q.get("draft_ref")}):
        return None  # a conflict about this subject is already waiting for an answer -- never stack a second
    impact = "high" if q["issue"] in HIGH else "low"
    qid = f"cq_{uuid.uuid4().hex[:12]}"
    options = q["options"]
    guess = q.get("best_guess")
    status, answer, text, by, at = "open", None, None, None, None
    if impact == "low" and guess:
        # only important questions pause a run: a minor one proceeds on the best guess, kept as ASSUMED
        status, answer, by, at = "assumed", "assumed_low_impact", "system:question_rules (low impact)", datetime.now(timezone.utc)
        text = options[ord(guess) - 65] if len(guess) == 1 and guess.isalpha() and ord(guess) - 65 < len(options) else guess
    database.execute(
        "INSERT INTO consultant_question (question_id, tenant_id, connection_id, topic, subject, question, why, options, "
        "best_guess, status, answer, answer_text, answered_by, answered_at, impact, origin, draft_ref, rank, evidence_key) "
        "VALUES (:id, :t, :c, :topic, :subj, :q, :why, CAST(:opt AS JSONB), :g, :st, :a, :x, :by, :at, :imp, 'vocabulary', "
        ":ref, :rank, :k)",
        {"id": qid, "t": tenant_id, "c": connection_id, "topic": "conflict" if q["issue"] in ("conflict", "dimension_conflict") else "vocabulary",
         "subj": q.get("subject"), "q": q["question"], "why": q["why"], "opt": json.dumps(options), "g": guess,
         "st": status, "a": answer, "x": text, "by": by, "at": at, "imp": impact, "ref": q.get("draft_ref"),
         "rank": _rank(q["kind"], q["issue"], q.get("table"), usage), "k": q["evidence_key"]})
    if status == "assumed":
        import engagement
        engagement.answer_event(tenant_id, dict(database.fetch_one("SELECT * FROM consultant_question WHERE question_id = :q",
                                                                   {"q": qid})))
    return qid


def raise_connection(tenant_id: str, connection_id: str, call=None, find_conflicts_too: bool = True) -> Dict[str, Any]:
    import engagement
    usage = _usage(tenant_id, connection_id)
    qs = draft_questions(tenant_id, connection_id)
    conflicts = find_conflicts(tenant_id, connection_id, call=call) if find_conflicts_too else []
    qs += [conflict_question(c, connection_id) for c in conflicts]
    made = {"high": 0, "low_assumed": 0, "already_asked": 0, "no_longer_apply": 0}
    made["no_longer_apply"] += close_duplicate_conflicts(tenant_id, connection_id)
    apply_conflict_outcomes(tenant_id, connection_id)
    # an OPEN draft question whose issue no longer exists (the draft changed, or a check got smarter) is closed
    # as "no longer applies" -- never left waiting; answered ones are history and stay as they are
    keys = {q["evidence_key"] for q in qs}
    for old in database.fetch_all(
            "SELECT question_id FROM consultant_question WHERE tenant_id = :t AND connection_id = :c AND origin = 'vocabulary' "
            # also a minor question the SYSTEM assumed (never a person's answer) whose issue no longer exists
            "AND topic = 'vocabulary' AND (status = 'open' OR (status = 'assumed' AND answered_by LIKE 'system:question_rules%')) "
            "AND evidence_key <> ALL(:keys)",
            {"t": tenant_id, "c": connection_id, "keys": list(keys) or [""]}):
        database.execute("UPDATE consultant_question SET status = 'dismissed', answered_by = 'system:question_rules "
                         "(no longer applies)', answered_at = now() WHERE question_id = :q", {"q": old["question_id"]})
        made["no_longer_apply"] += 1
    for q in qs:
        qid = _insert(tenant_id, connection_id, q, usage)
        if not qid:
            made["already_asked"] += 1
        elif q["issue"] in HIGH:
            made["high"] += 1
        else:
            made["low_assumed"] += 1
    name = (database.fetch_one("SELECT connection_name FROM connection_metadata WHERE connection_id = :c",
                               {"c": connection_id}) or {}).get("connection_name", connection_id)
    cost = sum(float(c.get("cost") or 0) for c in conflicts[:1])
    at = datetime.now(timezone.utc)
    engagement.record(
        tenant_id, "decision",
        f"Questions for the business on {name}'s vocabulary: {made['high']} important question(s) (they pause the run), "
        f"{made['low_assumed']} minor one(s) proceeding on the best guess as assumed, {made['already_asked']} not asked "
        f"again (already asked), {made['no_longer_apply']} closed as no longer applying; {len(conflicts)} conflict(s) with "
        f"the source's own evidence ({sum(1 for c in conflicts if c.get('draft'))} in the draft's definitions).",
        source_key=f"question_rules:{connection_id}:{at.isoformat()}", step_id="question_rules",
        connection_id=connection_id, happened_at=at, details={**made, "conflicts": len(conflicts), "cost": cost})
    return {"connection_id": connection_id, **made, "conflicts": len(conflicts)}


def close_duplicate_conflicts(tenant_id: str, connection_id: str) -> int:
    """an OPEN conflict question about a subject whose conflict the business already ANSWERED is a duplicate
    (raised before the fingerprint was made order-stable) -- close it as no longer applying."""
    dups = database.fetch_all(
        "SELECT o.question_id FROM consultant_question o WHERE o.tenant_id = :t AND o.connection_id = :c "
        "AND o.topic = 'conflict' AND o.status = 'open' AND (o.draft_ref IS NULL OR o.draft_ref LIKE 'answer:%') "
        "AND EXISTS (SELECT 1 FROM consultant_question a WHERE a.tenant_id = o.tenant_id AND a.connection_id = "
        "o.connection_id AND a.topic = 'conflict' AND a.status = 'answered' AND a.subject = o.subject "
        "AND a.question_id <> o.question_id AND (a.draft_ref IS NULL OR a.draft_ref LIKE 'answer:%'))",
        {"t": tenant_id, "c": connection_id})
    for d in dups:
        database.execute("UPDATE consultant_question SET status = 'dismissed', answered_by = 'system:question_rules "
                         "(no longer applies -- already answered)', answered_at = now() WHERE question_id = :q",
                         {"q": d["question_id"]})
    return len(dups)


def _challenged_answer(tenant_id: str, q: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    ref = str(q.get("draft_ref") or "")
    if ref.startswith("answer:"):
        return database.fetch_one("SELECT * FROM consultant_question WHERE question_id = :q AND tenant_id = :t",
                                  {"q": ref.split(":", 1)[1], "t": tenant_id})
    return database.fetch_one(  # raised before: the answered question about the same subject
        "SELECT * FROM consultant_question WHERE tenant_id = :t AND connection_id = :c AND subject = :s "
        "AND topic <> 'conflict' AND status = 'answered' ORDER BY answered_at DESC LIMIT 1",
        {"t": tenant_id, "c": q["connection_id"], "s": q.get("subject")})


def apply_conflict_outcomes(tenant_id: str, connection_id: Optional[str] = None) -> int:
    """when the business answered a conflict with "The database is right" (option B of an answer-conflict), the
    earlier answer it contradicts is SUPERSEDED: kept on record (status `dismissed`, answered_by names the question
    and who decided) but no longer given to the consultant as a confirmed fact -- so it is not told both versions, and
    the conflict is not found again. "My earlier answer is right" changes nothing. Idempotent; journalled."""
    import engagement
    n = 0
    for q in database.fetch_all(
            "SELECT * FROM consultant_question WHERE tenant_id = :t AND topic = 'conflict' AND status = 'answered' "
            "AND answer = 'B' AND (draft_ref IS NULL OR draft_ref LIKE 'answer:%') "
            "AND (CAST(:c AS TEXT) IS NULL OR connection_id = :c)", {"t": tenant_id, "c": connection_id}):
        old = _challenged_answer(tenant_id, dict(q))
        if not old or old["status"] != "answered" or old["question_id"] == q["question_id"]:
            continue
        database.execute("UPDATE consultant_question SET status = 'dismissed', answered_by = :by WHERE question_id = :q",
                         {"by": f"superseded by {q['question_id']} ({q.get('answered_by') or 'the business'}: the database is right)"[:200],
                          "q": old["question_id"]})
        engagement.record(tenant_id, "decision",
                          f"The business decided the database is right about {q.get('subject')}: its earlier answer "
                          f"\"{str(old.get('answer_text') or '')[:160]}\" is superseded and no longer used.",
                          source_key=f"superseded:{old['question_id']}", step_id="question_rules",
                          connection_id=q["connection_id"], actor=q.get("answered_by"),
                          details={"superseded": old["question_id"], "by": q["question_id"]})
        n += 1
    return n


def progress(tenant_id: str) -> Dict[str, int]:
    r = database.fetch_one(
        "SELECT count(*) FILTER (WHERE impact = 'high') AS high_total, "
        "count(*) FILTER (WHERE impact = 'high' AND status IN ('answered', 'assumed', 'dismissed')) AS high_done, "
        "count(*) FILTER (WHERE impact = 'low' AND status = 'assumed') AS low_assumed, "
        "count(*) FILTER (WHERE status = 'open') AS still_open FROM consultant_question WHERE tenant_id = :t",
        {"t": tenant_id})
    return {k: int(v or 0) for k, v in dict(r).items()}


def progress_line(tenant_id: str) -> str:
    p = progress(tenant_id)
    return (f"{p['high_done']} of {p['high_total']} important question(s) answered; {p['low_assumed']} minor one(s) "
            f"proceeding on the best guess (assumed -- you can still change them at sign-off).")


def missing_tables() -> List[str]:
    return [t for t in REQUIRED if not database.fetch_one("SELECT to_regclass(:t) AS x", {"t": f"public.{t}"})["x"]]


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="The question rules (DECISIONS.md #282, Phase 2 Block 3).")
    p.add_argument("cmd", choices=["raise", "progress", "list"])
    p.add_argument("--tenant-id", required=True)
    p.add_argument("--connection-id", default=None)
    p.add_argument("--yes", action="store_true", help="do not ask before the conflict-finding model calls (#267)")
    a = p.parse_args(argv)
    miss = missing_tables()
    if miss:
        print(f"ERROR: table(s) {', '.join(miss)} missing -- run apply_schema.py with the current sql/schema.sql first.")
        return 2
    if a.cmd == "progress":
        print(progress_line(a.tenant_id))
        return 0
    if a.cmd == "list":  # the questions, readable -- open ones most important first, then what was assumed
        import consultant
        open_qs = consultant.open_questions(a.tenant_id, a.connection_id)
        print(f"OPEN -- {len(open_qs)} question(s), most important first:")
        for n, q in enumerate(open_qs, 1):
            opts = q["options"] if isinstance(q["options"], list) else json.loads(q["options"] or "[]")
            print(f"\n{n}. [{q['impact'].upper()}] {q['connection_name']} -- {q['question']}")
            for k, o in enumerate(opts):
                print(f"     {chr(65 + k)}) {o}" + ("   <- best guess" if q.get("best_guess") == chr(65 + k) else ""))
            if not opts:
                print("     (answer in your own words)")
        assumed = database.fetch_all(
            "SELECT q.question, q.answer_text, c.connection_name FROM consultant_question q JOIN connection_metadata c "
            "USING (connection_id) WHERE q.tenant_id = :t AND q.origin = 'vocabulary' AND q.status = 'assumed' "
            "AND (CAST(:c AS TEXT) IS NULL OR q.connection_id = :c) ORDER BY q.rank DESC",
            {"t": a.tenant_id, "c": a.connection_id})
        print(f"\nASSUMED -- {len(assumed)} minor question(s) proceeding on the best guess (changeable at sign-off):")
        for q in assumed:
            print(f"  - {q['connection_name']} -- {q['question'][:180]}\n      assumed: {q['answer_text']}")
        print("\n" + progress_line(a.tenant_id))
        return 0
    conns = [governance.require_active_connection(a.connection_id, a.tenant_id)] if a.connection_id \
        else governance.list_active_source_connections(a.tenant_id)
    if not a.yes:
        if not sys.stdin.isatty():
            print(f"ERROR: may make up to {len(conns)} model call(s) (conflict finding), but nobody can confirm. Pass --yes.")
            return 3
        if input(f"Up to {len(conns)} model call(s). Type 'yes' to continue: ").strip().lower() != "yes":
            print("Nothing raised.")
            return 0
    for c in conns:
        r = raise_connection(a.tenant_id, c["connection_id"])
        print(f"{c['connection_id']}: {r['high']} important question(s), {r['low_assumed']} minor assumed, "
              f"{r['already_asked']} already asked, {r['no_longer_apply']} closed (no longer apply), "
              f"{r['conflicts']} conflict(s)")
    print(progress_line(a.tenant_id))
    return 0


if __name__ == "__main__":
    sys.exit(main())
