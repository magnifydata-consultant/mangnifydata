"""
doc_render.py -- (phase 4a.3): the readable RENDERINGS of a stored lifecycle document.

PURE COMPUTATION. A rendering is a VIEW of the structured master (doc_model.py, FD-33), never a second source:
  render_html(doc) the in-app reading view, in the design pack's themes: A evidence report (control block,
                        answer first, each statement with its label and, on request, its evidence), C register (the
                        "what to confirm" questions as rows with stable ids), E locked preview (an Enterprise document,
                        its sentence about this data, never an empty page).
  render_markdown(doc)  the same content as a Markdown download (a snapshot; changes go back through the app).

Every number shown is the fact's own value, formatted with its thousands separators; placeholders never leak; every
text is escaped; an empty table cell says "not recorded"; a document that is not approved says so in its footer.
"""
from __future__ import annotations

import html
import re
from typing import Any, Dict, List, Optional

import doc_model as dm

# {fact} is the number; {fact:singular words|plural words} is the wording that agrees with it ("1 table has",
# "3 tables have") -- the template says both forms, the renderer picks one; nothing is guessed from English.
_PH = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)(?::([^{}|]*)\|([^{}]*))?\}")
_LABEL_CLASS = {"Observed": "lbl-observed", "Measured": "lbl-measured", "Customer-confirmed": "lbl-confirmed",
                "Derived": "lbl-derived", "Assumption": "lbl-assumption", "Recommendation": "lbl-proposal",
                "Decision required": "lbl-decision", "Not assessed": "lbl-gap"}
EMPTY = "not recorded"
NOT_APPROVED = "Draft, not approved: no approval record exists for this version."


def number(v: Any) -> str:
    if isinstance(v, bool) or v is None:
        return EMPTY if v is None else str(v)
    if isinstance(v, int):
        return f"{v:,}"
    if isinstance(v, float):
        return f"{v:,.0f}" if v.is_integer() else f"{v:,.2f}"
    return str(v)


def claim_text(c: dm.Claim) -> str:
    def sub(m):
        if m.group(1) not in c.facts:
            return m.group(0)
        v = c.facts[m.group(1)].value
        if m.group(2) is None:
            return number(v)
        try:
            one = float(v) == 1
        except (TypeError, ValueError):
            one = False
        return m.group(2) if one else m.group(3)
    return _PH.sub(sub, c.text)


# --------------------------------------------------------------: readable by a non-technical reader

_MONTHS = ("January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
           "November", "December")
_ISO_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})(?:[T ](\d{2}):(\d{2}))?")


def human_time(v: Any, with_time: bool = True) -> str:
    """"2026-10-20T01:14:22.5+05:00" -> "20 October 2026, 01:14" (the clock time as recorded, which is the
    workspace's time zone); a date alone -> "20 October 2026". Anything else is returned as it is."""
    m = _ISO_RE.match(str(v or "").strip())
    if not m:
        return str(v) if v not in (None, "") else "time not recorded"
    y, mo, d, hh, mm = m.groups()
    day = f"{int(d)} {_MONTHS[int(mo) - 1]} {y}"
    return f"{day}, {hh}:{mm}" if with_time and hh is not None else day


READING_GUIDE_TITLE = "How to read this document"
READING_GUIDE = [
    "This document was written by MagnifyData from what it read and measured in your data; nothing in it was made "
    "up by a model.",
    "Each statement ends with a label saying how sure it is: Observed means read directly from the database; "
    "Measured means counted by MagnifyData; Derived means worked out from other facts; Customer-confirmed means a "
    "person on your side confirmed it; Decision required means a question for you; Not assessed means it is not "
    "covered yet or not available in this version.",
    "A table is a set of records in your database (for example orders) and a column is one field of it (for example "
    "the order date).",
    "Q-001 and similar refer to the questions at the end of the document.",
    "The numbers in square brackets, such as [E-1], point to the appendix, which shows where each figure comes from "
    "and when it was read.",
]
APPENDIX_TITLE = "Where each statement comes from"
APPENDIX_HEAD = ["Ref", "Figure", "Source", "Read at", "How it was worked out", "Technical reference"]

PLAIN_SOURCES = {
    "table_metadata": "the database's list of tables",
    "column_metadata": "the database's list of columns",
    "table_profile": "MagnifyData's measurement of each table",
    "profiling_results": "MagnifyData's measurement of each column",
    "column_evidence": "MagnifyData's measurement of what each column holds",
    "semantic_column_metadata": "the column descriptions, classifications and personal-data findings in MagnifyData",
    "table_relationship_metadata": "the links between tables",
    "schema_audit_log": "the record of changes to the database structure",
    "dq_rule": "the quality rules held by MagnifyData",
    "dq_result": "the latest runs of the quality rules",
    "dq_issue": "the quality issue log",
    "connection_metadata": "the connection settings",
    "engine capability map": "MagnifyData's list of what each kind of database exposes",
    "document registers": "the tables in this document",
    "readiness_assessment": "the stored AI-readiness assessment",
    "raid_entry": "the risks, assumptions, issues and dependencies log",
    "question_register": "the list of questions",
    "question_answer": "your answers to the questions",
    "pii_review_event": "the record of people's reviews of personal data",
    "tenant settings": "the workspace's AI settings",
    "schedule": "the schedules MagnifyData runs",
    "data_layer": "the data layers set up in MagnifyData",
    "source_evidence": "what MagnifyData read from the database's own catalog (such as view definitions)",
    "semantic_table_metadata": "the table settings in MagnifyData",
}


def plain_source(f: dm.Fact) -> str:
    t = str((f.source or {}).get("table") or "")
    if t in PLAIN_SOURCES:
        return PLAIN_SOURCES[t]
    if "raid_catalog" in t:
        return "MagnifyData's catalogue of standard risks and assumptions"
    if t.endswith("JSON schema"):
        return "the published data-contract standard"
    return t.replace("_", " ") if t else "source not recorded"


def evidence_index(doc: dm.Document):
    """One appendix entry per DISTINCT fact (the same snapshot used twice -> one E- id), numbered in reading order.
    Returns ([(E-id, fact name, Fact)], {claim_id: [E-ids]}) -- shared by all four formats."""
    import json as _json
    from dataclasses import asdict as _asdict
    entries, by_key, refs = [], {}, {}
    for s in doc.sections:
        for b in s.blocks:
            for c in b.claims:
                ids = []
                for name, f in c.facts.items():
                    key = _json.dumps(_asdict(f), sort_keys=True, default=str)
                    if key not in by_key:
                        by_key[key] = f"E-{len(entries) + 1}"
                        entries.append((by_key[key], name, f))
                    if by_key[key] not in ids:
                        ids.append(by_key[key])
                refs[c.claim_id] = ids
    return entries, refs


_UNIT_ONE = {"tables": "table", "columns": "column", "rules": "rule", "rows": "row", "connections": "connection",
             "issues": "issue", "kinds": "kind", "changes": "change", "groups": "group", "rules run": "rule run",
             "documents": "document", "questions": "question", "answers": "answer", "entries": "entry",
             "sources": "source", "values": "value", "relationships": "relationship", "joins": "join",
             "references": "reference", "files": "file", "topics": "topic", "conditions": "condition", "approvals": "approval", "settings": "setting", "views": "view", "links": "link", "systems": "system", "flows": "flow", "entries": "entry", "layers": "layer", "outputs": "output"}


def unit_for(value: Any, unit: Optional[str]) -> str:
    """The unit agreeing with its number: "1 table", "3 tables"."""
    u = unit or ""
    try:
        one = float(value) == 1
    except (TypeError, ValueError):
        one = False
    return _UNIT_ONE.get(u, u) if one else u


def appendix_rows(entries) -> List[List[str]]:
    rows = []
    for eid, name, f in entries:
        how = [f.formula] if f.formula else []
        how += list(f.limitations or [])
        if f.confidence:
            how.append(f"confidence: {f.confidence}")
        src = f.source or {}
        tech = [f"{name} ({f.label})", str(src.get("table") or "")]
        tech += [f"{w} {src[k]}" for k, w in (("run_id", "run"), ("rules_version", "rules"), ("event_record", "record"))
                 if src.get(k)]
        rows.append([eid, f"{number(f.value)} {unit_for(f.value, f.unit)}".strip(), plain_source(f),
                     human_time(f.observed_at),
                     "; ".join(how) or "read directly", "; ".join(x for x in tech if x)])
    return rows


def section_names(doc: dm.Document, ids) -> str:
    """'DOC-022.S04' -> its title ("3. Columns ..."); an id in another document -> "<document> section <n>"."""
    titles = {s.section_id: s.title for s in doc.sections}
    out = []
    for i in ids or []:
        if i in titles:
            out.append(titles[i])
        elif "." in str(i):
            d, sec = str(i).split(".", 1)
            out.append(f"{d}, section {int(sec[1:]) - 1 if sec[1:].isdigit() else sec}")
        else:
            out.append(str(i))
    return "; ".join(out)


def _refs_text(refs: Dict[str, List[str]], c: dm.Claim) -> str:
    ids = refs.get(c.claim_id) or []
    return f" [{', '.join(ids)}]" if ids else ""


def _e(v: Any) -> str:
    return html.escape(number(v) if not isinstance(v, str) else v)


def _source_line(f: dm.Fact) -> str:
    src = f.source or {}
    bits = [str(src.get("table") or "unknown source")]
    for key, word in (("run_id", "run"), ("rules_version", "rules"), ("event_record", "record")):
        if src.get(key):
            bits.append(f"{word} {src[key]}")
    bits.append(str(f.observed_at or "time not recorded"))
    return ", ".join(bits)


def _approval(doc: dm.Document) -> str:
    return f"Approved: {doc.approval_ref}" if doc.approval_ref else NOT_APPROVED


# ---------------------------------------------------------------- HTML

def _claim_html(c: dm.Claim, refs: Dict[str, List[str]], tag: str = "li") -> str:
    cls = _LABEL_CLASS[c.label]
    ref = _refs_text(refs, c)
    return (f"<{tag} class=\"doc-claim\"><span class=\"doc-text\">{html.escape(claim_text(c))}</span>"
            f"<span class=\"doc-ref\">{html.escape(ref)}</span> "
            f"<span class=\"doc-label {cls}\">{html.escape(c.label)}</span></{tag}>")


def _table_html(items: List[Dict[str, Any]], cols: List[str] = None) -> str:
    if not items:
        return "<p class=\"doc-empty\">Nothing to list.</p>"
    cols = cols or list(items[0].keys())
    head = "".join(f"<th>{html.escape(str(k))}</th>" for k in cols)
    body = "".join("<tr>" + "".join(f"<td>{_e(r.get(k))}</td>" for k in cols) + "</tr>" for r in items)
    return f"<div class=\"doc-scroll\"><table class=\"table\"><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></div>"


def answer_line(it: Dict[str, Any]) -> str:
    """the register's answer to a confirm-list question, in words (every renderer uses this one function)."""
    a = it.get("answer") or {}
    if not a:
        return "Not answered"
    when = f"{a.get('by')}, {human_time(a.get('at'), with_time=False)}"
    if a.get("kind") == "dont_know":
        return f"Don't know ({a.get('ref')}) -- still open; {when}"
    line = f"Answered ({a.get('ref')}): {a.get('text')} -- {when}"
    if a.get("review_due"):
        why = a.get("review_reason") or "older than 12 months"
        why = "older than 12 months" if why == "the answer is older than twelve months" else why
        return line + f"; review due ({why}), not used as confirmation"
    return line


def _confirm_html(items: List[Dict[str, Any]], doc: dm.Document) -> str:
    if not items:
        return "<p class=\"doc-empty\">The evidence raises no question for this document.</p>"
    rows = "".join(
        f"<tr><td class=\"mono\">{html.escape(str(it.get('question_id')))}</td><td>{html.escape(str(it.get('question')))}"
        f"</td><td>{html.escape(str(it.get('why') or ''))}</td><td>{html.escape(str(it.get('owner_role') or ''))}</td>"
        f"<td>{html.escape(section_names(doc, it.get('affects')))}</td>"
        f"<td>{html.escape(answer_line(it))}</td></tr>" for it in items)
    return ("<div class=\"doc-scroll\"><table class=\"table doc-register\"><thead><tr><th>Id</th><th>Question</th>"
            "<th>Why it matters</th><th>Who answers</th><th>Affects</th><th>Answer</th></tr></thead><tbody>" + rows
            + "</tbody></table></div>")


# --------------------------------------------------------------: the writing layer (v2)

NO_FINDING = "The evidence raises no finding for this document."   # checked, nothing found -- said, not hidden


def first_number(c: dm.Claim, fact: Optional[str] = None) -> str:
    """A figure's big number: the fact NAMED by the figures block (a stored document's facts come back in
    alphabetical order, so "the first fact" is not safe); without a name, the first fact (older documents)."""
    if fact and fact in c.facts:
        return number(c.facts[fact].value)
    for f in c.facts.values():
        return number(f.value)
    return ""


def figure_number(b: dm.Block, c: dm.Claim) -> str:
    named = {it.get("claim_id"): it.get("fact") for it in b.items or []}
    return first_number(c, named.get(c.claim_id))


def _sup(c: dm.Claim, refs: Dict[str, List[str]]) -> str:
    ids = refs.get(c.claim_id) or []
    return f"<sup class=\"doc-ref2\">{html.escape(', '.join(ids))}</sup>" if ids else ""


def _p2(c: dm.Claim, refs: Dict[str, List[str]], lead: str = "") -> str:
    """v2: a claim as plain text with small evidence marks -- no label word (the labels are explained once, with the
    evidence appendix)."""
    return f"<p class=\"doc-p2\">{lead}{html.escape(claim_text(c))}{_sup(c, refs)}</p>"


def chart_svg(items: List[Dict[str, Any]], title: str = "") -> str:
    """A horizontal bar chart drawn from the register's rows (inline SVG, no script)."""
    if not items:
        return ""
    top = max(float(i["value"]) for i in items) or 1.0
    h, label_w, bar_w = 22 * len(items) + 8, 170, 360
    rows = []
    for k, it in enumerate(items):
        y = 6 + 22 * k
        w = max(1.0, bar_w * float(it["value"]) / top)
        rows.append(f'<text x="{label_w - 8}" y="{y + 13}" text-anchor="end" font-size="11">{html.escape(str(it["label"]))}</text>'
                    f'<rect x="{label_w}" y="{y + 2}" width="{w:.1f}" height="15" rx="2" class="doc-bar"></rect>'
                    f'<text x="{label_w + w + 6:.1f}" y="{y + 13}" font-size="11">{html.escape(number(it["value"]))}</text>')
    cap = f"<figcaption>{html.escape(title)}</figcaption>" if title else ""
    return (f'<figure class="doc-chart">{cap}<svg viewBox="0 0 {label_w + bar_w + 90} {h}" role="img" '
            f'aria-label="{html.escape(title or "chart")}" width="100%">{"".join(rows)}</svg></figure>')


def _block_html_v2(b: dm.Block, doc: dm.Document, refs: Dict[str, List[str]]) -> Optional[str]:
    by_id = {c.claim_id: c for c in b.claims}
    if b.type == "ai_paragraph":
        it = (b.items or [{}])[0]
        return (f"<div class=\"doc-ai\"><p class=\"doc-ai-note\">{html.escape(dm.AI_NOTE)}</p>"
                f"<p class=\"doc-p2\">{html.escape(it.get('text') or '')}</p></div>")
    if b.type == "figures":
        tiles = "".join(f"<div class=\"doc-fig\"><div class=\"doc-fig-n\">{html.escape(figure_number(b, c))}</div>"
                        f"<div class=\"doc-fig-l\">{html.escape(claim_text(c))}{_sup(c, refs)}</div></div>" for c in b.claims)
        return f"<div class=\"doc-figs\">{tiles}</div>"
    if b.type == "findings" and not b.items:
        return f"<p class=\"doc-empty\">{NO_FINDING}</p>"
    if b.type == "findings":
        out = []
        for n, it in enumerate(b.items, start=1):
            out.append(f"<li class=\"doc-finding\"><h3>{html.escape(it['title'])}</h3>"
                       + _p2(by_id[it["found"]], refs, "<b>What we found.</b> ")
                       + _p2(by_id[it["why"]], refs, "<b>Why it matters.</b> ")
                       + _p2(by_id[it["todo"]], refs, "<b>What to do.</b> ") + "</li>")
        return "<ol class=\"doc-findings\">" + "".join(out) + "</ol>"
    if b.type == "chart":
        return chart_svg(b.items, (b.columns or [""])[0])
    if b.type == "not_covered":
        return "".join(_p2(c, refs) for c in b.claims)
    if b.type in ("lead", "sentence", "narrative"):
        return "".join(_p2(c, refs) for c in b.claims)
    return None


def _block_html(b: dm.Block, doc: dm.Document, refs: Dict[str, List[str]]) -> str:
    if getattr(doc, "style", "v1") == "v2":
        v2 = _block_html_v2(b, doc, refs)
        if v2 is not None:
            return v2
    if b.type == "table":
        return _table_html(b.items, dm.table_columns(b))
    if b.type == "confirm_list":
        return _confirm_html(b.items, doc)
    if b.type == "locked_preview":
        inner = "".join(_claim_html(c, refs, "p") for c in b.claims)
        return (f"<div class=\"doc-locked\"><div class=\"doc-locked-head\"><span class=\"mono\">{html.escape(b.document_id or '')}"
                f"</span> <span class=\"doc-label lbl-locked\">Not available in this version</span></div>{inner}</div>")
    if b.type == "lead":
        return "<div class=\"doc-lead\">" + "".join(_claim_html(c, refs, "p") for c in b.claims) + "</div>"
    return "<ul class=\"doc-claims\">" + "".join(_claim_html(c, refs) for c in b.claims) + "</ul>"


def render_html(doc: dm.Document) -> str:
    entries, refs = evidence_index(doc)
    meta = [("Version", doc.version), ("Status", doc.status), ("Readiness", doc.readiness), ("Owner", doc.owner_role),
            ("Approver", doc.approver_role), ("Evidence cut-off", human_time(doc.source_cutoff_at))]
    head = "".join(f"<div><dt>{html.escape(k)}</dt><dd>{html.escape(str(v))}</dd></div>" for k, v in meta)
    v2 = getattr(doc, "style", "v1") == "v2"
    out = [f"<article class=\"doc{' doc-v2' if v2 else ''}\"><header class=\"doc-head\"><div class=\"doc-id mono\">"
           f"{html.escape(doc.document_id)}"
           f"</div><h1 class=\"doc-title\">{html.escape(doc.title)}</h1><p class=\"doc-phase\">{html.escape(doc.phase)}, "
           f"Version {html.escape(doc.version)}, {html.escape(doc.readiness)}</p><dl class=\"doc-meta\">{head}</dl></header>"]
    guide = (f"<section class=\"doc-guide\"><h2>{READING_GUIDE_TITLE}</h2><ul>"
             + "".join(f"<li>{html.escape(x)}</li>" for x in READING_GUIDE) + "</ul></section>")
    # (reverses move): the reading guide is at the TOP, in v2 as in v1 -- it tells the
    # reader how to read the document, so it comes first.
    out.append(guide)
    for s in doc.sections:
        out.append(f"<section class=\"doc-sec\" id=\"{html.escape(s.section_id)}\"><h2>{html.escape(s.title)}</h2>"
                   + "".join(_block_html(b, doc, refs) for b in s.blocks) + "</section>")
    if entries:
        out.append(f"<section class=\"doc-sec doc-appendix\" id=\"appendix\"><h2>{APPENDIX_TITLE}</h2>"
                   + _table_html([dict(zip(APPENDIX_HEAD, r)) for r in appendix_rows(entries)], APPENDIX_HEAD)
                   + "</section>")
    else:
        out.append(f"<section class=\"doc-sec doc-appendix\" id=\"appendix\"><h2>{APPENDIX_TITLE}</h2>"
                   "<p class=\"doc-empty\">No figure is used in this document.</p></section>")
    related = ", ".join(doc.related_documents) or "none"
    out.append(f"<footer class=\"doc-foot\"><p>{html.escape(_approval(doc))}</p><p>Evidence hash "
               f"<span class=\"mono\">{html.escape(doc.fact_store_version)}</span>, Template {html.escape(doc.template_version)}"
               f", related documents {html.escape(related)}.</p></footer></article>")
    return "".join(out)


# ---------------------------------------------------------------- Markdown

def _md_cell(v: Any) -> str:
    # quotes stay quotes (an apostrophe showed as &#x27; in the Markdown); < > & are still escaped
    return html.escape(number(v) if not isinstance(v, str) else v, quote=False).replace("|", "\\|").replace("\n", " ")


def _md_table(cols: List[str], rows: List[List[Any]]) -> List[str]:
    out = ["| " + " | ".join(_md_cell(c) for c in cols) + " |", "|" + "---|" * len(cols)]
    out += ["| " + " | ".join(_md_cell(v) for v in r) + " |" for r in rows]
    return out


def _md_claim(c: dm.Claim, bullet: bool, refs: Dict[str, List[str]]) -> List[str]:
    return [f"{'- ' if bullet else ''}{claim_text(c)}{_refs_text(refs, c)} *({c.label})*"]


def _md_v2(b: dm.Block, refs: Dict[str, List[str]]) -> Optional[List[str]]:
    """the v2 blocks in Markdown; None for a block v1 draws."""
    by_id = {c.claim_id: c for c in b.claims}
    r = lambda c: (f" [{', '.join(refs[c.claim_id])}]" if refs.get(c.claim_id) else "")   # noqa: E731
    if b.type == "ai_paragraph":
        it = (b.items or [{}])[0]
        return [f"> *{dm.AI_NOTE}*", ">", f"> {it.get('text') or ''}", ""]
    if b.type == "figures":
        return [f"- **{figure_number(b, c)}** -- {claim_text(c)}{r(c)}" for c in b.claims]
    if b.type == "findings" and not b.items:
        return [NO_FINDING]
    if b.type == "findings":
        out = []
        for n, it in enumerate(b.items, start=1):
            f, w, d = by_id[it["found"]], by_id[it["why"]], by_id[it["todo"]]
            out += [f"### {n}. {it['title']}", "", f"**What we found.** {claim_text(f)}{r(f)}", "",
                    f"**Why it matters.** {claim_text(w)}", "", f"**What to do.** {claim_text(d)}", ""]
        return out
    if b.type == "chart":
        return ([f"*{b.columns[0]}*", ""] if b.columns and b.columns[0] else []) + \
            _md_table(["", ""], [[it["label"], number(it["value"])] for it in b.items])
    if b.type in ("not_covered", "lead", "sentence", "narrative"):
        return [f"{claim_text(c)}{r(c)}" + ("  " if i < len(b.claims) - 1 else "") for i, c in enumerate(b.claims)]
    return None


def render_markdown(doc: dm.Document) -> str:
    entries, refs = evidence_index(doc)
    v2 = getattr(doc, "style", "v1") == "v2"
    guide = [f"> **{READING_GUIDE_TITLE}**", ">"] + [f"> - {x}" for x in READING_GUIDE] + [""]
    out = [f"# {doc.document_id} {doc.title}", "",
           f"{doc.phase}. Version {doc.version}, {doc.status}, {doc.readiness}. Owner: {doc.owner_role}. "
           f"Approver: {doc.approver_role}. Evidence cut-off: {human_time(doc.source_cutoff_at)}.", ""] + guide  # guide at top
    for s in doc.sections:
        out += [f"## {s.title}", ""]
        for b in s.blocks:
            md2 = _md_v2(b, refs) if v2 else None
            if md2 is not None:
                out += md2
            elif b.type == "table":
                if b.items:
                    cols = dm.table_columns(b)
                    out += _md_table(cols, [[r.get(k) for k in cols] for r in b.items])
                else:
                    out.append("Nothing to list.")
            elif b.type == "confirm_list":
                if b.items:
                    out += _md_table(["Id", "Question", "Why it matters", "Who answers", "Affects", "Answer"],
                                     [[it.get("question_id"), it.get("question"), it.get("why"), it.get("owner_role"),
                                       section_names(doc, it.get("affects")), answer_line(it)] for it in b.items])
                else:
                    out.append("The evidence raises no question for this document.")
            elif b.type == "locked_preview":
                out.append(f"**{b.document_id}**: Not available in this version.")
                for c in b.claims:
                    out += _md_claim(c, False, refs)
            else:
                for c in b.claims:
                    out += _md_claim(c, b.type != "lead", refs)
            out.append("")
    out += [f"## {APPENDIX_TITLE}", ""]   # the reading guide is now at the top (above), not here
    out += _md_table(APPENDIX_HEAD, appendix_rows(entries)) if entries else ["No figure is used in this document."]
    out += ["", "---", "", _approval(doc), "",
            f"Evidence hash {doc.fact_store_version}, template {doc.template_version}, related documents "
            f"{', '.join(doc.related_documents) or 'none'}.", ""]
    return "\n".join(out)
