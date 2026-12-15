"""
doc_generate.py -- (phase 4a.2): build a lifecycle document from its TEMPLATE (wording, structure)
and the EVIDENCE (numbers), check it (doc_validate.py) and store it as an immutable VERSION (table document_version).

  build(template, facts, scope, inventory, now)   pure: the document, version 0.1, readiness computed from its claims
      * a claim whose evidence is missing becomes "Not assessed" with the template's when_missing words (or is left
        out when the template gives none) -- never a guessed number;
      * when_zero: the first fact is 0 -> the template's own words for that case, still carrying the fact;
      * only_if: the claim or question appears only when that fact is above 0 -- no question the evidence does not
        raise.
  generate(tenant, connection, document_id, created_by)   read the evidence, build, check; store when the checks pass.
      Unchanged evidence (same fact hash and template version) keeps the latest version; otherwise the next one.
  versions(...), load(...)   the stored history and any one version.

Command line:  python doc_generate.py --tenant-id <t> --connection-id <c> SAR-01 [--by <name>]
"""
from __future__ import annotations

import argparse
import json
import sys
from typing import Any, Dict, List, Optional

import database
import doc_evidence
import editions
import doc_model as dm
import doc_templates
import doc_validate as dv


ENTERPRISE_NOTE = "Not available in this version."   # the reader is never told about Enterprise


def _present(facts: Dict[str, dm.Fact], name: Optional[str]) -> bool:
    return name is None or (name in facts and bool(facts[name].value))


def _claim(c: Dict[str, Any], facts: Dict[str, dm.Fact]) -> Optional[dm.Claim]:
    if not _present(facts, c.get("only_if")):
        return None
    needed = list(c.get("facts") or [])
    base = dict(claim_id=c["claim_id"], raid_ref=c.get("raid_ref"), event_kind=c.get("event_kind"),
                material=c.get("material", True))
    if any(n not in facts for n in needed):
        if not c.get("when_missing"):
            return None
        return dm.Claim(text=c["when_missing"], label="Not assessed", facts={}, **base)
    used = {n: facts[n] for n in needed}
    text = c["text"]
    if c.get("when_zero") and needed and not facts[needed[0]].value:
        text = c["when_zero"]
    return dm.Claim(text=text, label=c["label"], facts=used, **base)


_FINDINGS: Dict[str, Any] = {}


def finding_kinds() -> Dict[str, Any]:
    """the reviewed catalogue of finding kinds (doc_templates/findings.json)."""
    if not _FINDINGS:
        import os
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "doc_templates", "findings.json"),
                  encoding="utf-8") as f:
            _FINDINGS.update(json.load(f)["kinds"])
    return _FINDINGS


def _findings_block(b: Dict[str, Any], facts: Dict[str, dm.Fact]) -> Optional[dm.Block]:
    """The findings that APPLY, most important first (the catalogue's fixed rank): each a title and three claims --
    what we found (from facts), why it matters and what to do (fixed, reviewed wording)."""
    cat = finding_kinds()
    chosen = []
    for kind in b.get("kinds") or []:
        spec = cat[kind]
        less = spec.get("only_if_less")
        if less and not (less[0] in facts and less[1] in facts and facts[less[0]].value < facts[less[1]].value):
            continue
        found = _claim({"claim_id": f"C-FND-{kind}", "only_if": spec.get("only_if"), **spec["found"]}, facts)
        if found is None:
            continue
        chosen.append((spec["rank"], kind, spec, found))
    if not chosen:
        return dm.Block(type="findings")      # checked, nothing found -- said, not hidden
    claims, items = [], []
    for _, kind, spec, found in sorted(chosen, key=lambda x: x[0]):
        why = dm.Claim(claim_id=f"C-WHY-{kind}", label="Recommendation", text=spec["why"])
        todo = dm.Claim(claim_id=f"C-DO-{kind}", label="Recommendation", text=spec["todo"])
        claims += [found, why, todo]
        items.append({"kind": kind, "title": spec["title"], "found": found.claim_id, "why": why.claim_id,
                      "todo": todo.claim_id})
    return dm.Block(type="findings", claims=claims, items=items)


def _apply_answers(blocks: List[dm.Block], answers: Dict[str, Dict[str, Any]], scope: Dict[str, Any],
                   used: Dict[str, str]) -> List[dm.Block]:
    """(register Part C): reuse the ONE recorded answer. A current answer to a question this section's claims
    cite replaces a "Decision required" claim by a Customer-confirmed one stating the answer (other labels keep their
    claim and gain the answer after it, once per question in the document). "Don't know" and an answer due for review
    change no claim -- they are shown in the confirm list only; nothing is confirmed by them."""
    out = []
    for b in blocks:
        if b.type in ("table", "confirm_list", "locked_preview") or not b.claims:
            out.append(b)
            continue
        claims = []
        for c in b.claims:
            a = answers.get(used.get(c.raid_ref or "", ""), {}) if c.raid_ref else {}
            current = a.get("kind") in ("option", "custom") and not a.get("review_due")
            if not current:
                claims.append(c)
                continue
            if c.label != "Decision required":
                claims.append(c)
            if a.get("_stated"):
                continue
            a["_stated"] = True
            fact = dm.Fact(fact_key=f"answer:{a['topic']}", value=a["text"], label="Customer-confirmed", unit=None,
                           scope=dict(scope), observed_at=a["at"],
                           source={"table": "question_answer", "key": {"question_ref": a["ref"],
                                                                       "answer_id": a["answer_id"]},
                                   "answered_by": a["by"]})
            claims.append(dm.Claim(claim_id=f"{c.claim_id}-A", label="Customer-confirmed", raid_ref=c.raid_ref,
                                   text="The customer answered: {answer}", facts={"answer": fact}))
        out.append(dm.Block(type=b.type, claims=claims, items=b.items, document_id=b.document_id, columns=b.columns))
    return out


def build(template: Dict[str, Any], facts: Dict[str, dm.Fact], scope: Dict[str, Any],
          inventory: List[Dict[str, Any]], now: str, tables: Optional[Dict[str, List[Dict[str, Any]]]] = None,
          answers: Optional[Dict[str, Dict[str, Any]]] = None) -> dm.Document:
    registers = dict(tables or {}, inventory=inventory)
    answers = {k: dict(v) for k, v in (answers or {}).items()}   # topic -> the current answer (question_register)
    used: Dict[str, str] = {}                                     # local Q-id -> topic, for the questions asked here
    for s in template["sections"]:
        for b in s.get("blocks") or []:
            if b.get("type") == "confirm_list":
                for it in b.get("items") or []:
                    if _present(facts, it.get("only_if")) and it.get("topic"):
                        used[it["question_id"]] = it["topic"]
    sections = []
    style = template.get("style", "v1")
    # in the v2 style the gaps are ONE "not covered" list, not a section each
    not_covered = [str(s.get("purpose") or s["title"]).replace("For: ", "", 1).rstrip(". ")
                   for s in template["sections"] if s.get("edition") == "enterprise"] if style == "v2" else []
    for s in template["sections"]:
        if s.get("edition") == "enterprise" and style == "v2":
            continue
        if s.get("edition") == "enterprise":
            # an Enterprise section stays in the open document -- what it is for, and "not assessed here"
            text = f"{s['purpose']} {ENTERPRISE_NOTE}"
            claim = dm.Claim(claim_id=f"C-{s['section_id'].split('.')[-1]}-E", text=text, label="Not assessed")
            sections.append(dm.Section(section_id=s["section_id"], title=s["title"],
                                       blocks=[dm.Block(type="sentence", claims=[claim])]))
            continue
        blocks = []
        for b in s["blocks"]:
            if b["type"] == "confirm_list":
                items = [{k: v for k, v in it.items() if k != "only_if"} for it in b.get("items") or []
                         if _present(facts, it.get("only_if"))]
                for it in items:
                    a = answers.get(it.get("topic") or "")
                    if a:  # the register's answer, shown with the question -- id, kind, who, when, review due
                        it["answer"] = {k: a.get(k) for k in ("ref", "answer_id", "kind", "text", "by", "at",
                                                              "review_due", "review_reason")}
                blocks.append(dm.Block(type="confirm_list", items=items))
            elif b["type"] == "table":
                rows = [dict(r) for r in registers.get(b.get("table"), [])]
                blocks.append(dm.Block(type="table", items=rows, columns=list(rows[0].keys()) if rows else []))
            elif b["type"] == "findings":
                blocks.append(_findings_block(b, facts))
            elif b["type"] == "chart":
                rows = [r for r in registers.get(b.get("table"), []) if isinstance(r.get(b["value"]), (int, float))]
                rows = sorted(rows, key=lambda r: -r[b["value"]])[: int(b.get("top") or 10)]
                if rows:
                    blocks.append(dm.Block(type="chart", items=[{"label": r[b["label"]], "value": r[b["value"]]}
                                                                for r in rows], columns=[b.get("title") or ""]))
            elif b["type"] == "not_covered":
                parts = not_covered + list(b.get("also") or [])
                if parts:
                    # the default says what says; a template may state its own lead (SAR-01: the business)
                    lead = b.get("lead")
                    text = (f"{lead}: " + "; ".join(parts) + "." if lead else
                            "This document does not cover: " + "; ".join(parts) + f". {ENTERPRISE_NOTE}")
                    claim = dm.Claim(claim_id="C-NC", label="Not assessed", text=text)
                    blocks.append(dm.Block(type="not_covered", claims=[claim]))
            elif b["type"] == "figures":                       # the big number, by NAME
                pairs = [(x, (c.get("facts") or [None])[0]) for c in b.get("claims") or [] for x in [_claim(c, facts)] if x]
                if pairs:
                    blocks.append(dm.Block(type="figures", claims=[x for x, _ in pairs],
                                           items=[{"claim_id": x.claim_id, "fact": f} for x, f in pairs]))
            else:
                claims = [x for x in (_claim(c, facts) for c in b.get("claims") or []) if x]
                if claims:
                    blocks.append(dm.Block(type=b["type"], claims=claims, document_id=b.get("document_id")))
        sections.append(dm.Section(section_id=s["section_id"], title=s["title"],
                                   blocks=_apply_answers(blocks, answers, scope, used)))
    doc = dm.Document(document_id=template["document_id"], title=template["title"], phase=template["phase"],
                      version="0.1", status="Draft", readiness="Template only", owner_role=template["owner_role"],
                      approver_role=template["approver_role"], source_cutoff_at=now,
                      fact_store_version=dm.NOT_YET_ASSIGNED, template_version=template["template_version"],
                      sections=sections, related_documents=list(template.get("related_documents") or []),
                      style=style)
    doc.readiness = dv.computed_readiness(doc)
    doc.fact_store_version = dm.fact_hash(doc)
    return doc


def _rows(tenant_id: str, connection_id: Optional[str], document_id: str) -> List[Dict[str, Any]]:
    return database.fetch_all(
        "SELECT version, status, readiness, fact_hash, template_version, created_by, created_at, body "
        "FROM document_version WHERE tenant_id = :t AND connection_id IS NOT DISTINCT FROM :c AND document_id = :d "
        "ORDER BY created_at DESC, document_version_id DESC", {"t": tenant_id, "c": connection_id, "d": document_id})


def _next(version: str) -> str:
    major, minor = version.split(".")
    return f"{major}.{int(minor) + 1}"


# documents whose generation is BLOCKED by an open decision. SAR-17 (AI-readiness design)
# produces nothing -- no score, no placeholder, no document -- until the O4 readiness rubric is decided, recorded,
# built and tested; the refusal does not depend on whether a template file exists.
# SAR-17 now runs -- but ONLY on the approved rubric: readiness.load_rubric() refuses an unapproved, altered or
# failing rubric, and then SAR-17 stays blocked with that reason (C: the generation service checks, not the page).
BLOCKED: Dict[str, str] = {}
BLOCKED_TITLES: Dict[str, str] = {}
RUBRIC_GATED = {"SAR-17": "SAR-17 is blocked -- O4 readiness rubric required"}


# documents about the whole workspace, not one connection (stored with no connection)
WORKSPACE = ("SAR-08", "SAR-17", "DOC-021", "DOC-028", "DOC-029", "DOC-074")
# SAR-08 IS the RAID log, which is full-version -- not offered in the open edition
if not editions.enabled("raid"):
    WORKSPACE = tuple(d for d in WORKSPACE if d != "SAR-08")


def workspace_order(ids):
    """SAR-08 gathers every document's open questions -- it is written LAST, after the
    other workspace documents have raised theirs (it counted 36 instead of 46 when written first)."""
    return [d for d in ids if d != "SAR-08"] + [d for d in ids if d == "SAR-08"]
WORKSPACE_TITLES = {"SAR-08": "RAID log", "SAR-17": "AI-readiness design", "DOC-021": "Business glossary",
                    "DOC-028": "Information systems inventory", "DOC-074": "Interface register",
                    "DOC-029": "Data architecture (current state)"}


def generate(tenant_id: str, connection_id: Optional[str], document_id: str, created_by: Optional[str] = None
             ) -> Dict[str, Any]:
    if document_id in BLOCKED:
        raise ValueError(BLOCKED[document_id])
    if document_id in RUBRIC_GATED:
        import readiness
        try:
            readiness.load_rubric()
        except readiness.RubricRejected as e:
            raise ValueError(f"{RUBRIC_GATED[document_id]}: {e}")
    if document_id in WORKSPACE:
        connection_id = None
    out = _generate(tenant_id, connection_id, document_id, created_by)
    if not out["problems"]:  # the document's "What to confirm" joins the one question register
        import question_register
        out["register"] = question_register.collect(tenant_id, connection_id, document_id)
    return out


def _generate(tenant_id: str, connection_id: str, document_id: str, created_by: Optional[str] = None
              ) -> Dict[str, Any]:
    template = doc_templates.load(document_id)
    now = doc_evidence._iso(database.fetch_one("SELECT now() AS n")["n"])
    if template.get("subject") == "readiness":   # SAR-17 -- one tenant assessment on the approved rubric
        import question_register
        import readiness_report
        cutoff = database.fetch_one("SELECT now() AS n")["n"]
        facts, tables, _aid = readiness_report.prepare(tenant_id, cutoff, now, created_by)
        doc = build(template, facts, {"tenant_id": tenant_id}, [], now, tables,
                    question_register.current_answers(tenant_id, None))
        return _store(tenant_id, None, document_id, created_by, doc)
    if template.get("subject") == "workspace":   # a workspace document built from workspace evidence readers
        import question_register
        readers = {"glossary": doc_evidence.collect_glossary, "systems": doc_evidence.collect_systems,
                   "interfaces": doc_evidence.collect_interfaces,
                   "architecture": doc_evidence.collect_architecture}
        facts, tables = {}, {}
        for name in template.get("evidence") or []:
            f, t = readers[name](tenant_id, now)
            facts, tables = {**facts, **f}, {**tables, **t}
        _add_content_fingerprint(template, facts, tables, [], tenant_id, None, now)
        doc = build(template, facts, {"tenant_id": tenant_id}, [], now, tables,
                    question_register.current_answers(tenant_id, None))
        return _store(tenant_id, None, document_id, created_by, doc)
    if template.get("subject") == "tenant":   # SAR-08 -- the workspace's RAID log and question register
        if not editions.enabled("raid"):     # built from the RAID log, which is full-version
            raise ValueError(f"{document_id} is built from the RAID log, which is part of the full version.")
        pass  # (full-version code removed in the open edition)
    facts, inventory = doc_evidence.collect(tenant_id, connection_id)
    tables = doc_evidence.collect_tables(tenant_id, connection_id)
    if "contracts" in (template.get("evidence") or []):  # SAR-12's registers and facts
        cfacts, cregs = doc_evidence.collect_contracts(tenant_id, connection_id, now)
        facts = {**facts, **cfacts}
        tables = {**tables, **cregs}
    if "security" in (template.get("evidence") or []):  # SAR-13's connection and classification evidence
        sfacts, sregs = doc_evidence.collect_security(tenant_id, connection_id, now)
        facts = {**facts, **sfacts}
        tables = {**tables, **sregs}
    if "governance" in (template.get("evidence") or []):  # SAR-14's ownership, catalog, quality, changes
        gfacts, gregs = doc_evidence.collect_governance(tenant_id, connection_id, now)
        facts = {**facts, **gfacts}
        tables = {**tables, **gregs}
    if "dictionary" in (template.get("evidence") or []):  # DOC-022's tables and columns
        dfacts, dregs = doc_evidence.collect_dictionary(tenant_id, connection_id, now)
        facts = {**facts, **dfacts}
        tables = {**tables, **dregs}
    if "inventory" in (template.get("evidence") or []):  # DOC-023's asset registers
        ifacts, iregs = doc_evidence.collect_inventory(tenant_id, connection_id, now)
        facts = {**facts, **ifacts}
        tables = {**tables, **iregs}
    if "coverage" in (template.get("evidence") or []):  # DOC-027's coverage registers
        vfacts, vregs = doc_evidence.collect_coverage(tenant_id, connection_id, now)
        facts = {**facts, **vfacts}
        tables = {**tables, **vregs}
    if "classification" in (template.get("evidence") or []):  # DOC-053's classification registers
        kfacts, kregs = doc_evidence.collect_classification(tenant_id, connection_id, now)
        facts = {**facts, **kfacts}
        tables = {**tables, **kregs}
    if "personal_data" in (template.get("evidence") or []):  # DOC-043's personal-data registers
        pfacts, pregs = doc_evidence.collect_personal_data(tenant_id, connection_id, now)
        facts = {**facts, **pfacts}
        tables = {**tables, **pregs}
    if "quality_catalogue" in (template.get("evidence") or []):  # DOC-035's rule catalogue
        qfacts, qregs = doc_evidence.collect_quality_catalogue(tenant_id, connection_id, now)
        facts = {**facts, **qfacts}
        tables = {**tables, **qregs}
    if "profile_assessment" in (template.get("evidence") or []):  # DOC-036's measurements
        afacts, aregs = doc_evidence.collect_profile_assessment(tenant_id, connection_id, now)
        facts = {**facts, **afacts}
        tables = {**tables, **aregs}
    if "reference_data" in (template.get("evidence") or []):  # DOC-078's code lists
        rfacts, rregs = doc_evidence.collect_reference_data(tenant_id, connection_id, now)
        facts = {**facts, **rfacts}
        tables = {**tables, **rregs}
    if "ai_exposure" in (template.get("evidence") or []):  # DOC-085's AI exposure
        xfacts, xregs = doc_evidence.collect_ai_exposure(tenant_id, connection_id, now)
        facts = {**facts, **xfacts}
        tables = {**tables, **xregs}
    if "view_lineage" in (template.get("evidence") or []):  # DOC-032's lineage inside the database
        lfacts, lregs = doc_evidence.collect_view_lineage(tenant_id, connection_id, now)
        facts = {**facts, **lfacts}
        tables = {**tables, **lregs}
    if "master_candidates" in (template.get("evidence") or []):  # DOC-077's candidates
        mfacts, mregs = doc_evidence.collect_master_candidates(tenant_id, connection_id, now)
        facts = {**facts, **mfacts}
        tables = {**tables, **mregs}
    if "issue_log" in (template.get("evidence") or []):  # DOC-038's issue log
        gfacts, gregs = doc_evidence.collect_issue_log(tenant_id, connection_id, now)
        facts = {**facts, **gfacts}
        tables = {**tables, **gregs}
    # a change in a document's TABLES alone (a comment, a name) makes a new version -- not only a count.
    # computed after every register is merged, so it also covers registers read by an evidence reader.
    _add_content_fingerprint(template, facts, tables, inventory, tenant_id, connection_id, now)
    import question_register
    doc = build(template, facts, {"tenant_id": tenant_id, "connection_id": connection_id}, inventory, now, tables,
                question_register.current_answers(tenant_id, connection_id))
    return _store(tenant_id, connection_id, document_id, created_by, doc)


def _add_content_fingerprint(template: Dict[str, Any], facts: Dict[str, Any], tables: Dict[str, Any], inventory,
                             tenant_id: str, connection_id: Optional[str], now: str) -> None:
    """when a template uses it, the fingerprint of the document's tables -- so a change in a table alone
    makes a new version. ONE helper for connection and workspace documents."""
    used = [b.get("table") for s in template["sections"] for b in s.get("blocks") or [] if b.get("type") == "table"]
    if not any(c.get("facts") and "content_fingerprint" in c["facts"] for s in template["sections"]
               for b in s.get("blocks") or [] for c in b.get("claims") or []):
        return
    import hashlib
    import json as _json
    regs = {k: (inventory if k == "inventory" else tables.get(k)) for k in used}
    facts["content_fingerprint"] = dm.Fact(
        fact_key="content_fingerprint",
        value=hashlib.sha256(_json.dumps(regs, sort_keys=True, default=str).encode()).hexdigest()[:16],
        label="Derived", unit=None, scope={"tenant_id": tenant_id, "connection_id": connection_id},
        observed_at=now, source={"table": "document registers", "key": {"connection_id": connection_id}},
        formula="SHA-256 over the document's tables, first 16 characters", input_fact_ids=sorted(used))


def _store(tenant_id: str, connection_id: Optional[str], document_id: str, created_by: Optional[str],
           doc: dm.Document) -> Dict[str, Any]:
    out = {"document_id": document_id, "readiness": doc.readiness, "open_points": dv.open_points(doc),
           "problems": [], "version": None, "created": False}
    latest = (_rows(tenant_id, connection_id, document_id) or [None])[0]
    if latest and latest["fact_hash"] == doc.fact_store_version and latest["template_version"] == doc.template_version:
        out.update(version=latest["version"], readiness=latest["readiness"])
        return out
    doc.version = _next(latest["version"]) if latest else "0.1"
    if connection_id and getattr(doc, "style", "v1") == "v2":   # AI mode on -> the paragraph
        import doc_ai
        doc_ai.add_paragraph(tenant_id, connection_id, doc)
    problems = dv.validate(doc)
    if problems:
        out["problems"] = [{"code": p.code, "where": p.where, "message": p.message} for p in problems]
        return out
    database.execute(
        "INSERT INTO document_version (tenant_id, connection_id, document_id, version, status, readiness, fact_hash, "
        "template_version, body, created_by) VALUES (:t, :c, :d, :v, :s, :r, :h, :tv, CAST(:b AS jsonb), :by)",
        {"t": tenant_id, "c": connection_id, "d": document_id, "v": doc.version, "s": doc.status, "r": doc.readiness,
         "h": doc.fact_store_version, "tv": doc.template_version, "b": dm.to_json(doc), "by": created_by})
    out.update(version=doc.version, created=True)
    return out


def versions(tenant_id: str, connection_id: Optional[str], document_id: str) -> List[Dict[str, Any]]:
    return [{k: r[k] for k in ("version", "status", "readiness", "fact_hash", "created_by", "created_at")}
            for r in _rows(tenant_id, connection_id, document_id)]


def load(tenant_id: str, connection_id: Optional[str], document_id: str, version: Optional[str] = None
         ) -> Optional[dm.Document]:
    for r in _rows(tenant_id, connection_id, document_id):
        if version is None or r["version"] == version:
            body = r["body"]
            return dm.from_dict(body if isinstance(body, dict) else json.loads(body))
    return None


OFFERED = ("SAR-01", "SAR-11", "SAR-12", "SAR-13", "SAR-14", "DOC-022", "DOC-023", "DOC-027", "DOC-032", "DOC-035", "DOC-036", "DOC-038", "DOC-043", "DOC-053", "DOC-077", "DOC-078", "DOC-085")
FORMATS = ("md", "html", "pdf", "docx", "odcs")
_PAGE_CSS = (  # a written HTML file stands alone -- the reading view's look without the app around it
    "body{font-family:-apple-system,Segoe UI,Roboto,Helvetica,Arial,sans-serif;color:#182329;background:#fff;"
    "margin:0;padding:24px}.doc{max-width:880px;margin:0 auto;line-height:1.55}.mono{font-family:ui-monospace,"
    "Consolas,monospace}.doc-head{border-bottom:1px solid #DCE1E4;padding-bottom:14px}.doc-title{margin:2px 0 4px;"
    "font-size:26px}.doc-phase{color:#53636B}.doc-meta{display:grid;grid-template-columns:repeat(auto-fit,"
    "minmax(170px,1fr));gap:8px 18px}.doc-meta dt{font-size:12px;color:#74828A}.doc-meta dd{margin:0}"
    ".doc-sec{padding:14px 0;border-bottom:1px solid #DCE1E4}.doc-sec h2{font-size:17px}.doc-label{display:"
    "inline-block;font-size:11.5px;padding:0 7px;border-radius:9px;margin-left:4px;border:1px solid transparent}"
    ".lbl-observed,.lbl-confirmed{background:#E8F4EC;color:#287A52}.lbl-measured{background:#E4F2F0;color:#167C78}"
    ".lbl-derived,.lbl-proposal,.lbl-locked{background:#F0F2F3;color:#53636B}.lbl-assumption,.lbl-decision{"
    "background:#FFF4D8;color:#9A6500}.lbl-gap{color:#74828A;border:1px dashed #DCE1E4}.doc-ev{font-size:13px}"
    ".doc-ev-note{color:#74828A;font-size:12px}.doc-scroll{overflow-x:auto}table{border-collapse:collapse;"
    "font-size:13px}th,td{border:1px solid #DCE1E4;padding:4px 7px;text-align:left;vertical-align:top}"
    "th{background:#E4F2F0}.doc-locked{border:1px dashed #C4CDD2;border-radius:8px;padding:10px 14px}"
    ".doc-foot{font-size:13px;color:#53636B}@media (prefers-color-scheme:dark){body{background:#12191d;"
    "color:#e6ecef}th{background:#1e3a38}th,td,.doc-sec,.doc-head{border-color:#2c3a40}}"
    # the writing layer (v2); the AI paragraph
    ".doc-ai{background:#fdf6dc;border:1px solid #e6d48a;border-radius:4px;padding:8px 12px;margin:0 0 10px}.doc-ai-note{font-size:11.5px;color:#6b5a00;margin:0 0 4px}"
    ".doc-v2 .doc-p2{margin:0 0 8px;line-height:1.55}.doc-ref2{font-size:9px;color:#8a979d;margin-left:2px}"
    ".doc-figs{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:10px;margin:4px 0 8px}"
    ".doc-fig{border-top:3px solid #167c78;background:#eef6f5;padding:10px 12px;border-radius:4px}"
    ".doc-fig-n{font-size:24px;font-weight:700;color:#167c78;line-height:1.1}.doc-fig-l{font-size:12.5px;color:#4a575d;margin-top:4px}"
    ".doc-findings{padding-left:22px;margin:0}.doc-finding{margin:0 0 14px;padding-bottom:10px;border-bottom:1px solid #dce1e4}"
    ".doc-finding h3{font-size:15px;margin:2px 0 6px}.doc-chart{margin:6px 0 10px}"
    ".doc-chart figcaption{font-size:12px;color:#5d6b72;margin-bottom:4px}.doc-bar{fill:#167c78}"
)


def write_files(doc: dm.Document, out_dir: str, formats=FORMATS) -> List[str]:
    """the stored version written to files -- the same renderings the Documents page downloads."""
    import html as _html
    import os
    import doc_export
    import doc_render
    os.makedirs(out_dir, exist_ok=True)
    stem = f"{doc.document_id}_v{doc.version}"
    written = []

    def put(name: str, data) -> None:
        path = os.path.join(out_dir, name)
        with open(path, "wb") as f:
            f.write(data.encode("utf-8") if isinstance(data, str) else data)
        written.append(path)
    for fmt in formats:
        if fmt == "md":
            put(f"{stem}.md", doc_render.render_markdown(doc))
        elif fmt == "html":
            put(f"{stem}.html", "<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\"><meta name=\"viewport\" "
                                "content=\"width=device-width, initial-scale=1\"><title>"
                                f"{_html.escape(doc.document_id + ' ' + doc.title)}</title><style>{_PAGE_CSS}</style>"
                                f"</head><body>{doc_render.render_html(doc)}</body></html>")
        elif fmt == "pdf":
            put(f"{stem}.pdf", doc_export.render_pdf(doc))
        elif fmt == "docx":
            put(f"{stem}.docx", doc_export.render_docx(doc))
        elif fmt == "odcs" and doc.document_id == "SAR-12":
            import doc_odcs
            put(doc_odcs.zip_name(doc), doc_odcs.bundle(doc))
    return written


def source_connections(tenant_id: str) -> List[Dict[str, Any]]:
    return database.fetch_all(
        "SELECT c.connection_id, c.connection_name, c.type, (SELECT count(*) FROM table_metadata t WHERE "
        "t.connection_id = c.connection_id AND t.active_flag IS TRUE) AS tables FROM connection_metadata c WHERE "
        "c.tenant_id = :t AND upper(COALESCE(c.connection_role, 'SOURCE')) = 'SOURCE' ORDER BY c.connection_name",
        {"t": tenant_id})


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        description="Generate lifecycle documents from the evidence and, with --out, write them as files.",
        epilog="Examples:  python doc_generate.py --tenant-id tenant_demo --list-connections\n"
               "           python doc_generate.py --tenant-id tenant_demo --connection-id conn_x all --out exports\n"
               "           python doc_generate.py --tenant-id tenant_demo --all-connections all --out exports\n"
               "           python doc_generate.py --tenant-id tenant_demo --connection-id conn_x SAR-12 --export-only "
               "--version 0.1 --out exports",
        formatter_class=argparse.RawDescriptionHelpFormatter)
    # --all-connections runs the whole tenant
    ap.add_argument("--tenant-id", required=True)
    ap.add_argument("--connection-id", help="the source connection (see --list-connections)")
    ap.add_argument("--all-connections", action="store_true",
                    help="every source connection of the tenant that has tables (#456); with --out, each "
                         "connection's files go to <out>/<connection id>/")
    ap.add_argument("--by", default=None, help="who generated it (kept with the version)")
    ap.add_argument("--list-connections", action="store_true", help="list the tenant's source connections and stop")
    ap.add_argument("--out", help="write each document to this folder (relative to the backend folder)")
    ap.add_argument("--formats", default=",".join(FORMATS),
                    help=f"which files to write with --out, comma-separated (default: {','.join(FORMATS)}; "
                         "odcs is for SAR-12 only)")
    ap.add_argument("--export-only", action="store_true",
                    help="do not generate; write a version already stored (the latest, or --version)")
    ap.add_argument("--version", help="with --export-only: the stored version to write")
    ap.add_argument("document_ids", nargs="*", metavar="document_id",
                    help=f"one or more of {', '.join(OFFERED)}, or 'all'")
    a = ap.parse_args(argv)

    if a.list_connections:
        rows = source_connections(a.tenant_id)
        if not rows:
            print(f"No source connection in {a.tenant_id}.")
        for r in rows:
            print(f"  {r['connection_id']}  {r['connection_name']} ({r['type']}, {r['tables']} tables)")
        return 0
    only_ws = bool(a.document_ids) and all(d.upper() in WORKSPACE for d in a.document_ids)
    if not a.document_ids or (a.connection_id and a.all_connections) or \
            (not only_ws and not a.connection_id and not a.all_connections):
        ap.error("give --connection-id OR --all-connections, and at least one document id (or --list-connections); "
                 f"{', '.join(WORKSPACE)} need neither")
    ids = list(OFFERED) + list(WORKSPACE) if [d.lower() for d in a.document_ids] == ["all"] \
        else [d.upper() for d in a.document_ids]
    ws_ids = workspace_order([d for d in ids if d in WORKSPACE])   # once per workspace; SAR-08 last
    ids = [d for d in ids if d not in WORKSPACE]
    formats = [f.strip().lower() for f in a.formats.split(",") if f.strip()]
    bad = [f for f in formats if f not in FORMATS]
    if bad:
        ap.error(f"unknown format(s): {', '.join(bad)} -- use {', '.join(FORMATS)}")
    if a.all_connections:
        import os
        conns = source_connections(a.tenant_id)
        if not conns:
            print(f"No source connection in {a.tenant_id}.")
            return 2
        worst, done = 0, 0
        for c in conns:
            if not c["tables"]:
                print(f"== {c['connection_id']} ({c['connection_name']}): skipped -- no tables discovered yet.")
                continue
            print(f"== {c['connection_id']} ({c['connection_name']}, {c['tables']} tables)")
            worst = max(worst, _run(a, c["connection_id"], ids, formats,
                                    os.path.join(a.out, c["connection_id"]) if a.out else None))
            done += 1
        print(f"Done: {done} of {len(conns)} connections.")
        if ws_ids:
            print("== the whole workspace")
            worst = max(worst, _run(a, None, ws_ids, formats, os.path.join(a.out, "workspace") if a.out else None))
        return worst
    worst = _run(a, a.connection_id, ids, formats, a.out) if ids else 0
    if ws_ids:   # asked for on their own: written where --out says (rely on it)
        worst = max(worst, _run(a, None, ws_ids, formats, a.out))
    return worst


def _run(a, connection_id: str, ids: List[str], formats: List[str], out: Optional[str]) -> int:
    """One connection: generate (unless --export-only) and write (with an output folder) each document."""
    worst = 0
    for document_id in ids:
        if not a.export_only:
            try:
                r = generate(a.tenant_id, connection_id, document_id, a.by)
            except ValueError as e:
                print(str(e))
                worst = max(worst, 2)
                continue
            if r["problems"]:
                print(f"{document_id} was NOT stored -- the checks found problems:")
                for p in r["problems"]:
                    print(f"  [{p['code']}] {p['where']}: {p['message']}")
                worst = max(worst, 1)
                continue
            print(f"{document_id} version {r['version']} ({'new' if r['created'] else 'unchanged evidence'}) -- "
                  f"{r['readiness']}")
            refs = [p for p in r["open_points"] if p["ref"]]
            if refs:
                print("What to confirm:")
                for p in refs:
                    print(f"  {p['ref']}  {p['text']}")
        if out:
            doc = load(a.tenant_id, connection_id, document_id, a.version if a.export_only else None)
            if doc is None:
                print(f"{document_id}: no stored version" + (f" {a.version}" if a.version else "") +
                      " to write -- generate it first.")
                worst = max(worst, 2)
                continue
            try:
                paths = write_files(doc, out, formats)
            except ImportError as e:
                print(f"{document_id}: a file needs a library this installation lacks ({e.name}); "
                      "run docker compose build.")
                worst = max(worst, 2)
                continue
            for path in paths:
                print(f"  wrote {path}")
    return worst


if __name__ == "__main__":
    sys.exit(main())
