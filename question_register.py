"""
question_register.py: the ONE consolidated question register, Part A (collection).

Every stored lifecycle document exposes its unresolved items in a structured "What to confirm" list (confirm_list
block: question_id, question, why, owner_role, affects, and a TOPIC key and a SCOPE written in the
template). This module gathers them into one register per tenant:

  * Deduplication is by the explicit topic key, never by a model: the same topic in several documents (e.g.
    "ownership.table_owners" in SAR-01 Q-001, SAR-12 Q-002, SAR-14 Q-002) is ONE register entry, and every origin --
    document, version, affected sections, local Q-id, connection, its own wording and role -- is kept. Questions
    needing different decisions have different topics, so they stay distinct.
  * Scope: 'connection' topics are one entry per connection; 'tenant' topics (security policy, jurisdictions, DPIA,
    governance decision rights ...) are one entry for the whole tenant, whichever connection's document raised them.
  * Stable ids: QR-0001, QR-0002 ... per tenant, assigned once and never reused.
  * Nothing is invented: no owner name, deadline, priority or rating. The roles shown are the ones the templates name
    (all of them, when origins differ); best guess = none ("No best guess is justified by the evidence.").
  * Raised / not raised: when a newer version of a document no longer asks a question (its only_if fact fell to zero),
    that origin is marked not raised; an entry no origin raises any more is 'not_raised' -- never "answered".
  * Related evidence: the fact keys behind the question (its only_if fact and the facts of the claims that cite its
    Q-id) and the sections those claims sit in.

collect(tenant, connection, document_id)   gather one document's latest stored version (called after generating)
backfill(tenant)                            gather every connection's latest version of every document, once
entries(tenant)                             the register with its origins, latest answer and history
answer(tenant, ref, kind, ...) (Part B): record an answer ONCE -- an option, the person's own words, or
                                            "don't know" -- append-only, with who, when, how and what the question looked
                                            like; "don't know" keeps the question unresolved (status dont_know), never a
                                            confirmation and never a best guess. An answer is current for 12 months, then
                                            "review due".
current_answers(tenant, connection) (Part C): the latest answer per topic, for documents to reuse
affected(tenant): stored documents whose questions' answers changed since they were
                                            made -- document, version, sections, question ids -- for review
regenerate_affected(tenant, by): generate exactly those documents again (targeted regeneration)
RAID links (Part D) build on these tables.
"""
from __future__ import annotations

import argparse
import json
import sys
from typing import Any, Dict, List, Optional

import database
import doc_model as dm
import editions
import doc_templates

NO_GUESS = "No best guess is justified by the evidence."
TRIGGERS_PATH = __import__("os").path.join(__import__("os").path.dirname(__import__("os").path.abspath(__file__)),
                                           "doc_templates", "review_triggers.json")
VALID_DAYS = 365          # a customer answer is current for at most 12 months, then "review due"
KINDS = ("option", "custom", "dont_know")


def _template_topics(document_id: str) -> Dict[str, Dict[str, str]]:
    """{local Q-id: {topic, scope, only_if}} from the current template: the keys for versions stored before, and
    the fact a question depends on (a stored item does not keep its only_if)."""
    try:
        t = doc_templates.load(document_id)
    except Exception:
        return {}
    out = {}
    for s in t.get("sections", []):
        for b in s.get("blocks", []):
            if b.get("type") == "confirm_list":
                for q in b.get("items", []):
                    out[q["question_id"]] = {"topic": q.get("topic"), "scope": q.get("scope"),
                                             "only_if": q.get("only_if")}
    return out


def _evidence_for(doc: dm.Document, question_id: str) -> Dict[str, List[str]]:
    facts, sections = set(), set()
    for s in doc.sections:
        for b in s.blocks:
            for c in b.claims:
                if c.raid_ref == question_id or question_id in (c.text or ""):
                    facts.update(c.facts.keys())
                    sections.add(s.section_id)
    return {"facts": sorted(facts), "sections": sorted(sections)}


def items_of(doc: dm.Document) -> List[Dict[str, Any]]:
    """The structured "What to confirm" items of one stored document, with topic, scope and related evidence."""
    fallback = _template_topics(doc.document_id)
    out = []
    for s in doc.sections:
        for b in s.blocks:
            if b.type != "confirm_list":
                continue
            for it in b.items:
                qid = it.get("question_id")
                known = fallback.get(qid, {})
                topic = it.get("topic") or known.get("topic")
                if not topic:
                    raise ValueError(f"{doc.document_id} {qid} has no topic key: add one to its template (#475).")
                ev = _evidence_for(doc, qid)
                cond = it.get("only_if") or known.get("only_if")
                facts = sorted(set(ev["facts"]) | ({cond} if cond else set()))
                out.append({"question_id": qid, "question": it.get("question"), "why": it.get("why"),
                            "options": list(it.get("options") or []),
                            "owner_role": it.get("owner_role"), "topic": topic,
                            "scope": it.get("scope") or known.get("scope") or "connection",
                            "sections": sorted(set(it.get("affects") or []) | set(ev["sections"])),
                            "fact_keys": facts})
    return out


def _register_key(tenant_id: str, ref: str) -> str:
    return f"{tenant_id}/{ref}"


def _next_ref(tenant_id: str) -> str:
    row = database.fetch_one("SELECT max(CAST(substr(question_ref, 4) AS INTEGER)) AS n FROM question_register "
                             "WHERE tenant_id = :t", {"t": tenant_id})
    return f"QR-{int((row or {}).get('n') or 0) + 1:04d}"


def _entry_for(tenant_id: str, connection_id: str, item: Dict[str, Any]) -> str:
    conn = None if item["scope"] == "tenant" else connection_id
    row = database.fetch_one("SELECT register_key FROM question_register WHERE tenant_id = :t AND topic_key = :k "
                             "AND COALESCE(connection_id, '') = COALESCE(:c, '')",
                             {"t": tenant_id, "k": item["topic"], "c": conn})
    if row:
        return row["register_key"]
    ref = _next_ref(tenant_id)
    key = _register_key(tenant_id, ref)
    database.execute(
        "INSERT INTO question_register (register_key, tenant_id, question_ref, topic_key, scope, connection_id, "
        "question, why, best_guess_note, options) VALUES (:key, :t, :ref, :k, :s, :c, :q, :w, :ng, CAST(:o AS jsonb))",
        {"key": key, "t": tenant_id, "ref": ref, "k": item["topic"], "s": item["scope"], "c": conn,
         "q": item["question"], "w": item["why"], "ng": NO_GUESS, "o": json.dumps(item.get("options") or [])})
    return key


def collect(tenant_id: str, connection_id: Optional[str], document_id: str) -> Dict[str, Any]:
    """Gather the LATEST stored version of one document into the register. Idempotent."""
    import doc_generate
    doc = doc_generate.load(tenant_id, connection_id, document_id)
    if doc is None:
        return {"document_id": document_id, "collected": 0, "not_raised": 0}
    return collect_doc(tenant_id, connection_id, doc)


def collect_doc(tenant_id: str, connection_id: Optional[str], doc: dm.Document) -> Dict[str, Any]:
    """Gather one document's "What to confirm" (stored or about to be stored) into the register."""
    document_id = doc.document_id
    items = items_of(doc)
    raised_keys = set()
    for it in items:
        key = _entry_for(tenant_id, connection_id, it)
        raised_keys.add((key, it["question_id"]))
        database.execute(
            "INSERT INTO question_origin (register_key, tenant_id, document_id, connection_id, local_question_id, "
            "document_version, sections, fact_keys, question, why, owner_role, raised) VALUES (:key, :t, :d, :c, "
            ":q, :v, CAST(:s AS jsonb), CAST(:f AS jsonb), :text, :why, :role, TRUE) "
            "ON CONFLICT (register_key, document_id, COALESCE(connection_id, ''), local_question_id) DO UPDATE SET "
            "document_version = EXCLUDED.document_version, sections = EXCLUDED.sections, fact_keys = "
            "EXCLUDED.fact_keys, question = EXCLUDED.question, why = EXCLUDED.why, owner_role = EXCLUDED.owner_role, "
            "raised = TRUE, last_seen_at = now()",
            {"key": key, "t": tenant_id, "d": document_id, "c": connection_id, "q": it["question_id"],
             "v": doc.version, "s": json.dumps(it["sections"]), "f": json.dumps(it["fact_keys"]),
             "text": it["question"], "why": it["why"], "role": it["owner_role"]})
    # origins of this document no longer raised by its latest version
    stale = 0
    for o in database.fetch_all("SELECT origin_id, register_key, local_question_id FROM question_origin WHERE "
                                "tenant_id = :t AND document_id = :d AND connection_id IS NOT DISTINCT FROM :c "
                                "AND raised IS TRUE",
                                {"t": tenant_id, "d": document_id, "c": connection_id}):
        if (o["register_key"], o["local_question_id"]) not in raised_keys:
            database.execute("UPDATE question_origin SET raised = FALSE, document_version = :v, last_seen_at = now() "
                             "WHERE origin_id = :o", {"v": doc.version, "o": o["origin_id"]})
            stale += 1
    _refresh_status(tenant_id)
    return {"document_id": document_id, "version": doc.version, "collected": len(items), "not_raised": stale}


def answer(tenant_id: str, question_ref: str, kind: str, answered_by: str, text: Optional[str] = None,
           option: Optional[str] = None, channel: str = "page") -> Dict[str, Any]:
    """Record one answer (append-only). kind: option (one of the question's options) | custom (the person's own
    words) | dont_know. Raises ValueError with a plain sentence when the answer cannot be accepted."""
    if kind not in KINDS:
        raise ValueError("The answer must be one of the offered options, your own words, or \"don't know\".")
    if not (answered_by or "").strip():
        raise ValueError("An answer needs the name of the person giving it.")
    reg = database.fetch_one("SELECT * FROM question_register WHERE tenant_id = :t AND question_ref = :r",
                             {"t": tenant_id, "r": (question_ref or "").strip().upper()})
    if not reg:
        raise ValueError(f"There is no question {question_ref} in this workspace.")
    if reg.get("source") == "consultant":   # its one answer lives with the consultant's question
        raise ValueError(f"{reg['question_ref']} is the consultant's question: answer it on the Consultant page, "
                         "where its answer is kept.")
    options = reg["options"] if isinstance(reg["options"], list) else json.loads(reg["options"] or "[]")
    value, words = None, None
    if kind == "option":
        if option not in options:
            raise ValueError("Choose one of the offered options." if options else
                             "This question offers no options: answer in your own words or say \"don't know\".")
        value, words = option, option
    elif kind == "custom":
        words = (text or "").strip()
        if not words:
            raise ValueError("Write the answer, or choose \"don't know\".")
        if len(words) > 4000:
            raise ValueError("The answer is longer than 4,000 characters; shorten it.")
    origins = database.fetch_all("SELECT document_id, document_version, local_question_id, connection_id, raised "
                                 "FROM question_origin WHERE register_key = :k ORDER BY document_id, connection_id",
                                 {"k": reg["register_key"]})
    provenance = {"channel": channel, "question": reg["question"], "status_before": reg["status"],
                  "origins": [dict(o) for o in origins]}
    database.execute(
        "INSERT INTO question_answer (register_key, tenant_id, answer_kind, answer_value, answer_text, answered_by, "
        "provenance) VALUES (:k, :t, :kind, :v, :w, :by, CAST(:p AS jsonb))",
        {"k": reg["register_key"], "t": tenant_id, "kind": kind, "v": value, "w": words, "by": answered_by.strip(),
         "p": json.dumps(provenance, default=str)})
    status = "dont_know" if kind == "dont_know" else "answered"
    database.execute("UPDATE question_register SET status = :s, updated_at = now() WHERE register_key = :k",
                     {"s": status, "k": reg["register_key"]})
    return {"question_ref": reg["question_ref"], "status": status, "kind": kind, "answer": words}


def _triggers() -> Dict[str, List[str]]:
    try:
        with open(TRIGGERS_PATH, encoding="utf-8") as f:
            return json.load(f)["topics"]
    except (OSError, ValueError, KeyError):
        return {}


def material_change(tenant_id: str, topic: str, connection_id: Optional[str], answered_at: Any
                    ) -> Optional[str]:
    """(clarification 3): a plain reason when a recorded change AFTER the answer makes it due for review
    early -- a source schema change, or a change to the connection's configuration; None otherwise."""
    kinds = _triggers().get(topic) or []
    if not kinds or not answered_at:
        return None
    p = {"t": tenant_id, "c": connection_id, "at": answered_at}
    if "schema_change" in kinds:
        row = database.fetch_one(
            "SELECT max(a.detected_on) AS at FROM schema_audit_log a JOIN table_metadata t ON t.table_id = a.table_id "
            "WHERE t.tenant_id = :t AND (CAST(:c AS TEXT) IS NULL OR t.connection_id = :c) AND a.detected_on > :at", p)
        if row and row["at"]:
            return f"the source schema changed on {str(row['at'])[:10]}"
    if "connection_change" in kinds:
        row = database.fetch_one(
            "SELECT max(updated_at) AS at FROM connection_metadata WHERE tenant_id = :t AND "
            "(CAST(:c AS TEXT) IS NULL OR connection_id = :c) AND updated_at > :at", p)
        if row and row["at"]:
            return f"the connection's settings changed on {str(row['at'])[:10]}"
    return None


def history(tenant_id: str, question_ref: str) -> List[Dict[str, Any]]:
    """Every answer to a question, newest first, with whether each was current at the time it was superseded."""
    rows = database.fetch_all(
        "SELECT a.answer_id, a.answer_kind, a.answer_value, a.answer_text, a.answered_by, a.answered_at, a.provenance, "
        "a.answered_at + make_interval(days => :d) AS review_due_at, (a.answered_at + make_interval(days => :d)) < "
        "now() AS review_due FROM question_answer a JOIN question_register r ON r.register_key = a.register_key "
        "WHERE r.tenant_id = :t AND r.question_ref = :q ORDER BY a.answered_at DESC, a.answer_id DESC",
        {"t": tenant_id, "q": question_ref, "d": VALID_DAYS})
    return [dict(r) for r in rows]


def _refresh_status(tenant_id: str) -> None:
    """open while any origin raises it; not_raised when none does. (Answer states arrive with Part B.)"""
    database.execute(
        "UPDATE question_register r SET status = CASE WHEN EXISTS (SELECT 1 FROM question_origin o WHERE "
        "o.register_key = r.register_key AND o.raised) THEN 'open' ELSE 'not_raised' END, updated_at = now() "
        "WHERE r.tenant_id = :t AND r.source = 'document' AND r.status IN ('open', 'not_raised')", {"t": tenant_id})


def backfill(tenant_id: str) -> List[Dict[str, Any]]:
    """Gather every stored document's latest version (and, the consultant's questions) -- once after an upgrade."""
    sync_consultant(tenant_id)
    rows = database.fetch_all("SELECT DISTINCT connection_id, document_id FROM document_version WHERE tenant_id = :t "
                              "ORDER BY connection_id NULLS FIRST, document_id", {"t": tenant_id})
    return [dict(collect(tenant_id, r["connection_id"], r["document_id"]), connection_id=r["connection_id"])
            for r in rows]


def entries(tenant_id: str, include_not_raised: bool = True) -> List[Dict[str, Any]]:
    regs = database.fetch_all(
        "SELECT r.*, c.connection_name FROM question_register r LEFT JOIN connection_metadata c ON "
        "c.connection_id = r.connection_id WHERE r.tenant_id = :t ORDER BY r.question_ref", {"t": tenant_id})
    out = []
    for r in regs:
        if not include_not_raised and r["status"] == "not_raised":
            continue
        origins = database.fetch_all(
            "SELECT o.*, c.connection_name FROM question_origin o LEFT JOIN connection_metadata c ON "
            "c.connection_id = o.connection_id WHERE o.register_key = :k ORDER BY o.document_id, o.connection_id, "
            "o.local_question_id", {"k": r["register_key"]})
        for o in origins:
            for f in ("sections", "fact_keys"):
                if isinstance(o[f], str):
                    o[f] = json.loads(o[f])
        roles = []
        for o in origins:
            if o["owner_role"] and o["owner_role"] not in roles:
                roles.append(o["owner_role"])
        hist = history(tenant_id, r["question_ref"]) if r.get("source") != "consultant" else _consultant_answer(r)
        latest = hist[0] if hist else None
        shown = r["status"]
        reason = None
        if latest and latest["answer_kind"] != "dont_know":
            reason = ("the answer is older than twelve months" if latest["review_due"] else
                      material_change(tenant_id, r["topic_key"], r["connection_id"], latest["answered_at"])
                      if r.get("source") != "consultant" else None)
            if reason:
                shown = "review_due"      # no longer current until reconfirmed
        if latest is not None:
            latest = dict(latest, review_reason=reason)
        raid_refs = []          # the RAID log is full-version -- no cross-references in the open edition
        pass  # (full-version code removed in the open edition)
        out.append({**dict(r), "roles": roles, "origins": [dict(o) for o in origins], "latest_answer": latest,
                    "answers": hist, "shown_status": shown, "raid_refs": raid_refs})
    return out


# --------------------------------------------------------------: the consultant's questions as an origin

_CONSULTANT_STATUS = {"open": "open", "answered": "answered", "assumed": "dont_know", "dismissed": "not_raised"}
CONSULTANT_GUESS_NOTE = "Best guess by the consultant (a model) -- unconfirmed until a person answers."


def sync_consultant(tenant_id: str) -> int:
    """Bring the consultant's questions (consultant_question) into the one register as another origin. Their answer
    stays in consultant_question (answered on the Consultant page) -- one answer; their publishing gate is untouched."""
    n = 0
    for q in database.fetch_all("SELECT question_id, connection_id, question, why, options, best_guess, status "
                                "FROM consultant_question WHERE tenant_id = :t ORDER BY created_at, question_id",
                                {"t": tenant_id}):
        topic = f"consultant:{q['question_id']}"
        opts = q["options"] if isinstance(q["options"], list) else json.loads(q["options"] or "[]")
        opts = [o.get("text") if isinstance(o, dict) else str(o) for o in opts]
        item = {"topic": topic, "scope": "connection", "question": q["question"], "why": q["why"], "options": opts}
        key = _entry_for(tenant_id, q["connection_id"], item)
        status = _CONSULTANT_STATUS.get(q["status"], "open")
        database.execute(
            "UPDATE question_register SET source = 'consultant', source_ref = :id, question = :q, why = :w, "
            "options = CAST(:o AS jsonb), best_guess = :g, best_guess_note = :gn, status = :s, updated_at = now() "
            "WHERE register_key = :k",
            {"id": q["question_id"], "q": q["question"], "w": q["why"], "o": json.dumps(opts), "g": q["best_guess"],
             "gn": CONSULTANT_GUESS_NOTE if q["best_guess"] else NO_GUESS, "s": status, "k": key})
        database.execute(
            "INSERT INTO question_origin (register_key, tenant_id, document_id, connection_id, local_question_id, "
            "document_version, question, why, raised) VALUES (:k, :t, 'CONSULTANT', :c, :id, '-', :q, :w, :r) "
            "ON CONFLICT (register_key, document_id, COALESCE(connection_id, ''), local_question_id) DO UPDATE SET "
            "question = EXCLUDED.question, why = EXCLUDED.why, raised = EXCLUDED.raised, last_seen_at = now()",
            {"k": key, "t": tenant_id, "c": q["connection_id"], "id": q["question_id"], "q": q["question"],
             "w": q["why"], "r": q["status"] != "dismissed"})
        n += 1
    return n


def _consultant_answer(reg: Dict[str, Any]) -> List[Dict[str, Any]]:
    q = database.fetch_one("SELECT answer, answer_text, answered_by, answered_at, status FROM consultant_question "
                           "WHERE question_id = :i", {"i": reg.get("source_ref")})
    if not q or not q["answered_at"]:
        return []
    kind = "dont_know" if q["status"] == "assumed" or q["answer"] == "dont_know" else "custom"
    return [{"answer_id": None, "answer_kind": kind, "answer_value": q["answer"], "answer_text": q["answer_text"],
             "answered_by": q["answered_by"], "answered_at": q["answered_at"], "provenance": {"channel": "consultant"},
             "review_due_at": None, "review_due": False}]


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="The consolidated question register (DECISIONS.md #475).")
    ap.add_argument("--tenant-id", required=True)
    ap.add_argument("--backfill", action="store_true", help="gather every stored document's questions (once)")
    ap.add_argument("--all", action="store_true", help="also list questions no document raises any more")
    ap.add_argument("--answer", metavar="QR-0001", help="answer this question (with --text, --option or --dont-know)")
    ap.add_argument("--text", help="the answer in your own words")
    ap.add_argument("--option", help="one of the question's offered options")
    ap.add_argument("--dont-know", action="store_true", help="record \"don't know\" (the question stays unresolved)")
    ap.add_argument("--by", help="who is answering (required with --answer)")
    ap.add_argument("--affected", action="store_true",
                    help="list the documents whose questions' answers changed since they were made (#486)")
    ap.add_argument("--regenerate-affected", action="store_true",
                    help="generate exactly those documents again (#486)")
    a = ap.parse_args(argv)
    if a.affected or a.regenerate_affected:
        rows = affected(a.tenant_id)
        if not rows:
            print("No document needs regenerating: every document shows the current answers.")
            return 0
        for r in rows:
            qs = ", ".join(f"{q['question_ref']} ({q['change']})" for q in r["questions"])
            print(f"  {r['connection_id']} {r['document_id']} v{r['version']}: {qs}; sections {', '.join(r['sections'])}")
        if a.regenerate_affected:
            for r in regenerate_affected(a.tenant_id, a.by):
                print(f"  {r['connection_id']} {r['document_id']}: v{r['from_version']} -> v{r['version']}"
                      + (" (not stored: the checks found problems)" if r["problems"] else ""))
        return 0
    if a.answer:
        kind = "dont_know" if a.dont_know else ("option" if a.option else "custom")
        try:
            r = answer(a.tenant_id, a.answer, kind, a.by or "", text=a.text, option=a.option, channel="command line")
        except ValueError as e:
            print(f"Not done: {e}")
            return 2
        print(f"{r['question_ref']}: " + ("\"don't know\" recorded -- the question stays open." if kind == "dont_know"
                                         else f"answer recorded: {r['answer']}"))
        return 0
    if a.backfill:
        for r in backfill(a.tenant_id):
            print(f"  {r['connection_id']} {r['document_id']}: {r['collected']} questions"
                  + (f", {r['not_raised']} no longer raised" if r["not_raised"] else ""))
    rows = entries(a.tenant_id, include_not_raised=a.all)
    if not rows:
        print("The register is empty: generate a document first (doc_generate.py).")
    for e in rows:
        where = "whole workspace" if e["scope"] == "tenant" else (e["connection_name"] or e["connection_id"])
        print(f"{e['question_ref']}  [{e['shown_status']}] ({where}) {e['question']}")
        if e["latest_answer"]:
            la = e["latest_answer"]
            said = "don't know" if la["answer_kind"] == "dont_know" else la["answer_text"]
            print(f"        answer: {said} -- {la['answered_by']}, {str(la['answered_at'])[:10]}"
                  + (" (review due)" if e["shown_status"] == "review_due" else ""))
        print(f"        who answers: {', '.join(e['roles']) or 'not recorded'}; priority: not set")
        for o in e["origins"]:
            flag = "" if o["raised"] else "  (no longer raised)"
            print(f"        from {o['document_id']} v{o['document_version']} {o['local_question_id']} "
                  f"({o['connection_name'] or o['connection_id']}); sections {', '.join(o['sections'])}{flag}")
    return 0


if __name__ == "__main__":
    sys.exit(main())


# --------------------------------------------------------------: Part C -- reuse and targeted regeneration

def current_answers(tenant_id: str, connection_id: Optional[str]) -> Dict[str, Dict[str, Any]]:
    """{topic: latest answer} for the tenant's workspace-wide questions and this connection's questions. Every kind is
    returned ("don't know" too) so a document can SHOW it; only a current option / own-words answer confirms."""
    rows = database.fetch_all(
        "SELECT DISTINCT ON (r.register_key) r.topic_key, r.connection_id, r.question_ref, a.answer_id, "
        "a.answer_kind, a.answer_text, "
        "a.answered_by, a.answered_at, (a.answered_at + make_interval(days => :d)) < now() AS review_due "
        "FROM question_register r JOIN question_answer a ON a.register_key = r.register_key WHERE r.tenant_id = :t "
        "AND (r.connection_id IS NULL OR r.connection_id = :c) ORDER BY r.register_key, a.answered_at DESC, "
        "a.answer_id DESC", {"t": tenant_id, "c": connection_id, "d": VALID_DAYS})
    out = {}
    for r in rows:
        reason = "the answer is older than twelve months" if r["review_due"] else None
        if not reason and r["answer_kind"] != "dont_know":
            reason = material_change(tenant_id, r["topic_key"], r["connection_id"], r["answered_at"])
        out[r["topic_key"]] = {"topic": r["topic_key"], "ref": r["question_ref"], "answer_id": r["answer_id"],
                               "kind": r["answer_kind"], "text": r["answer_text"], "by": r["answered_by"],
                               "at": str(r["answered_at"]), "review_due": bool(reason), "review_reason": reason}
    return out


def affected(tenant_id: str) -> List[Dict[str, Any]]:
    """Each stored document (latest version) whose questions now have a different answer state than the one it was
    made with: a new or changed answer, a "don't know", or an answer that has become due for review."""
    import doc_generate
    out = []
    for r in database.fetch_all("SELECT DISTINCT connection_id, document_id FROM document_version WHERE "
                                "tenant_id = :t ORDER BY connection_id NULLS FIRST, document_id",
                                {"t": tenant_id}):
        doc = doc_generate.load(tenant_id, r["connection_id"], r["document_id"])
        if doc is None:
            continue
        now = current_answers(tenant_id, r["connection_id"])
        changed, sections = [], set()
        for s in doc.sections:
            for b in s.blocks:
                if b.type != "confirm_list":
                    continue
                for it in b.items:
                    a = now.get(it.get("topic") or "")
                    was = it.get("answer") or {}
                    state_now = (a["answer_id"], a["kind"], a["review_due"]) if a else None
                    state_was = (was.get("answer_id"), was.get("kind"), bool(was.get("review_due"))) if was else None
                    if state_now != state_was:
                        changed.append({"question_id": it.get("question_id"),
                                        "question_ref": (a or was).get("ref"),
                                        "change": ("answered" if a and a["kind"] != "dont_know" and not a["review_due"]
                                                   else "don't know recorded" if a and a["kind"] == "dont_know"
                                                   else "review due" if a else "answer withdrawn")})
                        sections.update(it.get("affects") or [])
        if changed:
            out.append({"connection_id": r["connection_id"], "document_id": r["document_id"],
                        "version": doc.version, "sections": sorted(sections), "questions": changed})
    return out


def regenerate_affected(tenant_id: str, by: Optional[str] = None) -> List[Dict[str, Any]]:
    """Generate again exactly the affected documents (each a new version when its answers changed)."""
    import doc_generate
    results = []
    for a in affected(tenant_id):
        r = doc_generate.generate(tenant_id, a["connection_id"], a["document_id"], by)
        results.append({"connection_id": a["connection_id"], "document_id": a["document_id"],
                        "from_version": a["version"], "version": r.get("version"), "created": r.get("created"),
                        "problems": r.get("problems")})
    return results
