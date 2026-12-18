"""
implementation_runner.py. The same step sequence as
scripts/run_implementation.ps1, runnable from the UI: a button starts it,
progress streams live, and a failed SCRIPT step retries itself a bounded
number of times before stopping and asking a human to look.

Deliberately NOT a rewrite of the PowerShell version's logic -- STEPS below
is a direct, line-by-line translation of run_implementation.ps1's own
Invoke-ScriptStep/Invoke-ReviewStep calls (read from the real file, not
reconstructed from memory), so the two stay behaviorally identical. Two
real differences, both improvements, both explained:

1. State lives in implementation_run_state (Postgres), not a JSON file on
   disk. diagnosed exactly the bug class this avoids: a
   database reset has no way to also reach a file outside the database, so
   the two can silently disagree. Here there is only one source of truth.
2. No `docker compose exec` -- the UI process already runs inside the
   backend's own environment (BYOD_BACKEND_PATH), so each script step is a
   plain subprocess of the CURRENT interpreter, not a second container hop.

Bounded, not infinite, retry: a SCRIPT step (never a review step -- a human
reviewing a workbook is not something to auto-retry) that fails is retried
up to MAX_AUTO_RETRIES times with a short backoff, then stops for a human.
Auto-retrying forever on a REAL bug (the still-open schema
error, say) would just spend LLM API calls in an infinite loop without
ever succeeding -- bounded retry catches a transient failure (a dropped
connection, a momentary rate limit) without doing that.
"""
from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass
import logging
import re
from datetime import datetime, timezone
from typing import Callable, Dict, List, Optional

import database
import editions
import governance

MAX_AUTO_RETRIES = 3
RETRY_BACKOFF_SECONDS = (5, 20, 60)  # one entry per retry attempt; last value repeats if more are ever configured
# real tuning issue, caught live -- a background thread
# killed abruptly (the host process dying, not a graceful stop) never
# reaches run_pipeline's `finally: release_lock(...)`, so the lock simply
# sits there until it's judged stale. The heartbeat thread updates this
# every 30s while a run is genuinely alive, so 120s (4 missed heartbeats)
# is generous enough to never mistake a slow-but-alive step (ai_layer_full
# legitimately runs for minutes) for a crash, while not leaving a person
# stuck behind a dead run for an hour, as an earlier, untuned 3600s did in
# this session's own testing.
LOCK_STALE_SECONDS = 120


@dataclass
class ScriptStep:
    step_id: str
    commands: List[List[str]]           # each a python argv, e.g. ["facts_layer.py", "--tenant-id", "{tenant_id}", "--job", "profile"]
    post_check: Optional[List[str]] = None  # visibility check, run after (never gates)


@dataclass
class ReviewStep:
    step_id: str
    workbook_name: str
    governance_policy: bool = False     # Round 1 only: apply_governance_policy semantics
    clarifications: bool = False        # glossary clarification pause (always a human)
    consultant_questions: bool = False  # the consultant's questions for the business (always a human)
    vocabulary_signoff: bool = False    # waits until the business signed the vocabulary off (a person)


@dataclass
class RunnerResult:
    ok: bool
    stopped_at: Optional[str] = None    # step_id the run stopped on, if not fully complete
    reason: str = ""


# Translated directly from run_implementation.ps1's own call sequence (read
# from the real file for, not reconstructed from memory)
# suggest_batch_1 through smoke_test, in order.
STEPS: List["ScriptStep | ReviewStep"] = [
    ReviewStep("round1_governance_policy", "round1_governance.xlsx", governance_policy=True),
    # every fact job gates on governed_context_table
    # _column.ai_eligible (facts_layer.fetch_eligible_tables()), and before
    # this step the ONLY compile in the pipeline was ai_layer_full -- after
    # all of them. A fresh or wiped tenant therefore produced zero facts of
    # every type with every step reporting success (reproduced on real
    # data: 0 profile facts vs 505). ai_eligible comes from Round 1's
    # approvals, so this runs immediately after it. Free: no LLM, no embeddings.
    ScriptStep("compile_governed_context", [
        ["update_ai_layer.py", "--tenant-id", "{tenant_id}", "--compile-only"],
    ]),
    # profiling MUST run before the analytical job below.
    # build_analytical_candidates() identifies dimensions from
    # profiling_results.distinct_count (via _latest_distinct_count()) and
    # excludes any column without one as "no profiled distinct_count (run
    # profiling first)". correctly wired profiling.py into the pipeline
    # for the first time, but placed it in facts_deterministic (step 7) --
    # six steps AFTER `--job analytical` runs here, so every column was
    # excluded and Job 3a produced zero facts on a from-scratch run.
    # Profiling depends only on discovered schema + a reachable source, so
    # it is safe this early; it is NOT duplicated in facts_deterministic
    # any more (one real read against the source per run, not two).
    ScriptStep("profiling", [
        ["profiling.py", "--tenant-id", "{tenant_id}"],
    ]),
    # (step 2, safe joins): every join candidate MEASURED right after profiling -- match rate,
    # cardinality, nulls, enforced -- so the consultant and the sign-off see evidence, not assumptions. Counts only,
    # no model; a paid platform's large tables are not read unless confirmed (--confirm-large by hand).
    ScriptStep("measure_joins", [
        # (phase 3c): relationships found by matching values -- stored as PROPOSALS (inactive)
        # that wait for a person; join measurement below never sees them until one is confirmed
        ["find_value_links.py", "find", "--tenant-id", "{tenant_id}"],
        ["join_measurement.py", "--tenant-id", "{tenant_id}"],
    ]),
    # describe the schema BEFORE linking. The linker reads
    # each table's and column's description, but until now the only ones that
    # existed at this point were discovery's heuristics ("A numeric measure
    # representing amt, typically aggregated with SUM") -- the LLM descriptions
    # came in ai_layer_full, after linking, Round 2 and binding (added a
    # second link pass to compensate). Generating them here lets the ONE link
    # pass work from real definitions (and embeddings). ai_layer_full below
    # stays: it is skip-aware, so it only adds what is new by then (metric
    # descriptions, glossary-enriched context, re-embedding).
    # (order): the consultant understands the business
    # FIRST -- from discovery + profiling alone -- and every later LLM step
    # (descriptions first) is grounded in that understanding. A failure stops
    # here with what to fix; an unchanged dossier reuses the stored answer.
    ScriptStep("consultant_understand", [
        # first read what the source databases say about themselves (evidence for the consultant)
        ["source_evidence.py", "collect", "--tenant-id", "{tenant_id}"],
        # (phase 3a): roles, types and aggregation from that evidence + profiling + keys -- no model;
        # the consultant and every later step then see evidence-based roles
        ["evidence_roles.py", "apply", "--tenant-id", "{tenant_id}"],
        ["consultant.py", "understand", "--tenant-id", "{tenant_id}", "--yes"],
    ]),
    # the consultant's questions for the business -- pauses (human AND LLM mode) until
    # answered on the Business Understanding page or in the workbook; then it re-reads its understanding.
    ReviewStep("consultant_questions", "consultant_questions.xlsx", consultant_questions=True),
    ScriptStep("describe_schema", [
        ["update_ai_layer.py", "--tenant-id", "{tenant_id}", "--yes"],
    ]),
    # bind tables/columns to the pre-built glossary of
    # their assigned packs (a no-op for a table with no pack). Confident links
    # land PENDING and are reviewed in Round 2 like before; anything the LLM
    # can't decide -- or picks with low confidence -- becomes a clarification
    # QUESTION instead of a guess.
    # (Phase 2 Block 5): the business vocabulary REPLACES the pack linker, the clarification step,
    # the per-table glossary/metric suggesters, the reference binder and the rule suggester. Drafted from the
    # consultant's own measures and dimensions, real questions only, then ONE sign-off by the business
    # the run waits for it.
    ScriptStep("draft_vocabulary", [
        ["vocabulary.py", "draft", "--tenant-id", "{tenant_id}", "--yes"],
        ["question_rules.py", "raise", "--tenant-id", "{tenant_id}", "--yes"],
    ]),
    ReviewStep("vocabulary_signoff", "", vocabulary_signoff=True),
    # (step 2): with data layers, the consultant writes the NEXT ready layer's tables (after the
    # vocabulary is signed off -- the brief uses it); nothing runs before a person approves them on Your Data Layers.
    # Without data layers: nothing to do.
    # (generate_layers is added just below -- full-version only)
    ScriptStep("analytical_facts", [
        ["facts_layer.py", "--tenant-id", "{tenant_id}", "--job", "analytical"],
    ], post_check=["check_facts_produced.py", "--tenant-id", "{tenant_id}"]),
    ReviewStep("round2_glossary_metrics_facts", "round2_glossary_metrics_facts.xlsx"),
    ScriptStep("synonym_backfill", [
        ["backfill_glossary_synonyms.py", "--tenant-id", "{tenant_id}"],
    ]),
    ScriptStep("facts_deterministic", [
        # profiling.py now runs in its own `profiling`
        # step BEFORE suggest_batch_1 -- `--job analytical` there needs the
        # distinct counts it writes, so running it here was six steps too late.
        # Deliberately NOT repeated here: one real read against the tenant's
        # source per pipeline run, not two.
        ["facts_layer.py", "--tenant-id", "{tenant_id}", "--job", "profile"],
        ["facts_layer.py", "--tenant-id", "{tenant_id}", "--job", "metric"],
    ], post_check=["check_facts_produced.py", "--tenant-id", "{tenant_id}"]),
    ScriptStep("ai_layer_full", [
        ["update_ai_layer.py", "--tenant-id", "{tenant_id}", "--yes"],
    ]),
    # the second link pass (relink_with_descriptions)
    # is gone -- descriptions and embeddings now exist before the one pass
    # (describe_schema), which was its whole reason. A second pass here would
    # also be able to raise NEW questions after the clarification pause.
    ReviewStep("round4_ai_descriptions", "round4_ai_descriptions.xlsx"),
    ScriptStep("re_embed", [
        ["update_ai_layer.py", "--tenant-id", "{tenant_id}", "--skip-descriptions"],
    ]),
    # this workspace's own headline questions (the consultant's), not three hard-coded
    # questions against one use case's connection ids; nothing to ask -> success_empty via the post-check.
    ScriptStep("smoke_test", [
        ["smoke_test.py", "--tenant-id", "{tenant_id}"],
    ], post_check=["smoke_test.py", "--tenant-id", "{tenant_id}", "--count-only"]),
]
# data layers are full-version -- the open edition has no layer_generation.py, so it has no
# "generate layers" step at all (it failed there on the user's machine: "can't open file 'layer_generation'"). The
# full version puts it back in its place, right after the vocabulary sign-off. A saved state for the step in an open
# workspace is ignored: every list of steps (the page, the run, the "why this run" line) comes from STEPS.
pass  # (full-version code removed in the open edition)
_STEP_INDEX = {s.step_id: i for i, s in enumerate(STEPS)}

# the technical steps whose results depend on the relationships -- re-run together from the page
# ("Re-run with the current relationships") after relationships change, without redoing any review or the consultant
RELATIONSHIP_STEPS = ("measure_joins", "analytical_facts", "facts_deterministic", "ai_layer_full", "re_embed",
                      "smoke_test")


def reset_relationship_steps(tenant_id: str) -> List[str]:
    """Mark RELATIONSHIP_STEPS (those this edition has) to run again; the run then skips every other finished step."""
    done = [sid for sid in RELATIONSHIP_STEPS if sid in _STEP_INDEX]
    for sid in done:
        reset_step(tenant_id, sid)
    return done


# ---------------------------------------------------------------------------
# State (DB-backed)
# ---------------------------------------------------------------------------
def get_step_state(tenant_id: str, step_id: str) -> dict:
    row = database.fetch_one(
        "SELECT * FROM implementation_run_state WHERE tenant_id = :tid AND step_id = :sid",
        {"tid": tenant_id, "sid": step_id},
    )
    if row:
        return dict(row)
    database.execute(
        "INSERT INTO implementation_run_state (tenant_id, step_id) VALUES (:tid, :sid) "
        "ON CONFLICT (tenant_id, step_id) DO NOTHING",
        {"tid": tenant_id, "sid": step_id},
    )
    return {"tenant_id": tenant_id, "step_id": step_id, "status": "pending", "phase": None, "attempt_count": 0}


def set_step_state(tenant_id: str, step_id: str, **fields) -> None:
    if fields.get("last_error"):
        fields["last_error"] = public_text(fields["last_error"])
    # real bug, caught by live-testing (not review)
    # the INSERT's own column/VALUES lists used to name only tenant_id and
    # step_id, so a step with NO existing row (nothing yet created by
    # get_step_state()) silently ignored every field the caller asked for
    # and fell back to the table's plain column defaults (status='pending')
    # on the INSERT path; only the ON CONFLICT DO UPDATE branch ever
    # actually applied them. Every real caller in this module happens to
    # call get_step_state() first, which creates the bare row, so this
    # never surfaced there -- it broke on the very first DIRECT call this
    # module's own tests made. Fixed at the root: the INSERT now lists the
    # same fields, so both branches set identical values regardless of
    # whether the row existed yet.
    fields.setdefault("updated_at", datetime.now(timezone.utc))
    field_names = list(fields.keys())
    insert_cols = ", ".join(["tenant_id", "step_id"] + field_names)
    insert_vals = ", ".join([":tid", ":sid"] + [f":{k}" for k in field_names])
    update_cols = ", ".join(f"{k} = :{k}" for k in field_names)
    database.execute(
        f"INSERT INTO implementation_run_state ({insert_cols}) VALUES ({insert_vals}) "
        f"ON CONFLICT (tenant_id, step_id) DO UPDATE SET {update_cols}",
        {"tid": tenant_id, "sid": step_id, **fields},
    )
    # the one place BOTH runners record a step's result -> the engagement journal
    if fields.get("status") in ("success", "failed", "awaiting_human"):
        import engagement
        # the moment as STORED (the value engagement.backfill() reads back) -- using this
        # function's own updated_at, microseconds away from finished_at, made the backfill journal the same result
        # a second time.
        row = database.fetch_one("SELECT coalesce(finished_at, updated_at) AS at FROM implementation_run_state "
                                 "WHERE tenant_id = :t AND step_id = :s", {"t": tenant_id, "s": step_id})
        at = row["at"] if row and row["at"] else datetime.now(timezone.utc)
        engagement.step_event(tenant_id, step_id, fields["status"], at, fields.get("last_error"))


def get_all_state(tenant_id: str) -> List[dict]:
    rows = {r["step_id"]: dict(r) for r in database.fetch_all(
        "SELECT * FROM implementation_run_state WHERE tenant_id = :tid", {"tid": tenant_id})}
    out = []
    for s in STEPS:
        kind = "review" if isinstance(s, ReviewStep) else "script"
        r = rows.get(s.step_id, {"status": "pending", "phase": None, "attempt_count": 0, "last_error": None})
        out.append({"step_id": s.step_id, "kind": kind, **{k: r.get(k) for k in
                    ("status", "phase", "attempt_count", "last_error", "workbook_path", "started_at", "finished_at")}})
    return out


def _delete_step_row(tenant_id: str, step_id: str) -> bool:
    """the ONE place a single step's recorded state is
    deleted. reset_step() (the UI's Retry, validated against STEPS) and
    reset_step_state() (unvalidated, returns whether a row existed) had
    grown into two copies of the same DELETE -- a duplicate choke point,
    exactly what principle says not to leave behind. Both keep their own
    public contract; only the deletion is shared."""
    return bool(database.execute(
        "DELETE FROM implementation_run_state WHERE tenant_id = :tid AND step_id = :sid",
        {"tid": tenant_id, "sid": step_id}))


def reset_step(tenant_id: str, step_id: str) -> None:
    """The UI's equivalent of -Retry, but scoped to ONE step, and of just
    deleting a key from the .ps1 JSON state file for a full re-run."""
    if step_id not in _STEP_INDEX:
        raise ValueError(f"unknown step_id: {step_id!r}")
    _delete_step_row(tenant_id, step_id)
    import engagement
    engagement.reset_event(tenant_id, f"step {step_id}", step_id)


# tables the pipeline's own scripts need. A deployment that
# skipped apply_schema.py used to fail deep inside a step with "relation ...
# does not exist" (the user's real run: link_glossary, after an hour of
# describe_schema). Checked once, up front, with a plain instruction.
REQUIRED_TABLES = ("implementation_run_state", "implementation_run_log", "implementation_run_lock",
                   "glossary_term_mapping", "glossary_clarification", "consultant_business_model",
                   "consultant_question", "engagement_journal", "source_evidence", "vocabulary_draft",
                   "metric_metadata", "intelligence_fact", "profiling_results", "governed_context_table",
                   "column_evidence", "semantic_word_list", "semantic_evidence_setting")


def missing_schema() -> List[str]:
    return [t for t in REQUIRED_TABLES
            if database.fetch_one("SELECT to_regclass(:t) AS r", {"t": f"public.{t}"})["r"] is None]


def schema_problem() -> Optional[str]:
    missing = missing_schema()
    if not missing:
        return None
    return (f"The database schema is older than this code (missing: {', '.join(missing)}). "
            f"Run apply_schema.py -- the same way you normally run it -- then start again.")


def lock_holder(tenant_id: str) -> Optional[dict]:
    """who holds the run lock, if anyone (after clearing a
    stale one) -- so a refusal can say which run it is and since when."""
    if not is_locked(tenant_id):
        return None
    row = database.fetch_one("SELECT run_id, started_at, heartbeat_at FROM implementation_run_lock "
                             "WHERE tenant_id = :tid", {"tid": tenant_id})
    return dict(row) if row else None


def reset_all(tenant_id: str) -> None:
    database.execute("DELETE FROM implementation_run_state WHERE tenant_id = :tid", {"tid": tenant_id})
    import engagement
    engagement.reset_event(tenant_id, "all steps")


# ---------------------------------------------------------------------------
# Lock -- one active run per tenant at a time
# ---------------------------------------------------------------------------
def try_acquire_lock(tenant_id: str, run_id: str) -> bool:
    # real bug caught by testing against real Postgres
    # database.fetch_one() uses a plain engine.connect() (correct for a
    # read: nothing to commit), so using it here for an INSERT...RETURNING
    # meant the insert was silently rolled back on every call, and this
    # function returned True from a row that never actually persisted.
    # database.execute() commits (engine.begin()) and its own docstring
    # already promises a rowcount -- ON CONFLICT DO NOTHING reports 0 rows
    # affected on a real conflict, 1 on a real insert, which is exactly
    # this function's contract; no RETURNING needed at all.
    database.execute(
        "DELETE FROM implementation_run_lock WHERE tenant_id = :tid "
        "AND heartbeat_at < now() - (:stale || ' seconds')::interval",
        {"tid": tenant_id, "stale": LOCK_STALE_SECONDS},
    )
    rowcount = database.execute(
        "INSERT INTO implementation_run_lock (tenant_id, run_id) VALUES (:tid, :rid) "
        "ON CONFLICT (tenant_id) DO NOTHING",
        {"tid": tenant_id, "rid": run_id},
    )
    return rowcount == 1


def heartbeat_lock(tenant_id: str, run_id: str) -> None:
    database.execute(
        "UPDATE implementation_run_lock SET heartbeat_at = now() WHERE tenant_id = :tid AND run_id = :rid",
        {"tid": tenant_id, "rid": run_id},
    )


def release_lock(tenant_id: str, run_id: str) -> None:
    database.execute(
        "DELETE FROM implementation_run_lock WHERE tenant_id = :tid AND run_id = :rid",
        {"tid": tenant_id, "rid": run_id},
    )


def is_locked(tenant_id: str) -> bool:
    database.execute(
        "DELETE FROM implementation_run_lock WHERE tenant_id = :tid "
        "AND heartbeat_at < now() - (:stale || ' seconds')::interval",
        {"tid": tenant_id, "stale": LOCK_STALE_SECONDS},
    )
    return database.fetch_one(
        "SELECT 1 FROM implementation_run_lock WHERE tenant_id = :tid", {"tid": tenant_id}) is not None


# ---------------------------------------------------------------------------
# Logging -- DB-backed so a closed browser tab loses nothing
# ---------------------------------------------------------------------------
# what reaches the
# live log and the step errors (implementation_run_log / last_error -- shown on the Run Implementation page, and kept
# in every dump) is the PUBLIC story of the run. Never the internals: no script names or command lines, no file paths,
# no Python tracebacks with their source lines, no SQL. The full detail goes to the SERVER log (the container's own
# output: `docker compose logs app` / `ui`), and a PowerShell run still shows everything in its own console and log file.
_server_log = logging.getLogger("byod.implementation")
_TB_STATE: Dict[tuple, bool] = {}
_TB_START = re.compile(r"^\s*Traceback \(most recent call last\):")
_TB_NOISE = re.compile(r"^\s*(File \"|\^+\s*$|~+\s*$|The above exception was|During handling of the above|\[SQL:|\[parameters:|"
                       r"\(Background on this error|LINE \d+:)")
_TB_FINAL = re.compile(r"^([A-Za-z_][\w.]*(?:Error|Exception|Exit|Interrupt|Violation|Warning))(?::\s*(.*))?$")
_PATH = re.compile(r"(?:[A-Za-z]:)?(?:[\\/][\w.\- ]+)+[\\/]([\w.\-]+)")
_PY = re.compile(r"(?<![\w/\\.])([A-Za-z_]\w*)\.(?:py|ps1)\b")  # PowerShell script names too


# internal references in wording already stored (the journal is append-only) -- removed for the page
_DOC_REF = re.compile(r"\s*\((?:see\s+)?(?:DECISIONS|CONTEXT|ROADMAP|IMPLEMENTATION|ARCHITECTURE|DATABASE|FEATURES)"
                      r"\.md[^)]*\)|\s*(?:[Ss]ee\s+)?\b(?:DECISIONS|CONTEXT|ROADMAP|ARCHITECTURE|DATABASE|FEATURES)\.md(?:\s*#\d+(?:/#?\d+)*)?")
_STORED = [
    (re.compile(r"\s*\(llm_mode\)"), ""),
    (re.compile(r"\bTenant '[^']*' has llm_mode=DISABLED \(or unset\)\.?"), "AI calls are turned off for this workspace."),
    (re.compile(r"\bLLM calls are disabled\b"), "AI calls are turned off"),
    (re.compile(r"\bdeterministic pass only\b"), "only the rule-based pass ran"),
    (re.compile(r"No active sql_agent_provider_config for tenant '[^']*'\.\s*"), "No SQL Agent model is set up for this workspace. "),
    (re.compile(r"\s*\(AI Configuration, or setup_chat_provider(?:\.py)?[^)]*\)"), " on the AI Configuration page"),
    (re.compile(r"\s*\(setup_chat_provider(?:\.py)?[^)]*\)"), " on the AI Configuration page"),
    (re.compile(r"\brun setup_\w+(?:\.py)? first\b"), "an administrator sets it up first"),
    (re.compile(r"\bllm_mode\b"), "the AI setting"),
    (re.compile(r"(?<!\.)\.\.(?!\.)"), "."),     # a removed reference can leave ".."; an ellipsis is kept
]


def public_text(text: str) -> str:
    """One line made safe for the page: paths reduced to their last part, '.py'/'.ps1' dropped from script names,
    internal references (decision-log entries, setting and script names in stored wording) removed."""
    t = _DOC_REF.sub("", str(text or ""))
    for rx, plain in _STORED:
        t = rx.sub(plain, t)
    t = _PATH.sub(lambda m: m.group(1), t)
    return _PY.sub(lambda m: m.group(1), t)


def _public_line(tenant_id: str, run_id: str, step_id: Optional[str], text: str) -> Optional[str]:
    """None = keep it off the page (server log only); otherwise the public version of the line."""
    key = (tenant_id, run_id, step_id)
    raw = str(text or "")
    if raw.startswith("RUN: python "):
        _server_log.info("[%s/%s] %s", tenant_id, step_id, raw)
        return "Running the next task of this step..."
    if _TB_START.match(raw):
        first = not _TB_STATE.get(key)
        _TB_STATE[key] = True
        _server_log.error("[%s/%s] %s", tenant_id, step_id, raw)
        return ("An internal error occurred -- the technical details are kept in the server log "
                "(docker compose logs), not shown here.") if first else None
    if _TB_STATE.get(key):
        _server_log.error("[%s/%s] %s", tenant_id, step_id, raw)
        m = _TB_FINAL.match(raw.strip())
        if m and not raw.startswith(" "):
            _TB_STATE[key] = False
            msg = (m.group(2) or "").split("[SQL:")[0].strip()
            return f"ERROR: {m.group(1).split('.')[-1]}: {public_text(msg)[:200]}" if msg else f"ERROR: {m.group(1).split('.')[-1]}"
        return None
    if _TB_NOISE.match(raw):
        _server_log.info("[%s/%s] %s", tenant_id, step_id, raw)
        return None
    return public_text(raw)


def log(tenant_id: str, run_id: str, text: str, step_id: Optional[str] = None, level: str = "INFO") -> None:
    text = _public_line(tenant_id, run_id, step_id, text)
    if text is None:
        return
    database.execute(
        "INSERT INTO implementation_run_log (tenant_id, run_id, step_id, level, line) "
        "VALUES (:tid, :rid, :sid, :lvl, :line)",
        {"tid": tenant_id, "rid": run_id, "sid": step_id, "lvl": level, "line": text},
    )


def sanitize_existing_log(tenant_id: Optional[str] = None) -> Dict[str, int]:
    """bring lines written BEFORE the fix in line with it -- replayed in order through the same rules; a line the
    page must not show is removed, the rest rewritten. (Run output, not anything a person gave; the full detail of new
    runs is in the server log.)"""
    rows = database.fetch_all("SELECT log_id, tenant_id, run_id, step_id, line FROM implementation_run_log "
                              "WHERE CAST(:t AS TEXT) IS NULL OR tenant_id = :t ORDER BY log_id", {"t": tenant_id})
    out = {"checked": len(rows), "rewritten": 0, "removed": 0}
    saved = dict(_TB_STATE)
    _TB_STATE.clear()
    prev = logging.getLogger("byod.implementation").disabled
    logging.getLogger("byod.implementation").disabled = True  # replaying history: not new server-log output
    try:
        for r in rows:
            new = _public_line(r["tenant_id"], "sanitize:" + str(r["run_id"]), r["step_id"], r["line"])
            if new is None:
                database.execute("DELETE FROM implementation_run_log WHERE log_id = :i", {"i": r["log_id"]})
                out["removed"] += 1
            elif new != r["line"]:
                database.execute("UPDATE implementation_run_log SET line = :l WHERE log_id = :i", {"l": new, "i": r["log_id"]})
                out["rewritten"] += 1
        for r in database.fetch_all("SELECT tenant_id, step_id, last_error FROM implementation_run_state WHERE last_error IS NOT "
                                    "NULL AND (CAST(:t AS TEXT) IS NULL OR tenant_id = :t)", {"t": tenant_id}):
            clean = public_text(r["last_error"])
            if clean != r["last_error"]:
                database.execute("UPDATE implementation_run_state SET last_error = :e WHERE tenant_id = :t AND step_id = :s",
                                 {"e": clean, "t": r["tenant_id"], "s": r["step_id"]})
                out["rewritten"] += 1
    finally:
        _TB_STATE.clear()
        _TB_STATE.update(saved)
        logging.getLogger("byod.implementation").disabled = prev
    return out


def tail_log(tenant_id: str, after_id: int = 0, limit: int = 500) -> List[dict]:
    return database.fetch_all(
        "SELECT log_id, run_id, step_id, level, line, created_at FROM implementation_run_log "
        "WHERE tenant_id = :tid AND log_id > :after ORDER BY log_id LIMIT :lim",
        {"tid": tenant_id, "after": after_id, "lim": limit},
    )


# ---------------------------------------------------------------------------
# Execution
# ---------------------------------------------------------------------------
def _fill(argv: List[str], tenant_id: str) -> List[str]:
    return [a.format(tenant_id=tenant_id) for a in argv]


def run_command(tenant_id: str, run_id: str, step_id: str, argv: List[str],
                backend_dir: str, echo: bool = False) -> int:
    """One subprocess, same interpreter, output streamed line-by-line into
    implementation_run_log as it's produced (not buffered to the end).

    echo=True also prints each line to stdout -- used by
    implementation_state_cli.py's `exec`, so a run_implementation.ps1 run
    shows its output in the console/log file AND in the UI's live log."""
    cmd = [sys.executable] + _fill(argv, tenant_id)
    log(tenant_id, run_id, "RUN: python " + " ".join(_fill(argv, tenant_id)), step_id)
    proc = subprocess.Popen(cmd, cwd=backend_dir, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, bufsize=1)
    for line in proc.stdout:
        text = line.rstrip("\n")
        if echo:
            print(text, flush=True)
        log(tenant_id, run_id, text, step_id)
    proc.wait()
    return proc.returncode


def run_script_step(tenant_id: str, run_id: str, step: ScriptStep, backend_dir: str) -> bool:
    state = get_step_state(tenant_id, step.step_id)
    attempt = int(state.get("attempt_count") or 0)
    set_step_state(tenant_id, step.step_id, status="in_progress", started_at=datetime.now(timezone.utc))

    for cmd in step.commands:
        rc = run_command(tenant_id, run_id, step.step_id, cmd, backend_dir)
        if rc != 0:
            attempt += 1
            n_cmd = step.commands.index(cmd) + 1
            _server_log.error("[%s/%s] command failed (exit %s): python %s", tenant_id, step.step_id, rc,
                              " ".join(_fill(cmd, tenant_id)))
            reason = f"task {n_cmd} of {len(step.commands)} failed (exit {rc}) -- details in the log above"
            if attempt <= MAX_AUTO_RETRIES:
                wait = RETRY_BACKOFF_SECONDS[min(attempt - 1, len(RETRY_BACKOFF_SECONDS) - 1)]
                log(tenant_id, run_id, f"[{step.step_id}] attempt {attempt}/{MAX_AUTO_RETRIES} failed: {reason}. "
                    f"Retrying automatically in {wait}s...", step.step_id, level="WARN")
                set_step_state(tenant_id, step.step_id, attempt_count=attempt, last_error=reason)
                time.sleep(wait)
                return run_script_step(tenant_id, run_id, step, backend_dir)  # re-run this whole step from its first command
            log(tenant_id, run_id, f"[{step.step_id}] FAILED after {attempt} attempt(s): {reason}. "
                "Stopping the run here -- use the Retry button once you've looked into it.", step.step_id, level="ERROR")
            set_step_state(tenant_id, step.step_id, status="failed", attempt_count=attempt, last_error=reason,
                          finished_at=datetime.now(timezone.utc))
            return False

    if step.post_check:
        # the return code now DOES matter -- 2 means
        # "ran fine, found nothing" (check_facts_produced.py), still never
        # a hard failure (never retried, never blocks), but recorded as a
        # DIFFERENT status so a later resume doesn't silently treat it the
        # same as a real "success" forever. Any other non-zero code from a
        # post_check is treated the same as 0 here -- post_check has never
        # been allowed to fail the step outright (own design), only
        # to change how "done" is recorded.
        post_rc = run_command(tenant_id, run_id, step.step_id, step.post_check, backend_dir)
        if post_rc == 2:
            log(tenant_id, run_id,
                f"*** [{step.step_id}] completed, but its post-check found NOTHING produced. ***\n"
                f"*** This step will still be treated as done and skipped on the next run -- ***\n"
                f"*** re-read the post-check output above before assuming this run is finished. ***\n"
                f"*** To force it to run again: the Re-run button, or run_implementation.ps1 -ResetStep {step.step_id}. ***",
                step.step_id, level="WARN")
            set_step_state(tenant_id, step.step_id, status="success_empty", attempt_count=attempt, last_error=None,
                          finished_at=datetime.now(timezone.utc))
            log(tenant_id, run_id, f"[{step.step_id}] complete (empty result -- see warning above).", step.step_id)
            return True

    set_step_state(tenant_id, step.step_id, status="success", attempt_count=attempt, last_error=None,
                  finished_at=datetime.now(timezone.utc))
    log(tenant_id, run_id, f"[{step.step_id}] complete.", step.step_id)
    return True


def reset_step_state(tenant_id: str, step_id: str) -> bool:
    """targeted recovery for exactly the situation that
    prompted this entry -- a step recorded 'success' (or 'success_empty')
    that a human has determined needs to genuinely run again, without
    nuking every OTHER step's progress the way deleting the whole state
    file (the .ps1 version's own local JSON) does. Deletes the one row;
    get_step_state() recreates it as 'pending' the next time anything asks,
    exactly like a step that has never run. Returns False if the step had
    no recorded state at all (nothing to reset)."""
    removed = _delete_step_row(tenant_id, step_id)
    if removed:
        import engagement
        engagement.reset_event(tenant_id, f"step {step_id}", step_id)
    return removed


def run_review_step(tenant_id: str, run_id: str, step: ReviewStep, actor: str, mode: str,
                    backend_dir: str) -> Optional[bool]:
    """Returns True (applied), False (failed), or None (paused -- awaiting
    a human, same as the .ps1 version's `exit 0`; the run stops here without
    marking the step failed). Generation and, in LLM mode, application both
    reuse review_template.py's own importable functions directly -- no
    subprocess needed for those two -- while apply_governance_policy.py and
    auto_review_template.py are run as real subprocesses (LLM mode's own
    review judgment scripts), matching the .ps1 version's own split."""
    import os
    if step.clarifications:
        return run_clarification_step(tenant_id, run_id, step, actor, backend_dir)
    if step.vocabulary_signoff:
        return run_signoff_gate(tenant_id, run_id, step)
    if step.consultant_questions:
        return run_consultant_questions_step(tenant_id, run_id, step, actor, backend_dir)
    state = get_step_state(tenant_id, step.step_id)
    phase = state.get("phase")
    # real bug caught by live-testing, not review -- this
    # function used to read state["workbook_path"] below even after
    # GENERATING the workbook earlier in the SAME call. set_step_state()
    # writes the new path to the database, but the local `state` dict from
    # the get_step_state() call at the top of this function is never
    # re-fetched, so it stayed at its stale entry-time value (None, for a
    # step that had never run before) for the rest of the call. Tracked as
    # its own local from here on, updated at each point it's actually known,
    # rather than trusted to still be correct after any state-changing call.
    workbook_path = state.get("workbook_path")

    if not phase or phase == "pending":
        import review_template
        out_dir = os.path.join(backend_dir, "review_workbooks")
        os.makedirs(out_dir, exist_ok=True)
        workbook_path = os.path.join(out_dir, step.workbook_name)
        log(tenant_id, run_id, f"[{step.step_id}] Generating review workbook -> {workbook_path}", step.step_id)
        review_template.generate_review_template(None, workbook_path, tenant_id=tenant_id)
        set_step_state(tenant_id, step.step_id, status="in_progress", phase="generated", workbook_path=workbook_path,
                      started_at=datetime.now(timezone.utc))
        phase = "generated"

    # a step still waiting for a human used to fall
    # through every branch below to `return True  # already applied` -- so
    # pressing Start before uploading the workbook ran the rest of the
    # pipeline past a review nobody did (reproduced on real Postgres). It
    # now re-enters the "generated" branch: human mode pauses again, LLM
    # mode reviews the same workbook. More likely now that the .ps1 shares
    # this state and pauses with this exact phase.
    if phase == "awaiting_human":
        phase = "generated"

    if phase == "generated":
        if mode == "human":
            log(tenant_id, run_id, f"[{step.step_id}] Waiting for review -- download the workbook from the "
                "Implementation page, edit it, and upload it back to continue.", step.step_id, level="ACTION")
            set_step_state(tenant_id, step.step_id, status="awaiting_human", phase="awaiting_human")
            return None
        argv = (["apply_governance_policy.py", "--file", workbook_path] if step.governance_policy
               else ["auto_review_template.py", "--file", workbook_path, "--tenant-id", "{tenant_id}"])
        rc = run_command(tenant_id, run_id, step.step_id, argv, backend_dir)
        if rc != 0:
            set_step_state(tenant_id, step.step_id, status="failed", last_error="auto-review failed",
                          finished_at=datetime.now(timezone.utc))
            return False
        set_step_state(tenant_id, step.step_id, phase="reviewed")
        phase = "reviewed"

    if phase == "reviewed":
        import review_template
        log(tenant_id, run_id, f"[{step.step_id}] Applying {workbook_path}", step.step_id)
        review_template.apply_review_template(workbook_path, actor=actor, expected_tenant_id=tenant_id)
        set_step_state(tenant_id, step.step_id, status="success", phase="applied",
                      finished_at=datetime.now(timezone.utc))
        log(tenant_id, run_id, f"[{step.step_id}] Applied successfully.", step.step_id)
        return True

    return True  # already applied


def run_clarification_step(tenant_id: str, run_id: str, step: ReviewStep, actor: str,
                           backend_dir: str) -> Optional[bool]:
    """Nothing open -> done, no pause. Otherwise write the
    clarification workbook and PAUSE -- in human AND LLM mode: these are the
    questions the LLM could not answer itself, so no automated reviewer may
    answer them either. When the workbook comes back (upload -> phase
    'reviewed'), apply the answers; if any are still blank, write a fresh
    workbook of just those and pause again rather than continue."""
    import os
    import glossary_clarification as gc
    import review_template
    state = get_step_state(tenant_id, step.step_id)
    phase = state.get("phase")
    workbook_path = state.get("workbook_path")

    if phase == "reviewed" and workbook_path:
        log(tenant_id, run_id, f"[{step.step_id}] Applying your answers from {os.path.basename(workbook_path)}", step.step_id)
        try:
            r = review_template.apply_clarification_template(workbook_path, tenant_id, actor=actor)
        except ValueError as exc:
            log(tenant_id, run_id, f"[{step.step_id}] Could not read the returned workbook: {exc}. "
                "Upload the clarification workbook with the answers filled in.", step.step_id, level="ERROR")
            set_step_state(tenant_id, step.step_id, status="awaiting_human", phase="awaiting_human",
                          last_error=str(exc))
            return None
        for line in r["results"]:
            log(tenant_id, run_id, f"[{step.step_id}]   {line}", step.step_id)
        for f in r["failed"]:
            log(tenant_id, run_id, f"[{step.step_id}]   NOT applied: {f}", step.step_id, level="WARN")
        log(tenant_id, run_id, f"[{step.step_id}] {r['applied']} answer(s) applied, {r['unanswered']} left blank, "
            f"{len(r['failed'])} invalid.", step.step_id)
        phase = None  # fall through: re-check what is still open

    remaining = gc.open_count(tenant_id)
    if remaining == 0:
        note = "answers applied" if phase is None and state.get("phase") == "reviewed" else "the linker had no questions"
        log(tenant_id, run_id, f"[{step.step_id}] No glossary clarification needed ({note}) -- continuing.", step.step_id)
        set_step_state(tenant_id, step.step_id, status="success", phase="applied", last_error=None,
                      finished_at=datetime.now(timezone.utc))
        return True

    out_dir = os.path.join(backend_dir, "review_workbooks")
    os.makedirs(out_dir, exist_ok=True)
    workbook_path = os.path.join(out_dir, step.workbook_name)
    review_template.generate_clarification_template(workbook_path, tenant_id)
    set_step_state(tenant_id, step.step_id, status="awaiting_human", phase="awaiting_human",
                  workbook_path=workbook_path, started_at=datetime.now(timezone.utc))
    log(tenant_id, run_id,
        f"[{step.step_id}] CLARIFICATION REQUIRED: {remaining} glossary binding(s) could not be decided "
        f"confidently from the available metadata, so the system is asking instead of guessing. Download "
        f"{step.workbook_name} from this page, answer each question (an option letter, 'none' or 'skip'), and "
        f"upload it back -- the run resumes from here and applies your answers. This pause happens in LLM mode too.",
        step.step_id, level="ACTION")
    return None


def run_consultant_questions_step(tenant_id: str, run_id: str, step: ReviewStep, actor: str,
                                  backend_dir: str) -> Optional[bool]:
    """same shape as run_clarification_step(): nothing open -> refine with any answers
    and continue; otherwise write the workbook and PAUSE (human AND LLM mode: these are questions only the
    business can answer). Answers can also be given on the Business Understanding page -- once nothing is
    open, the next run continues."""
    import os
    import consultant
    state = get_step_state(tenant_id, step.step_id)
    workbook_path = state.get("workbook_path")
    if state.get("phase") == "reviewed" and workbook_path:
        log(tenant_id, run_id, f"[{step.step_id}] Applying your answers from {os.path.basename(workbook_path)}", step.step_id)
        try:
            r = consultant.apply_question_workbook(workbook_path, tenant_id, actor)
        except (ValueError, OSError) as exc:
            log(tenant_id, run_id, f"[{step.step_id}] Could not read the returned workbook: {exc}", step.step_id, level="ERROR")
            set_step_state(tenant_id, step.step_id, status="awaiting_human", phase="awaiting_human", last_error=str(exc))
            return None
        for f in r["failed"]:
            log(tenant_id, run_id, f"[{step.step_id}]   NOT applied: {f}", step.step_id, level="WARN")
        log(tenant_id, run_id, f"[{step.step_id}] {r['applied']} answer(s) applied, {r['blank']} left blank, "
            f"{len(r['failed'])} invalid.", step.step_id)
        if r.get("query_history"):
            log(tenant_id, run_id, f"[{step.step_id}] " + consultant._query_history_line(r["query_history"]), step.step_id)

    remaining = consultant.open_count(tenant_id)
    if remaining == 0:
        failed = []
        for c in governance.list_active_source_connections(tenant_id):
            r = consultant.refine(tenant_id, c["connection_id"], actor=f"system:consultant (answers by {actor})")
            if r["status"] == "failed":
                failed.append(f"{c['connection_name']}: {r['error']}")
            elif r["status"] == "ok" and not r.get("reused"):
                log(tenant_id, run_id, f"[{step.step_id}] {c['connection_name']}: understanding updated with the "
                    f"business's answers.", step.step_id)
        if failed:
            msg = "The consultant could not take the answers into account -- " + "; ".join(failed)
            log(tenant_id, run_id, f"[{step.step_id}] {msg}", step.step_id, level="ERROR")
            set_step_state(tenant_id, step.step_id, status="failed", last_error=msg[:2000])
            return False
        log(tenant_id, run_id, f"[{step.step_id}] No open questions for the business -- continuing.", step.step_id)
        set_step_state(tenant_id, step.step_id, status="success", phase="applied", last_error=None,
                      finished_at=datetime.now(timezone.utc))
        return True

    out_dir = os.path.join(backend_dir, "review_workbooks")
    os.makedirs(out_dir, exist_ok=True)
    workbook_path = os.path.join(out_dir, step.workbook_name)
    consultant.generate_question_workbook(workbook_path, tenant_id)
    set_step_state(tenant_id, step.step_id, status="awaiting_human", phase="awaiting_human",
                  workbook_path=workbook_path, started_at=datetime.now(timezone.utc))
    log(tenant_id, run_id,
        f"[{step.step_id}] QUESTIONS FOR THE BUSINESS: the consultant has {remaining} question(s) the data "
        f"cannot answer. Answer them on the Business Understanding page, or download {step.workbook_name} from "
        f"this page, fill the 'answer' column (option letter, your own words, or \"don't know\") -- and, "
        f"optionally, paste the queries your team runs, each with why it is used, in its 'Query History' sheet -- and upload it. "
        f"Then start the run again. This pause happens in LLM mode too.", step.step_id, level="ACTION")
    return None


BACKEND_DIR_FOR_WORKBOOKS: List[Optional[str]] = [None]  # set by run_pipeline for the sign-off workbook
_ACTOR_FOR_RUN: List[Optional[str]] = [None]


def run_signoff_gate(tenant_id: str, run_id: str, step: ReviewStep) -> Optional[bool]:
    """continue only once the business has signed the vocabulary off (page, workbook or CLI);
    otherwise PAUSE -- in every mode: the run never signs anything off by itself."""
    import question_rules
    import signoff
    # like the other review steps -- a returned workbook is applied (and fully decided connections published),
    # and while waiting a fresh workbook is written for what is left
    workbook = os.path.join(BACKEND_DIR_FOR_WORKBOOKS[0] or os.getcwd(), "review_workbooks", signoff.WORKBOOK_NAME)
    g = signoff.gate_cycle(tenant_id, _ACTOR_FOR_RUN[0] or "pipeline", workbook)
    if g.get("applied"):
        r = g["applied"]
        log(tenant_id, run_id, f"[{step.step_id}] Workbook applied: {r['edited']} edited, {r['confirmed']} confirmed, "
            f"{r['rejected']} rejected, {len(r['failed'])} refused.", step.step_id)
    for pub in g.get("published") or []:
        log(tenant_id, run_id, f"[{step.step_id}] Published: {pub}", step.step_id)
    if g.get("warning"):
        log(tenant_id, run_id, f"[{step.step_id}] NOTE: {g['warning']}", step.step_id, level="WARN")
    if g["ready"]:
        set_step_state(tenant_id, step.step_id, status="success", phase="applied",
                       finished_at=datetime.now(timezone.utc), last_error=None)
        log(tenant_id, run_id, f"[{step.step_id}] The business vocabulary is signed off -- continuing.", step.step_id)
        return True
    set_step_state(tenant_id, step.step_id, status="awaiting_human", phase="awaiting_human",
                   started_at=datetime.now(timezone.utc))
    log(tenant_id, run_id, f"[{step.step_id}] SIGN-OFF NEEDED: review 'Your Business Vocabulary' and publish each "
        f"connection -- the run continues once everything is signed off.", step.step_id, level="ACTION")
    for line in g["lines"]:
        log(tenant_id, run_id, f"[{step.step_id}]   {line}", step.step_id, level="ACTION")
    if g.get("workbook"):
        set_step_state(tenant_id, step.step_id, workbook_path=g["workbook"])
        log(tenant_id, run_id, f"[{step.step_id}]   Or fill in the workbook '{signoff.WORKBOOK_NAME}' (review_workbooks "
            f"folder, or Download workbook on the Run Implementation page) and run again -- returning it is your "
            f"sign-off.", step.step_id, level="ACTION")
    log(tenant_id, run_id, f"[{step.step_id}] {question_rules.progress_line(tenant_id)}", step.step_id, level="ACTION")
    return None


def mark_reviewed(tenant_id: str, step_id: str, uploaded_workbook_path: str) -> None:
    """Called by the UI's upload handler once a human has edited and
    uploaded the workbook back -- moves the step from awaiting_human to
    reviewed (its own apply still happens on the NEXT run_pipeline call,
    matching the .ps1 version's re-run-to-continue shape)."""
    set_step_state(tenant_id, step_id, status="in_progress", phase="reviewed", workbook_path=uploaded_workbook_path)


WHY_PREFIX = "Why this run: "


def run_reason(tenant_id: str, stop_after: Optional[str] = None, reason: Optional[str] = None,
               reset_step: Optional[str] = None, reset_all: bool = False) -> str:
    """one line, logged at the start of
    every run by BOTH runners -- the person's own reason if given, and what the state says the run is for: starting
    fresh, continuing after people answered or signed off, retrying a failed step, re-running a reset step -- and where
    it was asked to stop."""
    names = {s.step_id: s.step_id.replace("_", " ") for s in STEPS}
    state = {r["step_id"]: r for r in get_all_state(tenant_id)}
    first = next((s.step_id for s in STEPS if (state.get(s.step_id) or {}).get("status") != "success"), None)
    st = (state.get(first) or {}).get("status") if first else None
    parts = []
    if reason and reason.strip():
        parts.append(f"\"{reason.strip()[:300]}\"")
    if reset_all:
        parts.append("a full restart -- every step was reset")
    elif reset_step:
        parts.append(f"re-running '{names.get(reset_step, reset_step)}' from scratch (it was reset)")
    if first is None:
        parts.append("every step is already done -- nothing left to run")
    elif all((state.get(s.step_id) or {}).get("status") in (None, "pending") for s in STEPS):
        parts.append("a first run -- starting from the beginning")
    elif st == "awaiting_human":
        parts.append(f"continuing at '{names[first]}', which was waiting for people")
    elif st == "failed":
        parts.append(f"retrying '{names[first]}', which failed last time")
    else:
        parts.append(f"continuing from '{names[first]}'")
    if stop_after:
        parts.append(f"asked to stop after '{names.get(stop_after, stop_after)}'")
    return WHY_PREFIX + "; ".join(parts) + "."


def run_pipeline(tenant_id: str, actor: str, mode: str, backend_dir: str,
                 on_line: Optional[Callable[[str], None]] = None, stop_after: Optional[str] = None,
                 reason: Optional[str] = None) -> RunnerResult:
    """Runs every step from the first non-success one onward, in order,
    stopping on the first failure or human-review pause. Safe to call
    again after either -- picks up exactly where it left off, same as
    `-Retry`/a plain re-run of the .ps1 version.

    `stop_after` (a step id) ends the run cleanly once that
    step is done -- whether it ran now or was already done -- so the
    implementation can be run STAGE BY STAGE and each stage checked before the
    next. A later call without it (or with a later step) continues from there."""
    if stop_after and stop_after not in _STEP_INDEX:
        return RunnerResult(False, reason=f"unknown step '{stop_after}' for stop_after -- valid: "
                                          f"{', '.join(s.step_id for s in STEPS)}")
    run_id = uuid.uuid4().hex[:12]
    problem = schema_problem()
    if problem:
        try:
            log(tenant_id, run_id, problem, level="ERROR")
        except Exception:  # noqa: BLE001 -- the log table may itself be the missing piece; the reason still returns
            pass
        return RunnerResult(False, reason=problem)
    if not try_acquire_lock(tenant_id, run_id):
        return RunnerResult(False, reason="A run is already in progress for this tenant.")
    try:  # journal whatever happened before (idempotent; never blocks the run)
        import engagement
        engagement.backfill(tenant_id)
    except Exception:  # noqa: BLE001
        import logging
        logging.getLogger("byod.engagement").warning("engagement journal backfill failed", exc_info=True)
    try:
        log(tenant_id, run_id, f"Starting implementation run (mode={mode}, actor={actor}).")
        log(tenant_id, run_id, run_reason(tenant_id, stop_after=stop_after, reason=reason))
        BACKEND_DIR_FOR_WORKBOOKS[0], _ACTOR_FOR_RUN[0] = backend_dir, actor
        stop_hb = threading.Event()

        def _hb():
            while not stop_hb.wait(30):
                heartbeat_lock(tenant_id, run_id)
        threading.Thread(target=_hb, daemon=True).start()

        def _stop_here(step_id: str) -> bool:
            if stop_after and step_id == stop_after:
                log(tenant_id, run_id, f"Stopped after '{step_id}', as requested -- check this stage, then start the "
                    f"run again to continue from the next step.", step_id, level="ACTION")
                return True
            return False

        try:
            if stop_after:
                log(tenant_id, run_id, f"This run will stop after step '{stop_after}'.")
            for step in STEPS:
                state = get_step_state(tenant_id, step.step_id)
                if state.get("status") == "success":
                    log(tenant_id, run_id, f"Step '{step.step_id}' already completed -- skipping.", step.step_id)
                    if _stop_here(step.step_id):
                        return RunnerResult(True, stopped_at=step.step_id, reason="stopped as requested")
                    continue
                if state.get("status") == "success_empty":
                    # still skipped (never auto-retried -- a genuinely empty
                    # result CAN be legitimate, own reasoning), but repeats the warning on
                    # EVERY resume, not just the run that first produced it, so it can't scroll out
                    # of sight the way a single warning buried mid-log already did for real.
                    log(tenant_id, run_id,
                        f"*** Step '{step.step_id}' is marked done, but its post-check found NOTHING "
                        f"produced last time. Skipping anyway (never auto-retried) -- if this is wrong, "
                        f"reset it: the Re-run button, or run_implementation.ps1 -ResetStep {step.step_id}. ***",
                        step.step_id, level="WARN")
                    if _stop_here(step.step_id):
                        return RunnerResult(True, stopped_at=step.step_id, reason="stopped as requested")
                    continue
                if isinstance(step, ReviewStep):
                    result = run_review_step(tenant_id, run_id, step, actor, mode, backend_dir)
                    if result is None:
                        return RunnerResult(False, stopped_at=step.step_id, reason="awaiting human review")
                    if not result:
                        return RunnerResult(False, stopped_at=step.step_id, reason="review step failed")
                else:
                    if not run_script_step(tenant_id, run_id, step, backend_dir):
                        return RunnerResult(False, stopped_at=step.step_id, reason="script step failed")
                if _stop_here(step.step_id):
                    return RunnerResult(True, stopped_at=step.step_id, reason="stopped as requested")
            log(tenant_id, run_id, "Implementation flow complete.", level="ACTION")
            return RunnerResult(True)
        finally:
            stop_hb.set()
    finally:
        release_lock(tenant_id, run_id)


def start_pipeline_background(tenant_id: str, actor: str, mode: str, backend_dir: str,
                              stop_after: Optional[str] = None, reason: Optional[str] = None) -> str:
    """Kicks off run_pipeline in a background thread; returns immediately.
    The caller (Flask route) polls state/log via the tail_log/get_all_state
    functions above -- no direct handle to the thread is needed."""
    t = threading.Thread(target=run_pipeline, args=(tenant_id, actor, mode, backend_dir),
                         kwargs={"stop_after": stop_after or None, "reason": reason or None}, daemon=True)
    t.start()
    return "started"
