"""
implementation_state_cli.py.

Lets scripts/run_implementation.ps1 keep its progress in the SAME place as
the UI's Run Implementation page: `implementation_run_state` (progress),
`implementation_run_lock` (one run per workspace) and `implementation_run_log`
(the live log). Before the .ps1 kept a JSON file on the host that the UI
never read, so a PowerShell run was invisible to the page, a Start pressed in
the UI re-ran everything, and nothing stopped the two running at once.

Every subcommand calls implementation_runner's own functions -- no second
copy of the state/lock logic (principle). Called from the .ps1 as
`docker compose exec -T app python implementation_state_cli.py <cmd> ...`.

Machine-readable replies are ONE stdout line starting with `@@STATE@@ `
followed by JSON, so the caller can find it among any other output.

Exit codes: 0 ok; 2 bad arguments; 3 `reset` found nothing to reset;
4 lock held by another run; 5 lock lost mid-run (`exec`); 6 schema older than the code.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import threading
from datetime import datetime, timezone
from typing import Any, Dict, Optional

import database
import implementation_runner as ir

MARKER = "@@STATE@@ "
STATUSES = ("pending", "in_progress", "awaiting_human", "success", "success_empty", "failed")
SETTABLE = ("status", "phase", "attempt_count", "last_error", "workbook_path", "started_at", "finished_at")
TIMESTAMPS = ("started_at", "finished_at")
HEARTBEAT_SECONDS = 30  # same cadence as implementation_runner.run_pipeline's own heartbeat thread
BACKEND_DIR = os.path.dirname(os.path.abspath(__file__))


def _emit(obj: Any) -> None:
    print(MARKER + json.dumps(obj, default=lambda v: v.isoformat() if hasattr(v, "isoformat") else str(v)), flush=True)


def _parse_value(key: str, raw: str) -> Any:
    if raw == "null":
        return None
    if key in TIMESTAMPS:
        if raw == "now":
            return datetime.now(timezone.utc)
        return datetime.fromisoformat(raw)
    if key == "attempt_count":
        return int(raw)
    if key == "status" and raw not in STATUSES:
        raise ValueError(f"status must be one of {', '.join(STATUSES)}")
    return raw


def parse_fields(pairs) -> Dict[str, Any]:
    fields: Dict[str, Any] = {}
    for p in pairs or []:
        if "=" not in p:
            raise ValueError(f"--field expects key=value, got {p!r}")
        k, v = p.split("=", 1)
        if k not in SETTABLE:
            raise ValueError(f"field {k!r} is not settable (allowed: {', '.join(SETTABLE)})")
        fields[k] = _parse_value(k, v)
    return fields


def _check_step(step_id: str) -> None:
    if step_id not in ir._STEP_INDEX:
        raise ValueError(f"unknown step id {step_id!r} -- the step list lives in implementation_runner.STEPS")


def cmd_get(a) -> int:
    _check_step(a.step)
    st = ir.get_step_state(a.tenant_id, a.step)
    _emit({k: st.get(k) for k in ("step_id", "status", "phase", "attempt_count", "last_error", "workbook_path",
                                  "started_at", "finished_at")})
    return 0


def cmd_set(a) -> int:
    _check_step(a.step)
    ir.set_step_state(a.tenant_id, a.step, **parse_fields(a.field))
    if a.log:
        ir.log(a.tenant_id, a.run_id or "ps1", a.log, a.step, level=a.level)
    return 0


def cmd_reset(a) -> int:
    existed = ir.reset_step_state(a.tenant_id, a.step)
    _emit({"existed": existed})
    return 0 if existed else 3


def cmd_reset_all(a) -> int:
    ir.reset_all(a.tenant_id)
    _emit({"reset": True})
    return 0


def cmd_why(a) -> int:
    line = ir.run_reason(a.tenant_id, stop_after=a.stop_after, reason=a.reason, reset_step=a.reset_step,
                         reset_all=a.reset_all)
    ir.log(a.tenant_id, a.run_id or "ps1", line)
    print(MARKER + json.dumps({"why": line}))
    return 0


def cmd_sanitize_log(a) -> int:
    r = ir.sanitize_existing_log(a.tenant_id)
    print(f"{r['checked']} log line(s) checked: {r['rewritten']} rewritten, {r['removed']} removed.")
    return 0


def cmd_log(a) -> int:
    ir.log(a.tenant_id, a.run_id or "ps1", a.line, a.step, level=a.level)
    return 0


def cmd_lock_acquire(a) -> int:
    if ir.try_acquire_lock(a.tenant_id, a.run_id):
        _emit({"acquired": True})
        return 0
    _emit({"acquired": False, "holder": ir.lock_holder(a.tenant_id)})
    return 4


def cmd_lock_release(a) -> int:
    ir.release_lock(a.tenant_id, a.run_id)
    return 0


def _holds_lock(tenant_id: str, run_id: str) -> bool:
    return database.fetch_one("SELECT 1 FROM implementation_run_lock WHERE tenant_id = :t AND run_id = :r",
                              {"t": tenant_id, "r": run_id}) is not None


def cmd_exec(a) -> int:
    """Run one pipeline script inside the container, heartbeating the lock
    while it runs. The .ps1 is single-threaded and some steps run for over
    an hour (ai_layer_full); without this the lock would go stale after
    ir.LOCK_STALE_SECONDS and the UI could start a second run on top."""
    argv = list(a.argv)
    if argv and argv[0] == "--":
        argv = argv[1:]
    if not argv or not argv[0].endswith(".py"):
        print("exec: expected a python script and its arguments after --", file=sys.stderr)
        return 2
    if not _holds_lock(a.tenant_id, a.run_id):
        print(f"exec: run {a.run_id} no longer holds the run lock for {a.tenant_id} -- another run may have "
              f"started. Stopping rather than running two at once.", file=sys.stderr)
        return 5
    stop = threading.Event()

    def _hb():
        while not stop.wait(HEARTBEAT_SECONDS):
            ir.heartbeat_lock(a.tenant_id, a.run_id)
    threading.Thread(target=_hb, daemon=True).start()
    try:
        ir.heartbeat_lock(a.tenant_id, a.run_id)
        return ir.run_command(a.tenant_id, a.run_id, a.step, argv, BACKEND_DIR, echo=True)
    finally:
        stop.set()


# JSON-file keys (.ps1 before) -> implementation_run_state columns
_JSON_TIME_KEYS = {"started_at": ("started_at", "generated_at"),
                   "finished_at": ("finished_at", "applied_at", "failed_at")}


def import_json_state(tenant_id: str, doc: Dict[str, Any], force: bool = False) -> Dict[str, Any]:
    """One-time carry-over of a earlier implementation_state.<tenant>.json,
    so switching runners never throws away recorded progress. Skipped when
    the database already has state for this tenant (the database wins),
    unless force. Unknown step ids are reported, not imported."""
    if doc.get("tenant_id") and doc["tenant_id"] != tenant_id:
        raise ValueError(f"state file is for tenant {doc['tenant_id']!r}, not {tenant_id!r}")
    existing = database.fetch_one("SELECT COUNT(*) AS n FROM implementation_run_state WHERE tenant_id = :t",
                                  {"t": tenant_id})["n"]
    if existing and not force:
        return {"imported": 0, "skipped_existing_db_state": int(existing), "unknown_steps": [], "mode": doc.get("mode")}
    imported, unknown = 0, []
    for step_id, st in (doc.get("steps") or {}).items():
        if step_id not in ir._STEP_INDEX:
            unknown.append(step_id)
            continue
        st = st or {}
        fields: Dict[str, Any] = {}
        status = st.get("status") or "pending"
        fields["status"] = status if status in STATUSES else "pending"
        if st.get("phase"):
            fields["phase"] = st["phase"]
            if st["phase"] == "awaiting_human":
                fields["status"] = "awaiting_human"  # the UI shows it as waiting, not generic in-progress
        if st.get("error"):
            fields["last_error"] = str(st["error"])
        if st.get("workbook"):
            # the container's own path: that is where review_template.py reads and writes it
            fields["workbook_path"] = "/app/review_workbooks/" + os.path.basename(str(st["workbook"]).replace("\\", "/"))
        for col, keys in _JSON_TIME_KEYS.items():
            for k in keys:
                if st.get(k):
                    fields[col] = datetime.fromisoformat(str(st[k]))
                    break
        ir.set_step_state(tenant_id, step_id, **fields)
        imported += 1
    return {"imported": imported, "skipped_existing_db_state": 0, "unknown_steps": unknown, "mode": doc.get("mode")}


def cmd_journal_backfill(a) -> int:
    """journal what happened before (idempotent) -- called by the .ps1 at the start of a run."""
    import engagement
    _emit({"written": engagement.backfill(a.tenant_id)})
    return 0


def cmd_steps(a) -> int:
    """the pipeline's step ids, in order (from implementation_runner.STEPS)."""
    _emit({"steps": [s.step_id for s in ir.STEPS]})
    return 0


def cmd_schema_check(a) -> int:
    """exit 6 (with the instruction) when apply_schema.py wasn't run."""
    problem = ir.schema_problem()
    _emit({"ok": problem is None, "problem": problem})
    return 6 if problem else 0


def cmd_clarifications_open(a) -> int:
    """how many glossary clarification questions are open."""
    import glossary_clarification as gc
    _emit({"open": gc.open_count(a.tenant_id)})
    return 0


def cmd_consultant_questions_open(a) -> int:
    """how many of the consultant's questions for the business are open."""
    import consultant
    _emit({"open": consultant.open_count(a.tenant_id)})
    return 0


def cmd_import_json(a) -> int:
    raw = sys.stdin.read()
    if raw.startswith("\ufeff"):
        raw = raw[1:]  # Windows PowerShell 5.1 pipes a BOM
    _emit(import_json_state(a.tenant_id, json.loads(raw), force=a.force))
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Shared implementation-run state for run_implementation.ps1 (DECISIONS.md #232).")
    sub = p.add_subparsers(dest="cmd", required=True)

    def add(name, fn, step=False, run=False):
        s = sub.add_parser(name)
        s.add_argument("--tenant-id", required=True)
        if step:
            s.add_argument("--step", required=True)
        if run:
            s.add_argument("--run-id", required=True)
        s.set_defaults(fn=fn)
        return s

    add("get", cmd_get, step=True)
    s = add("set", cmd_set, step=True)
    s.add_argument("--field", action="append", default=[], help="key=value; 'now' for a timestamp, 'null' to clear")
    s.add_argument("--log", default=None, help="also write this line to the run log")
    s.add_argument("--level", default="INFO")
    s.add_argument("--run-id", default=None)
    add("reset", cmd_reset, step=True)
    add("reset-all", cmd_reset_all)
    s = add("log", cmd_log)
    s.add_argument("--line", required=True)
    s.add_argument("--step", default=None)
    s.add_argument("--level", default="INFO")
    s.add_argument("--run-id", default=None)
    add("lock-acquire", cmd_lock_acquire, run=True)
    add("lock-release", cmd_lock_release, run=True)
    s = add("exec", cmd_exec, run=True)
    s.add_argument("--step", default=None)
    s.add_argument("argv", nargs=argparse.REMAINDER)
    add("clarifications-open", cmd_clarifications_open)
    add("consultant-questions-open", cmd_consultant_questions_open)
    add("journal-backfill", cmd_journal_backfill)
    s = sub.add_parser("schema-check"); s.set_defaults(fn=cmd_schema_check)
    s = sub.add_parser("steps"); s.set_defaults(fn=cmd_steps)
    # clean the live log / step errors written before the fix (no script names, paths, tracebacks)
    s = sub.add_parser("sanitize-log"); s.add_argument("--tenant-id", default=None); s.set_defaults(fn=cmd_sanitize_log)
    # the .ps1 logs "why this run" through the same function as the Python runner
    s = sub.add_parser("why"); s.add_argument("--tenant-id", required=True); s.add_argument("--run-id", default=None)
    s.add_argument("--stop-after", default=None); s.add_argument("--reset-step", default=None)
    s.add_argument("--reset-all", action="store_true"); s.add_argument("--reason", default=None); s.set_defaults(fn=cmd_why)
    s = add("import-json", cmd_import_json)
    s.add_argument("--force", action="store_true")
    return p


def main(argv: Optional[list] = None) -> int:
    a = build_parser().parse_args(argv)
    try:
        return a.fn(a)
    except ValueError as exc:
        print(f"implementation_state_cli: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
