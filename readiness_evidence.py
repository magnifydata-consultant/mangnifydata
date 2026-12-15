"""
readiness_evidence.py: SAR-17 part 2 -- the evidence for all 47 conditions, for the WHOLE TENANT,
as it stood at the evidence cut-off.

collect(tenant, cutoff) -> {"inputs": {condition_id: input}, "scope": [...], "snapshot": {...}}

  * Scope: every SOURCE connection with active tables is included; target connections are excluded (they are
    not evidence about the source data); a connection whose catalog or profiles are stale or missing is marked
    "incompletely assessed". No connection gets a result of its own -- counts are tenant-wide with drill-down.
  * Freshness: catalog facts count for 30 days after the connection's latest discovery (the latest update of
    its table records -- the discovery run rewrites them), profiles 30 days after each table's latest profile, rule
    runs 30 days; MagnifyData-managed facts (owners, stewards, domains, classes, rule approvals, issues, connection
    settings, logins) are read as they stand at the cut-off -- the cut-off is taken at the start of the generation and
    the snapshot is stored with the assessment (F3). Coverage conditions (T1.1, T2.1) count only fresh profiles;
    result conditions over a population with stale evidence are Not assessable, naming what is stale.
  * Capability (F4): keys and comments count only for engines the capability map marks supported; unsupported ->
    metadata_not_exposed, unknown -> missing_measurement.
  * Suggestions never count as met; a person's rejection of a personal-data finding counts as a review (F5).
  * Declarations are the register's current answers; expired ones are review due.
Pure reading: no writes, no model.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

import database
import evidence_description
import question_register
import readiness

WINDOW = 30
SEVERE = ("high", "critical")


def _name(t: Dict[str, Any]) -> str:
    return f"{t['connection_name'] or t['connection_id']}/{t['table_name']}"


def _human(actor: Optional[str]) -> bool:
    return bool(actor) and not str(actor).startswith("system:")


def _approved_by_person(r: Dict[str, Any]) -> bool:
    import doc_evidence   # the same calculation SAR-14 shows
    return doc_evidence.approval_state(r["status"], r["reviewed_by"], True) in doc_evidence.PERSON_APPROVALS


def _dt(v: Any) -> Optional[datetime]:
    return v if isinstance(v, datetime) else None


def collect(tenant_id: str, cutoff: datetime) -> Dict[str, Any]:
    p = {"t": tenant_id}
    old = cutoff - timedelta(days=WINDOW)
    conns = database.fetch_all(
        "SELECT c.connection_id, c.connection_name, c.type, upper(COALESCE(c.connection_role, 'SOURCE')) AS role, "
        "(SELECT max(t.updated_at) FROM table_metadata t WHERE t.connection_id = c.connection_id AND t.active_flag) "
        "AS discovered_at, (SELECT count(*) FROM table_metadata t WHERE t.connection_id = c.connection_id AND "
        "t.active_flag) AS n FROM connection_metadata c WHERE c.tenant_id = :t ORDER BY c.connection_name", p)
    sources = [c for c in conns if c["role"] == "SOURCE" and c["n"]]
    src_ids = [c["connection_id"] for c in sources]
    family: Dict[str, Optional[str]] = {}
    for c in sources:
        try:
            import engines.registry as registry
            family[c["connection_id"]] = registry.resolve(c["type"]).family
        except Exception:
            family[c["connection_id"]] = None
    tables = database.fetch_all(
        "SELECT t.table_id, t.table_name, t.connection_id, c.connection_name, t.comments, t.data_owner, "
        "t.data_steward, t.business_domain, t.classification FROM table_metadata t JOIN "
        "connection_metadata c ON c.connection_id = t.connection_id WHERE t.tenant_id = :t AND t.active_flag IS TRUE "
        "AND upper(COALESCE(c.connection_role, 'SOURCE')) = 'SOURCE' ORDER BY c.connection_name, t.table_name", p)
    tid = {t["table_id"]: t for t in tables}
    n = len(tables)
    stale_cat = sorted(c["connection_name"] or c["connection_id"] for c in sources
                       if not _dt(c["discovered_at"]) or c["discovered_at"] < old)

    prof = {}
    for r in database.fetch_all(
            "SELECT DISTINCT ON (table_id) table_id, run_id, row_count, duplicate_rows, profiled_at FROM table_profile "
            "WHERE tenant_id = :t AND profiled_at <= :cut ORDER BY table_id, profiled_at DESC", {**p, "cut": cutoff}):
        prof[r["table_id"]] = r
    fresh = {k for k, r in prof.items() if k in tid and r["profiled_at"] >= old}
    stale_prof = sorted(_name(tid[k]) for k in prof if k in tid and k not in fresh)
    unprof = sorted(_name(t) for t in tables if t["table_id"] not in prof)

    cols = database.fetch_all(
        "SELECT cm.table_id, cm.column_name, cm.nullable, cm.is_primary_key, cm.source_comment, sc.pii_category, "
        "sc.is_reviewed, sc.reviewed_by FROM column_metadata cm LEFT JOIN semantic_column_metadata sc ON "
        "sc.table_id = cm.table_id AND sc.column_name = cm.column_name WHERE cm.table_id IN (SELECT table_id FROM "
        "table_metadata WHERE tenant_id = :t AND active_flag IS TRUE) ORDER BY cm.table_id, cm.column_name", p)
    cols = [c for c in cols if c["table_id"] in tid]

    def cap_reason(meta: str) -> Tuple[List[str], List[str]]:
        bad = {"unsupported": [], "unknown": []}
        for c in sources:
            state = readiness.engine_capability(family[c["connection_id"]])[meta]
            if state != "supported":
                bad[state].append(c["connection_name"] or c["connection_id"])
        return (["metadata_not_exposed"] if bad["unsupported"] else []) + \
            (["missing_measurement"] if bad["unknown"] else []), bad["unsupported"] + bad["unknown"]

    def frac(num_items, den_items, reasons=None, items=None, **extra):
        out = {"numerator": len(num_items), "denominator": len(den_items), "reasons": list(reasons or []),
               "items": sorted(items if items is not None else set(den_items) - set(num_items))}
        out.update(extra)
        return out

    I: Dict[str, Dict[str, Any]] = {}
    all_names = [_name(t) for t in tables]
    fresh_names = [_name(tid[k]) for k in fresh]
    # ---------------- trusted integrated data
    for cid in ("T1.1", "T2.1"):
        I[cid] = frac(fresh_names, all_names, items=sorted(set(all_names) - set(fresh_names)))
    key_reason, key_conns = cap_reason("primary_keys")
    keyed = sorted({_name(tid[c["table_id"]]) for c in cols if c["is_primary_key"]})
    for cid in ("T1.2", "T2.2", "T3.4"):
        reasons = list(key_reason) + (["stale_evidence"] if stale_cat else [])
        I[cid] = frac(keyed, all_names, reasons, items=(key_conns + stale_cat) if reasons else None)
    rels = database.fetch_all(
        "SELECT source_table_id, target_table_id, relationship_type, is_reviewed FROM table_relationship_metadata "
        "WHERE tenant_id = :t AND active_flag IS TRUE", p)
    pairs: Dict[Tuple[str, str], bool] = {}
    for r in rels:
        if r["source_table_id"] in tid and r["target_table_id"] in tid and r["source_table_id"] != r["target_table_id"]:
            key = tuple(sorted((r["source_table_id"], r["target_table_id"])))
            ok = str(r["relationship_type"] or "").lower().startswith("foreign key") or bool(r["is_reviewed"])
            pairs[key] = pairs.get(key, False) or ok
    def pname(k):
        return f"{_name(tid[k[0]])} -- {tid[k[1]]['table_name']}"
    I["T1.3"] = {"count": sum(1 for v in pairs.values() if v), "population": n * (n - 1) // 2 if n >= 2 else 0,
                 "reasons": ["stale_evidence"] if stale_cat else [],
                 "items": sorted(pname(k) for k, v in pairs.items() if not v)}
    I["T2.4"] = frac([k for k, v in pairs.items() if v], list(pairs), ["stale_evidence"] if stale_cat else [],
                     items=sorted(pname(k) for k, v in pairs.items() if not v))
    dup_known = [k for k in fresh if prof[k]["duplicate_rows"] is not None]
    dup_missing = sorted(_name(tid[k]) for k in fresh if prof[k]["duplicate_rows"] is None)
    I["T2.3"] = frac([k for k in dup_known if prof[k]["duplicate_rows"] > 0], dup_known,
                     ["missing_measurement"] if dup_missing else [],
                     items=dup_missing or sorted(_name(tid[k]) for k in dup_known if prof[k]["duplicate_rows"] > 0))
    I["T2.3"]["numerator"], I["T2.3"]["denominator"] = (
        sum(1 for k in dup_known if prof[k]["duplicate_rows"] > 0), len(dup_known))
    # required columns: a NOT NULL constraint, or an in-use not-null rule approved by a person (counted once)
    rules = database.fetch_all(
        "SELECT rule_id, table_id, column_name, rule_type, status, owner, reviewed_by FROM dq_rule WHERE tenant_id = :t "
        "AND active_flag IS TRUE AND status NOT IN ('rejected', 'inactive')", p)
    rules = [r for r in rules if r["table_id"] in tid]
    human = [r for r in rules if _approved_by_person(r)]
    required = {(c["table_id"], c["column_name"]) for c in cols if c["nullable"] is False}
    required |= {(r["table_id"], r["column_name"]) for r in human if str(r["rule_type"]).upper() == "NOT_NULL"
                 and r["column_name"]}
    req_fresh = sorted(rc for rc in required if rc[0] in fresh)
    req_stale = sorted({_name(tid[rc[0]]) for rc in required if rc[0] in prof and rc[0] not in fresh})
    nulls = {}
    if req_fresh:
        for r in database.fetch_all(
                "SELECT table_id, column_name, attribute_value FROM profiling_results WHERE tenant_id = :t AND "
                "attribute_id = 'null_count' AND run_id = ANY(:runs)",
                {**p, "runs": list({prof[k]["run_id"] for k in fresh})}):
            nulls[(r["table_id"], r["column_name"])] = r["attribute_value"]
    empty_tables = sorted({_name(tid[rc[0]]) for rc in req_fresh if not prof[rc[0]]["row_count"]})
    no_count = sorted(f"{_name(tid[rc[0]])}.{rc[1]}" for rc in req_fresh
                      if prof[rc[0]]["row_count"] and nulls.get(rc) in (None, ""))
    with_rows = [rc for rc in req_fresh if prof[rc[0]]["row_count"]]
    zero = [rc for rc in with_rows if str(nulls.get(rc)).strip() in ("0", "0.0")]
    reasons = (["stale_evidence"] if req_stale else []) + (["missing_measurement"] if empty_tables or no_count else [])
    I["T2.5"] = frac(zero, with_rows, reasons,
                     items=(req_stale + empty_tables + no_count) if reasons else
                     sorted(f"{_name(tid[rc[0]])}.{rc[1]} ({nulls.get(rc)} empty)" for rc in with_rows if rc not in zero))
    covered = sorted({_name(tid[r["table_id"]]) for r in human})
    I["T3.1"] = frac(covered, all_names)
    runs = {r["rule_id"]: r["at"] for r in database.fetch_all(
        "SELECT rule_id, max(COALESCE(completed_at, started_at)) AS at FROM dq_rule_execution WHERE tenant_id = :t "
        "AND status = 'success' AND COALESCE(completed_at, started_at) <= :cut GROUP BY rule_id", {**p, "cut": cutoff})}
    ran = [r["rule_id"] for r in human if _dt(runs.get(r["rule_id"])) and runs[r["rule_id"]] >= old]
    I["T3.2"] = frac(ran, [r["rule_id"] for r in human],
                     items=sorted(f"{_name(tid[r['table_id']])}: {r['rule_id']}" for r in human
                                  if r["rule_id"] not in ran))
    issues = database.fetch_all(
        "SELECT i.issue_id, i.severity, i.owner, r.table_id FROM dq_issue i JOIN dq_rule r ON r.rule_id = i.rule_id "
        "WHERE i.tenant_id = :t AND i.status NOT IN ('resolved', 'dismissed') AND i.created_at <= :cut", {**p, "cut": cutoff})
    issues = [i for i in issues if i["table_id"] in tid]
    severe = [i for i in issues if str(i["severity"]).lower() in SEVERE]
    I["T3.3"] = {"count": len(severe), "population": len(issues), "items": sorted(i["issue_id"] for i in severe)}
    # ---------------- semantic layer
    tc_reason, tc_conns = cap_reason("table_comments")
    cc_reason, cc_conns = cap_reason("column_comments")
    tab_doc = [_name(t) for t in tables if (t["comments"] or "").strip()]
    col_all = [f"{_name(tid[c['table_id']])}.{c['column_name']}" for c in cols]
    col_doc = [f"{_name(tid[c['table_id']])}.{c['column_name']}" for c in cols if (c["source_comment"] or "").strip()]
    for cid in ("S1.1", "S2.1", "S3.1"):
        r = list(tc_reason) + (["stale_evidence"] if stale_cat else [])
        I[cid] = frac(tab_doc, all_names, r, items=(tc_conns + stale_cat) if r else None)
    for cid in ("S1.2", "S2.2", "S3.2"):
        r = list(cc_reason) + (["stale_evidence"] if stale_cat else [])
        I[cid] = frac(col_doc, col_all, r, items=(cc_conns + stale_cat) if r else None)
    code_cols = [c for c in cols if len(evidence_description.parse_code_labels(c["source_comment"])) >= 2
                 and not (c["pii_category"] or "").strip()]
    distinct = {}
    if code_cols and fresh:
        for r in database.fetch_all(
                "SELECT table_id, column_name, attribute_value FROM profiling_results WHERE tenant_id = :t AND "
                "attribute_id = 'distinct_values' AND run_id = ANY(:runs)",
                {**p, "runs": list({prof[k]["run_id"] for k in fresh})}):
            distinct[(r["table_id"], r["column_name"])] = r["attribute_value"]
    checked, conflicts = [], []
    for c in code_cols:
        key = (c["table_id"], c["column_name"])
        if c["table_id"] in fresh and distinct.get(key):
            import json as _json
            try:
                vals = _json.loads(distinct[key])
            except (TypeError, ValueError):
                continue
            checked.append(key)
            res = evidence_description.check_labels(evidence_description.parse_code_labels(c["source_comment"]), vals)
            if res["unlabelled"]:
                conflicts.append(key)
    def cn(k):
        return f"{_name(tid[k[0]])}.{k[1]}"
    eligible = [(c["table_id"], c["column_name"]) for c in code_cols]
    I["S2.3"] = frac([cn(k) for k in checked], [cn(k) for k in eligible])
    I["S2.4"] = frac([cn(k) for k in conflicts], [cn(k) for k in checked], items=[cn(k) for k in conflicts])
    I["S3.3"] = {"all_numerator": len(checked), "all_denominator": len(eligible), "none_count": len(conflicts),
                 "items": sorted({cn(k) for k in eligible if k not in checked} | {cn(k) for k in conflicts})}
    I["S3.4"] = {"reasons": ["no_evidence_source"]}
    # ---------------- governance (MagnifyData-managed: state at the cut-off; never metadata_not_exposed)
    def has(field):
        return [_name(t) for t in tables if (t[field] or "").strip()]
    for cid, field in (("G1.1", "data_owner"), ("G2.1", "data_owner"), ("G3.1", "data_owner"),
                       ("G1.2", "data_steward"), ("G2.2", "data_steward"), ("G3.2", "data_steward"),
                       ("G2.3", "business_domain"), ("G3.3", "business_domain")):
        I[cid] = frac(has(field), all_names)
    I["G2.4"] = frac([r["rule_id"] for r in human], [r["rule_id"] for r in rules],
                     items=sorted(f"{_name(tid[r['table_id']])}: {r['rule_id']} ({r['status']})" for r in rules
                                  if r not in human))
    I["G2.5"] = frac([r["rule_id"] for r in human if r["owner"]], [r["rule_id"] for r in human])
    I["G3.4"] = frac([i["issue_id"] for i in issues if i["owner"]], [i["issue_id"] for i in issues], complete=True)
    # ---------------- security and privacy
    import connections as conn_mod
    db_conns, stored, unenc = [], [], []
    for c in sources:
        d = conn_mod.describe(c["connection_id"], tenant_id)
        name = c["connection_name"] or c["connection_id"]
        if family[c["connection_id"]]:
            db_conns.append((name, str(d.get("tls") or "")))
        if d.get("credential_set"):
            stored.append(name)
            if not d.get("credential_encrypted"):
                unenc.append(name)
    I["P1.1"] = {"count": len(unenc), "population": len(stored), "complete": True, "items": sorted(unenc)}
    enc = [nme for nme, mode in db_conns if mode in ("require", "verify")]
    ver = [nme for nme, mode in db_conns if mode == "verify"]
    for cid in ("P1.2", "P2.1"):
        I[cid] = frac(enc, [x for x, _ in db_conns], complete=True)
    I["P3.1"] = frac(ver, [x for x, _ in db_conns], complete=True)
    classed = has("classification")   # (rubric v1.1): the ENFORCED class -- the highest of the table's columns
    for cid in ("P1.3", "P2.2", "P3.2"):
        I[cid] = frac(classed, all_names)
    rejected = {(r["table_id"], r["column_name"]) for r in database.fetch_all(
        "SELECT DISTINCT ON (table_id, column_name) table_id, column_name, decision FROM pii_review_event WHERE "
        "tenant_id = :t AND reviewed_at <= :cut ORDER BY table_id, column_name, reviewed_at DESC, event_id DESC",
        {**p, "cut": cutoff}) if r["decision"] == "rejected" and r["table_id"] in tid}
    confirmed = {(c["table_id"], c["column_name"]) for c in cols if (c["pii_category"] or "").strip()
                 and c["is_reviewed"] and _human(c["reviewed_by"])}
    open_sugg = {(c["table_id"], c["column_name"]) for c in cols if (c["pii_category"] or "").strip()
                 and not (c["is_reviewed"] and _human(c["reviewed_by"]))}
    complete = len(fresh) == n and n > 0
    I["P2.3"] = frac([cn(k) for k in confirmed | rejected], [cn(k) for k in confirmed | rejected | open_sugg],
                     complete=complete, items=sorted(cn(k) for k in open_sugg) if (confirmed | rejected | open_sugg)
                     else sorted(set(all_names) - set(fresh_names)))
    pii_tables = sorted({k[0] for k in confirmed})
    I["P2.4"] = frac([_name(tid[t]) for t in pii_tables if (tid[t]["classification"] or "").strip()],
                     [_name(tid[t]) for t in pii_tables], complete=complete)
    # declarations: the register's current answers
    answers = question_register.current_answers(tenant_id, None)
    refs = {r["topic_key"] + "|" + str(r["connection_id"]): r["question_ref"] for r in database.fetch_all(
        "SELECT topic_key, connection_id, question_ref FROM question_register WHERE tenant_id = :t", p)}

    def decl(topic, a, qr):
        state = "unanswered" if not a or a["kind"] == "dont_know" else ("review_due" if a["review_due"] else "answered")
        return {"state": state, "qr": qr, "answer": (a or {}).get("text")}
    for cid, topic in (("G3.5", "change.source_change_approval"), ("P3.3", "security.policy_and_risk_owner"),
                       ("P3.4", "privacy.jurisdictions_and_laws"), ("P3.6", "privacy.dpia_status")):
        I[cid] = decl(topic, answers.get(topic), refs.get(topic + "|None"))
    srcs = []
    for c in sources:
        a = question_register.current_answers(tenant_id, c["connection_id"]).get("security.encryption_at_rest_keys")
        d = decl("security.encryption_at_rest_keys", a, refs.get("security.encryption_at_rest_keys|"
                                                                    + c["connection_id"]))
        srcs.append({"id": c["connection_name"] or c["connection_id"], "state": d["state"], "qr": d["qr"]})
    I["P3.5"] = {"sources": srcs}
    if not tables:   # no in-scope table: nothing table-based can be shown -- the conditions see empty data
        pass
    # display-only -- non-required columns at least half empty (nulls only in v1); never affects a level
    all_nulls = {}
    if fresh:
        for r in database.fetch_all(
                "SELECT table_id, column_name, attribute_value FROM profiling_results WHERE tenant_id = :t AND "
                "attribute_id = 'null_count' AND run_id = ANY(:runs)",
                {**p, "runs": list({prof[k]["run_id"] for k in fresh})}):
            all_nulls[(r["table_id"], r["column_name"])] = r["attribute_value"]
    largely = []
    for c in cols:
        key = (c["table_id"], c["column_name"])
        if c["table_id"] not in fresh or key in required:
            continue
        rows_n = prof[c["table_id"]]["row_count"]
        if not rows_n:
            largely.append({"Column": f"{_name(tid[c['table_id']])}.{c['column_name']}", "Empty share": "--",
                            "Note": "not assessable: the table has no rows"})
            continue
        try:
            share = float(all_nulls.get(key)) / float(rows_n)
        except (TypeError, ValueError):
            continue
        if share >= 0.5:
            largely.append({"Column": f"{_name(tid[c['table_id']])}.{c['column_name']}",
                            "Empty share": f"{round(share * 100, 1)}%",
                            "Note": "Largely empty -- an observation, not a requirement"})
    scope = []
    for c in conns:
        name = c["connection_name"] or c["connection_id"]
        if c["role"] != "SOURCE":
            scope.append({"Connection": name, "State": "excluded", "Reason": "not a source connection"})
        elif not c["n"]:
            scope.append({"Connection": name, "State": "incompletely assessed", "Reason": "no tables discovered"})
        else:
            gaps = []
            if name in stale_cat:
                gaps.append(f"catalog older than {WINDOW} days")
            if any(x.startswith(name + "/") for x in unprof):
                gaps.append("tables not profiled")
            if any(x.startswith(name + "/") for x in stale_prof):
                gaps.append(f"profiles older than {WINDOW} days")
            scope.append({"Connection": name, "State": "incompletely assessed" if gaps else "included",
                          "Reason": "; ".join(gaps) or None})
    snapshot = {"tables": n, "fresh_profiles": len(fresh), "stale_profiles": stale_prof, "unprofiled": unprof,
                "stale_catalog": stale_cat, "sources": src_ids,
                "managed_values": {_name(t): {k: t[k] for k in ("data_owner", "data_steward", "business_domain",
                                                                 "classification")} for t in tables},
                "rules_human_approved": sorted(r["rule_id"] for r in human),
                "connections": [{"connection": x, "tls": m} for x, m in db_conns], "logins_stored": sorted(stored)}
    return {"inputs": I, "scope": scope, "snapshot": snapshot, "largely_empty": sorted(largely, key=lambda x: x["Column"])}
