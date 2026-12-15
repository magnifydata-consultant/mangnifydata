"""
tools/golden_check.py -- (closing round 1). Asks every question in golden_questions.json through the
SAME answering path the Ask MagnifyData page uses (layer5_execution.run, every connection of the tenant), and compares
each answer with the expected one.

Plain words: the golden questions define "working". Asked by hand they took a person half an hour; this asks
them all, says for each CORRECT / WRONG / DECLINED / NEEDS YOU, prints the total, and keeps every run in
golden_runs/ so the trend shows.

Verdicts:
- CORRECT   every number (or, for a text answer, every word) of `expected` appears in the answer
- WRONG     an answer was given, but it lacks something `expected` requires
- DECLINED  no answer (MagnifyData declined, or the page would show "Declined") -- for an expected
            "not answerable" / "ambiguous" question this is CORRECT
- NEEDS YOU `confirm: true` in the file -- only the user can say whether the answer is right; the answer is shown

Usage (from the backend folder):
    docker compose exec app python tools/golden_check.py --tenant-id tenant_demo
It uses the tenant's AI settings (like the page). Exit code 0 = no WRONG; 1 = at least one WRONG.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import warnings
from datetime import datetime, timezone
from typing import Any, Dict, List

_BACKEND = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _BACKEND not in sys.path:
    sys.path.insert(0, _BACKEND)
warnings.filterwarnings("ignore")

GOLDEN = os.path.join(_BACKEND, "golden_questions.json")
RUNS = os.path.join(_BACKEND, "golden_runs")
_NOT_ANSWERABLE = ("not answerable", "ambiguous")
_STOP = {"and", "the", "of", "a", "an", "same", "as", "per", "is", "are", "to", "by", "in", "for", "rate", "average",
         "total", "range", "records"}


def answer_text(result: Dict[str, Any]) -> str:
    """The words a person would read on the Ask page for this result (the page's own render paths)."""
    if result.get("status") != "success":
        return ""
    if result.get("mode") == "fact_bypass":
        f = result.get("fact") or {}
        return " ".join([f.get("fact_text") or ""] + [c.get("fact_text") or "" for c in f.get("facts") or []])
    if result.get("mode") == "metric_bypass":
        return (result.get("value_fact") or {}).get("fact_text") or ""
    if result.get("mode") == "catalog":
        return json.dumps(result.get("catalog") or {}, default=str)
    return result.get("answer") or (f"Found {result.get('row_count')} rows." if result.get("row_count") is not None
                                    else "")


def _numbers(s: str) -> List[str]:
    return [n.replace(",", "") for n in re.findall(r"\d[\d,]*(?:\.\d+)?", s or "")]


def _norm_num(n: str) -> str:
    try:
        f = float(n)
        return str(int(f)) if f == int(f) else f"{f:.2f}".rstrip("0").rstrip(".")
    except ValueError:
        return n


def verdict(q: Dict[str, Any], result: Dict[str, Any]) -> str:
    expected = str(q.get("expected") or "")
    text = answer_text(result)
    declined = not text.strip()
    if any(k in expected.lower() for k in _NOT_ANSWERABLE):
        return "CORRECT" if declined else "NEEDS YOU"
    if q.get("confirm"):
        return "DECLINED" if declined else "NEEDS YOU"
    if declined:
        return "DECLINED"
    core = re.sub(r"\([^)]*\)", " ", expected.split("...")[0])      # what must appear: before "...", outside (...)
    exp_nums = {_norm_num(n) for n in _numbers(core)}
    got_nums = {_norm_num(n) for n in _numbers(text)}
    words = {w for w in re.findall(r"[a-z]+", core.lower()) if w not in _STOP and len(w) > 1}
    if not exp_nums and not words:
        return "NEEDS YOU"
    ok = exp_nums <= got_nums and all(re.search(rf"\b{w}", text.lower()) for w in words)
    return "CORRECT" if ok else "WRONG"


def run(tenant_id: str, ask=None) -> Dict[str, Any]:
    """Ask every golden question; `ask(tenant_id, question) -> result` (default: the page's own path)."""
    if ask is None:
        import governance
        import layer5_execution
        if not governance.llm_call_allowed(tenant_id, requires_samples=False):
            raise SystemExit("The Magnify Data Consultant is DISABLED for this tenant -- enable it on the AI "
                             "Configuration page first (the Ask page needs it too).")

        def ask(t, q):
            return layer5_execution.run(t, None, q)
    questions = json.load(open(GOLDEN, encoding="utf-8"))["questions"]
    rows = []
    for q in questions:
        try:
            result = ask(tenant_id, q["q"])
        except Exception as exc:  # noqa: BLE001 -- one failing question never stops the run
            result = {"status": "failure", "error": f"{type(exc).__name__}: {str(exc).splitlines()[0][:200]}"}
        rows.append({"q": q["q"], "expected": q.get("expected"), "verdict": verdict(q, result),
                     "answer": answer_text(result) or result.get("reason") or result.get("error") or "",
                     "status": result.get("status"), "mode": result.get("mode")})
    totals = {k: sum(1 for r in rows if r["verdict"] == k) for k in ("CORRECT", "WRONG", "DECLINED", "NEEDS YOU")}
    return {"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "tenant_id": tenant_id,
            "questions": len(rows), "totals": totals, "rows": rows}


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="Ask the golden questions and compare with the expected answers.")
    p.add_argument("--tenant-id", required=True)
    p.add_argument("--no-save", action="store_true", help="do not keep this run in golden_runs/")
    a = p.parse_args(argv)
    out = run(a.tenant_id)
    for i, r in enumerate(out["rows"], 1):
        print(f"{i:2}. {r['verdict']:<9} {r['q']}")
        print(f"      expected: {r['expected']}")
        print(f"      answer:   {(r['answer'] or '-')[:220]}")
    t = out["totals"]
    print()
    print(f"{t['CORRECT']} correct, {t['WRONG']} wrong, {t['DECLINED']} declined, {t['NEEDS YOU']} need you "
          f"(of {out['questions']}). Last recorded by hand (#321): 15 of 19 correct, 0 wrong.")
    if not a.no_save:
        os.makedirs(RUNS, exist_ok=True)
        path = os.path.join(RUNS, f"golden_{out['at'][:19].replace(':', '').replace('-', '')}.json")
        json.dump(out, open(path, "w", encoding="utf-8"), indent=1, default=str)
        print(f"Kept: {os.path.relpath(path, _BACKEND)}")
    return 1 if t["WRONG"] else 0


if __name__ == "__main__":
    sys.exit(main())
