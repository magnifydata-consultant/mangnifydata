"""
unanswered.py. The questions the workspace could NOT answer, for the admin to act on.

Every question asked is already logged in fact_answer_log with whether it was declined (is_fact_miss), the
closest candidates and the checked answer's reason. This module turns that log into a work list:

  * the declined questions, repeats grouped (same question up to case, spacing and trailing punctuation), with how
    often and when they were asked, why they declined, the closest facts found (as text) and the business words
    of the signed-off glossary that appear in them;
  * the admin's decision per question: handled (e.g. a synonym was added on the Business Glossary page) or
    dismissed (the data really does not hold it) -- journalled as the business's decision, who and when;
  * a question asked AGAIN after it was marked handled -- and declined again -- comes back as 'reopened', so a fix
    that did not work is visible. A dismissed question stays dismissed.

Nothing here answers questions or changes the glossary: suggesting the missing word needs a model's judgement and
is a later step (scope).

CLI (backend):
    python unanswered.py list --tenant-id <t> [--all]
    python unanswered.py handle  --tenant-id <t> --question "Salary" --actor <you> [--note "..."]
    python unanswered.py dismiss --tenant-id <t> --question "average age?" --actor <you> [--note "..."]
    python unanswered.py reopen  --tenant-id <t> --question "Salary" --actor <you>
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import database

STATUSES = ("open", "handled", "dismissed")


def question_key(question: str) -> str:
    """Repeats of one question share a key: lower case, single spaces, no trailing punctuation."""
    q = re.sub(r"\s+", " ", (question or "").strip().lower())
    return re.sub(r"[\s?!.,;:]+$", "", q)


def _closest_facts(candidates: Any, limit: int = 3) -> List[Dict[str, Any]]:
    """The candidates a declined question came closest to, as text (facts and metrics), best first."""
    cands = candidates if isinstance(candidates, list) else json.loads(candidates or "[]")
    cands = sorted([c for c in cands if isinstance(c, dict) and c.get("id")], key=lambda c: -(c.get("similarity") or 0))
    fact_ids = [c["id"] for c in cands if c.get("kind") == "fact"]
    metric_ids = [c["id"] for c in cands if c.get("kind") == "metric"]
    texts: Dict[str, str] = {}
    if fact_ids:
        for r in database.fetch_all("SELECT fact_id, fact_text FROM intelligence_fact WHERE fact_id = ANY(:i)", {"i": fact_ids}):
            texts[r["fact_id"]] = r["fact_text"]
    if metric_ids:
        for r in database.fetch_all("SELECT metric_id, metric_name FROM metric_metadata WHERE metric_id = ANY(:i)",
                                    {"i": metric_ids}):
            texts[r["metric_id"]] = f"Metric: {r['metric_name']}"
    out = []
    for c in cands:
        if c["id"] in texts:
            out.append({"kind": c.get("kind"), "id": c["id"], "text": texts[c["id"]], "similarity": c.get("similarity")})
        if len(out) >= limit:
            break
    return out


def _decisions(tenant_id: str) -> Dict[str, Dict[str, Any]]:
    return {r["question_key"]: dict(r) for r in database.fetch_all(
        "SELECT * FROM unanswered_question_review WHERE tenant_id = :t", {"t": tenant_id})}


def list_unanswered(tenant_id: str, include_closed: bool = False, limit: int = 200,
                    details: bool = True) -> List[Dict[str, Any]]:
    """Declined questions, grouped, newest-asked first. Each: key, question (the latest wording), times_asked,
    first_asked, last_asked, status (open | reopened | handled | dismissed), reason, closest_facts, business_words,
    decided_by, decided_at, note."""
    rows = database.fetch_all(
        """SELECT log_id, question, check_reason, candidates, route_action, created_at FROM fact_answer_log
           WHERE tenant_id = :t AND is_fact_miss ORDER BY created_at DESC""", {"t": tenant_id})
    groups: Dict[str, Dict[str, Any]] = {}
    for r in rows:
        k = question_key(r["question"])
        if not k:
            continue
        g = groups.get(k)
        if g is None:   # rows are newest first: the first one seen is the latest
            g = groups[k] = {"key": k, "question": r["question"].strip(), "times_asked": 0, "last_asked": r["created_at"],
                             "first_asked": r["created_at"], "reason": r["check_reason"], "route_action": r["route_action"],
                             "_candidates": r["candidates"]}
        g["times_asked"] += 1
        g["first_asked"] = r["created_at"]
    decisions = _decisions(tenant_id)
    l3, terms = None, []
    if details:
        try:
            import layer3_retrieval as l3
            terms = l3.fetch_glossary_terms(tenant_id)
        except Exception:  # noqa: BLE001 -- the list must not fail because the glossary could not be read
            l3, terms = None, []
    out = []
    for g in sorted(groups.values(), key=lambda x: x["last_asked"], reverse=True):
        d = decisions.get(g["key"])
        status = "open"
        if d:
            status = d["status"]
            if status == "handled" and d.get("decided_at") and g["last_asked"] > d["decided_at"]:
                status = "reopened"     # declined again after it was handled: the fix did not work
        if not include_closed and status in ("handled", "dismissed"):
            continue
        g["status"] = status
        g["decided_by"], g["decided_at"], g["note"] = (d or {}).get("decided_by"), (d or {}).get("decided_at"), (d or {}).get("note")
        cands = g.pop("_candidates")
        g["closest_facts"] = _closest_facts(cands) if details else []
        g["business_words"] = ([{"term": v["term"], "words": v["words"]} for v in l3.vocabulary_for_question(g["question"], terms)]
                               if l3 else [])
        out.append(g)
        if len(out) >= limit:
            break
    return out


def count_open(tenant_id: str) -> int:
    """How many declined questions still need the admin (open or reopened) -- the menu's badge."""
    return len(list_unanswered(tenant_id, details=False, limit=10 ** 6))


def decide(tenant_id: str, question: str, status: str, actor: str, note: Optional[str] = None) -> Dict[str, Any]:
    """Record the admin's decision for a declined question (by its wording; repeats share it). 'open' re-opens."""
    if status not in STATUSES:
        raise ValueError(f"status must be one of {STATUSES}")
    if not (actor or "").strip():
        raise ValueError("an actor is required -- the decision is recorded as someone's")
    key = question_key(question)
    asked = database.fetch_all("SELECT DISTINCT question FROM fact_answer_log WHERE tenant_id = :t AND is_fact_miss",
                               {"t": tenant_id})
    if key not in {question_key(r["question"]) for r in asked}:   # one definition of "the same question"
        raise ValueError(f"no declined question {question!r} in this workspace")
    now = datetime.now(timezone.utc)
    database.execute(
        """INSERT INTO unanswered_question_review (tenant_id, question_key, status, note, decided_by, decided_at)
           VALUES (:t, :k, :s, :n, :a, :now)
           ON CONFLICT (tenant_id, question_key) DO UPDATE SET status = EXCLUDED.status, note = EXCLUDED.note,
               decided_by = EXCLUDED.decided_by, decided_at = EXCLUDED.decided_at""",
        {"t": tenant_id, "k": key, "s": status, "n": (note or "").strip() or None, "a": actor.strip(), "now": now})
    try:
        import engagement
        verb = {"handled": "marked handled", "dismissed": "dismissed", "open": "re-opened"}[status]
        engagement.record(tenant_id, "decision", f"Unanswered question {verb}: \"{question.strip()}\"",
                          source_key=f"unanswered:{key}:{status}:{now.isoformat()}", actor=actor.strip(),
                          details={"question": question.strip(), "status": status, "note": note})
    except Exception:  # noqa: BLE001 -- the journal never blocks the decision
        pass
    return {"key": key, "status": status, "decided_by": actor.strip(), "decided_at": now}


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="Questions the workspace could not answer (DECISIONS.md #326).")
    p.add_argument("cmd", choices=["list", "handle", "dismiss", "reopen"])
    p.add_argument("--tenant-id", required=True)
    p.add_argument("--question"); p.add_argument("--actor"); p.add_argument("--note")
    p.add_argument("--all", action="store_true", help="list: include handled and dismissed questions")
    a = p.parse_args(argv)
    if a.cmd == "list":
        items = list_unanswered(a.tenant_id, include_closed=a.all)
        for it in items:
            print(f"[{it['status']:<9}] {it['times_asked']:>3}x  last {it['last_asked']:%Y-%m-%d %H:%M}  \"{it['question']}\"")
            if it["reason"]:
                print(f"{'':16}why: {it['reason']}")
            for f in it["closest_facts"]:
                print(f"{'':16}closest: {f['text']}")
            if it["business_words"]:
                print(f"{'':16}business words: " + "; ".join(f"{w['term']} ({', '.join(w['words'])})" for w in it["business_words"]))
        print(f"\n{len(items)} question(s)" + ("" if a.all else " needing attention (open or reopened)"))
        return 0
    if not a.question:
        print("Not run: --question is required"); return 2
    try:
        r = decide(a.tenant_id, a.question, {"handle": "handled", "dismiss": "dismissed", "reopen": "open"}[a.cmd],
                   a.actor or "", a.note)
    except ValueError as exc:
        print(f"Not run: {exc}"); return 2
    print(f"\"{a.question}\" -> {r['status']} by {r['decided_by']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
