"""
home_summary.py: what the Home page shows -- four coverage counts, ONE work queue ("Needs
attention") drawn from every area, metadata gaps and the latest runs.

Read-only and metadata-only: every number comes from the metadata database; no source or landing database is opened
(the Home page must stay fast and must work when a source is down). Each part is read on its own: a part that cannot
be read is reported as "could not be checked" by name and never stops the rest (like the menu's badge).
"""
from __future__ import annotations

import logging
from typing import Any, Callable, Dict, List, Optional

import database
import editions

log = logging.getLogger(__name__)


def _one(sql: str, tid: str) -> int:
    return int(database.fetch_one(sql, {"t": tid})["n"])


def _safe(name: str, fn: Callable[[], Any], broken: List[str]) -> Any:
    """Run one read; on any failure log the detail (never shown) and remember the part's NAME for the page."""
    try:
        return fn()
    except Exception:  # noqa: BLE001 -- one part never breaks Home
        log.info("home_summary: %s could not be read", name, exc_info=True)
        broken.append(name)
        return None


def _count_unanswered(tid: str) -> int:
    import unanswered
    return unanswered.count_open(tid)


def _count_consultant(tid: str) -> int:
    return _one("SELECT count(*) AS n FROM consultant_question WHERE tenant_id = :t AND status = 'open'", tid)


# The work queue: (key, area, plain sentence for N items, where it is resolved, the next step, status word, tone).
# The order is the order on the page: what blocks trusted answers first.
QUEUE_SOURCES: List[Dict[str, Any]] = [
    {"key": "quality", "area": "Data quality", "link": "/data-quality", "next": "Review the issues",
     "status": "Open", "tone": "bad",
     "text": lambda n: f"{n} open data-quality issue{'s' if n != 1 else ''}",
     "count": lambda t: _one("SELECT count(*) AS n FROM dq_issue WHERE tenant_id = :t AND status = 'open'", t)},
    {"key": "consultant", "area": "Business understanding", "link": "/consultant", "next": "Answer the questions",
     "status": "Needs you", "tone": "warn",
     "text": lambda n: f"{n} question{'s' if n != 1 else ''} from the Magnify Data Consultant",
     "count": _count_consultant},
    {"key": "signoff", "area": "Sign-off", "link": "/vocabulary", "next": "Confirm or edit",
     "status": "Suggested", "tone": "sugg",
     "text": lambda n: f"{n} suggested business term{'s' if n != 1 else ''} waiting for your sign-off",
     "count": lambda t: _one("SELECT count(*) AS n FROM vocabulary_draft WHERE tenant_id = :t AND decision IS NULL", t)},
    # relationships work by default -- the ones nobody has checked are named here
    {"key": "relationships", "area": "Relationships", "link": "/relationships", "next": "Check or reject",
     "status": "In use, not checked", "tone": "warn",
     "text": lambda n: f"{n} relationship{'s' if n != 1 else ''} in use that nobody has checked yet",
     "count": lambda t: _one("SELECT count(*) AS n FROM table_relationship_metadata WHERE tenant_id = :t "
                             "AND active_flag = TRUE AND is_reviewed IS NOT TRUE", t)},
    {"key": "schema", "area": "Schema changes", "link": "/schema-changes", "next": "See what changed",
     "status": "Last 7 days", "tone": "info",
     "text": lambda n: f"{n} change{'s' if n != 1 else ''} found in your sources in the last 7 days",
     "count": lambda t: _one("SELECT count(*) AS n FROM schema_audit_log WHERE tenant_id = :t "
                             "AND detected_on >= now() - interval '7 days'", t)},
    {"key": "unanswered", "area": "Unanswered questions", "link": "/unanswered", "next": "See why they were declined",
     "status": "Declined", "tone": "info",
     "text": lambda n: f"{n} question{'s' if n != 1 else ''} people asked that could not be answered",
     "count": _count_unanswered},
    {"key": "files", "area": "Files", "link": "/connections", "next": "Open the file connection",
     "status": "Held back", "tone": "warn",
     "text": lambda n: f"{n} file{'s' if n != 1 else ''} held back or quarantined",
     "count": lambda t: _one("SELECT count(*) AS n FROM file_ledger WHERE tenant_id = :t "
                             "AND status IN ('held', 'quarantined')", t)},
]

# data layers and record merging are full-version -- their queue items exist only where they do
# (each in its old place: "held" after "unanswered", "entities" last)
pass  # (full-version code removed in the open edition)
pass  # (full-version code removed in the open edition)

RUN_WORDS = {"successful": ("Finished", "ok"), "failed": ("Failed", "bad"), "running": ("Running", "info")}


def summary(tenant_id: str) -> Dict[str, Any]:
    broken: List[str] = []
    t = tenant_id

    counts = {
        "connections_total": _safe("Connections", lambda: _one(
            "SELECT count(*) AS n FROM connection_metadata WHERE tenant_id = :t", t), broken),
        "connections_active": _safe("Active connections", lambda: _one(
            "SELECT count(*) AS n FROM connection_metadata WHERE tenant_id = :t AND active_flag", t), broken),
        "tables": _safe("Tables", lambda: _one(
            "SELECT count(*) AS n FROM table_metadata WHERE tenant_id = :t", t), broken),
        "tables_described": _safe("Confirmed descriptions", lambda: _one(
            "SELECT count(*) AS n FROM semantic_table_metadata s JOIN table_metadata m ON m.table_id = s.table_id "
            "WHERE m.tenant_id = :t AND s.is_reviewed AND COALESCE(s.business_description, '') <> ''", t), broken),
        "tables_profiled": _safe("Profiled tables", lambda: _one(
            "SELECT count(DISTINCT table_id) AS n FROM profiling_results WHERE tenant_id = :t", t), broken),
    }

    queue = []
    for src in QUEUE_SOURCES:
        n = _safe(src["area"], (lambda s=src: s["count"](t)), broken)
        if n:
            queue.append({k: src[k] for k in ("key", "area", "link", "next", "status", "tone")} | {
                "count": n, "text": src["text"](n)})

    total = counts["tables"]
    gaps = []
    for label, done, link in (("Tables without a confirmed description", counts["tables_described"], "/catalog"),
                              ("Tables never profiled", counts["tables_profiled"], "/profiling")):
        if total is not None and done is not None:
            gaps.append({"label": label, "missing": max(total - done, 0), "total": total, "link": link,
                         "pct_done": round(100 * done / total) if total else 0})

    # (C2): landing runs are open -- Home lists them in both editions
    runs = _safe("Recent runs", lambda: database.fetch_all(
        "SELECT r.run_id, r.status, r.dateandtime, r.ingest_mode, c.connection_name FROM run_metadata r "
        "LEFT JOIN connection_metadata c ON c.connection_id = r.connection_id "
        "WHERE r.tenant_id = :t ORDER BY r.dateandtime DESC LIMIT 5", {"t": t}), broken) or []
    recent = []
    for r in runs:
        word, tone = RUN_WORDS.get((r.get("status") or "").lower(), ((r.get("status") or "Unknown").capitalize(), ""))
        recent.append({"run_id": r["run_id"], "connection": r.get("connection_name") or "a connection",
                       "mode": r.get("ingest_mode"), "when": r.get("dateandtime"), "status": word, "tone": tone})

    return {"counts": counts, "queue": queue, "gaps": gaps, "recent_runs": recent, "unavailable": broken}
