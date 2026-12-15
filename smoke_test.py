"""
smoke_test.py. The last pipeline step: ask a few real
questions end to end (retrieve -> assemble -> answer, Layer 3-5) and report
what came back.

It used to run three questions HARD-CODED in both runners, against two
connection ids of the test-bench workspace -- on any other workspace those
connections do not exist. The app is
generic (digest): the questions now come from THIS workspace's own
data -- for every active source connection, the headline questions the
consultant wrote in its latest stored understanding, i.e. the
questions a business user of this data would most likely ask. Nothing
use-case-specific lives here.

Outcomes (a smoke test observes, it does not gate on
correct refusals): `success` and `blocked` (a governed decline) are both
fine; only `failure` (a real error) fails the step, exit 1. A workspace with
no stored understanding has nothing to ask: the run says so and exits 0, and
the step's POST-CHECK (`--count-only`, no model calls) exits 2, which both
runners already record as `success_empty` -- never silently "passed".

Usage:
    python smoke_test.py --tenant-id <tenant> [--per-connection 2]
    python smoke_test.py --tenant-id <tenant> --question "..." [--question "..."]
    python smoke_test.py --tenant-id <tenant> --count-only    # post-check: exit 2 when there is nothing to ask
"""
from __future__ import annotations

import argparse
import json
import sys
from typing import Any, Callable, Dict, List, Optional

import governance

DEFAULT_PER_CONNECTION = 2


def questions_for(tenant_id: str, per_connection: int = DEFAULT_PER_CONNECTION) -> List[Dict[str, Any]]:
    """[{connection_id, connection_name, question}] -- each active source connection's own headline
    questions, from its newest OK understanding; none for a connection that has not been understood."""
    import consultant
    out = []
    for c in governance.list_active_source_connections(tenant_id):
        row = consultant.latest(tenant_id, c["connection_id"], "ok")
        if not row:
            continue
        bm = row["business_model"] if not isinstance(row["business_model"], str) else json.loads(row["business_model"])
        for q in [str(x).strip() for x in (bm.get("headline_questions") or []) if str(x).strip()][:max(per_connection, 0)]:
            out.append({"connection_id": c["connection_id"], "connection_name": c.get("connection_name"), "question": q})
    return out


def run(tenant_id: str, questions: List[Dict[str, Any]], role: str = "analyst",
        ask: Optional[Callable[..., Dict[str, Any]]] = None) -> Dict[str, Any]:
    if ask is None:
        import layer5_execution
        ask = layer5_execution.run
    results = []
    for q in questions:
        try:
            r = ask(tenant_id, q.get("connection_id"), q["question"], role=role)
            status = r.get("status") or "failure"
        except Exception as exc:  # noqa: BLE001 -- a crash is a real failure, reported, not raised
            r, status = {"error": str(exc)}, "failure"
        results.append({**q, "status": status, "detail": r.get("reason") or r.get("error") or r.get("answer")})
    counts = {s: sum(1 for x in results if x["status"] == s) for s in ("success", "blocked", "failure")}
    return {"results": results, "counts": counts}


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="Ask this workspace's own headline questions end to end (DECISIONS.md #260).")
    p.add_argument("--tenant-id", required=True)
    p.add_argument("--per-connection", type=int, default=DEFAULT_PER_CONNECTION,
                   help=f"headline questions to ask per connection (default {DEFAULT_PER_CONNECTION})")
    p.add_argument("--question", action="append", default=None,
                   help="ask this instead (repeatable); searched across every active connection")
    p.add_argument("--role", default="analyst")
    p.add_argument("--count-only", action="store_true",
                   help="only count the questions it would ask (no model calls); exit 2 when there are none")
    a = p.parse_args(argv)
    qs = ([{"connection_id": None, "connection_name": "all connections", "question": x} for x in a.question]
          if a.question else questions_for(a.tenant_id, a.per_connection))
    if a.count_only:
        print(f"{len(qs)} question(s) to ask.")
        return 0 if qs else 2
    if not qs:
        print("Nothing to ask: no connection of this workspace has a stored business understanding with headline "
              "questions yet (run consultant.py understand), and no --question was given.")
        return 0
    out = run(a.tenant_id, qs, role=a.role)
    for r in out["results"]:
        print(f"[{r['status']}] {r['connection_name']}: {r['question']}\n    {str(r['detail'] or '')[:300]}")
    c = out["counts"]
    print(f"{len(out['results'])} question(s): {c['success']} answered, {c['blocked']} declined by governance, "
          f"{c['failure']} failed.")
    return 1 if c["failure"] else 0


if __name__ == "__main__":
    sys.exit(main())
