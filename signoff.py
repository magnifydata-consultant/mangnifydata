"""
signoff.py -- (Phase 2 Block 4): ONE sign-off of the business
vocabulary -- "Your business vocabulary" -- on a page and in a workbook.

  * The whole draft (Block 2) per connection: measures (definition, formula,
    filters, test-run value), dimensions, business conditions, synonyms, the
    pack term borrowed. What NEEDS the business comes first: items with an
    open question, a failed formula, a missing definition, or a flag.
  * Confirm IN BULK ("confirm all" per connection), or per item: confirm,
    edit (term, definition, synonyms -- the original is kept), or reject WITH
    A REASON. An item whose formula failed or that lacks a definition cannot
    be confirmed until it is fixed (edited) or rejected.
  * Nothing is published while an IMPORTANT question for that connection is
    still open, or while any item is undecided. Assumed minor answers remain
    changeable (they are the consultant's questions; answered on the Business
    Understanding page).
  * (a "latest row per key" measure is now computed by the facts layer and published answerable.)
  * PUBLISH -- only through the EXISTING functions: every confirmed item
    becomes a confirmed glossary term (an existing term of the same name is
    linked, never overwritten) with a confirmed link to its column; a measure
    becomes a confirmed metric drafted by the consultant and reviewed by the
    business, its filters inside its expression (CASE WHEN ...); a condition
    becomes a confirmed business rule. A measure with a "latest row per key"
    rule is published for reference but not for answering (not ai-eligible)
    until the answering layer supports it (Block 5) -- said, not hidden.
  * Every confirmation (counted), rejection (with its reason), edit and
    publication is journalled.

Usage:
    python signoff.py status   --tenant-id <t>
    python signoff.py template --tenant-id <t> --output <file.xlsx>
    python signoff.py apply    --tenant-id <t> --file <file.xlsx> --actor <name>
    python signoff.py confirm-all --tenant-id <t> --connection-id <c> --actor <name>
    python signoff.py publish  --tenant-id <t> --connection-id <c> --actor <name>
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import database
import governance

REQUIRED = ("vocabulary_draft", "consultant_question", "engagement_journal")
SHEET = "Your business vocabulary"
HEADERS = ["draft_id", "connection", "kind", "term", "definition", "synonyms", "formula", "test result",
           "needs your attention", "decision", "reason"]
EDITABLE = ("term", "definition", "synonyms")
DECISIONS = ("confirm", "reject")
UNCONFIRMABLE = ("check_failed", "needs_definition")
RULE_OPS = {"=": "eq", "<>": "neq", "!=": "neq", ">": "gt", ">=": "gte", "<": "lt", "<=": "lte",
            "is_null": "is_null", "is_not_null": "is_not_null", "in": "in"}


# ---------------------------------------------------------------------------
# Reading the draft
# ---------------------------------------------------------------------------
def formula_text(r: Dict[str, Any]) -> str:
    def f(x):
        op = {"is_null": "is empty", "is_not_null": "is not empty"}.get(x["op"])
        return f"{x['column']} {op}" if op else f"{x['column']} {x['op']} {x.get('value')}"
    filters = r.get("filters") or []
    where = (" where " + " and ".join(f(x) for x in filters)) if filters else ""
    lp = r.get("latest_per")
    latest = f" -- latest row per {lp['key']} by {lp['order_by']}" if lp else ""
    if r["kind"] == "measure":
        return f"{r.get('aggregation') or ''}({r.get('expression') or (r.get('table_name') or '') + '.' + (r.get('column_name') or '')}){where}{latest}"
    if r["kind"] == "condition":
        return f"rows of {r.get('table_name')}{where}"
    return f"{r.get('table_name')}.{r.get('column_name') or ''}"


def attention(r: Dict[str, Any], open_refs: set) -> List[str]:
    """What the business must look at before this item can be confirmed or published."""
    out = []
    if r["status"] == "check_failed":
        out.append(f"the formula fails on the database: {(r.get('check_error') or '')[:120]}")
    if r["status"] == "needs_definition":
        out.append("no proper definition yet -- write one")
    if f"{r['kind']}:{r['term']}" in open_refs:
        out.append("an important question about it is still open")
    for fl in [x.strip() for x in (r.get("flags") or "").split(",") if x.strip()]:
        out.append({"definition_mismatch": "its description and calculation may disagree",
                    "not_a_grouping": "one value per record -- may not group anything",
                    "single_value": "only one value in the data today"}.get(fl, fl))
    return out


def _broad_words(tenant_id: str, rows: List[Dict[str, Any]]) -> set:
    """the broad one-word synonyms among these drafts (synonym_quality), judged against the
    whole workspace's names."""
    import synonym_quality
    ids = {(t["connection_id"], (t["table_name"] or "").lower()): t["table_id"] for t in database.fetch_all(
        "SELECT table_id, connection_id, table_name FROM table_metadata WHERE tenant_id = :t", {"t": tenant_id})}
    terms = [{"term": r["term"], "synonyms": r.get("synonyms"),
              "table_id": ids.get((r.get("connection_id"), (r.get("table_name") or "").lower()))} for r in rows]
    return synonym_quality.broad_synonyms(terms, synonym_quality.names_index(tenant_id))


def broad_note(r: Dict[str, Any], broad: set) -> List[str]:
    """A NOTE, not an attention item: it never stops a confirm. It tells the person which synonyms the answer
    check will treat only as possible meanings, so they can replace them with words specific to this term."""
    words = [w for (t, w) in sorted(broad) if t == (r.get("term") or "").strip().lower()]
    return [f"broad synonym(s) {', '.join(repr(w) for w in words)} -- also fit other things here, so answers treat "
            "them only as possible meanings"] if words else []


def items(tenant_id: str, connection_id: Optional[str] = None) -> List[Dict[str, Any]]:
    open_refs = {q["draft_ref"] for q in database.fetch_all(
        "SELECT draft_ref FROM consultant_question WHERE tenant_id = :t AND status = 'open' AND draft_ref IS NOT NULL",
        {"t": tenant_id})}
    rows = [dict(r) for r in database.fetch_all(
        "SELECT v.*, c.connection_name FROM vocabulary_draft v JOIN connection_metadata c USING (connection_id) "
        "WHERE v.tenant_id = :t AND (CAST(:c AS TEXT) IS NULL OR v.connection_id = :c)",
        {"t": tenant_id, "c": connection_id})]
    kind_order = {"measure": 0, "condition": 1, "dimension": 2}
    broad = _broad_words(tenant_id, rows)
    for r in rows:
        r["attention"] = attention(r, open_refs)
        r["formula"] = formula_text(r)
        r["notes"] = broad_note(r, broad)
    rows.sort(key=lambda r: (r["connection_name"], 0 if r["attention"] and not r["decision"] else 1,
                             kind_order.get(r["kind"], 9), r["term"].lower()))
    return rows


def status(tenant_id: str) -> List[Dict[str, Any]]:
    out = []
    for c in governance.list_active_source_connections(tenant_id):
        cid = c["connection_id"]
        rs = items(tenant_id, cid)
        if not rs:
            continue
        open_high = database.fetch_one(
            "SELECT count(*) AS n FROM consultant_question WHERE tenant_id = :t AND connection_id = :c "
            "AND status = 'open' AND impact = 'high'", {"t": tenant_id, "c": cid})["n"]
        out.append({"connection_id": cid, "connection_name": c.get("connection_name"), "items": len(rs),
                    "confirmed": sum(1 for r in rs if r["decision"] == "confirmed"),
                    "rejected": sum(1 for r in rs if r["decision"] == "rejected"),
                    "undecided": sum(1 for r in rs if not r["decision"]),
                    "need_attention": sum(1 for r in rs if r["attention"] and not r["decision"]),
                    "published": sum(1 for r in rs if r["published_at"]),
                    "open_important_questions": int(open_high)})
    return out


# ---------------------------------------------------------------------------
# Deciding
# ---------------------------------------------------------------------------
def _row(tenant_id: str, draft_id: str) -> Dict[str, Any]:
    r = database.fetch_one("SELECT * FROM vocabulary_draft WHERE tenant_id = :t AND draft_id = :d",
                           {"t": tenant_id, "d": draft_id})
    if not r:
        raise ValueError(f"no draft item {draft_id} in this workspace")
    return dict(r)


def edit(tenant_id: str, draft_id: str, actor: str, **changes: Any) -> bool:
    """Change the term, definition or synonyms of an item; the original text is kept (once)."""
    r = _row(tenant_id, draft_id)
    if r["published_at"]:
        raise ValueError(f"'{r['term']}' is already published -- change it where it is published")
    ch = {k: (str(v).strip() or None) for k, v in changes.items() if k in EDITABLE and v is not None
          and str(v).strip() != (r.get(k) or "")}
    if not ch:
        return False
    if "term" in ch and not ch["term"]:
        raise ValueError("a term cannot be empty")
    original = r.get("original_text") or {k: r.get(k) for k in EDITABLE}
    sets = ", ".join(f"{k} = :{k}" for k in ch)
    new_status = r["status"]
    if "definition" in ch and r["status"] == "needs_definition" and len(ch["definition"] or "") >= 20:
        new_status = "ok" if r.get("check_result") else "not_tested"  # the missing definition is now written
    database.execute(f"UPDATE vocabulary_draft SET {sets}, original_text = CAST(:o AS JSONB), status = :st "
                     f"WHERE draft_id = :d", {**ch, "o": json.dumps(original), "st": new_status, "d": draft_id})
    import engagement
    engagement.record(tenant_id, "decision", f"Vocabulary edited by the business: '{r['term']}' -- "
                      + "; ".join(f"{k} now \"{str(v)[:120]}\"" for k, v in ch.items()) + ".",
                      source_key=f"signoff_edit:{draft_id}:{datetime.now(timezone.utc).isoformat()}",
                      step_id="vocabulary_signoff", connection_id=r["connection_id"], actor=actor,
                      details={"draft_id": draft_id, "before": original, "changes": ch})
    return True


def decide(tenant_id: str, draft_id: str, decision: str, actor: str, reason: Optional[str] = None,
           journal: bool = True) -> Dict[str, Any]:
    decision = (decision or "").strip().lower()
    if decision not in DECISIONS:
        raise ValueError("decision must be 'confirm' or 'reject'")
    r = _row(tenant_id, draft_id)
    if r["published_at"]:
        raise ValueError(f"'{r['term']}' is already published")
    if decision == "confirm" and r["status"] in UNCONFIRMABLE:
        raise ValueError(f"'{r['term']}' cannot be confirmed yet: "
                         + ("its formula fails on the database -- reject it, or describe the right calculation in a "
                            "question answer" if r["status"] == "check_failed" else "it needs a definition -- edit it first"))
    if decision == "reject" and not (reason or "").strip():
        raise ValueError("a rejection needs a reason -- it is recorded so it is not proposed again")
    value = "confirmed" if decision == "confirm" else "rejected"
    database.execute("UPDATE vocabulary_draft SET decision = :v, decision_reason = :why, decided_by = :a, decided_at = now() "
                     "WHERE draft_id = :d", {"v": value, "why": (reason or "").strip() or None, "a": actor, "d": draft_id})
    if journal and value == "rejected":
        import engagement
        engagement.review_event(tenant_id, "Your business vocabulary", "reject", f"'{r['term']}' ({r['kind']})",
                                reason.strip(), actor=actor, key=draft_id)
    return {"draft_id": draft_id, "term": r["term"], "decision": value}


def confirm_all(tenant_id: str, connection_id: str, actor: str) -> Dict[str, Any]:
    """Confirm, in one go, every undecided item that needs nothing from the business."""
    done, skipped = 0, []
    for r in items(tenant_id, connection_id):
        if r["decision"]:
            continue
        if r["attention"] or r["status"] in UNCONFIRMABLE:
            skipped.append(r["term"])
            continue
        decide(tenant_id, r["draft_id"], "confirm", actor, journal=False)
        done += 1
    import engagement
    engagement.record(tenant_id, "decision",
                      f"The business confirmed {done} vocabulary item(s) in one go"
                      + (f"; {len(skipped)} still need attention first ({', '.join(skipped[:8])})" if skipped else "") + ".",
                      source_key=f"signoff_confirm_all:{connection_id}:{datetime.now(timezone.utc).isoformat()}",
                      step_id="vocabulary_signoff", connection_id=connection_id, actor=actor,
                      details={"confirmed": done, "need_attention": skipped})
    return {"confirmed": done, "need_attention": skipped}


# ---------------------------------------------------------------------------
# Publishing -- existing functions only
# ---------------------------------------------------------------------------
def _literal(v: Any) -> str:
    if isinstance(v, bool):
        return "TRUE" if v else "FALSE"
    if isinstance(v, (int, float)):
        return repr(v)
    return "'" + str(v).replace("'", "''") + "'"


def _key_column(tenant_id: str, table_id: Optional[str], column: Optional[str]) -> Optional[str]:
    """'sole' if the column is the table's whole primary key, 'part' if part of it (never NULL), else None."""
    if not (table_id and column):
        return None
    pks = [r["column_name"].lower() for r in database.fetch_all(
        "SELECT column_name FROM column_metadata WHERE table_id = :x AND is_primary_key = TRUE", {"x": table_id})]
    c = column.lower()
    return None if c not in pks else ("sole" if len(pks) == 1 else "part")


def metric_expression(r: Dict[str, Any], key: Optional[str] = None) -> str:
    """AGG(x) with the measure's filters inside it as CASE WHEN -- the metric layer's expression form
    ("SUM(actualcost)"), values rendered as SQL literals (already validated: scalars or lists of scalars).
    counting RECORDS by a key column needs no key at all -- COUNT(*) (or COUNT(CASE WHEN ... THEN 1 END)):
    the same number, and a restricted identifier (e.g. an address id not approved for AI) is never touched."""
    agg = (r.get("aggregation") or "count").lower()
    if not r.get("expression") and ((agg == "count" and key in ("sole", "part")) or (agg == "count_distinct" and key == "sole")):
        conds0 = _conditions(r)
        return f"COUNT(CASE WHEN {' AND '.join(conds0)} THEN 1 END)" if conds0 else "COUNT(*)"
    x = r.get("expression") or r["column_name"]
    conds = []
    for f in r.get("filters") or []:
        if f["op"] == "is_null":
            conds.append(f"{f['column']} IS NULL")
        elif f["op"] == "is_not_null":
            conds.append(f"{f['column']} IS NOT NULL")
        elif f["op"] == "in":
            conds.append(f"{f['column']} IN ({', '.join(_literal(v) for v in f['value'])})")
        else:
            conds.append(f"{f['column']} {'<>' if f['op'] in ('<>', '!=') else f['op']} {_literal(f['value'])}")
    if conds:
        x = f"CASE WHEN {' AND '.join(conds)} THEN {x} END"
    return f"COUNT(DISTINCT {x})" if agg == "count_distinct" else f"{agg.upper()}({x})"


def _conditions(r: Dict[str, Any]) -> List[str]:
    conds = []
    for f in r.get("filters") or []:
        if f["op"] == "is_null":
            conds.append(f"{f['column']} IS NULL")
        elif f["op"] == "is_not_null":
            conds.append(f"{f['column']} IS NOT NULL")
        elif f["op"] == "in":
            conds.append(f"{f['column']} IN ({', '.join(_literal(v) for v in f['value'])})")
        else:
            conds.append(f"{f['column']} {'<>' if f['op'] in ('<>', '!=') else f['op']} {_literal(f['value'])}")
    return conds


def apply_row_count_rule(tenant_id: str, actor: str = "system:row_count_rule") -> List[str]:
    """metrics published before the rule -- COUNT(DISTINCT <whole key>) / COUNT(<key column>) without filters
    become COUNT(*): the same number, no identifier needed. Idempotent; journalled."""
    import re as _re
    import metrics
    done = []
    for m in database.fetch_all("SELECT metric_id, metric_name, sql_expression, base_table_id FROM metric_metadata "
                                "WHERE tenant_id = :t AND active_flag = TRUE", {"t": tenant_id}):
        mm = _re.match(r"^\s*COUNT\(\s*(DISTINCT\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*\)\s*$", m["sql_expression"] or "", _re.I)
        if not mm:
            continue
        key = _key_column(tenant_id, m["base_table_id"], mm.group(2))
        if (mm.group(1) and key == "sole") or (not mm.group(1) and key in ("sole", "part")):
            metrics.update_metric(m["metric_id"], tenant_id, sql_expression="COUNT(*)")
            done.append(f"{m['metric_name']}: {m['sql_expression']} -> COUNT(*)")
    if done:
        import engagement
        engagement.record(tenant_id, "decision", "Record-count metrics no longer need an identifier column: "
                          + "; ".join(done) + ".", source_key=f"row_count_rule:{datetime.now(timezone.utc).isoformat()}",
                          actor=actor, details={"changed": done})
    return done


def _table_id(tenant_id: str, connection_id: str, table_name: Optional[str]) -> Optional[str]:
    if not table_name:
        return None
    r = database.fetch_one("SELECT table_id FROM table_metadata WHERE tenant_id = :t AND connection_id = :c "
                           "AND lower(table_name) = lower(:n) AND active_flag = TRUE", {"t": tenant_id, "c": connection_id,
                                                                                        "n": table_name})
    return r["table_id"] if r else None


def _term(tenant_id: str, r: Dict[str, Any], table_id: Optional[str], actor: str) -> tuple:
    """-> (glossary_id, created?) -- an existing term of the same name is LINKED, never overwritten."""
    import semantic
    ex = database.fetch_one("SELECT glossary_id FROM business_glossary WHERE tenant_id = :t AND lower(term) = lower(:x)",
                            {"t": tenant_id, "x": r["term"]})
    if ex:
        return ex["glossary_id"], False
    gid = semantic.add_glossary_term(tenant_id, r["term"], r["definition"] or r["term"], synonyms=r.get("synonyms"),
                                     related_table_id=table_id, related_column_name=r.get("column_name"),
                                     applies_to="column" if r.get("column_name") else "table")
    semantic.confirm_glossary_term(gid, actor=actor)
    return gid, True


def publish(tenant_id: str, connection_id: str, actor: str) -> Dict[str, Any]:
    import business_rules
    import engagement
    import metrics
    import semantic
    st = next((s for s in status(tenant_id) if s["connection_id"] == connection_id), None)
    if not st:
        raise ValueError("nothing drafted for this connection")
    if st["open_important_questions"]:
        raise ValueError(f"{st['open_important_questions']} important question(s) for this connection are still open "
                         f"-- answer them first (Business Understanding page)")
    if st["undecided"]:
        raise ValueError(f"{st['undecided']} item(s) are not decided yet -- confirm or reject each first")
    out = {"terms_created": 0, "terms_linked_existing": 0, "links": 0, "metrics": 0, "metrics_latest_per_key": 0,
           "rules": 0, "skipped": []}
    for r in items(tenant_id, connection_id):
        if r["decision"] != "confirmed" or r["published_at"]:
            continue
        ref: Dict[str, Any] = {}
        try:
            tid = _table_id(tenant_id, connection_id, r.get("table_name"))
            gid, created = _term(tenant_id, r, tid, actor)
            ref["glossary_id"] = gid
            out["terms_created" if created else "terms_linked_existing"] += 1
            if tid:
                semantic.propose_glossary_mapping(tenant_id, gid, tid, r.get("column_name"), source="llm",
                                                  confidence=1.0, reason="signed off in 'Your business vocabulary'",
                                                  actor=actor)
                m = database.fetch_one("SELECT mapping_id, status FROM glossary_term_mapping WHERE tenant_id = :t AND "
                                       "glossary_id = :g AND table_id = :x AND column_name IS NOT DISTINCT FROM :c",
                                       {"t": tenant_id, "g": gid, "x": tid, "c": r.get("column_name")})
                if m and m["status"] == "pending":
                    semantic.confirm_glossary_mapping(m["mapping_id"], tenant_id, actor=actor)
                if m:
                    ref["mapping_id"] = m["mapping_id"]
                    out["links"] += 1
            if r["kind"] == "measure" and tid:
                expr = metric_expression(r, key=_key_column(tenant_id, tid, r.get("column_name")))
                twin = _same_formula_metric(tenant_id, tid, expr)
                if metrics.metric_name_exists(tenant_id, r["term"]):
                    out["skipped"].append(f"metric '{r['term']}' already exists -- linked by its term only")
                elif twin:  # never a second metric with the same table and formula under another name
                    ref["metric_id"] = twin["metric_id"]
                    out.setdefault("metrics_reused", []).append(f"'{r['term']}' = existing '{twin['metric_name']}'")
                else:
                    mid = metrics.create_metric(tenant_id, r["term"], business_description=r["definition"],
                                                business_definition=r["definition"], sql_expression=expr,
                                                base_table_id=tid, aggregation_method=r.get("aggregation"),
                                                synonyms=r.get("synonyms"), is_reviewed=False, metric_source="llm")
                    metrics.confirm_metric(mid, tenant_id, reviewed_by=actor)
                    if r.get("latest_per"):  # the facts layer computes "latest row per key" now
                        metrics.update_metric(mid, tenant_id, latest_per=r["latest_per"])
                        out["metrics_latest_per_key"] += 1
                    ref["metric_id"] = mid
                    out["metrics"] += 1
            if r["kind"] == "condition" and tid:
                conds = [{"column": f["column"], "operator": RULE_OPS[f["op"]], "value": f.get("value")}
                         for f in r.get("filters") or []]
                rid = business_rules.create_business_rule(tenant_id, gid, tid, r["term"], conds,
                                                          description=r["definition"], actor=actor)
                ref["rule_id"] = rid
                out["rules"] += 1
            database.execute("UPDATE vocabulary_draft SET published_at = now(), published_ref = CAST(:ref AS JSONB) "
                             "WHERE draft_id = :d", {"ref": json.dumps(ref), "d": r["draft_id"]})
        except Exception as exc:  # noqa: BLE001 -- one item failing is reported with its reason; the rest publish
            out["skipped"].append(f"'{r['term']}': {str(exc).splitlines()[0][:200]}")
    name = st["connection_name"]
    engagement.record(
        tenant_id, "problem" if out["skipped"] else "outcome",
        f"The business vocabulary for {name} was signed off and published: {out['terms_created']} new term(s), "
        f"{out['terms_linked_existing']} linked to existing terms, {out['links']} link(s) to the data, {out['metrics']} "
        f"metric(s) ({out['metrics_latest_per_key']} using the latest row per item), "
        f"{out['rules']} business rule(s); {st['rejected']} item(s) rejected"
        + (f"; {len(out['skipped'])} not published: {'; '.join(out['skipped'][:5])}" if out["skipped"] else "") + ".",
        source_key=f"signoff_publish:{connection_id}:{datetime.now(timezone.utc).isoformat()}",
        step_id="vocabulary_signoff", connection_id=connection_id, actor=actor, details=out)
    return out


# ---------------------------------------------------------------------------
# Workbook
# ---------------------------------------------------------------------------
def write_template(tenant_id: str, path: str) -> int:
    from openpyxl import Workbook
    from openpyxl.styles import Font
    from openpyxl.worksheet.datavalidation import DataValidation
    wb = Workbook()
    ws = wb.active
    ws.title = SHEET
    ws.append(HEADERS)
    for c in ws[1]:
        c.font = Font(bold=True)
    n = 0
    for r in items(tenant_id):
        if r["published_at"]:
            continue
        ws.append([r["draft_id"], r["connection_name"], r["kind"], r["term"], r["definition"], r["synonyms"],
                   r["formula"], r.get("check_result") or r.get("check_error"), "; ".join(r["attention"] + r["notes"]),
                   {"confirmed": "confirm", "rejected": "reject"}.get(r["decision"] or ""), r.get("decision_reason")])
        n += 1
    dv = DataValidation(type="list", formula1='"confirm,reject"', allow_blank=True)
    ws.add_data_validation(dv)
    dv.add(f"J2:J{max(n + 1, 2)}")
    for col, width in zip("ABCDEFGHIJK", (14, 26, 11, 30, 70, 40, 50, 22, 45, 11, 40)):
        ws.column_dimensions[col].width = width
    notes = wb.create_sheet("How to sign off")
    for line in ("Your business vocabulary -- review it, then sign it off.",
                 "Rows that need your attention come first in each connection.",
                 "You may edit 'term', 'definition' and 'synonyms' (comma-separated) -- the original is kept.",
                 "decision: 'confirm' or 'reject'. A reject needs a 'reason' (recorded, so it is not proposed again).",
                 "Blank = not decided yet. An item whose formula fails, or without a definition, cannot be confirmed "
                 "until it is fixed or rejected.",
                 "Important open questions are answered on the Business Understanding page."):
        notes.append([line])
    wb.save(path)
    return n


def apply_template(tenant_id: str, path: str, actor: str) -> Dict[str, Any]:
    from openpyxl import load_workbook
    ws = load_workbook(path, read_only=True, data_only=True)[SHEET]
    rows = list(ws.iter_rows(values_only=True))
    idx = {str(h).strip(): i for i, h in enumerate(rows[0]) if h}
    out = {"edited": 0, "confirmed": 0, "rejected": 0, "blank": 0, "failed": []}
    for row in rows[1:]:
        did = row[idx["draft_id"]] if idx.get("draft_id") is not None else None
        if not did:
            continue
        try:
            if edit(tenant_id, did, actor, **{k: row[idx[k]] for k in EDITABLE if k in idx}):
                out["edited"] += 1
            d = str(row[idx["decision"]] or "").strip().lower()
            if not d:
                out["blank"] += 1
                continue
            cur = _row(tenant_id, did)["decision"]
            if {"confirm": "confirmed", "reject": "rejected"}.get(d) == cur:
                continue
            decide(tenant_id, did, d, actor, reason=row[idx["reason"]] if "reason" in idx else None)
            out["confirmed" if d == "confirm" else "rejected"] += 1
        except ValueError as exc:
            out["failed"].append(f"{did}: {exc}")
    return out


def apply_latest_rules(tenant_id: str) -> Dict[str, Any]:
    """a metric published before the facts layer could compute "latest row per key" (it was kept from answering)
    gets its rule and becomes answerable -- from the SIGNED-OFF draft item it was published from. Idempotent."""
    import metrics
    done = []
    for r in database.fetch_all("SELECT term, latest_per, published_ref FROM vocabulary_draft WHERE tenant_id = :t "
                                "AND published_at IS NOT NULL AND latest_per IS NOT NULL", {"t": tenant_id}):
        mid = (r["published_ref"] or {}).get("metric_id")
        m = database.fetch_one("SELECT latest_per, ai_eligible FROM metric_metadata WHERE metric_id = :m AND tenant_id = :t",
                               {"m": mid, "t": tenant_id}) if mid else None
        if m and (m["latest_per"] != r["latest_per"] or not m["ai_eligible"]):
            metrics.update_metric(mid, tenant_id, latest_per=r["latest_per"], ai_eligible=True)
            done.append(r["term"])
    return {"updated": done}


def gate(tenant_id: str) -> Dict[str, Any]:
    """(Block 5): the pipeline's sign-off pause. Ready only when no important question is open and
    every drafted connection is fully decided and every confirmed item published -- by a PERSON, on the page, the
    workbook or the CLI (the run never signs anything off by itself)."""
    st = status(tenant_id)
    open_q = int(database.fetch_one("SELECT count(*) AS n FROM consultant_question WHERE tenant_id = :t AND status = 'open' "
                                    "AND impact = 'high'", {"t": tenant_id})["n"])
    waiting = [s for s in st if s["undecided"] or s["confirmed"] > s["published"]]
    lines = []
    if open_q:
        lines.append(f"{open_q} important question(s) are open -- answer them on the Business Understanding page.")
    for s in waiting:
        lines.append(f"{s['connection_name']}: {s['undecided']} item(s) to decide, "
                     f"{s['confirmed'] - s['published']} confirmed but not yet published.")
    if not st:
        lines.append("No vocabulary was drafted (the consultant found no measures or dimensions) -- nothing to sign off.")
    return {"ready": not open_q and not waiting, "lines": lines, "connections": st, "open_questions": open_q}


WORKBOOK_NAME = "vocabulary_signoff.xlsx"  # the pause's own workbook, like the other review steps


def gate_cycle(tenant_id: str, actor: str, workbook_path: str) -> Dict[str, Any]:
    """the sign-off pause, like the other review steps: (1) if the person returned the workbook,
    apply it (their decisions and edits) and publish every connection that is now fully decided with no important
    question open -- returning the workbook IS their sign-off; the file is then set aside so it is never applied twice;
    (2) check the gate; (3) still waiting -> write a FRESH workbook for what is left and say where it is."""
    import os
    from datetime import datetime as _dt
    applied = published = None
    set_aside_problem = None
    if workbook_path and os.path.exists(workbook_path):
        applied = apply_template(tenant_id, workbook_path, actor)
        done = os.path.join(os.path.dirname(workbook_path),
                            f"vocabulary_signoff.applied-{_dt.now().strftime('%Y%m%d-%H%M%S')}.xlsx")
        try:
            os.replace(workbook_path, done)
        except OSError as exc:
            # on Windows a workbook still OPEN IN EXCEL cannot be renamed. That must not fail the
            # sign-off: the decisions are already applied, and applying the same workbook again changes nothing.
            set_aside_problem = (f"could not set the workbook aside ({exc.__class__.__name__}) -- is it still open in "
                                 f"Excel? Harmless: its decisions are applied; close it before the next run.")
        published = []
        for st in status(tenant_id):
            if st["undecided"] == 0 and st["confirmed"] > st["published"] and st["open_important_questions"] == 0:
                try:
                    publish(tenant_id, st["connection_id"], actor)
                    published.append(st["connection_name"])
                except ValueError as exc:
                    published.append(f"{st['connection_name']} NOT published: {exc}")
    g = gate(tenant_id)
    wrote = None
    if not g["ready"] and workbook_path:
        try:
            os.makedirs(os.path.dirname(workbook_path), exist_ok=True)
            write_template(tenant_id, workbook_path)
            wrote = workbook_path
        except OSError as exc:  # the file is open in Excel -- say so instead of failing the step
            set_aside_problem = (f"could not write a fresh workbook ({exc.__class__.__name__}) -- close it in Excel "
                                 f"and run again, or use the 'Your Business Vocabulary' page.")
    return {**g, "applied": applied, "published": published, "workbook": wrote, "warning": set_aside_problem}


def _same_formula_metric(tenant_id: str, table_id: str, expression: str) -> Optional[Dict[str, Any]]:
    """an existing ACTIVE metric on the same table with the same formula (whitespace/case-insensitive)."""
    norm = " ".join(expression.lower().split())
    for m in database.fetch_all("SELECT metric_id, metric_name, sql_expression FROM metric_metadata WHERE tenant_id = :t "
                                "AND base_table_id = :b AND active_flag = TRUE", {"t": tenant_id, "b": table_id}):
        if " ".join(str(m["sql_expression"] or "").lower().split()) == norm:
            return dict(m)
    return None


def missing_tables() -> List[str]:
    return [t for t in REQUIRED if not database.fetch_one("SELECT to_regclass(:t) AS x", {"t": f"public.{t}"})["x"]]


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="Sign off the business vocabulary (DECISIONS.md #287, Phase 2 Block 4).")
    p.add_argument("cmd", choices=["status", "template", "apply", "confirm-all", "publish", "gate", "latest-rules", "row-counts"])
    p.add_argument("--workbook", help="gate: the pause's workbook -- applied if returned, written fresh while waiting (#300)")
    p.add_argument("--tenant-id", required=True)
    p.add_argument("--connection-id")
    p.add_argument("--output")
    p.add_argument("--file")
    p.add_argument("--actor")
    a = p.parse_args(argv)
    miss = missing_tables()
    if miss:
        print(f"ERROR: table(s) {', '.join(miss)} missing -- run apply_schema.py with the current sql/schema.sql first.")
        return 2
    if a.cmd in ("apply", "confirm-all", "publish") and not a.actor:
        p.error("--actor is required: every decision records who made it")
    try:
        if a.cmd == "row-counts":
            r = apply_row_count_rule(a.tenant_id)
            print(f"{len(r)} record-count metric(s) now use COUNT(*):" + "".join(f"\n  {x}" for x in r))
            return 0
        if a.cmd == "latest-rules":
            r = apply_latest_rules(a.tenant_id)
            print(f"{len(r['updated'])} metric(s) now use their 'latest row per key' rule: {', '.join(r['updated']) or '-'}")
            return 0
        if a.cmd == "gate":  # exit 0 = signed off, continue; exit 4 = waiting for people
            if a.workbook:  # the full cycle, as the runners use it
                if not a.actor:
                    p.error("gate --workbook needs --actor: applying a workbook records who decided")
                g = gate_cycle(a.tenant_id, a.actor, a.workbook)
                if g["applied"]:
                    r = g["applied"]
                    print(f"Workbook applied: {r['edited']} edited, {r['confirmed']} confirmed, {r['rejected']} rejected, "
                          f"{r['blank']} left blank, {len(r['failed'])} refused.")
                    for f in r["failed"][:20]:
                        print(f"    refused: {f}")
                for pub in g["published"] or []:
                    print(f"Published: {pub}")
                if g["workbook"]:
                    print(f"Workbook for your review: {g['workbook']}")
                if g.get("warning"):
                    print(f"NOTE: {g['warning']}")
            else:
                g = gate(a.tenant_id)
            for line in g["lines"]:
                print(line)
            print("SIGNED OFF -- continuing." if g["ready"] else "WAITING for the sign-off.")
            return 0 if g["ready"] else 4
        if a.cmd == "status":
            for s in status(a.tenant_id):
                print(f"{s['connection_name']}: {s['items']} item(s) -- {s['confirmed']} confirmed, {s['rejected']} rejected, "
                      f"{s['undecided']} undecided ({s['need_attention']} need attention), {s['published']} published; "
                      f"{s['open_important_questions']} important question(s) open")
        elif a.cmd == "template":
            print(f"Wrote {write_template(a.tenant_id, a.output)} item(s) to {a.output}")
        elif a.cmd == "apply":
            r = apply_template(a.tenant_id, a.file, a.actor)
            print(f"{r['edited']} edited, {r['confirmed']} confirmed, {r['rejected']} rejected, {r['blank']} left blank, "
                  f"{len(r['failed'])} refused")
            for f in r["failed"][:20]:
                print(f"    refused: {f}")
            return 3 if r["failed"] else 0
        elif a.cmd == "confirm-all":
            r = confirm_all(a.tenant_id, a.connection_id, a.actor)
            print(f"{r['confirmed']} confirmed; {len(r['need_attention'])} need attention first: {', '.join(r['need_attention'])}")
        elif a.cmd == "publish":
            r = publish(a.tenant_id, a.connection_id, a.actor)
            print(json.dumps(r, indent=1))
    except ValueError as exc:
        print(f"NOT DONE: {exc}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
