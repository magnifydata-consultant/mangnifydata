"""
raid.py -- DECISIONS.md #487: the question register Part D -- SAR-08's RAID log (risks, assumptions, issues,
dependencies), one per workspace, sharing stable references with the ONE question register (#459).

  * An entry exists ONLY where the RAID catalog (doc_templates/raid/raid_catalog.json) says a question topic IS or
    AFFECTS a risk, assumption, issue or dependency -- never automatically for every question. Each entry links to its
    register question(s) by stable ids (R- / A- / I- / D-nnn <-> QR-nnnn).
  * Nothing is invented: likelihood, impact, owner, response, trigger and due date are "not recorded" until a PERSON
    records them (record()); statements are the catalog's fixed text.
  * An entry is never closed automatically -- not when its question is answered, not when no document asks it any
    more; a person closes it with a reason (close()), and can reopen it. Every change is an append-only raid_event.
  * collect() gives SAR-08's facts and registers.

sync(tenant)                       create the catalog's entries for the register's questions, link them
entries(tenant)                    every entry with its links, the linked questions' state, and its history
record / close / reopen            a person's changes, each an event
collect(tenant, now)               (facts, registers) for SAR-08
Command line:  python raid.py --tenant-id <t> [--close R-001 --reason "..." --by <name>] [--reopen ...]
                                  [--record R-001 --owner "..." --due 2026-12-31 --likelihood ... --by <name>]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from typing import Any, Dict, List, Optional, Tuple

import database
import question_register
from doc_model import Fact

CATALOG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "doc_templates", "raid", "raid_catalog.json")
PREFIX = {"Risk": "R", "Assumption": "A", "Issue": "I", "Dependency": "D"}
RECORDABLE = ("likelihood", "impact", "owner", "response", "trigger_event", "due_date")
SYSTEM = "system:raid_catalog"


def catalog() -> Dict[str, Any]:
    with open(CATALOG_PATH, encoding="utf-8") as f:
        return json.load(f)


def _next_ref(tenant_id: str, raid_type: str) -> str:
    p = PREFIX[raid_type]
    row = database.fetch_one("SELECT max(CAST(substr(raid_ref, 3) AS INTEGER)) AS n FROM raid_entry WHERE "
                             "tenant_id = :t AND raid_type = :ty", {"t": tenant_id, "ty": raid_type})
    return f"{p}-{int((row or {}).get('n') or 0) + 1:03d}"


def sync(tenant_id: str) -> Dict[str, int]:
    """Make the catalog's RAID entries for the register's questions (any question a document has raised), link them.
    Existing entries are never rewritten or closed here."""
    question_register.sync_consultant(tenant_id)
    cat = catalog()
    created = linked = 0
    for r in database.fetch_all("SELECT register_key, topic_key, connection_id FROM question_register WHERE "
                                "tenant_id = :t AND source = 'document' ORDER BY question_ref", {"t": tenant_id}):
        spec = cat["topics"].get(r["topic_key"])
        if not spec:
            continue
        row = database.fetch_one("SELECT raid_key FROM raid_entry WHERE tenant_id = :t AND topic_key = :k AND "
                                 "COALESCE(connection_id, '') = COALESCE(:c, '')",
                                 {"t": tenant_id, "k": r["topic_key"], "c": r["connection_id"]})
        if row:
            key = row["raid_key"]
        else:
            ref = _next_ref(tenant_id, spec["type"])
            key = f"{tenant_id}/{ref}"
            database.execute(
                "INSERT INTO raid_entry (raid_key, tenant_id, raid_ref, raid_type, topic_key, connection_id, title, "
                "statement, catalog_version) VALUES (:k, :t, :ref, :ty, :topic, :c, :title, :st, :v)",
                {"k": key, "t": tenant_id, "ref": ref, "ty": spec["type"], "topic": r["topic_key"],
                 "c": r["connection_id"], "title": spec["title"], "st": spec["statement"], "v": cat["version"]})
            database.execute("INSERT INTO raid_event (raid_key, tenant_id, kind, actor, reason) VALUES (:k, :t, "
                             "'created', :a, :why)", {"k": key, "t": tenant_id, "a": SYSTEM,
                                                       "why": f"Question topic {r['topic_key']} is a {spec['type'].lower()} "
                                                              f"in the RAID catalog {cat['version']}."})
            created += 1
        n = database.execute("INSERT INTO raid_question_link (raid_key, register_key) VALUES (:k, :r) "
                             "ON CONFLICT DO NOTHING", {"k": key, "r": r["register_key"]})
        linked += 1 if n else 0
    return {"created": created, "linked": linked}


def _find(tenant_id: str, ref: str) -> Dict[str, Any]:
    row = database.fetch_one("SELECT * FROM raid_entry WHERE tenant_id = :t AND raid_ref = :r",
                             {"t": tenant_id, "r": (ref or "").strip().upper()})
    if not row:
        raise ValueError(f"There is no RAID entry {ref} in this workspace.")
    return row


def _actor(by: str) -> str:
    if not (by or "").strip():
        raise ValueError("A change to the RAID log needs the name of the person making it.")
    return by.strip()


def record(tenant_id: str, ref: str, by: str, **values: Optional[str]) -> Dict[str, Any]:
    """A person records likelihood, impact, owner, response, trigger or due date (only what they give)."""
    actor = _actor(by)
    row = _find(tenant_id, ref)
    given = {k: (v.strip() if isinstance(v, str) else v) for k, v in values.items() if k in RECORDABLE and v}
    if not given:
        raise ValueError("Give at least one of: likelihood, impact, owner, response, trigger, due date.")
    sets = ", ".join(f"{k} = :{k}" for k in given)
    database.execute(f"UPDATE raid_entry SET {sets}, updated_at = now() WHERE raid_key = :key",
                     {**given, "key": row["raid_key"]})
    database.execute("INSERT INTO raid_event (raid_key, tenant_id, kind, actor, details) VALUES (:k, :t, 'recorded', "
                     ":a, CAST(:d AS jsonb))", {"k": row["raid_key"], "t": tenant_id, "a": actor,
                                                 "d": json.dumps(given, default=str)})
    return {"raid_ref": row["raid_ref"], "recorded": sorted(given)}


def _set_status(tenant_id: str, ref: str, by: str, reason: str, status: str, kind: str) -> Dict[str, Any]:
    actor = _actor(by)
    if not (reason or "").strip():
        raise ValueError("Say why -- an entry is closed or reopened only with a reason.")
    row = _find(tenant_id, ref)
    if row["status"] == status:
        raise ValueError(f"{row['raid_ref']} is already {status}.")
    database.execute("UPDATE raid_entry SET status = :s, updated_at = now() WHERE raid_key = :k",
                     {"s": status, "k": row["raid_key"]})
    database.execute("INSERT INTO raid_event (raid_key, tenant_id, kind, actor, reason) VALUES (:k, :t, :kind, :a, "
                     ":r)", {"k": row["raid_key"], "t": tenant_id, "kind": kind, "a": actor, "r": reason.strip()})
    return {"raid_ref": row["raid_ref"], "status": status}


def close(tenant_id: str, ref: str, by: str, reason: str) -> Dict[str, Any]:
    return _set_status(tenant_id, ref, by, reason, "closed", "closed")


def reopen(tenant_id: str, ref: str, by: str, reason: str) -> Dict[str, Any]:
    return _set_status(tenant_id, ref, by, reason, "open", "reopened")


def entries(tenant_id: str) -> List[Dict[str, Any]]:
    rows = database.fetch_all(
        "SELECT e.*, c.connection_name FROM raid_entry e LEFT JOIN connection_metadata c ON c.connection_id = "
        "e.connection_id WHERE e.tenant_id = :t ORDER BY e.raid_type, e.raid_ref", {"t": tenant_id})
    out = []
    for e in rows:
        qs = database.fetch_all(
            "SELECT r.question_ref, r.status, r.question FROM raid_question_link l JOIN question_register r ON "
            "r.register_key = l.register_key WHERE l.raid_key = :k ORDER BY r.question_ref", {"k": e["raid_key"]})
        ev = database.fetch_all("SELECT kind, actor, reason, details, happened_at FROM raid_event WHERE raid_key = :k "
                                "ORDER BY happened_at, event_id", {"k": e["raid_key"]})
        answered = bool(qs) and all(q["status"] == "answered" for q in qs)
        out.append({**dict(e), "questions": [dict(q) for q in qs], "events": [dict(x) for x in ev],
                    "note": ("Its questions are answered -- a person decides whether to close it."
                             if answered and e["status"] == "open" else None)})
    return out


def _nr(v: Any) -> str:
    return "not recorded" if v in (None, "") else str(v)


def collect(tenant_id: str, now: str) -> Tuple[Dict[str, Fact], Dict[str, List[Dict[str, Any]]]]:
    """(facts, registers) for SAR-08 -- from the RAID log and the question register, as they stand now."""
    sync(tenant_id)
    ents = entries(tenant_id)
    regs_q = question_register.entries(tenant_id, include_not_raised=True)
    scope = {"tenant_id": tenant_id}

    def where(e):
        return "the whole workspace" if not e["connection_id"] else (e["connection_name"] or e["connection_id"])

    def links(e):
        return ", ".join(f"{q['question_ref']} ({q['status'].replace('_', ' ')})" for q in e["questions"]) or None
    by_type: Dict[str, List[Dict[str, Any]]] = {t: [] for t in PREFIX}
    for e in ents:
        base = {"Id": e["raid_ref"], "Title": e["title"], "Statement": e["statement"], "For": where(e)}
        if e["raid_type"] == "Risk":
            extra = {"Likelihood": _nr(e["likelihood"]), "Impact": _nr(e["impact"]), "Response": _nr(e["response"]),
                     "Trigger": _nr(e["trigger_event"])}
        elif e["raid_type"] == "Issue":
            extra = {"Corrective action": _nr(e["response"])}
        elif e["raid_type"] == "Dependency":
            extra = {"Required by": _nr(e["due_date"])}
        else:
            extra = {"Validation": _nr(e["response"])}
        common = {"Owner": _nr(e["owner"]), "Due": _nr(e["due_date"]) if e["raid_type"] != "Dependency" else None,
                  "Status": e["status"] + (" -- questions answered, review" if e["note"] else ""),
                  "Questions": links(e)}
        row = {**base, **extra, **common}
        if row.get("Due") is None:
            row.pop("Due")
        by_type[e["raid_type"]].append(row)
    raid_of: Dict[str, List[str]] = {}
    for e in ents:
        for q in e["questions"]:
            raid_of.setdefault(q["question_ref"], []).append(e["raid_ref"])
    qrows = []
    for q in regs_q:
        la = q.get("latest_answer")
        ans = ("not answered" if not la else "don't know" if la["answer_kind"] == "dont_know"
               else la["answer_text"])
        qrows.append({"Question": q["question_ref"], "Text": q["question"],
                      "For": "the whole workspace" if q["scope"] == "tenant" else
                      (q.get("connection_name") or q["connection_id"]),
                      "Status": q["shown_status"].replace("_", " "), "Answer": ans,
                      "RAID": ", ".join(raid_of.get(q["question_ref"], [])) or None,
                      "Raised by": ", ".join(f"{o['document_id']} {o['local_question_id']}" for o in q["origins"])})
    hist = []
    for e in ents:
        for x in e["events"]:
            if x["kind"] in ("closed", "reopened", "recorded"):
                hist.append({"When": str(x["happened_at"])[:19], "Entry": e["raid_ref"], "Event": x["kind"],
                             "By": x["actor"], "Reason": x["reason"] or (json.dumps(x["details"]) if x["details"]
                                                                          else None)})
    regs = {"raid_risks": by_type["Risk"], "raid_assumptions": by_type["Assumption"], "raid_issues": by_type["Issue"],
            "raid_dependencies": by_type["Dependency"], "raid_questions": qrows, "raid_history": hist}

    src_r = {"table": "raid_entry", "key": {"tenant_id": tenant_id}}
    src_q = {"table": "question_register", "key": {"tenant_id": tenant_id}}

    def fact(name, value, unit, source):
        return Fact(fact_key=name, value=int(value), label="Observed", unit=unit, scope=dict(scope),
                    observed_at=now, source=source)
    opened = [e for e in ents if e["status"] == "open"]
    count = {t: sum(1 for e in opened if e["raid_type"] == t) for t in PREFIX}
    st = [q["status"] for q in regs_q]
    facts = {
        "raid_open": fact("raid_open", len(opened), "entries", src_r),
        "raid_risks_open": fact("raid_risks_open", count["Risk"], "risks", src_r),
        "raid_assumptions_open": fact("raid_assumptions_open", count["Assumption"], "assumptions", src_r),
        "raid_issues_open": fact("raid_issues_open", count["Issue"], "issues", src_r),
        "raid_dependencies_open": fact("raid_dependencies_open", count["Dependency"], "dependencies", src_r),
        "raid_closed": fact("raid_closed", sum(1 for e in ents if e["status"] == "closed"), "entries", src_r),
        "raid_not_recorded": fact("raid_not_recorded", sum(1 for e in opened if not e["owner"] or not e["due_date"]),
                                  "entries", src_r),
        "raid_catalog_topics": fact("raid_catalog_topics", len(catalog()["topics"]), "question topics",
                                    {"table": "doc_templates/raid/raid_catalog.json",
                                     "key": {"tenant_id": tenant_id}, "rules_version": catalog()["version"]}),
        "questions_open": fact("questions_open", sum(1 for s in st if s == "open"), "questions", src_q),
        "questions_answered": fact("questions_answered", sum(1 for s in st if s == "answered"), "questions", src_q),
        "questions_dont_know": fact("questions_dont_know", sum(1 for s in st if s == "dont_know"), "questions", src_q),
    }
    # a change in the log's CONTENT alone (a recorded owner, a new answer text) still makes a new SAR-08 version
    digest = hashlib.sha256(json.dumps(regs, sort_keys=True, default=str).encode()).hexdigest()[:16]
    facts["raid_fingerprint"] = Fact(fact_key="raid_fingerprint", value=digest, label="Derived", unit=None,
                                     scope=dict(scope), observed_at=now, source=src_r,
                                     formula="SHA-256 over the RAID and question registers, first 16 characters",
                                     input_fact_ids=["raid_entry", "raid_event", "question_register", "question_answer"])
    return facts, regs


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="The RAID log (DECISIONS.md #487).")
    ap.add_argument("--tenant-id", required=True)
    ap.add_argument("--close", metavar="R-001")
    ap.add_argument("--reopen", metavar="R-001")
    ap.add_argument("--record", metavar="R-001")
    ap.add_argument("--reason")
    ap.add_argument("--by")
    for k in ("likelihood", "impact", "owner", "response", "trigger"):
        ap.add_argument(f"--{k}")
    ap.add_argument("--due", help="YYYY-MM-DD")
    a = ap.parse_args(argv)
    try:
        if a.close:
            print(f"{close(a.tenant_id, a.close, a.by or '', a.reason or '')['raid_ref']} closed.")
            return 0
        if a.reopen:
            print(f"{reopen(a.tenant_id, a.reopen, a.by or '', a.reason or '')['raid_ref']} reopened.")
            return 0
        if a.record:
            r = record(a.tenant_id, a.record, a.by or "", likelihood=a.likelihood, impact=a.impact, owner=a.owner,
                       response=a.response, trigger_event=a.trigger, due_date=a.due)
            print(f"{r['raid_ref']}: recorded {', '.join(r['recorded'])}.")
            return 0
    except ValueError as e:
        print(f"Not done: {e}")
        return 2
    sync(a.tenant_id)
    rows = entries(a.tenant_id)
    if not rows:
        print("The RAID log is empty: generate documents first; their questions create the entries.")
    for e in rows:
        where = "whole workspace" if not e["connection_id"] else (e["connection_name"] or e["connection_id"])
        print(f"{e['raid_ref']}  [{e['status']}] {e['raid_type']}: {e['title']} ({where})")
        print(f"        owner: {_nr(e['owner'])}; due: {_nr(e['due_date'])}; questions: "
              + (", ".join(q["question_ref"] for q in e["questions"]) or "none"))
        if e["note"]:
            print(f"        {e['note']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
