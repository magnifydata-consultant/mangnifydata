"""(Scan 1.0 build 2, phase 4i-a): the Scan report -- one HTML page for a workspace.

Plain words: after a scan, one page says what MagnifyData found -- how much data, how much of it is personal, how much
the AI may see, what is undocumented, what the quality checks found, and how ready the data is for AI -- then lists
every document of both catalogs: each document this version builds is linked; every other one is
listed with "Not available in this version" and one sentence saying what it would be built from here.

Rules: every number comes from the SAME evidence functions the documents use (doc_evidence; the readiness assessment
SAR-17 stored) -- the report and the documents can never disagree (point 5); a number that cannot be read is
left out, never guessed; every name from a database is escaped; no model is called.

    python scan_report.py --tenant-id tenant_demo --out exports/scan [--by mustafa] [--formats html,pdf,docx,md]
                          [--no-generate]
Exit: 0 written; 1 written, but some documents did not pass their checks (named); 2 nothing to report (no source
connection with tables).
"""
from __future__ import annotations

import argparse
import html
import json
import os
import sys
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional

import database
import doc_evidence
import doc_generate

HERE = os.path.dirname(os.path.abspath(__file__))
NOT_AVAILABLE = doc_generate.ENTERPRISE_NOTE          # "Not available in this version."


def catalog() -> Dict[str, Any]:
    with open(os.path.join(HERE, "doc_templates", "catalog.json"), encoding="utf-8") as f:
        return json.load(f)


def _connections(tenant_id: str) -> List[Dict[str, Any]]:
    return [c for c in doc_generate.source_connections(tenant_id) if c["tables"]]


def build_documents(tenant_id: str, by: Optional[str] = None) -> List[Dict[str, Any]]:
    """Generate every offered document per source connection and the workspace documents (unchanged evidence keeps
    the stored version). Returns the problems: [{connection_id, document_id, problems | error}]."""
    bad = []
    for c in _connections(tenant_id):
        for d in doc_generate.OFFERED:
            bad += _gen(tenant_id, c["connection_id"], d, by)
    for d in doc_generate.workspace_order(list(doc_generate.WORKSPACE)):   # SAR-08 last
        bad += _gen(tenant_id, None, d, by)
    return bad


def _gen(tenant_id, connection_id, document_id, by):
    try:
        r = doc_generate.generate(tenant_id, connection_id, document_id, by)
    except ValueError as exc:
        return [{"connection_id": connection_id, "document_id": document_id, "error": str(exc)}]
    return [{"connection_id": connection_id, "document_id": document_id, "problems": r["problems"]}] \
        if r["problems"] else []


def _v(facts, name):
    f = facts.get(name)
    return f.value if f is not None and isinstance(f.value, (int, float)) else None


def findings(tenant_id: str) -> Dict[str, Any]:
    """The headline numbers, summed over the source connections -- each from the documents' own evidence."""
    now = datetime.now(timezone.utc).isoformat()
    keys = {"tables": 0, "columns": 0, "tables_without_description": 0, "columns_without_comment": 0,
            "tables_without_owner": 0, "declared_relationships": 0, "value_proposals": 0, "personal_columns": 0,
            "personal_tables": 0, "personal_open": 0, "ai_columns": 0, "ai_sensitive_columns": 0, "issues": 0,
            "failing_rules": 0}
    out: Dict[str, Any] = dict(keys)
    missing = set()
    conns = _connections(tenant_id)
    for c in conns:
        cid = c["connection_id"]
        base, _ = doc_evidence.collect(tenant_id, cid)
        for k in ("tables", "columns", "tables_without_description", "columns_without_comment", "tables_without_owner",
                  "declared_relationships", "value_proposals"):
            v = _v(base, k)
            out[k] += v or 0
            missing |= {k} if v is None else set()
        pf, pt = doc_evidence.collect_personal_data(tenant_id, cid, now)
        out["personal_columns"] += len(pt.get("personal_data_columns") or [])
        out["personal_tables"] += _v(pf, "pii_tables") or 0
        out["personal_open"] += _v(pf, "pii_columns_open") or 0
        af, _ = doc_evidence.collect_ai_exposure(tenant_id, cid, now)
        out["ai_columns"] += _v(af, "ai_columns") or 0
        out["ai_sensitive_columns"] += _v(af, "ai_sensitive_columns") or 0
        lf, _ = doc_evidence.collect_issue_log(tenant_id, cid, now)
        out["issues"] += _v(lf, "log_issues") or 0
        out["failing_rules"] += _v(lf, "log_failing_rules") or 0
    out["connections"] = len(conns)
    out["not_read"] = sorted(missing)
    t = database.fetch_one("SELECT tenant_name, llm_mode FROM tenant_metadata WHERE tenant_id = :t", {"t": tenant_id})
    out["workspace"] = (t or {}).get("tenant_name") or tenant_id
    out["ai_mode"] = (t or {}).get("llm_mode") or "DISABLED"
    return out


def readiness(tenant_id: str) -> List[Dict[str, Any]]:
    """The latest stored SAR-17 assessment: one row per dimension (name, status) -- empty when none is stored."""
    row = database.fetch_one("SELECT results, generated_at FROM readiness_assessment WHERE tenant_id = :t "
                             "ORDER BY generated_at DESC, assessment_id DESC LIMIT 1", {"t": tenant_id})
    if not row:
        return []
    res = row["results"] if isinstance(row["results"], dict) else json.loads(row["results"])
    return [{"name": d.get("name") or d.get("dimension"), "status": d.get("status")} for d in res.get("dimensions", [])]


# --------------------------------------------------------------------------------------------------------- rendering
_AI_WORDS = {"DISABLED": "switched off", "METADATA_ONLY": "on -- names and statistics only",
             "METADATA_AND_SAMPLES": "on -- names, statistics and sample values"}


def _e(x: Any) -> str:
    return html.escape(str(x), quote=True)


def _n(x: int, one: str, many: str) -> str:
    return f"{x:,} {one if x == 1 else many}"


def _teaser(doc: Dict[str, Any], f: Dict[str, Any]) -> str:
    """One sentence about THIS workspace for a document not built in this version -- from the findings only."""
    group = doc.get("group") or ""
    if doc["id"].startswith("SAR-"):
        return f"Would be built from this scan's {_n(f['tables'], 'table', 'tables')} and the answers to its open questions."
    if group.startswith(("G2", "G6")) and f["personal_columns"]:
        return f"Would start from the {_n(f['personal_columns'], 'personal-data column', 'personal-data columns')} this scan found."
    if group.startswith("G1") or doc["kind"] == "open_template":
        return f"Would cover the {_n(f['tables'], 'table', 'tables')} and {_n(f['columns'], 'column', 'columns')} this scan read."
    return "Needs activity, approvals or history recorded over time in MagnifyData."


def _finding_lines(f: Dict[str, Any]) -> List[str]:
    lines = [
        f"{_n(f['connections'], 'source', 'sources')}: {_n(f['tables'], 'table', 'tables')} and "
        f"{_n(f['columns'], 'column', 'columns')} read.",
        f"Personal data: {_n(f['personal_columns'], 'column', 'columns')} in {_n(f['personal_tables'], 'table', 'tables')}"
        + (f"; {_n(f['personal_open'], 'column is', 'columns are')} visible unmasked to every role." if f["personal_open"]
           else "; none is visible unmasked to every role."),
        f"AI: {_AI_WORDS.get(f['ai_mode'], f['ai_mode'])}. {_n(f['ai_columns'], 'column is', 'columns are')} approved for "
        f"AI use" + (f", {_n(f['ai_sensitive_columns'], 'of them', 'of them')} sensitive." if f["ai_sensitive_columns"]
                     else ", none of them sensitive."),
        f"Documentation: {_n(f['tables_without_description'], 'table has', 'tables have')} no description and "
        f"{_n(f['tables_without_owner'], 'table has', 'tables have')} no owner; "
        f"{_n(f['columns_without_comment'], 'column has', 'columns have')} no comment in the source.",
        f"Relationships: {_n(f['declared_relationships'], 'declared in the source', 'declared in the source')}; "
        f"{_n(f['value_proposals'], 'more found by matching values', 'more found by matching values')}, for a person to confirm.",
        (f"Quality: {_n(f['issues'], 'open issue', 'open issues')} from "
         f"{_n(f['failing_rules'], 'failing rule', 'failing rules')}." if f["issues"] or f["failing_rules"]
         else "Quality: no open issue from the rules that ran."),
    ]
    if f["not_read"]:
        lines.append("Not read in this scan: " + ", ".join(f["not_read"]) + ".")
    return lines


_CSS = (":root{--bg:#fff;--fg:#1d2a30;--mute:#5d6b72;--line:#dce1e4;--soft:#f3f6f7;--accent:#167c78}"
        "@media (prefers-color-scheme:dark){:root{--bg:#12191d;--fg:#e6ecef;--mute:#9aa8af;--line:#2c3a40;"
        "--soft:#1a242a;--accent:#4fb3ad}}*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);"
        "font:15px/1.55 system-ui,-apple-system,'Segoe UI',Roboto,sans-serif}main{max-width:980px;margin:0 auto;"
        "padding:28px 18px 60px}h1{font-size:26px;margin:0 0 4px}h2{font-size:19px;margin:30px 0 10px}"
        ".sub{color:var(--mute)}ul.find{padding-left:18px}ul.find li{margin:4px 0}.scroll{overflow-x:auto}"
        "table{border-collapse:collapse;width:100%;font-size:14px}th,td{border-bottom:1px solid var(--line);"
        "padding:6px 8px;text-align:left;vertical-align:top}th{background:var(--soft)}a{color:var(--accent)}"
        ".na{color:var(--mute)}.tag{font-size:12px;color:var(--mute);white-space:nowrap}code{font-size:13px}")


def render(tenant_id: str, link: Callable[[Optional[str], str], Optional[str]]) -> str:
    """The report page. `link(connection_id or None for the workspace, document_id)` gives each built document's
    address (a file in the report folder, or the app's document page)."""
    f = findings(tenant_id)
    cat = catalog()
    conns = _connections(tenant_id)
    built_ids = set(doc_generate.OFFERED) | set(doc_generate.WORKSPACE)

    def where(doc_id: str) -> List[str]:
        out = []
        if doc_id in doc_generate.WORKSPACE:
            v = doc_generate.load(tenant_id, None, doc_id)
            href = link(None, doc_id) if v else None
            if href:
                out.append(f'<a href="{_e(href)}">{_e(doc_id)} {_e(v.title)}</a> <span class="tag">version '
                           f'{_e(v.version)} &middot; {_e(v.readiness)}</span>')
            return out
        for c in conns:
            v = doc_generate.load(tenant_id, c["connection_id"], doc_id)
            href = link(c["connection_id"], doc_id) if v else None
            if href:
                out.append(f'<a href="{_e(href)}">{_e(doc_id)}</a> {_e(c["connection_name"])} '
                           f'<span class="tag">version {_e(v.version)} &middot; {_e(v.readiness)}</span>')
        return out

    def catalog_table(rows: List[Dict[str, Any]]) -> str:
        body = []
        for d in rows:
            links = where(d["id"]) if d["id"] in built_ids else []
            if links:
                cell = "<br>".join(links)
            else:
                cell = f'<span class="na">&#128274; {_e(NOT_AVAILABLE)} {_e(_teaser(d, f))}</span>'
            body.append(f"<tr><td>{_e(d['id'])}</td><td>{_e(d['title'])}</td><td>{cell}</td></tr>")
        return ('<div class="scroll"><table><thead><tr><th scope="col">Code</th><th scope="col">Document</th>'
                '<th scope="col">In this report</th></tr></thead><tbody>' + "".join(body) + "</tbody></table></div>")

    ready = readiness(tenant_id)
    ready_html = ('<div class="scroll"><table><thead><tr><th scope="col">Dimension</th><th scope="col">Result</th></tr>'
                  '</thead><tbody>' + "".join(f"<tr><td>{_e(r['name'])}</td><td>{_e(r['status'])}</td></tr>"
                                               for r in ready) + "</tbody></table></div>") if ready else \
        '<p class="na">No readiness assessment is stored yet -- it is made with the documents.</p>'
    built_sol = sum(1 for d in cat["solutioning"] if d["id"] in built_ids)
    built_gov = sum(1 for d in cat["governance"] if d["id"] in built_ids)
    when = datetime.now(timezone.utc).strftime("%-d %B %Y, %H:%M UTC")
    return (
        "<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\"><meta name=\"viewport\" content=\"width=device-width, "
        f"initial-scale=1\"><title>MagnifyData Scan report -- {_e(f['workspace'])}</title><style>{_CSS}</style></head>"
        f"<body><main><h1>MagnifyData Scan report</h1><div class=\"sub\">{_e(f['workspace'])} &middot; {_e(when)}</div>"
        "<h2>What this scan found</h2><ul class=\"find\">" + "".join(f"<li>{_e(x)}</li>" for x in _finding_lines(f)) +
        "</ul><h2>AI readiness</h2>" + ready_html +
        f"<p class=\"sub\">Every number on this page comes from the same evidence as the documents below; open a document "
        f"for the detail behind it, and the questions it raises.</p>"
        f"<h2>Your solution package</h2><p class=\"sub\">{built_sol} of {len(cat['solutioning'])} documents in this "
        f"version.</p>" + catalog_table(cat["solutioning"]) +
        f"<h2>Your governance pack</h2><p class=\"sub\">{built_gov} of {len(cat['governance'])} documents in this "
        f"version.</p>" + catalog_table(cat["governance"]) +
        "</main></body></html>")


def build(tenant_id: str, out_dir: str, by: Optional[str] = None, formats=("html", "pdf", "docx", "md"),
          generate: bool = True) -> Dict[str, Any]:
    """Generate the documents (unless generate=False), write each to <out>/documents/<connection | workspace>/ and
    the report to <out>/index.html. Returns {exit, path, problems, findings}."""
    if not _connections(tenant_id):
        return {"exit": 2, "path": None, "problems": [], "findings": None}
    problems = build_documents(tenant_id, by) if generate else []
    os.makedirs(out_dir, exist_ok=True)
    written: Dict[tuple, str] = {}
    for key in [(c["connection_id"], d) for c in _connections(tenant_id) for d in doc_generate.OFFERED] + \
               [(None, d) for d in doc_generate.WORKSPACE]:
        doc = doc_generate.load(tenant_id, key[0], key[1])
        if doc is None:
            continue
        folder = os.path.join("documents", key[0] or "workspace")
        paths = doc_generate.write_files(doc, os.path.join(out_dir, folder), formats)
        page = next((p for p in paths if p.endswith(".html")), None)
        if page:
            written[key] = os.path.join(folder, os.path.basename(page)).replace(os.sep, "/")
    page = render(tenant_id, lambda c, d: written.get((c, d)))
    path = os.path.join(out_dir, "index.html")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(page)
    return {"exit": 1 if problems else 0, "path": path, "problems": problems, "findings": findings(tenant_id)}


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Write the Scan report for a workspace: index.html and every document.")
    ap.add_argument("--tenant-id", required=True)
    ap.add_argument("--out", required=True, help="the report folder (relative to the backend folder)")
    ap.add_argument("--by", default=None, help="who generated it (kept with each document version)")
    ap.add_argument("--formats", default="html,pdf,docx,md", help="document files besides the report (html is needed "
                                                                  "for the links)")
    ap.add_argument("--no-generate", action="store_true", help="use the stored document versions as they are")
    a = ap.parse_args(argv)
    formats = tuple(x.strip().lower() for x in a.formats.split(",") if x.strip())
    if "html" not in formats:
        formats = ("html",) + formats
    try:
        r = build(a.tenant_id, a.out, by=a.by, formats=formats, generate=not a.no_generate)
    except ImportError as exc:
        print(f"A document file needs a library this installation lacks ({exc.name}); run docker compose build.")
        return 2
    if r["exit"] == 2:
        print(f"Nothing to report: the workspace {a.tenant_id} has no source connection with tables yet. Add a "
              f"connection and run discovery first.")
        return 2
    for p in r["problems"]:
        print(f"  {p['document_id']} ({p['connection_id'] or 'workspace'}) did not pass its checks -- "
              + ("; ".join(x["message"] for x in p.get("problems", [])) or p.get("error", "")))
    print(f"Wrote {r['path']} -- open it in a browser.")
    return r["exit"]


if __name__ == "__main__":
    sys.exit(main())
