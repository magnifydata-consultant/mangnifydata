"""
engagement.py -- (designs): the
ENGAGEMENT JOURNAL -- one continuous, permanent record of an implementation.

Every step's outcome, every decision, every question and answer, every problem
and every reset is written here, so that each later step -- and each re-run of
a step after a phase change, a reset or an upgrade -- can be BRIEFED with what
came before, the way a person on the project would remember it.

Permanent and append-only (enforced by a database trigger): nothing but
deleting the whole workspace removes an entry. Writes are idempotent through
`source_key`, which also lets `backfill()` build the journal from history that
already exists (steps, consultant runs, answers) -- so work done before the
journal existed is not missing from it.

Writing to the journal never breaks the work being recorded: a failed write is
logged and the caller carries on.

CLI:
  python engagement.py backfill --tenant-id T
  python engagement.py show     --tenant-id T [--limit 60] [--connection-id C]
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

import database

logger = logging.getLogger("byod.engagement")

KINDS = ("outcome", "decision", "answer", "rejection", "problem", "handover", "reset", "phase_change", "note")

# Which stage each pipeline step belongs to -- for reading the journal as a story.
STAGE_OF = {
    "round1_governance_policy": "Stage 2 - consultant", "compile_governed_context": "Stage 2 - consultant",
    "profiling": "Stage 2 - consultant", "consultant_understand": "Stage 2 - consultant",
    "consultant_questions": "Stage 2 - consultant", "describe_schema": "Stage 3 - descriptions",
    "link_glossary": "Stage 4 - glossary", "glossary_clarifications": "Stage 4 - glossary",
    "suggest_batch_1": "Stage 5 - suggestions and reviews", "round2_glossary_metrics_facts": "Stage 5 - suggestions and reviews",
    "bind_reference_content": "Stage 5 - suggestions and reviews", "suggest_business_rules": "Stage 5 - suggestions and reviews",
    "round3_business_rules": "Stage 5 - suggestions and reviews", "synonym_backfill": "Stage 6 - facts",
    "facts_deterministic": "Stage 6 - facts", "ai_layer_full": "Stage 7 - AI layer and answering",
    "round4_ai_descriptions": "Stage 7 - AI layer and answering", "re_embed": "Stage 7 - AI layer and answering",
    "smoke_test": "Stage 7 - AI layer and answering",
    # the Phase 2 steps
    "draft_vocabulary": "Stage 4 - business vocabulary", "vocabulary_signoff": "Stage 4 - business vocabulary",
    "analytical_facts": "Stage 5 - facts and reviews", "question_rules": "Stage 4 - business vocabulary",
}

# What each LLM step must achieve and what LATER steps need from it (point 2). Generic: about the
# role of the step in any implementation, never about one business. Added stage by stage as each is reached.
STEP_ROLES = {
    "describe_schema": (
        "YOUR ROLE IN THE ENGAGEMENT: you write the catalog descriptions every later step relies on -- glossary "
        "linking matches business terms against them, suggestions propose terms, metrics and rules from them, and "
        "question answering searches them. So be precise about MEANING: which rows are current versus history, "
        "units and currencies, what codes mean, which table is the authoritative one -- using the business's "
        "confirmed answers and what earlier steps established. Where the evidence leaves something open, say so "
        "plainly rather than guess."
    ),
    # (Phase 2 Block 3): the conflict finder of the question rules
    "question_rules": (
        "YOUR ROLE IN THE ENGAGEMENT: you protect the business's time and the answers' correctness. Only a real "
        "contradiction between what the business confirmed and what its own database says is worth asking about "
        "again -- and only once. Anything that is merely worded differently, or where the database is silent, is not."
    ),
    # (Block 5b): the reviewers of facts and of descriptions
    "review_facts": (
        "YOUR ROLE IN THE ENGAGEMENT: you are the gate before a computed fact is used to answer business questions. "
        "Approve a fact only if it is a meaningful business breakdown of the signed-off vocabulary and the business's "
        "confirmed answers -- a grouping people would actually use -- and reject technical or meaningless ones "
        "(identifiers, timestamps, near-unique values), with a short reason."
    ),
    "review_descriptions": (
        "YOUR ROLE IN THE ENGAGEMENT: you are the gate before a description is shown to the business and used to "
        "answer questions. Approve it only if it agrees with what the business confirmed and with the signed-off "
        "vocabulary; reject one that contradicts them or says nothing useful, with a short reason."
    ),
    # (Phase 2 Block 2): the vocabulary drafter
    "draft_vocabulary": (
        "YOUR ROLE IN THE ENGAGEMENT: you draft the business's VOCABULARY -- the words its people use, each tied to the "
        "exact data behind it. Every later step answers business questions with it, so each measure must say precisely "
        "what it counts and with which filters, each term must mean exactly what the business means, and each "
        "definition must let a person who has never seen the database understand it. The business will review and "
        "sign it off."
    ),
    # the Stage 5 link reviewer (not a pipeline step of its own -- it runs inside the review)
    "review_glossary_mappings": (
        "YOUR ROLE IN THE ENGAGEMENT: you are the gate before a glossary link is used to answer business questions. "
        "Judge the link on the EVIDENCE -- what the column or table actually holds according to its description -- "
        "not on how similar the names look: a same-named column can mean something else (a loyalty tier is not a "
        "customer segment; a dispatch date is not an order date; a technical row identifier is not a business "
        "identifier). Approve only a genuine fit; reject on real doubt, with a short reason -- rejections are "
        "recorded so the same link is not proposed again."
    ),
    # Stage 4's linker is briefed the same way
    "link_glossary": (
        "YOUR ROLE IN THE ENGAGEMENT: you connect the business's glossary to the data -- every later step relies on "
        "these links: suggestions build terms, metrics and rules on them, and question answering uses them to "
        "translate a business word into the right column. A wrong link actively misleads answers; a missing one "
        "can be added later. So link only where the column genuinely holds what the term means, using the "
        "business's confirmed answers and the descriptions and understanding established so far; where it is "
        "genuinely unclear, ask rather than guess."
    ),
}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def record(tenant_id: str, kind: str, summary: str, *, source_key: str, step_id: Optional[str] = None,
           connection_id: Optional[str] = None, details: Optional[Dict[str, Any]] = None, actor: Optional[str] = None,
           happened_at: Optional[datetime] = None, stage: Optional[str] = None) -> bool:
    """Append one entry. Idempotent on (tenant_id, source_key). Returns True if a NEW entry was written.
    Never raises: the journal must not break the work it records."""
    if kind not in KINDS:
        raise ValueError(f"unknown journal kind {kind!r}")
    try:
        # database.execute COMMITS and returns the row count (1 = new, 0 = already recorded). An earlier draft used
        # fetch_one(... RETURNING), which never commits: every entry was silently rolled back (caught by a real-data test).
        written = database.execute(
            """
            INSERT INTO engagement_journal (entry_id, tenant_id, connection_id, stage, step_id, kind, summary, details,
                source_key, actor, happened_at)
            VALUES (:id, :t, :c, :stage, :step, :kind, :summary, CAST(:details AS JSONB), :key, :actor, :at)
            ON CONFLICT (tenant_id, source_key) DO NOTHING
            """, {"id": f"ej_{uuid.uuid4().hex[:12]}", "t": tenant_id, "c": connection_id,
                  "stage": stage or (STAGE_OF.get(step_id) if step_id else None), "step": step_id, "kind": kind,
                  "summary": summary[:1000], "details": json.dumps(details, default=str) if details else None,
                  "key": source_key[:300], "actor": actor, "at": happened_at or _now()})
        return bool(written)
    except Exception:  # noqa: BLE001
        logger.warning("Could not write to the engagement journal (%s: %s)", kind, summary[:120], exc_info=True)
        return False


# ---------------------------------------------------------------------------
# What happened, described from the stored records (used by hooks AND backfill)
# ---------------------------------------------------------------------------
def profiling_coverage(tenant_id: str) -> List[Dict[str, Any]]:
    return database.fetch_all(
        """
        SELECT c.connection_id, c.connection_name,
               count(DISTINCT (cm.table_id, cm.column_name)) AS columns,
               count(DISTINCT (p.table_id, p.column_name)) AS profiled
        FROM connection_metadata c
        JOIN table_metadata t ON t.connection_id = c.connection_id AND t.active_flag = TRUE
        JOIN column_metadata cm ON cm.table_id = t.table_id
        LEFT JOIN profiling_results p ON p.table_id = cm.table_id AND p.column_name = cm.column_name
        WHERE c.tenant_id = :t AND c.active_flag = TRUE AND c.connection_role = 'SOURCE'
        GROUP BY 1, 2 ORDER BY 2
        """, {"t": tenant_id})


def step_event(tenant_id: str, step_id: str, status: str, at: datetime, last_error: Optional[str] = None,
               actor: Optional[str] = None) -> bool:
    """A step reached success / failed / awaiting_human."""
    if status not in ("success", "failed", "awaiting_human"):
        return False
    kind = {"success": "outcome", "failed": "problem", "awaiting_human": "note"}[status]
    words = {"success": "completed", "failed": "FAILED", "awaiting_human": "is waiting for people"}[status]
    summary = f"Step {step_id} {words}."
    details: Dict[str, Any] = {"status": status}
    if status == "failed" and last_error:
        summary += f" Reason: {str(last_error).splitlines()[0][:300]}"
    if status == "success" and step_id in _STEP_NUMBERS:  # what the step produced
        try:
            extra = _STEP_NUMBERS[step_id](tenant_id)
            if extra:
                summary += " " + extra
        except Exception:  # noqa: BLE001 -- the journal never breaks the work it records
            logger.warning("Could not count what %s produced", step_id, exc_info=True)
    if status == "success" and step_id == "profiling":
        cov = profiling_coverage(tenant_id)
        details["coverage"] = [dict(r) for r in cov]
        summary += " Profiled " + "; ".join(f"{r['connection_name']} {r['profiled']}/{r['columns']} columns"
                                              for r in cov) + "."
    # the key was built from the timestamp's TEXT, which depends on the session's time zone
    # the live write (UTC, "+00:00") and a backfill reading the same moment back produced two
    # keys, so the same step result was journalled twice (seen on the user's data: profiling). Keys are now in UTC,
    # and an entry for the same step and outcome within 5 seconds of the same moment (compared as timestamps,
    # zone-free) is not written again -- which also covers entries recorded earlier under a local-time key or a
    # few microseconds off (the live write used to take its own clock reading, not the stored one).
    if isinstance(at, datetime) and at.tzinfo is not None:
        at_utc = at.astimezone(timezone.utc)
    else:
        at_utc = at
    try:
        if at is not None and database.fetch_one(
                "SELECT 1 FROM engagement_journal WHERE tenant_id = :t AND step_id = :s AND kind = :k "
                "AND happened_at BETWEEN CAST(:at AS timestamptz) - interval '5 seconds' "
                "AND CAST(:at AS timestamptz) + interval '5 seconds' AND source_key LIKE 'step:%' LIMIT 1",
                {"t": tenant_id, "s": step_id, "k": kind, "at": at}):
            return False
    except Exception:  # noqa: BLE001 -- the journal never breaks the work it records
        logger.warning("Could not check the engagement journal for %s", step_id, exc_info=True)
    key_at = at_utc.isoformat() if isinstance(at_utc, datetime) else str(at_utc)
    return record(tenant_id, kind, summary, source_key=f"step:{step_id}:{status}:{key_at}", step_id=step_id,
                  details=details, actor=actor, happened_at=at)


def consultant_event(tenant_id: str, row: Dict[str, Any], connection_name: Optional[str] = None) -> bool:
    """One consultant run (understand or refine; ok or failed)."""
    name = connection_name or row["connection_id"]
    step = "consultant_questions" if row.get("pass") == "refine" else "consultant_understand"
    if row["status"] == "failed":
        return record(tenant_id, "problem", f"The consultant could not understand {name}: {row.get('error')}",
                      source_key=f"consultant_run:{row['model_run_id']}", step_id=step,
                      connection_id=row["connection_id"], happened_at=row.get("created_at"))
    if row["status"] != "ok":
        return False
    bm = row["business_model"] if not isinstance(row["business_model"], str) else json.loads(row["business_model"])
    v = row.get("validation") or {}
    v = json.loads(v) if isinstance(v, str) else v
    ents = [e["name"] + (" (in another connection)" if e.get("cross_connection") else "") for e in bm.get("entities", [])]
    measures = [m["name"] for m in bm.get("key_measures", [])]
    links = _cross_links(bm)
    if row.get("pass") == "refine":
        summary = (f"The consultant re-read {name} with {len(row.get('answers_used') or [])} answer(s) from the "
                   f"business: {bm.get('domain')}.")
        # say WHAT the re-read changed -- the bare line above was the same every time, so the
        # journal (and the next step's briefing) could not tell one refine from another.
        added, removed = _entity_changes(tenant_id, row, bm)
        if added:
            summary += f" Added: {', '.join(added[:10])}{' ...' if len(added) > 10 else ''}."
        if removed:
            summary += f" Dropped: {', '.join(removed[:10])}{' ...' if len(removed) > 10 else ''}."
        if not added and not removed:
            summary += " Entities unchanged."
        kind = "decision"
    else:
        shown = [e["table"] for e in (v.get("master_data") or {}).get("shown", [])]
        summary = (f"The consultant understood {name} as: {bm.get('domain')}. Entities: {', '.join(ents[:12])}"
                   f"{' ...' if len(ents) > 12 else ''}. Key measures: {', '.join(measures[:8]) or 'none'}."
                   + (f" Looked at master data of {len(shown)} table(s)." if shown else ""))
        kind = "outcome"
    if links:
        summary += f" Links to other connections: {'; '.join(links[:8])}{' ...' if len(links) > 8 else ''}."
    dropped = v.get("dropped") or []
    return record(tenant_id, kind, summary, source_key=f"consultant_run:{row['model_run_id']}", step_id=step,
                  connection_id=row["connection_id"], happened_at=row.get("created_at"),
                  actor=row.get("created_by"),  # was never passed
                  details={"model_run_id": row["model_run_id"], "domain": bm.get("domain"), "entities": ents,
                           "links_to_other_connections": links,
                           "key_measures": measures, "dropped_by_validation": dropped[:30],
                           "uncertainties": bm.get("uncertainties", [])[:10]})


def _connection_name(connection_id: Optional[str]) -> Optional[str]:
    if not connection_id:
        return None
    try:
        r = database.fetch_one("SELECT connection_name FROM connection_metadata WHERE connection_id = :c",
                               {"c": connection_id})
        return r["connection_name"] if r else connection_id
    except Exception:  # noqa: BLE001
        return connection_id


def _n(sql: str, tenant_id: str) -> int:
    return int((database.fetch_one(sql, {"t": tenant_id}) or {}).get("n") or 0)


def _facts_line(tenant_id: str, fact_type: str, label: str) -> str:
    total = _n(f"SELECT count(*) AS n FROM intelligence_fact WHERE tenant_id = :t AND fact_type = '{fact_type}'", tenant_id)
    ok = _n(f"SELECT count(*) AS n FROM intelligence_fact WHERE tenant_id = :t AND fact_type = '{fact_type}' "
            f"AND is_reviewed AND active_flag", tenant_id)
    return f"{total} {label} fact(s), {ok} approved for answering"


def _signoff_numbers(t: str) -> str:
    published = _n("SELECT count(*) AS n FROM vocabulary_draft WHERE tenant_id = :t AND published_at IS NOT NULL", t)
    rejected = _n("SELECT count(*) AS n FROM vocabulary_draft WHERE tenant_id = :t AND decision = 'rejected'", t)
    return f"{published} vocabulary item(s) signed off and published, {rejected} rejected."


def _draft_numbers(t: str) -> str:
    drafted = _n("SELECT count(*) AS n FROM vocabulary_draft WHERE tenant_id = :t", t)
    open_q = _n("SELECT count(*) AS n FROM consultant_question WHERE tenant_id = :t AND status = 'open' AND impact = 'high'", t)
    return f"{drafted} item(s) drafted; {open_q} important question(s) open."


def _facts_numbers(t: str) -> str:
    answerable = _n("SELECT count(*) AS n FROM metric_metadata WHERE tenant_id = :t AND active_flag AND is_reviewed "
                    "AND ai_eligible", t)
    return (_facts_line(t, "profile", "profile") + "; " + _facts_line(t, "metric_value", "metric-value")
            + f"; {answerable} metric(s) answerable.")


_STEP_NUMBERS = {
    "analytical_facts": lambda t: _facts_line(t, "analytical", "analytical") + ".",
    "facts_deterministic": _facts_numbers,
    "vocabulary_signoff": _signoff_numbers,
    "draft_vocabulary": _draft_numbers,
}


def describe_event(tenant_id: str, connection_id: str, *, written: int, batch_written: int, fallback_written: int,
                   failures: int, tables: int, columns: int, calls: int, tokens: int, cost: Optional[float],
                   retries: int = 0) -> bool:
    """what one connection's description run actually did (Stage 3), with numbers -- the step's
    own entry is only "completed"."""
    name = _connection_name(connection_id)
    cost_txt = f"${cost:.4f}" if cost is not None else "cost unknown"
    summary = (f"Descriptions written for {name}: {tables} table(s) and {columns} column(s) needed them; {written} "
               f"description/tag item(s) written ({batch_written} by {calls} per-table call(s), {fallback_written} "
               f"by single-item fallback), {failures} failed"
               + (f", {retries} table(s) needed one retry" if retries else "") + f"; {tokens} tokens, {cost_txt}.")
    at = _now()
    return record(tenant_id, "problem" if failures else "outcome", summary,
                  source_key=f"describe:{connection_id}:{at.isoformat()}", step_id="describe_schema",
                  connection_id=connection_id, happened_at=at,
                  details={"written": written, "batch_written": batch_written, "fallback_written": fallback_written,
                           "failures": failures, "tables": tables, "columns": columns, "calls": calls,
                           "tokens": tokens, "cost_usd": cost, "retries": retries})


def link_event(tenant_id: str, s: Dict[str, Any], connection_id: Optional[str] = None,
               actor: Optional[str] = None) -> bool:
    """what a glossary-linking run did (Stage 4)."""
    where = _connection_name(connection_id) or "all connections"
    summary = (f"Glossary linking ({where}): {s.get('tables', 0)} table(s) looked at "
               f"({s.get('tables_without_domain', 0)} with no glossary pack); proposed "
               f"{s.get('deterministic_proposed', 0)} exact-name link(s) and {s.get('llm_proposed', 0)} by the "
               f"consultant; {s.get('low_confidence_to_questions', 0) + s.get('clarifications_asked', 0)} question(s) "
               f"sent to the business instead of guessing; ${float(s.get('cost_usd') or 0):.4f}.")
    at = _now()
    return record(tenant_id, "outcome", summary, source_key=f"link:{connection_id or 'all'}:{at.isoformat()}",
                  step_id="link_glossary", connection_id=connection_id, actor=actor, happened_at=at,
                  details={k: v for k, v in s.items() if isinstance(v, (int, float, str))})


def clarification_answer_event(tenant_id: str, q: Dict[str, Any]) -> bool:
    """a glossary clarification the business answered (Stage 4), like the consultant's answers."""
    if q.get("status") != "applied":
        return False
    conn = None
    try:
        r = database.fetch_one("SELECT connection_id, table_name FROM table_metadata WHERE table_id = :x",
                               {"x": q["table_id"]})
        conn, tname = (r["connection_id"], r["table_name"]) if r else (None, q["table_id"])
    except Exception:  # noqa: BLE001
        tname = q["table_id"]
    where = f"{tname}.{q['column_name']}" if q.get("column_name") else tname
    return record(tenant_id, "answer",
                  f"The business answered a glossary question: [{where}] {q.get('question') or ''} -> "
                  f"{q.get('applied_result') or q.get('answer')}",
                  source_key=f"clarification:{q['clarification_id']}", step_id="glossary_clarifications",
                  connection_id=conn, actor=q.get("answered_by"), happened_at=q.get("answered_at"),
                  details={"answer": q.get("answer"), "note": q.get("answer_note")})


def review_event(tenant_id: str, sheet: str, decision: str, item: str, reason: Optional[str] = None,
                 actor: Optional[str] = None, key: Optional[str] = None) -> bool:
    """one REJECTION in a review, with its reason, so later steps do not propose it again."""
    at = _now()
    return record(tenant_id, "rejection",
                  f"Review ({sheet}): rejected {item}" + (f" -- {reason}" if reason else "") + ".",
                  source_key=f"review:{sheet}:{key or item}:{decision}:{at.isoformat()}", actor=actor,
                  happened_at=at, details={"sheet": sheet, "key": key, "reason": reason})


def review_summary_event(tenant_id: str, sheet: str, approved: int, rejected: int, actor: Optional[str] = None) -> bool:
    """one entry per reviewed sheet -- approvals are counted, not listed one by one."""
    if not approved and not rejected:
        return False
    at = _now()
    return record(tenant_id, "decision", f"Review ({sheet}): {approved} approved, {rejected} rejected.",
                  source_key=f"review_summary:{sheet}:{at.isoformat()}", actor=actor, happened_at=at,
                  details={"sheet": sheet, "approved": approved, "rejected": rejected})


def _cross_links(bm: Dict[str, Any]) -> List[str]:
    """'<Entity> -> <Entity> (<connection id>)' for each relationship over another connection's columns."""
    out = []
    for r in bm.get("relationships") or []:
        conns = sorted({v[1:].split(".", 1)[0] for v in r.get("via") or [] if str(v).startswith("@")})
        if conns:
            out.append(f"{r.get('from_entity')} -> {r.get('to_entity')} ({', '.join(conns)})")
    return out


def _entity_changes(tenant_id: str, row: Dict[str, Any], bm: Dict[str, Any]) -> Tuple[List[str], List[str]]:
    """Entity names added / dropped since this connection's previous OK understanding (before this run)."""
    try:
        prev = database.fetch_one(
            "SELECT business_model FROM consultant_business_model WHERE tenant_id = :t AND connection_id = :c "
            "AND status = 'ok' AND created_at < :at ORDER BY created_at DESC LIMIT 1",
            {"t": tenant_id, "c": row["connection_id"], "at": row.get("created_at")})
    except Exception:  # noqa: BLE001
        return [], []
    if not prev:
        return [], []
    pbm = prev["business_model"] if not isinstance(prev["business_model"], str) else json.loads(prev["business_model"])
    now = [e.get("name") for e in bm.get("entities") or []]
    before = [e.get("name") for e in pbm.get("entities") or []]
    low_before, low_now = {str(n).lower() for n in before}, {str(n).lower() for n in now}
    return ([n for n in now if str(n).lower() not in low_before], [n for n in before if str(n).lower() not in low_now])


def answer_event(tenant_id: str, q: Dict[str, Any]) -> bool:
    if q.get("status") not in ("answered", "assumed"):
        return False
    how = "answered" if q["status"] == "answered" else "did not know -- the consultant's best guess is ASSUMED"
    return record(tenant_id, "answer",
                  f"The business {how}: [{q.get('subject') or 'connection'}] {q['question']} -> {q.get('answer_text')}",
                  source_key=f"answer:{q['question_id']}", step_id="consultant_questions",
                  connection_id=q["connection_id"], actor=q.get("answered_by"), happened_at=q.get("answered_at"),
                  details={"question_id": q["question_id"], "topic": q.get("topic"), "status": q["status"]})


def reset_event(tenant_id: str, what: str, step_id: Optional[str] = None) -> bool:
    at = _now()
    return record(tenant_id, "reset", f"Run progress reset ({what}). Answers, confirmations and this journal are kept.",
                  source_key=f"reset:{what}:{at.isoformat()}", step_id=step_id, happened_at=at)


def backfill(tenant_id: str) -> int:
    """Journal what already happened before the journal existed (idempotent). Returns entries written."""
    n = 0
    names = {r["connection_id"]: r["connection_name"] for r in database.fetch_all(
        "SELECT connection_id, connection_name FROM connection_metadata WHERE tenant_id = :t", {"t": tenant_id})}
    for r in database.fetch_all("SELECT step_id, status, last_error, coalesce(finished_at, updated_at) AS at "
                                "FROM implementation_run_state WHERE tenant_id = :t AND status IN "
                                "('success', 'failed', 'awaiting_human') ORDER BY at", {"t": tenant_id}):
        n += step_event(tenant_id, r["step_id"], r["status"], r["at"], r.get("last_error"))
    for r in database.fetch_all("SELECT * FROM consultant_business_model WHERE tenant_id = :t ORDER BY created_at",
                                {"t": tenant_id}):
        n += consultant_event(tenant_id, dict(r), names.get(r["connection_id"]))
    try:  # a description run from before these entries existed -- reconstructed, once per connection
        for r in database.fetch_all(
                """
                SELECT t.connection_id, count(*) FILTER (WHERE st.ai_description_source = 'llm') AS tables_llm,
                       (SELECT count(*) FROM semantic_column_metadata sc JOIN table_metadata t2 ON t2.table_id = sc.table_id
                         WHERE t2.connection_id = t.connection_id AND sc.ai_description_source = 'llm') AS columns_llm,
                       (SELECT count(*) FROM ai_prompt_log l JOIN table_metadata t3 ON t3.table_id = l.table_id
                         WHERE l.tenant_id = :t AND l.purpose = 'describe_table_batch' AND t3.connection_id = t.connection_id) AS calls,
                       (SELECT coalesce(sum(l.cost_usd), 0) FROM ai_prompt_log l JOIN table_metadata t3 ON t3.table_id = l.table_id
                         WHERE l.tenant_id = :t AND l.purpose = 'describe_table_batch' AND t3.connection_id = t.connection_id) AS cost,
                       max(st.updated_at) AS at
                FROM table_metadata t JOIN semantic_table_metadata st ON st.table_id = t.table_id
                WHERE t.tenant_id = :t AND t.active_flag = TRUE GROUP BY t.connection_id
                """, {"t": tenant_id}):
            if not r["tables_llm"] or database.fetch_one(
                    "SELECT 1 FROM engagement_journal WHERE tenant_id = :t AND connection_id = :c AND step_id = 'describe_schema' "
                    "AND (source_key LIKE 'describe:%' OR source_key LIKE 'describe_backfill:%') LIMIT 1",
                    {"t": tenant_id, "c": r["connection_id"]}):
                continue
            n += record(tenant_id, "outcome",
                        f"Descriptions written for {names.get(r['connection_id'], r['connection_id'])} (reconstructed from "
                        f"the stored records): {r['tables_llm']} table(s) and {r['columns_llm']} column(s) described by the "
                        f"consultant in {r['calls']} per-table call(s), ${float(r['cost']):.4f}.",
                        source_key=f"describe_backfill:{r['connection_id']}", step_id="describe_schema",
                        connection_id=r["connection_id"], happened_at=r["at"],
                        details={"tables": r["tables_llm"], "columns": r["columns_llm"], "calls": r["calls"],
                                 "reconstructed": True})
    except Exception:  # noqa: BLE001
        logger.warning("Could not back-fill description runs", exc_info=True)
    try:  # glossary clarification answers too
        for r in database.fetch_all("SELECT * FROM glossary_clarification WHERE tenant_id = :t AND status = 'applied' "
                                    "ORDER BY answered_at", {"t": tenant_id}):
            n += clarification_answer_event(tenant_id, dict(r))
    except Exception:  # noqa: BLE001 -- an older database without the table
        logger.warning("Could not back-fill glossary clarification answers", exc_info=True)
    for r in database.fetch_all("SELECT * FROM consultant_question WHERE tenant_id = :t AND status IN "
                                "('answered', 'assumed') ORDER BY answered_at", {"t": tenant_id}):
        n += answer_event(tenant_id, dict(r))
    return n


# ---------------------------------------------------------------------------
# Reading it back
# ---------------------------------------------------------------------------
def entries(tenant_id: str, connection_id: Optional[str] = None, kinds: Optional[List[str]] = None,
            limit: int = 200) -> List[Dict[str, Any]]:
    return database.fetch_all(
        """
        SELECT * FROM engagement_journal
        WHERE tenant_id = :t AND (CAST(:c AS TEXT) IS NULL OR connection_id = :c OR connection_id IS NULL)
          AND (CAST(:k AS TEXT[]) IS NULL OR kind = ANY(CAST(:k AS TEXT[])))
        ORDER BY happened_at DESC, recorded_at DESC LIMIT :lim
        """, {"t": tenant_id, "c": connection_id, "k": kinds, "lim": limit})


MAX_BRIEFING_REJECTIONS = 10
BRIEFING_KINDS = ["outcome", "decision", "problem", "rejection", "handover", "phase_change"]


def briefing(tenant_id: str, for_step: str, connection_id: Optional[str] = None, max_chars: int = 2000) -> str:
    """what THIS step must achieve and what later steps need, plus what earlier steps established -- newest
    first, bounded. Answers are left out on purpose: they already reach prompts as confirmed facts."""
    parts = []
    role = STEP_ROLES.get(for_step)
    if role:
        parts.append(role)
    lines, used, seen = [], 0, set()
    rejections_shown = rejections_more = 0
    for e in entries(tenant_id, connection_id, BRIEFING_KINDS, limit=200):
        if e["kind"] == "outcome" and e["summary"] == f"Step {e['step_id']} completed.":
            continue  # a bare "completed" line tells the model nothing (it stays in the journal and on the page)
        if e["kind"] == "rejection":
            # a review can reject dozens of rows -- the newest few, then a count
            if rejections_shown >= MAX_BRIEFING_REJECTIONS:
                rejections_more += 1
                continue
            rejections_shown += 1
        if e["summary"] in seen:
            continue  # the same sentence again (a repeated re-read, a duplicate) says nothing new
        seen.add(e["summary"])
        line = f"- {e['happened_at']:%Y-%m-%d}: {e['summary']}"
        if used + len(line) > max_chars:
            lines.append("- (earlier entries omitted for length)")
            break
        lines.append(line)
        used += len(line)
    if rejections_more:
        lines.append(f"- ({rejections_more} more rejection(s) recorded -- do not propose rejected items again)")
    if lines:
        parts.append("WHAT HAS HAPPENED SO FAR IN THIS ENGAGEMENT (newest first):\n" + "\n".join(lines))
    return "\n".join(parts)


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="The engagement journal (DECISIONS.md #257).")
    sub = p.add_subparsers(dest="cmd", required=True)
    for name in ("backfill", "show"):
        s = sub.add_parser(name)
        s.add_argument("--tenant-id", required=True)
        if name == "show":
            s.add_argument("--limit", type=int, default=60)
            s.add_argument("--connection-id", default=None)
    a = p.parse_args(argv)
    if a.cmd == "backfill":
        print(f"{backfill(a.tenant_id)} new journal entr(y/ies) from existing history.")
        return 0
    for e in reversed(entries(a.tenant_id, a.connection_id, limit=a.limit)):
        print(f"{e['happened_at']:%Y-%m-%d %H:%M}  {e['kind']:<9} {e['stage'] or '':<34} {e['summary']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
