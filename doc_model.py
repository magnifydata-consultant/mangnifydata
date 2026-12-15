"""
doc_model.py -- (phase 4a.1; design adopted from the Solution Architect Workbench's authoring
contract and the Document Formats Specification, FD-33).

PURE COMPUTATION: no database, no model, no rendering. The STRUCTURED DOCUMENT MODEL is the master of every
lifecycle document (SAR-00..27); HTML, Markdown, Word, Excel, PDF and ODCS files are renderings of it (later builds).

  Document   the control block (id, title, phase, version, status, readiness, owner and approver roles, evidence
             cut-off, fact-store version, template version, related documents, approval record) + recorded conflicts
             + sections.
  Section    a fixed heading from the document's template, with a stable id ("SAR-01.S05") that survives moves.
  Block      lead | table | sentence | narrative | diagram | confirm_list | locked_preview.
  Claim one statement: text with {placeholders}, ONE of the eight labels (digest), the facts it uses,
             optional raid_ref (A-/R-/I-/D-/Q-/ADR- id), event_kind (for things that happen later), material flag.
  Fact       a SNAPSHOT of the evidence used: value, unit, scope, observed_at, the label it carries, the source
             (table, key, run_id / rules_version / event_record), confidence, limitations, and for a Derived fact
             its formula and input fact ids. A snapshot, not a pointer: the evidence tables are overwritten in place
             (column_evidence keeps one row per column), so a pointer alone would silently change meaning.

Three states are kept apart (OD-004): STATUS (where the document is in its life), READINESS (how much of it
rests on evidence) and the APPROVAL record (a real decision, never a label).
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

SCHEMA_VERSION = "doc-model/1"

CLAIM_LABELS = ("Observed", "Measured", "Customer-confirmed", "Derived", "Assumption",
                "Recommendation", "Decision required", "Not assessed")
EVIDENCE_LABELS = ("Observed", "Measured", "Customer-confirmed", "Derived")
READINESS = ("Evidence-based draft", "Assumption-based draft", "Template only", "Approved baseline", "Superseded")
STATUS = ("Draft", "In review", "Approved baseline", "Superseded", "Template only")
BLOCK_TYPES = ("lead", "table", "sentence", "narrative", "diagram", "confirm_list", "locked_preview",
               "figures", "findings", "chart", "not_covered",   # the writing layer
               "ai_paragraph")                                   # the one AI-written paragraph (AI mode on)
# Things that happen after the proposal: never stated as fact before their record exists (hard stop 7).
EVENT_KINDS = ("test_result", "uat_signoff", "release", "as_built", "approval", "realised_benefit", "actual_cost",
               "closure")
NOT_YET_ASSIGNED = "Not yet assigned"
# how the one AI-written paragraph is marked (here, so the pure renderers need not import doc_ai)
AI_NOTE = ("Written by the AI from the consultant's understanding of this data; every table and column name in it was "
           "checked against the database. It contains no figures -- every figure in this document comes from the evidence.")
NOT_ASSESSED = "Not assessed"


def _check(value: Any, allowed: tuple, what: str) -> Any:
    if value not in allowed:
        raise ValueError(f"{what} must be one of {', '.join(allowed)}; got {value!r}")
    return value


@dataclass
class Fact:
    fact_key: str
    value: Any
    label: str
    unit: Optional[str] = None
    scope: Dict[str, Any] = field(default_factory=dict)
    observed_at: Optional[str] = None
    source: Dict[str, Any] = field(default_factory=dict)
    confidence: Optional[str] = None
    limitations: List[str] = field(default_factory=list)
    formula: Optional[str] = None
    input_fact_ids: List[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        _check(self.label, EVIDENCE_LABELS, "A fact's label")

    def is_number(self) -> bool:
        return isinstance(self.value, (int, float)) and not isinstance(self.value, bool)


@dataclass
class Claim:
    claim_id: str
    text: str
    label: str
    facts: Dict[str, Fact] = field(default_factory=dict)
    raid_ref: Optional[str] = None
    event_kind: Optional[str] = None
    material: bool = True

    def __post_init__(self) -> None:
        _check(self.label, CLAIM_LABELS, "A claim's label")
        if self.event_kind is not None:
            _check(self.event_kind, EVENT_KINDS, "A claim's event kind")


@dataclass
class Block:
    type: str
    claims: List[Claim] = field(default_factory=list)
    items: List[Dict[str, Any]] = field(default_factory=list)      # confirm_list items, table rows
    document_id: Optional[str] = None                              # locked_preview: the locked document
    columns: List[str] = field(default_factory=list)               # a table's column ORDER (jsonb storage
                                                                   # reorders a row's keys; the order is kept here)

    def __post_init__(self) -> None:
        _check(self.type, BLOCK_TYPES, "A block's type")


@dataclass
class Section:
    section_id: str
    title: str
    blocks: List[Block] = field(default_factory=list)


@dataclass
class Document:
    document_id: str
    title: str
    phase: str
    version: str
    status: str
    readiness: str
    owner_role: str
    approver_role: str
    source_cutoff_at: str
    fact_store_version: str
    template_version: str
    sections: List[Section] = field(default_factory=list)
    related_documents: List[str] = field(default_factory=list)
    approval_ref: Optional[str] = None
    conflicts: List[Dict[str, Any]] = field(default_factory=list)  # [{fact_key, ref (I-/Q- id)}]
    schema_version: str = SCHEMA_VERSION
    style: str = "v1"      # "v2" -- the writing layer (figures, ranked findings, charts)

    def __post_init__(self) -> None:
        _check(self.status, STATUS, "A document's status")
        _check(self.readiness, READINESS, "A document's readiness")

    def claims(self):
        """(section, block, claim) for every claim, in document order."""
        for s in self.sections:
            for b in s.blocks:
                for c in b.claims:
                    yield s, b, c


# ---------------------------------------------------------------- dict / JSON

def _fact_from(d: Dict[str, Any]) -> Fact:
    return Fact(**{k: d[k] for k in Fact.__dataclass_fields__ if k in d})


def _claim_from(d: Dict[str, Any]) -> Claim:
    kw = {k: d[k] for k in Claim.__dataclass_fields__ if k in d and k != "facts"}
    kw["facts"] = {name: _fact_from(f) for name, f in (d.get("facts") or {}).items()}
    return Claim(**kw)


def _block_from(d: Dict[str, Any]) -> Block:
    return Block(type=d.get("type"), claims=[_claim_from(c) for c in d.get("claims") or []],
                 items=list(d.get("items") or []), document_id=d.get("document_id"),
                 columns=list(d.get("columns") or []))


def from_dict(d: Dict[str, Any]) -> Document:
    if d.get("schema_version", SCHEMA_VERSION) != SCHEMA_VERSION:
        raise ValueError(f"Unknown document schema version {d.get('schema_version')!r}")
    kw = {k: d[k] for k in Document.__dataclass_fields__ if k in d and k != "sections"}
    kw["sections"] = [Section(section_id=s["section_id"], title=s["title"],
                              blocks=[_block_from(b) for b in s.get("blocks") or []])
                      for s in d.get("sections") or []]
    return Document(**kw)


def _plain(obj: Any) -> Any:
    if isinstance(obj, (Document, Section, Block, Claim, Fact)):
        return {k: _plain(getattr(obj, k)) for k in obj.__dataclass_fields__}
    if isinstance(obj, dict):
        return {k: _plain(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_plain(v) for v in obj]
    return obj


def to_dict(doc: Document) -> Dict[str, Any]:
    return _plain(doc)


def to_json(doc: Document) -> str:
    return json.dumps(to_dict(doc), sort_keys=True, ensure_ascii=False, indent=1)


def from_json(text: str) -> Document:
    return from_dict(json.loads(text))


# ---------------------------------------------------------------- the fact-store hash

def fact_hash(doc: Document) -> str:
    """16 hex characters over every fact the document uses -- and the answer state of its questions -- (key, value, unit, scope, source with its run or rules
    version, label, formula), in a fixed order: any copy of the document can be traced to the exact evidence state it
    was built from. The reading time (observed_at) is left out: reading the same evidence again is not new
    evidence, so it does not make a new version."""
    rows = sorted(json.dumps({k: v for k, v in _plain(f).items() if k != "observed_at"}, sort_keys=True, default=str)
                  for _, _, c in doc.claims() for f in c.facts.values())
    # the answer state of each question in the confirm list (answer id, kind, review due) -- a new answer or a
    # "don't know" makes a new version even when no number moved. Documents without answers hash exactly as before.
    rows += sorted(json.dumps({"q": it.get("question_id"), "answer": {k: (it.get("answer") or {}).get(k) for k in
                               ("answer_id", "kind", "review_due")}}, sort_keys=True, default=str)
                   for s in doc.sections for b in s.blocks if b.type == "confirm_list" for it in b.items
                   if it.get("answer"))
    return hashlib.sha256("\n".join(rows).encode("utf-8")).hexdigest()[:16]


def table_columns(b: Block) -> List[str]:
    """a table block's columns in their intended order -- the stored order, else the first row's keys."""
    return list(b.columns) if b.columns else (list(b.items[0].keys()) if b.items else [])
