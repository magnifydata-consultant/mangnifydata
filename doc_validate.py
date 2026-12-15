"""
doc_validate.py -- (phase 4a.1; rules adopted from the Solution Architect Workbench's
"Cross-Document Consistency and Generation Rules", hard stops 1, 2, 3, 7, 9, 10; digest).

PURE COMPUTATION. validate(doc, known_ids) returns a list of Problems; an empty list means the document may be
shown as what it says it is. Plain words for each check:

  HS1 The control block is complete: a real document id -- SAR-00 to SAR-27 (solutioning) or, DOC-001 to
       DOC-090 (the governance catalog) -- title, phase, owner and approver roles, an evidence
       cut-off (a time, or "Not assessed"), a template version; version 1.0 or higher means approved, so it needs an
       approval record; a stated fact-store version must match the evidence the document actually uses.
  HS2  Every number has a source. No digit is typed into a claim's text (ids such as SAR-08 or Q-007 are not
       numbers); every {placeholder} has its fact; every fact names its source, scope and time, a number its unit,
       a Derived fact its formula and inputs; a claim labelled as evidence carries at least one fact.
  HS3  An Assumption has an A- id (it lives in SAR-08); a Decision required has a Q- id (it is asked once).
  HS7  Nothing that has not happened is stated as fact: a claim about a test result, UAT, release, as-built state,
       approval, benefit, actual cost or closure may carry an evidence label only when every fact behind it names
       the event's record; an approved status needs a real approval record.
  HS9  Every reference resolves: raid, approval and conflict ids, ids written in the text, related documents,
       locked documents, and the sections a question affects.
  HS10 Two values for the same fact in the same scope are a CONFLICT: recorded with an I- or Q- id, never silently
       resolved by picking one.
  READINESS  A document is never presented as better than its weakest material claim (computed_readiness).

open_points(doc) lists the assumptions, decisions and gaps -- the document's "what to confirm", which later builds
turn into the one question list (FD-32).
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Optional, Set

import doc_model as dm

_SAR = re.compile(r"^SAR-(\d{2})$")
_GOV = re.compile(r"^DOC-(\d{3})$")   # the governance catalog's documents (DOC-001 .. DOC-090)
_VERSION = re.compile(r"^(\d+)\.(\d+)$")
_PLACEHOLDER = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)(?::[^{}|]*\|[^{}]*)?\}")   # + {fact:one|many}
_ID_TOKEN = re.compile(r"\b(?:[A-Z][A-Z0-9]*-)+\d+(?:\.S\d+)?\b")
_DIGIT = re.compile(r"\d")
_PREFIX = {"Assumption": re.compile(r"^A-\d+$"), "Decision required": re.compile(r"^Q-\d+$")}
_CONFLICT_REF = re.compile(r"^(?:I|Q)-\d+$")
_RANK = {"Template only": 0, "Assumption-based draft": 1, "Evidence-based draft": 2}


@dataclass(frozen=True)
class Problem:
    code: str
    where: str
    message: str


def _sar_ok(doc_id: Optional[str]) -> bool:
    m = _SAR.match(doc_id or "")
    if m:
        return 0 <= int(m.group(1)) <= 27
    g = _GOV.match(doc_id or "")
    return bool(g) and 1 <= int(g.group(1)) <= 90


def _blank(v: Any) -> bool:
    return v is None or (isinstance(v, str) and not v.strip()) or v == {} or v == []


def _literal(text: str) -> str:
    return _ID_TOKEN.sub("", _PLACEHOLDER.sub("", text or ""))


def computed_readiness(doc: dm.Document) -> str:
    """The framework's three levels (FD-18): any material assumption or open decision -> assumption-based; otherwise
    evidence -> evidence-based; a document of recommendations only -> assumption-based; nothing but gaps ("Not
    assessed") or nothing at all -> template only."""
    labels = {c.label for _, _, c in doc.claims() if c.material}
    if labels & {"Assumption", "Decision required"}:
        return "Assumption-based draft"
    if labels & set(dm.EVIDENCE_LABELS):
        return "Evidence-based draft"
    if "Recommendation" in labels:
        return "Assumption-based draft"
    return "Template only"


def open_points(doc: dm.Document) -> List[Dict[str, Any]]:
    return [{"section_id": s.section_id, "claim_id": c.claim_id, "label": c.label, "ref": c.raid_ref,
             "text": c.text}
            for s, _, c in doc.claims() if c.label in ("Assumption", "Decision required", "Not assessed")]


def _control(doc: dm.Document) -> List[Problem]:
    out = []
    p = lambda m: out.append(Problem("HS1", doc.document_id or "document", m))  # noqa: E731
    if not _sar_ok(doc.document_id):
        p("The document id must be SAR-00 to SAR-27 or DOC-001 to DOC-090.")
    for name in ("title", "phase", "owner_role", "approver_role", "template_version", "source_cutoff_at"):
        if _blank(getattr(doc, name)):
            p(f"The control block's {name.replace('_', ' ')} is missing.")
    m = _VERSION.match(doc.version or "")
    if not m:
        p("The version must look like 0.1 or 1.0.")
    elif int(m.group(1)) >= 1 and _blank(doc.approval_ref):
        p("Version 1.0 or higher means an approved baseline; there is no approval record.")
    if doc.fact_store_version != dm.NOT_YET_ASSIGNED and doc.fact_store_version != dm.fact_hash(doc):
        p("The stated fact-store version does not match the evidence this document uses.")
    return out


def _sources(doc: dm.Document) -> List[Problem]:
    out = []
    for s, b, c in doc.claims():
        where = f"{s.section_id} {c.claim_id}"
        if _DIGIT.search(_literal(c.text)):
            out.append(Problem("HS2", where, "A number is typed into the text; numbers must come from facts."))
        for name in _PLACEHOLDER.findall(c.text or ""):
            if name not in c.facts:
                out.append(Problem("HS2", where, f"The placeholder {{{name}}} has no fact."))
        if c.label in dm.EVIDENCE_LABELS and not c.facts:
            out.append(Problem("HS2", where, f"A claim labelled {c.label} must carry the facts it rests on."))
        for name, f in c.facts.items():
            fw = f"{where} fact {name}"
            if _blank(f.source):
                out.append(Problem("HS2", fw, "The fact does not say where it came from."))
            if _blank(f.scope):
                out.append(Problem("HS2", fw, "The fact has no scope."))
            if _blank(f.observed_at):
                out.append(Problem("HS2", fw, "The fact has no time."))
            if f.is_number() and _blank(f.unit):
                out.append(Problem("HS2", fw, "A number needs its unit."))
            if f.label == "Derived" and (_blank(f.formula) or _blank(f.input_fact_ids)):
                out.append(Problem("HS2", fw, "A Derived fact needs its formula and the facts it was computed from."))
    for s in doc.sections:
        for b in s.blocks:
            for it in b.items if b.type == "confirm_list" else []:
                for key in ("question", "why"):
                    if _DIGIT.search(_literal(str(it.get(key) or ""))):
                        out.append(Problem("HS2", f"{s.section_id} {it.get('question_id')}",
                                           "A number is typed into a question; numbers must come from facts."))
    return out


def _ids(doc: dm.Document) -> List[Problem]:
    out = []
    for s, _, c in doc.claims():
        rx = _PREFIX.get(c.label)
        if rx and not rx.match(c.raid_ref or ""):
            need = "an A- id (SAR-08)" if c.label == "Assumption" else "a Q- id (the question list)"
            out.append(Problem("HS3", f"{s.section_id} {c.claim_id}", f"A {c.label} claim needs {need}."))
    for s in doc.sections:
        for b in s.blocks:
            for it in b.items if b.type == "confirm_list" else []:
                if not re.match(r"^Q-\d+$", str(it.get("question_id") or "")):
                    out.append(Problem("HS3", s.section_id, "A question in the confirm list needs a Q- id."))
    return out


def _events(doc: dm.Document) -> List[Problem]:
    out = []
    for s, _, c in doc.claims():
        if c.event_kind and c.label in dm.EVIDENCE_LABELS:
            if not c.facts or any(_blank((f.source or {}).get("event_record")) for f in c.facts.values()):
                out.append(Problem("HS7", f"{s.section_id} {c.claim_id}",
                                   f"A {c.event_kind.replace('_', ' ')} is stated as fact without the event's record."))
    if "Approved baseline" in (doc.status, doc.readiness) and _blank(doc.approval_ref):
        out.append(Problem("HS7", doc.document_id, "Approved without an approval record."))
    return out


def _references(doc: dm.Document, known: Set[str]) -> List[Problem]:
    out = []
    section_ids = {s.section_id for s in doc.sections}
    defined = {str(it.get("question_id")) for s in doc.sections for b in s.blocks if b.type == "confirm_list"
               for it in b.items}
    known = set(known) | defined

    def ref(token: Optional[str], where: str) -> None:
        if _blank(token):
            return
        if token.startswith(("SAR-", "DOC-")):
            base, _, sec = token.partition(".")
            if not _sar_ok(base) or (sec and base == doc.document_id and token not in section_ids):
                out.append(Problem("HS9", where, f"{token} does not exist."))
        elif token not in known:
            out.append(Problem("HS9", where, f"{token} does not resolve."))

    for d in doc.related_documents:
        ref(d, "related documents")
    ref(doc.approval_ref, "approval record")
    for cf in doc.conflicts:
        ref(cf.get("ref"), "conflicts")
    for s in doc.sections:
        for b in s.blocks:
            if b.type == "locked_preview":
                if not _sar_ok(b.document_id):
                    out.append(Problem("HS9", s.section_id, "A locked preview must name a real SAR document."))
            for it in b.items if b.type == "confirm_list" else []:
                for sec in it.get("affects") or []:
                    ref(sec, f"{s.section_id} {it.get('question_id')}")
    for s, _, c in doc.claims():
        where = f"{s.section_id} {c.claim_id}"
        ref(c.raid_ref, where)
        for token in _ID_TOKEN.findall(c.text or ""):
            ref(token, where)
    return out


def _canon(v: Any) -> str:
    return json.dumps(v, sort_keys=True, default=str)


def _conflicts(doc: dm.Document) -> List[Problem]:
    seen: Dict[tuple, Set[str]] = {}
    for _, _, c in doc.claims():
        for f in c.facts.values():
            seen.setdefault((f.fact_key, _canon(f.scope)), set()).add(_canon(f.value))
    recorded = {cf.get("fact_key") for cf in doc.conflicts if _CONFLICT_REF.match(str(cf.get("ref") or ""))}
    return [Problem("HS10", key, f"{key} has {len(vals)} different values in the same scope; record the conflict "
                                 "with an I- or Q- id instead of choosing one.")
            for (key, _), vals in seen.items() if len(vals) > 1 and key not in recorded]


def _readiness(doc: dm.Document) -> List[Problem]:
    if doc.readiness not in _RANK:
        return []
    got = computed_readiness(doc)
    if _RANK[doc.readiness] > _RANK[got]:
        return [Problem("READINESS", doc.document_id,
                        f"The document says {doc.readiness} but its material claims support {got}.")]
    return []


def validate(doc: dm.Document, known_ids: Iterable[str] = ()) -> List[Problem]:
    return (_control(doc) + _sources(doc) + _ids(doc) + _events(doc) + _references(doc, set(known_ids))
            + _conflicts(doc) + _readiness(doc))
