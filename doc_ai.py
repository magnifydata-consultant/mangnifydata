"""(queue Q7;): the one
AI-written part of a document -- a short paragraph saying what the data is about, for the start of a CONNECTION
document's executive summary, written from the consultant's understanding of that connection.

The rules
- only when the workspace's AI mode allows a model call (`governance.llm_call_allowed`) AND the consultant has an
  understanding of the connection; otherwise nothing is called and the document is the deterministic one;
- only when a NEW version is stored (`doc_generate._store`) -- the paragraph is stored in that version's body, so
  re-opening or exporting shows the same words; it is NOT part of the evidence fingerprint, so it never makes a new
  version by itself;
- checked by code before use: no digit at all (every number in a document comes from facts), every table or column
  name it uses exists in the connection, plain text of a sensible length -- any failure: no paragraph;
- shown marked as AI-written (NOTE) in every format.
"""
from __future__ import annotations

import json
import logging
import re
from typing import Any, Callable, Dict, List, Optional

import database
import doc_model as dm

logger = logging.getLogger("byod.doc_ai")

NOTE = dm.AI_NOTE
MIN_CHARS, MAX_CHARS = 120, 900

SYSTEM = ("You write ONE short paragraph that opens a data document read by business people. Plain English, two to "
          "four sentences, no numbers or digits, no markdown, no lists, no headings. Say what the data is about: the "
          "business, the main things it records and how they relate. You may name tables, exactly as listed under "
          "TABLES. Use only what the understanding says; add nothing.")


def _names(tenant_id: str, connection_id: str) -> set:
    rows = database.fetch_all(
        "SELECT lower(t.table_name) AS t, lower(c.column_name) AS c FROM table_metadata t LEFT JOIN column_metadata c "
        "ON c.table_id = t.table_id WHERE t.tenant_id = :t AND t.connection_id = :c", {"t": tenant_id, "c": connection_id})
    return {r["t"] for r in rows} | {r["c"] for r in rows if r["c"]}


def check(text: str, names: set) -> Optional[str]:
    """None when the paragraph may be used; otherwise why not."""
    if re.search(r"\d", text):
        return "it contains a number"
    if not MIN_CHARS <= len(text) <= MAX_CHARS:
        return f"its length ({len(text)} characters) is outside {MIN_CHARS}-{MAX_CHARS}"
    if re.search(r"(^|\n)\s*([#*\-]|\d+\.)\s", text) or "**" in text or "`" in text:
        return "it is not plain text"
    unknown = sorted({w for w in re.findall(r"\b[a-z][a-z0-9]*(?:_[a-z0-9]+)+\b", text.lower()) if w not in names})
    if unknown:
        return f"it uses a name that is not in this connection: {', '.join(unknown[:5])}"
    return None


def add_paragraph(tenant_id: str, connection_id: Optional[str], doc: dm.Document,
                  call: Optional[Callable[..., Dict[str, Any]]] = None) -> Dict[str, Any]:
    """Write, check and place the paragraph in `doc` (first block of its Executive summary). Returns
    {"written": bool, "reason": str}."""
    out = {"written": False, "reason": ""}
    if not connection_id or getattr(doc, "style", "v1") != "v2":
        out["reason"] = "not a connection document in the new style"
        return out
    summary = next((s for s in doc.sections if s.title == "Executive summary"), None)
    if summary is None:
        out["reason"] = "no executive summary"
        return out
    import governance
    if not governance.llm_call_allowed(tenant_id, requires_samples=False):
        out["reason"] = "the workspace's AI mode does not allow a model call"
        return out
    import consultant
    row = consultant.latest(tenant_id, connection_id, "ok")
    if not row:
        out["reason"] = "the consultant has no understanding of this connection"
        return out
    bm = row["business_model"] if isinstance(row["business_model"], dict) else json.loads(row["business_model"])
    names = _names(tenant_id, connection_id)
    tables = sorted({n for n in names if n in {r["t"] for r in database.fetch_all(
        "SELECT lower(table_name) AS t FROM table_metadata WHERE tenant_id = :t AND connection_id = :c",
        {"t": tenant_id, "c": connection_id})}})
    user = json.dumps({
        "domain": bm.get("domain"), "summary": str(bm.get("summary") or "")[:1500],
        "entities": [{"name": e.get("name"), "description": str(e.get("description") or "")[:200],
                      "tables": e.get("tables")} for e in (bm.get("entities") or [])][:25],
        "relationships": [{"from": r.get("from_entity"), "to": r.get("to_entity"), "meaning": r.get("meaning")}
                          for r in (bm.get("relationships") or [])][:25],
        "TABLES": tables}, ensure_ascii=False)
    try:
        call = call or consultant._caller(tenant_id, consultant.settings())
        res = call(SYSTEM, user, max_tokens=400, temperature=0.2, log_context="document_paragraph")
    except Exception as exc:  # noqa: BLE001 -- no paragraph; the document stands without it
        logger.info("doc_ai: no paragraph for %s %s -- the model call failed: %s", tenant_id, doc.document_id, exc)
        out["reason"] = "the model call failed"
        return out
    text = re.sub(r"\s+", " ", str(res.get("text") or "")).strip().strip('"')
    why = check(text, names)
    if why:
        logger.info("doc_ai: paragraph for %s %s not used -- %s", tenant_id, doc.document_id, why)
        out["reason"] = why
        return out
    summary.blocks.insert(0, dm.Block(type="ai_paragraph", items=[{"text": text, "model": res.get("model"),
                                                                     "written_for_version": doc.version}]))
    out.update(written=True)
    return out
