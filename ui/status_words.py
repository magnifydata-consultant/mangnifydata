"""
status_words.py: ONE status vocabulary for every page, and one way to show a page's outcome.

`status_html(raw)` turns a stored status ('successful', 'held', 'awaiting_human' ...) into the SAME plain word and tone
on every page: text plus a small dot, never colour alone. `notice_html(text, kind)` is the one banner for a page's
outcome (ok / error / info / warn). Both escape their text.
"""
from __future__ import annotations

from markupsafe import Markup, escape

# raw (lower case) -> (word on the page, tone). Tones: ok, warn, bad, info, sugg (suggested), conf (confirmed), "" (neutral)
WORDS = {
    "successful": ("Finished", "ok"), "success": ("Finished", "ok"), "succeeded": ("Finished", "ok"), "finished": ("Finished", "ok"),
    "completed": ("Finished", "ok"), "done": ("Done", "ok"),
    "success_empty": ("Finished, nothing found", "warn"), "partial": ("Partly done", "warn"),
    "failed": ("Failed", "bad"), "error": ("Failed", "bad"),
    "running": ("Running", "info"), "in_progress": ("Running", "info"), "pending": ("Waiting to start", "info"),
    "queued": ("Waiting to start", "info"), "paused": ("Paused", "warn"), "awaiting_human": ("Waiting for you", "warn"),
    "skipped": ("Skipped", ""), "cancelled": ("Cancelled", ""),
    "active": ("Active", "ok"), "inactive": ("Inactive", ""),
    "landed": ("Landed", "ok"), "held": ("Held", "warn"), "quarantined": ("Quarantined", "bad"),
    "duplicate": ("Duplicate", ""), "undone": ("Undone", ""), "returned": ("Returned", ""),
    "open": ("Open", "warn"), "reopened": ("Reopened", "warn"), "acknowledged": ("Acknowledged", "info"),
    "resolved": ("Resolved", "ok"), "handled": ("Handled", "ok"), "dismissed": ("Dismissed", ""),
    "draft": ("Draft", ""), "proposed": ("Proposed", "sugg"), "suggested": ("Suggested", "sugg"),
    "attention": ("Needs attention", "warn"), "approved": ("Approved", "ok"), "confirmed": ("Confirmed", "conf"),
    "rejected": ("Rejected", "bad"), "same": ("Same record", "ok"), "different": ("Different records", ""),
    "superseded": ("Superseded", ""), "requested": ("Requested", "info"), "erased": ("Erased", "ok"),
    # (from): an open-source model's standing on this machine
    "recommended": ("Recommended", "ok"), "measured": ("Measured", "info"), "not yet measured": ("Not yet measured", ""),
    "won't fit": ("Won't fit", "bad"),
}


def word(raw) -> tuple:
    key = str(raw or "").strip().lower()
    if not key:
        return ("Unknown", "")
    return WORDS.get(key, (key.replace("_", " ").capitalize(), ""))


def status_html(raw) -> Markup:
    label, tone = word(raw)
    return Markup('<span class="st {}">{}</span>').format(tone, label)


NOTICE_KINDS = {"ok", "error", "info", "warn"}


def notice_html(text, kind: str = "ok", prefix: str = "") -> Markup:
    """The one banner for a page's outcome. Empty text -> nothing. An error is announced to screen readers."""
    if not text:
        return Markup("")
    kind = kind if kind in NOTICE_KINDS else "info"
    role = ' role="alert"' if kind == "error" else ' role="status"'
    return Markup('<div class="notice notice-{}"{}>{}{}</div>').format(kind, Markup(role), prefix, text)
