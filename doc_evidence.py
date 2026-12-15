"""
doc_evidence.py -- (phase 4a.2): the EVIDENCE a document's numbers come from, read from the
metadata store for one connection and returned as doc_model.Fact snapshots -- each with its label, unit, scope, time
and source (table, and the profiling run or rules version where there is one).

Labels follow what the evidence is: the catalog's structure, comments, owners and declared
relationships are OBSERVED; profiles, join measurements, value-match proposals and column verdicts are MEASURED;
personal data a person reviewed is CUSTOMER-CONFIRMED; personal data only suggested is DERIVED (its formula says so).
A fact with no evidence behind it is simply absent -- the document then says "not assessed", never 0.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

import hashlib
import editions
import json

import database
import doc_render as _R   # human dates and plain source names, one wording for every document
import doc_odcs
import evidence_description
from doc_model import Fact

FACT_NAMES = ("tables", "columns", "tables_with_key", "tables_without_description", "columns_without_comment",
              "tables_without_owner", "declared_relationships", "measured_joins", "joins_not_full", "value_proposals",
              "tables_profiled", "rows_total", "tables_with_duplicates", "duplicate_rows", "columns_with_evidence",
              "pii_columns_reviewed", "pii_columns_candidate",
              # (SAR-11, open-source scope)
              "subject_areas", "standalone_tables", "landing_columns", "code_list_columns",
              # (SAR-12, data contracts)
              "required_columns", "contract_references", "allowed_values_checked", "allowed_value_conflicts",
              "odcs_files", "odcs_files_valid", "contract_fingerprint", "content_fingerprint",
              # (SAR-13, security and privacy)
              "tls_mode", "tls_weak", "credential_encrypted", "credential_unencrypted", "pii_tables",
              "tables_classified", "tables_unclassified",
              # (SAR-14, data governance)
              "tables_without_steward", "tables_without_domain", "dq_rules", "dq_rules_human_approved",
              "dq_rules_auto_approved", "dq_rules_approver_unknown", "dq_rules_review_only", "dq_rules_suggested",
              "dq_rules_run", "dq_rules_failing", "dq_issues_open", "dq_rules_without_owner", "schema_changes",
              # (DOC-022, data dictionary)
              "tables_without_meaning", "columns_without_meaning", "comments_unsupported", "comments_unknown",
              "columns_with_rules",
              # (DOC-023, data asset inventory)
              "assets_not_measured", "assets_with_freshness_check", "assets_freshness_failing",
              # (DOC-027, metadata coverage report)
              "tables_complete", "tables_incomplete",
              # (the enforced classification, column by column)
              "columns_class_confirmed", "columns_class_suggested", "columns_class_not_set",
              # (DOC-053, data classification register)
              "pii_columns_public", "columns_class_unknown_level",
              # (DOC-043, personal data inventory)
              "pii_categories", "pii_columns_open", "pii_columns_encryption_off",
              # (DOC-035, quality rules catalogue)
              "dq_rules_from_profile",
              # (DOC-036, profiling and quality assessment)
              "columns_profiled", "columns_fully_filled", "dq_issues_unresolved",
              # (DOC-078, reference data register)
              "code_lists", "code_lists_without_meanings", "code_lists_with_unlisted_values",
              "code_list_rules_suggested",
              # (DOC-085, AI exposure report)
              "llm_disabled", "llm_metadata_only", "llm_with_samples", "samples_allowed", "samples_not_allowed",
              "tables_ai_on", "ai_columns", "ai_pii_columns", "ai_sensitive_class_columns", "ai_sensitive_columns",
              "ai_unattributed_approvals", "ai_no_effect_approvals", "ai_unused_purpose_approvals",
              # (DOC-021, business glossary -- workspace)
              "glossary_terms", "glossary_terms_draft", "glossary_terms_no_definition", "glossary_terms_ai",
              "glossary_terms_unlinked", "glossary_links_confirmed", "glossary_links_pending",
              # (DOC-032, lineage inside the database)
              "views", "views_with_definition", "view_links", "views_cut_short", "views_reading_unknown",
              "views_unresolved",
              # (DOC-077, master data candidates)
              "master_candidates", "referenced_without_key", "references_found",
              # (DOC-028 systems, DOC-074 interfaces -- workspace)
              "systems", "systems_sources", "systems_targets", "systems_off", "sources_unscheduled",
              "flows", "flows_paused", "flows_failed", "flows_unscheduled",
              # (DOC-038, issue log)
              "log_entries", "log_issues", "log_failing_rules", "log_findings", "log_no_owner",
              # (DOC-029, current data architecture -- workspace)
              "arch_sources", "arch_layers", "arch_layers_undescribed", "arch_outputs", "arch_outputs_approved",
              "arch_outputs_held", "arch_outputs_pending")
TABLES = ("inventory", "subject_areas", "dictionary", "joins", "code_lists", "landing",
          "contract_source", "contract_index", "contract_fields", "allowed_values", "contract_files",
          "connection_security", "table_sensitivity", "personal_data",
          "stewardship", "catalog_completeness", "quality_rules", "schema_changes", "governance_kpis",
          "dictionary_tables", "dictionary_columns",
          "asset_register", "asset_protection", "asset_freshness",
          "coverage_elements", "coverage_gaps",
          "classification_levels", "classified_tables", "classified_columns",
          "personal_data_map", "personal_data_columns",
          "rules_by_state", "quality_rule_catalogue",
          "table_quality", "column_completeness", "quality_by_dimension", "unresolved_issues",
          "reference_lists", "reference_values",
          "ai_tables", "ai_columns",
          "glossary_terms", "glossary_links",
          "lineage_source", "view_lineage", "table_readers",
          "master_candidates", "referenced_without_key",
          "systems", "interfaces",
          "issue_log",
          "architecture_stages", "layer_outputs")

_TABLES = "SELECT table_id FROM table_metadata WHERE tenant_id = :t AND connection_id = :c AND active_flag IS TRUE"
_BLANK = "NULLIF(btrim(COALESCE({0}, '')), '') IS NULL"


def _iso(ts: Any) -> str:
    if isinstance(ts, datetime):
        return (ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)).isoformat()
    return str(ts)


def _one(sql: str, p: Dict[str, Any]) -> Dict[str, Any]:
    return database.fetch_one(sql, p) or {}


def collect(tenant_id: str, connection_id: str) -> Tuple[Dict[str, Fact], List[Dict[str, Any]]]:
    """(facts by name, inventory rows) for one connection."""
    p = {"t": tenant_id, "c": connection_id}
    now = _iso(_one("SELECT now() AS n", {})["n"])
    scope = {"tenant_id": tenant_id, "connection_id": connection_id}
    facts: Dict[str, Fact] = {}

    def add(name: str, value: Any, label: str, unit: str, source: Dict[str, Any], at: Optional[str] = None,
            **extra: Any) -> None:
        facts[name] = Fact(fact_key=name, value=int(value or 0), label=label, unit=unit, scope=dict(scope),
                           observed_at=at or now, source=source, **extra)

    tm = {"table": "table_metadata", "key": {"connection_id": connection_id}}
    cm = {"table": "column_metadata", "key": {"connection_id": connection_id}}
    t = _one(f"SELECT count(*) n, count(*) FILTER (WHERE {_BLANK.format('description')} AND "
             f"{_BLANK.format('comments')}) no_desc, count(*) FILTER (WHERE {_BLANK.format('data_owner')}) no_owner, "
             "count(*) FILTER (WHERE NULLIF(btrim(COALESCE(primary_key_columns, '')), '') IS NOT NULL OR EXISTS ("
             "SELECT 1 FROM column_metadata k WHERE k.table_id = tm.table_id AND k.is_primary_key)) with_key "
             "FROM table_metadata tm WHERE tenant_id = :t AND connection_id = :c AND active_flag IS TRUE", p)
    c = _one(f"SELECT count(*) n, count(*) FILTER (WHERE {_BLANK.format('source_comment')}) no_comment "
             f"FROM column_metadata WHERE table_id IN ({_TABLES})", p)
    add("tables", t.get("n"), "Observed", "tables", tm)
    add("columns", c.get("n"), "Observed", "columns", cm)
    add("tables_with_key", t.get("with_key"), "Observed", "tables", tm)
    add("tables_without_description", t.get("no_desc"), "Observed", "tables", tm)
    add("tables_without_owner", t.get("no_owner"), "Observed", "tables", tm)
    add("columns_without_comment", c.get("no_comment"), "Observed", "columns", cm)

    r = _one("SELECT count(*) FILTER (WHERE active_flag IS TRUE AND relationship_type ILIKE 'foreign key%') declared, "
             "count(*) FILTER (WHERE active_flag IS TRUE AND match_rate IS NOT NULL) measured, "
             "count(*) FILTER (WHERE active_flag IS TRUE AND match_rate < 1) not_full, "
             "count(*) FILTER (WHERE is_reviewed IS NOT TRUE AND relationship_type = 'value match') proposals, "
             "max(measured_at) at FROM table_relationship_metadata WHERE tenant_id = :t "
             f"AND source_table_id IN ({_TABLES})", p)
    rel = {"table": "table_relationship_metadata", "key": {"connection_id": connection_id}}
    add("declared_relationships", r.get("declared"), "Observed", "relationships", rel)
    measured_at = _iso(r["at"]) if r.get("at") else None
    add("measured_joins", r.get("measured"), "Measured", "joins", rel, measured_at)
    add("joins_not_full", r.get("not_full"), "Measured", "joins", rel, measured_at)
    add("value_proposals", r.get("proposals"), "Measured", "relationships", rel)

    prof = _one("WITH latest AS (SELECT DISTINCT ON (table_id) * FROM table_profile WHERE tenant_id = :t AND "
                f"table_id IN ({_TABLES}) ORDER BY table_id, profiled_at DESC, profile_id DESC) "
                "SELECT count(*) n, sum(row_count) rows_total, count(*) FILTER (WHERE duplicate_rows > 0) dup_tables, "
                "sum(duplicate_rows) dup_rows, max(profiled_at) at, "
                "(array_agg(run_id ORDER BY profiled_at DESC))[1] run FROM latest", p)
    if prof.get("n"):
        src = {"table": "table_profile", "key": {"connection_id": connection_id}, "run_id": prof.get("run")}
        at = _iso(prof["at"])
        add("tables_profiled", prof["n"], "Measured", "tables", src, at)
        add("rows_total", prof.get("rows_total"), "Measured", "rows", src, at)
        add("tables_with_duplicates", prof.get("dup_tables"), "Measured", "tables", src, at)
        add("duplicate_rows", prof.get("dup_rows"), "Measured", "rows", src, at)

    e = _one(f"SELECT count(*) n, max(rules_version) rv, max(computed_at) at FROM column_evidence "
             f"WHERE tenant_id = :t AND table_id IN ({_TABLES})", p)
    if e.get("n"):
        add("columns_with_evidence", e["n"], "Measured", "columns",
            {"table": "column_evidence", "key": {"connection_id": connection_id}, "rules_version": e.get("rv")},
            _iso(e["at"]) if e.get("at") else None)

    pii = _one("SELECT count(*) FILTER (WHERE is_reviewed IS TRUE) reviewed, count(*) FILTER (WHERE is_reviewed IS "
               f"NOT TRUE) candidate FROM semantic_column_metadata WHERE tenant_id = :t AND table_id IN ({_TABLES}) "
               "AND NULLIF(btrim(COALESCE(pii_category, '')), '') IS NOT NULL", p)
    sem = {"table": "semantic_column_metadata", "key": {"connection_id": connection_id}}
    add("pii_columns_reviewed", pii.get("reviewed"), "Customer-confirmed", "columns", sem)
    add("pii_columns_candidate", pii.get("candidate"), "Derived", "columns", sem,
        formula="columns with a personal-data category that no person has reviewed",
        input_fact_ids=["semantic_column_metadata.pii_category", "semantic_column_metadata.is_reviewed"])

    names = _table_names(p)
    groups = subject_areas(list(names.values()), [(names[a], names[b]) for a, b in _edges(p) if a in names and b in names])
    grouped = sum(len(g["tables"]) for g in groups)
    how = {"formula": "tables that reach each other through declared or measured joins, two or more per group",
           "input_fact_ids": ["table_relationship_metadata.active_flag", "table_relationship_metadata.match_rate"]}
    add("subject_areas", len(groups), "Derived", "groups", rel, **how)
    add("standalone_tables", len(names) - grouped, "Derived", "tables", rel, **how)
    lc = _one(f"SELECT count(*) n FROM column_metadata WHERE table_id IN ({_TABLES}) AND "
              "NULLIF(btrim(COALESCE(target_column_name, '')), '') IS NOT NULL", p)
    add("landing_columns", lc.get("n"), "Observed", "columns", cm)
    codes = sum(1 for r in database.fetch_all(f"SELECT source_comment FROM column_metadata WHERE table_id IN ({_TABLES})", p)
                if len(evidence_description.parse_code_labels(r["source_comment"])) >= 2)
    add("code_list_columns", codes, "Observed", "columns", cm)

    inventory = [{"Table": row["table_name"], "Columns": row["cols"], "Rows": row["row_count"],
                  "Duplicate rows": row["duplicate_rows"], "Owner": row["data_owner"] or None}
                 for row in database.fetch_all(
                     "SELECT tm.table_name, tm.data_owner, (SELECT count(*) FROM column_metadata cm WHERE cm.table_id "
                     "= tm.table_id) cols, p.row_count, p.duplicate_rows FROM table_metadata tm LEFT JOIN LATERAL ("
                     "SELECT row_count, duplicate_rows FROM table_profile tp WHERE tp.table_id = tm.table_id ORDER BY "
                     "profiled_at DESC, profile_id DESC LIMIT 1) p ON TRUE WHERE tm.tenant_id = :t AND tm.connection_id "
                     "= :c AND tm.active_flag IS TRUE ORDER BY tm.table_name", p)]
    return facts, inventory


# --------------------------------------------------------------: SAR-11's registers (open-source scope)

def subject_areas(tables: List[str], edges: List[Tuple[str, str]]) -> List[Dict[str, Any]]:
    """PURE. Groups of two or more tables that reach each other through joins, each named after its table with the
    most joins (ties: alphabetical). Largest group first."""
    parent = {t: t for t in tables}

    def root(x: str) -> str:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x
    degree: Dict[str, int] = {t: 0 for t in tables}
    for a, b in edges:
        if a == b or a not in parent or b not in parent:
            continue
        parent[root(a)] = root(b)
        degree[a] += 1
        degree[b] += 1
    groups: Dict[str, List[str]] = {}
    for t in tables:
        groups.setdefault(root(t), []).append(t)
    out = [{"name": sorted(g, key=lambda t: (-degree[t], t))[0], "tables": sorted(g)} for g in groups.values() if len(g) > 1]
    return sorted(out, key=lambda g: (-len(g["tables"]), g["name"]))


def _table_names(p: Dict[str, Any]) -> Dict[str, str]:
    return {r["table_id"]: r["table_name"] for r in database.fetch_all(
        "SELECT table_id, table_name FROM table_metadata WHERE tenant_id = :t AND connection_id = :c AND active_flag IS TRUE", p)}


def _edges(p: Dict[str, Any]) -> List[Tuple[str, str]]:
    return [(r["source_table_id"], r["target_table_id"]) for r in database.fetch_all(
        "SELECT source_table_id, target_table_id FROM table_relationship_metadata WHERE tenant_id = :t "
        f"AND active_flag IS TRUE AND source_table_id IN ({_TABLES})", p)]


def collect_tables(tenant_id: str, connection_id: str) -> Dict[str, List[Dict[str, Any]]]:
    """The registers a document's table blocks show, by name (TABLES), all read from the metadata store."""
    p = {"t": tenant_id, "c": connection_id}
    names = _table_names(p)
    groups = subject_areas(list(names.values()), [(names[a], names[b]) for a, b in _edges(p) if a in names and b in names])
    cols = database.fetch_all(
        "SELECT tm.table_name, cm.column_name, cm.data_type, cm.is_primary_key, cm.source_comment, cm.target_column_name, "
        "cm.target_type, ce.kind, sc.pii_category, sc.is_reviewed FROM column_metadata cm JOIN table_metadata tm ON "
        "tm.table_id = cm.table_id LEFT JOIN column_evidence ce ON ce.table_id = cm.table_id AND ce.column_name = "
        "cm.column_name LEFT JOIN semantic_column_metadata sc ON sc.table_id = cm.table_id AND sc.column_name = "
        "cm.column_name WHERE tm.tenant_id = :t AND tm.connection_id = :c AND tm.active_flag IS TRUE "
        "ORDER BY tm.table_name, cm.ordinal_position, cm.column_name", p)
    dictionary = [{"Table": r["table_name"], "Column": r["column_name"], "Type": r["data_type"],
                   "Key": "primary key" if r["is_primary_key"] else "no", "Holds": r["kind"] or "not measured",
                   "Comment": r["source_comment"] or None,
                   "Personal data": (f"{r['pii_category']} ({'confirmed' if r['is_reviewed'] else 'suggested'})"
                                     if r["pii_category"] else "none found")} for r in cols]
    code_lists = [{"Table": r["table_name"], "Column": r["column_name"], "Code": code, "Meaning": label}
                  for r in cols for code, label in evidence_description.parse_code_labels(r["source_comment"]).items()
                  if len(evidence_description.parse_code_labels(r["source_comment"])) >= 2]
    landing = [{"Source": f"{r['table_name']}.{r['column_name']}", "Source type": r["data_type"],
                "Landing column": r["target_column_name"], "Landing type": r["target_type"] or r["data_type"]}
               for r in cols if (r["target_column_name"] or "").strip()]
    joins = []
    for r in database.fetch_all(
            "SELECT source_table_id, source_column, target_table_id, target_column, relationship_type, active_flag, "
            "match_rate, COALESCE(measured_cardinality, cardinality) card, is_reviewed FROM table_relationship_metadata "
            f"WHERE tenant_id = :t AND source_table_id IN ({_TABLES}) ORDER BY active_flag DESC, relationship_id", p):
        if not r["active_flag"]:   # an inactive row is a rejected one -- suggestions are active
            continue
        how = (["suggested from matching values, not yet confirmed"]
               if r["relationship_type"] == "value match" and not r["is_reviewed"] else []) + \
              (["declared"] if (r["relationship_type"] or "").lower().startswith("foreign key") else []) + \
              (["measured"] if r["match_rate"] is not None else []) + (["confirmed by a person"] if r["is_reviewed"] else [])
        joins.append({"From": f"{names.get(r['source_table_id'], r['source_table_id'])}.{r['source_column']}",
                      "To": f"{names.get(r['target_table_id'], r['target_table_id'])}.{r['target_column']}",
                      "How known": ", ".join(how) or r["relationship_type"],
                      "Match rate": f"{float(r['match_rate']) * 100:.0f}%" if r["match_rate"] is not None else "not measured",
                      "Cardinality": r["card"] or "not measured"})
    return {"subject_areas": [{"Subject area": f"Around {g['name']}", "Tables": ", ".join(g["tables"]),
                               "Table count": len(g["tables"])} for g in groups],
            "dictionary": dictionary, "joins": joins, "code_lists": code_lists, "landing": landing}


# --------------------------------------------------------------: SAR-12's contract registers and facts

def _distinct_values(tenant_id: str, table_ids: List[str]) -> Dict[Tuple[str, str], List[Any]]:
    """{(table_id, column): values} from each table's LATEST profiling run, where the distinct values were captured
    (low-cardinality columns, and only when the tenant allows samples). Absent = not captured."""
    out: Dict[Tuple[str, str], List[Any]] = {}
    for tid in table_ids:
        run = database.fetch_one("SELECT run_id FROM profiling_results WHERE tenant_id = :t AND table_id = :x "
                                 "ORDER BY profiled_at DESC LIMIT 1", {"t": tenant_id, "x": tid})
        if not run:
            continue
        for r in database.fetch_all("SELECT column_name, attribute_value FROM profiling_results WHERE tenant_id = :t "
                                    "AND table_id = :x AND run_id = :r AND attribute_id = 'distinct_values'",
                                    {"t": tenant_id, "x": tid, "r": run["run_id"]}):
            try:
                vals = json.loads(r["attribute_value"]) if r["attribute_value"] else None
            except (TypeError, ValueError):
                vals = None
            if isinstance(vals, list):
                out[(tid, r["column_name"])] = vals
    return out


def collect_contracts(tenant_id: str, connection_id: str, now: str
                      ) -> Tuple[Dict[str, Fact], Dict[str, List[Dict[str, Any]]]]:
    """(facts, registers) for SAR-12: the source-level terms once, one contract per table, its fields, the allowed
    values the database's comments state (checked against captured values), and the ODCS files' check result."""
    p = {"t": tenant_id, "c": connection_id}
    scope = {"tenant_id": tenant_id, "connection_id": connection_id}
    conn = database.fetch_one("SELECT connection_name, type, host, port, database, schema FROM connection_metadata "
                              "WHERE tenant_id = :t AND connection_id = :c", p) or {}
    try:
        import engines.registry as registry
        family = registry.resolve(conn.get("type")).family
    except Exception:  # files, SaaS or an unknown type: a "custom" server
        family = None
    tables = database.fetch_all(
        "SELECT table_id, table_name, source_schema, table_type, comments, data_owner FROM table_metadata "
        "WHERE tenant_id = :t AND connection_id = :c AND active_flag IS TRUE ORDER BY table_name", p)
    names = {t["table_id"]: t["table_name"] for t in tables}
    schemas = {t["source_schema"] for t in tables if t["source_schema"]}
    srv = doc_odcs.server(family, conn, next(iter(schemas)) if len(schemas) == 1 else None)
    src_file = doc_odcs.source_file_name(connection_id)
    files = doc_odcs.file_names([t["table_name"] for t in tables])
    regs: Dict[str, List[Dict[str, Any]]] = {
        "contract_source": [{"Source contract": doc_odcs.stable_id(f"{connection_id}-source"),
                             "Source": conn.get("connection_name") or connection_id, "Server type": srv["type"],
                             "Host": srv.get("host"), "Port": str(srv["port"]) if srv.get("port") else None,
                             "Database": srv.get("database") or srv.get("serviceName"), "Schema": srv.get("schema"),
                             "File": src_file}]}
    cols = database.fetch_all(
        "SELECT cm.table_id, cm.column_name, cm.data_type, cm.nullable, cm.is_primary_key, cm.source_comment, "
        "sc.pii_category, sc.is_reviewed FROM column_metadata cm LEFT JOIN semantic_column_metadata sc ON "
        "sc.table_id = cm.table_id AND sc.column_name = cm.column_name "
        f"WHERE cm.table_id IN ({_TABLES}) ORDER BY cm.table_id, cm.ordinal_position, cm.column_name", p)
    refs: Dict[Tuple[str, str], str] = {}
    for r in references(p):   # the one reference query (SAR-12, DOC-022, DOC-077)
        if r["target_table_id"] in names:
            refs.setdefault((r["source_table_id"], r["source_column"]),
                            f"{names[r['target_table_id']]}.{r['target_column']}")
    values = _distinct_values(tenant_id, list(names))
    by_table: Dict[str, List[Dict[str, Any]]] = {}
    for c in cols:
        by_table.setdefault(c["table_id"], []).append(c)

    index, fields, allowed = [], [], []
    checked = conflicts = 0
    for t in tables:
        tcols = by_table.get(t["table_id"], [])
        index.append({"Contract": doc_odcs.stable_id(f"{connection_id}-{t['table_name']}"), "Table": t["table_name"],
                      "Object": (t["table_type"] or "table").lower(), "Columns": len(tcols),
                      "Physical name": f"{t['source_schema']}.{t['table_name']}" if t["source_schema"] else None,
                      "Owner": t["data_owner"] or None, "Status": "draft", "File": files[t["table_name"]],
                      "Comment": t["comments"] or None})
        for c in tcols:
            pii = c["pii_category"]
            fields.append({"Table": t["table_name"], "Column": c["column_name"], "Type": c["data_type"],
                           "Logical type": doc_odcs.logical_type(c["data_type"]),
                           "Required": "no" if c["nullable"] else "yes",
                           "Key": "primary key" if c["is_primary_key"] else "no",
                           "References": refs.get((t["table_id"], c["column_name"])),
                           "Personal data": f"{pii} ({'confirmed' if c['is_reviewed'] else 'suggested'})" if pii
                           else "none found", "Comment": c["source_comment"] or None})
            labels = evidence_description.parse_code_labels(c["source_comment"])
            if not labels:
                continue
            seen_vals = None if pii else values.get((t["table_id"], c["column_name"]))
            res = evidence_description.check_labels(labels, seen_vals)
            if seen_vals is not None:
                checked += 1
                conflicts += 1 if res["unlabelled"] else 0
            ok = seen_vals is None or not res["unlabelled"]
            for code, label in labels.items():
                seen = ("not checked" if seen_vals is None else
                        "yes" if code in res["kept"] else "no")
                allowed.append({"Table": t["table_name"], "Column": c["column_name"], "Value": code, "Meaning": label,
                                "Seen in the data": seen,
                                "In the contract": "yes" if ok else "no: values the comment does not list were seen"})
    regs.update(contract_index=index, contract_fields=fields, allowed_values=allowed)

    files_out = doc_odcs.contracts_from(regs, "0.0", now, [])
    regs["contract_files"] = doc_odcs.check_all(files_out)
    cm = {"table": "column_metadata", "key": {"connection_id": connection_id}}
    rel = {"table": "table_relationship_metadata", "key": {"connection_id": connection_id}}
    prof = {"table": "profiling_results", "key": {"connection_id": connection_id, "attribute": "distinct_values"}}
    std = {"table": f"{doc_odcs.STANDARD} JSON schema", "key": {"connection_id": connection_id},
           "rules_version": doc_odcs.ODCS_VERSION}

    def fact(name, value, label, unit, source, **extra):
        return Fact(fact_key=name, value=value, label=label, unit=unit, scope=dict(scope), observed_at=now,
                    source=source, **extra)
    facts = {
        "required_columns": fact("required_columns", sum(1 for f in fields if f["Required"] == "yes"), "Observed",
                                 "columns", cm),
        "contract_references": fact("contract_references", sum(1 for f in fields if f["References"]), "Observed",
                                    "references", rel),
        "allowed_values_checked": fact("allowed_values_checked", checked, "Measured", "columns", prof),
        "allowed_value_conflicts": fact("allowed_value_conflicts", conflicts, "Measured", "columns", prof),
        "odcs_files": fact("odcs_files", len(files_out), "Derived", "files", std,
                           formula="one contract file per table plus one source-level file",
                           input_fact_ids=["table_metadata.table_id", "connection_metadata.connection_id"]),
        "contract_fingerprint": fact(
            "contract_fingerprint", hashlib.sha256(json.dumps({k: v for k, v in regs.items() if k != "contract_files"},
                                                              sort_keys=True, default=str).encode()).hexdigest()[:16],
            "Derived", None, cm, formula="SHA-256 over the contract registers (source, index, fields, allowed "
                                         "values), first 16 characters",
            input_fact_ids=["SAR-12.S05", "SAR-12.S06", "SAR-12.S07", "SAR-12.S08"]),
    }
    if all(not r["Check"].startswith("not checked") for r in regs["contract_files"]):
        facts["odcs_files_valid"] = fact(
            "odcs_files_valid", sum(1 for r in regs["contract_files"] if r["Check"] == "passed"), "Derived", "files",
            std, formula=f"contract files with no problem found by the {doc_odcs.STANDARD} JSON schema",
            input_fact_ids=["SAR-12.S16"])
    return facts, regs


# --------------------------------------------------------------: rules in plain words

WHOLE_TABLE = "whole table"
RULE_TYPE_WORDS = {"NOT_NULL": "must be filled", "UNIQUE": "must not repeat", "VALID_FORMAT": "must match a set format",
                   "MIN": "lowest allowed value", "MAX": "highest allowed value", "RANGE": "allowed range of values",
                   "ALLOWED_VALUES": "list of allowed values", "REFERENCE_EXISTS": "must match another table",
                   "FRESHNESS": "must be recent", "ROW_COUNT": "number of rows"}


def rule_type_words(rule_type: Any) -> str:
    return RULE_TYPE_WORDS.get(str(rule_type or "").upper(), str(rule_type or "").replace("_", " ").lower())


def _a(word: str) -> str:
    return f"an {word}" if str(word)[:1].lower() in "aeiou" else f"a {word}"


def plain_rule(rule_type: Any, column: Optional[str], d: Dict[str, Any], table_name=None, personal: bool = False) -> str:
    """What a quality rule checks, as a sentence a non-technical reader understands. On a personal-data column
    the rule's values are not shown -- a pattern or a list can reveal the data."""
    t = str(rule_type or "").upper()
    col = column or "the table"
    if personal and t in ("VALID_FORMAT", "MIN", "MAX", "RANGE", "ALLOWED_VALUES"):
        what = {"VALID_FORMAT": "must match a set format", "MIN": "must be at least a set value",
                "MAX": "must be at most a set value", "RANGE": "must be within a set range",
                "ALLOWED_VALUES": "must be one of a set list"}[t]
        return f"{col} {what} (details not shown: personal data)"
    if t == "NOT_NULL":
        return f"{col} must be filled"
    if t == "UNIQUE":
        return f"{col} must not repeat"
    if t == "VALID_FORMAT":
        return f"{col} must match a set format"
    if t == "MIN":
        return f"{col} must be at least {_R.number(d.get('min'))}"
    if t == "MAX":
        return f"{col} must be at most {_R.number(d.get('max'))}"
    if t == "RANGE":
        return f"{col} must be between {_R.number(d.get('min'))} and {_R.number(d.get('max'))}"
    if t == "ALLOWED_VALUES":
        return f"{col} must be one of: " + ", ".join(str(v) for v in (d.get("values") or []))
    if t == "REFERENCE_EXISTS":
        ref = table_name(d.get("reference_table_id")) if table_name else d.get("reference_table_id")
        return f"every {col} must match {_a(str(d.get('reference_column')))} in {ref}"
    if t == "FRESHNESS":
        return f"{col} must be no older than {_R.number(d.get('max_age_hours'))} hours"
    if t == "ROW_COUNT":
        parts = []
        if "min_rows" in d:
            n = d["min_rows"]
            parts.append(f"at least {_R.number(n)} {'row' if n == 1 else 'rows'}")
        if "max_rows" in d:
            n = d["max_rows"]
            parts.append(f"at most {_R.number(n)} {'row' if n == 1 else 'rows'}")
        return "the table must have " + (" and ".join(parts) if parts else "a set number of rows")
    return f"{col}: {rule_type_words(t)}"


# --------------------------------------------------------------: one rule query (SAR-14, DOC-035)

def quality_rules(p: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The quality rules IN USE on one connection (rejected / inactive left out), each with its latest successful
    run -- the ONE query SAR-14 and DOC-035 both read, so they can never list different rules (digest)."""
    return database.fetch_all(
        "SELECT r.rule_id, r.table_id, r.column_name, r.rule_name, r.rule_type, r.rule_definition, r.severity, "
        "r.status, r.owner, r.steward, r.suggested_by, r.created_by, r.is_reviewed, r.reviewed_by, "
        "lr.pass_pct, lr.failed, lr.total, lr.at, "
        "EXISTS (SELECT 1 FROM dq_issue i WHERE i.rule_id = r.rule_id AND i.status NOT IN ('resolved', 'dismissed')) AS open_issue "
        "FROM dq_rule r LEFT JOIN LATERAL (SELECT res.pass_percentage AS pass_pct, res.failed_records AS failed, "
        "res.total_records AS total, COALESCE(e.completed_at, e.started_at) AS at FROM dq_rule_execution e "
        "JOIN dq_result res ON res.execution_id = e.execution_id WHERE e.rule_id = r.rule_id AND "
        "e.status = 'success' ORDER BY COALESCE(e.completed_at, e.started_at) DESC LIMIT 1) lr ON TRUE "
        f"WHERE r.tenant_id = :t AND r.table_id IN ({_TABLES}) AND r.active_flag IS TRUE "
        "AND r.status NOT IN ('rejected', 'inactive') ORDER BY r.table_id, r.column_name, r.rule_name", p)


# --------------------------------------------------------------: one reference query (SAR-12, DOC-022, DOC-077)

def references(p: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The links from a column of one table to another table in a connection that MagnifyData states as references:
    declared foreign keys, or relationships a person confirmed -- ONE query for every document."""
    return database.fetch_all(
        "SELECT source_table_id, source_column, target_table_id, target_column FROM table_relationship_metadata "
        f"WHERE tenant_id = :t AND source_table_id IN ({_TABLES}) AND active_flag IS TRUE AND "
        "(relationship_type ILIKE 'foreign key%' OR is_reviewed IS TRUE) ORDER BY relationship_id", p)


# --------------------------------------------------------------: one personal-data calculation (SAR-13, DOC-023)

def _pii_rows(p: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The columns confirmed or suggested as personal data in one connection's active tables -- the ONE query
    SAR-13 and DOC-023 both use, so their numbers cannot drift apart (digest)."""
    return database.fetch_all(
        "SELECT t.table_name, sc.column_name, sc.pii_category, sc.is_reviewed, sc.classification "
        "FROM semantic_column_metadata sc "
        "JOIN table_metadata t ON t.table_id = sc.table_id WHERE t.tenant_id = :t AND t.connection_id = :c AND "
        "t.active_flag IS TRUE AND sc.pii_category IS NOT NULL AND sc.pii_category <> '' "
        "ORDER BY t.table_name, sc.column_name", p)


# --------------------------------------------------------------: the ENFORCED classification

def table_class(value: Any) -> Optional[str]:
    """table_metadata.classification as a document shows it. security.py masks column by column; MagnifyData sets a
    table's class to the highest of its columns' -- so it is DERIVED, never "recorded by a person". The legacy
    the legacy table-level sensitivity field is read by no enforcement and by no document."""
    v = str(value or "").strip()
    return f"{v} (highest of its columns)" if v else None


def column_class(value: Any, reviewed: Any) -> str:
    """semantic_column_metadata.classification -- what security.py enforces for the column; a column without one is
    enforced as Internal (security._get_column_classification)."""
    v = str(value or "").strip()
    if not v:
        return "not set (enforced as Internal)"
    return f"{v} ({'confirmed' if reviewed else 'suggested'})"


def column_class_facts(p: Dict[str, Any], scope: Dict[str, Any], now: str, connection_id: str) -> Dict[str, Fact]:
    """The ONE count of columns by classification state (SAR-13, DOC-022 -- digest)."""
    r = database.fetch_one(
        "SELECT count(*) FILTER (WHERE NULLIF(btrim(COALESCE(sc.classification, '')), '') IS NOT NULL AND "
        "sc.is_reviewed IS TRUE) AS confirmed, count(*) FILTER (WHERE NULLIF(btrim(COALESCE(sc.classification, "
        "'')), '') IS NOT NULL AND sc.is_reviewed IS NOT TRUE) AS suggested, count(*) FILTER (WHERE "
        "NULLIF(btrim(COALESCE(sc.classification, '')), '') IS NULL) AS not_set FROM column_metadata cm LEFT JOIN "
        "semantic_column_metadata sc ON sc.table_id = cm.table_id AND sc.column_name = cm.column_name "
        f"WHERE cm.table_id IN ({_TABLES})", p) or {}
    src = {"table": "semantic_column_metadata", "key": {"connection_id": connection_id, "field": "classification"}}

    def f(name, value, label, **extra):
        return Fact(fact_key=name, value=int(value or 0), label=label, unit="columns", scope=dict(scope),
                    observed_at=now, source=src, **extra)
    return {"columns_class_confirmed": f("columns_class_confirmed", r.get("confirmed"), "Customer-confirmed"),
            "columns_class_suggested": f(
                "columns_class_suggested", r.get("suggested"), "Derived",
                formula="columns whose classification MagnifyData suggested from their kind of sensitive data "
                        "(semantic.suggest_classification) and no person has reviewed",
                input_fact_ids=["semantic_column_metadata.sensitivity_category",
                                "semantic_column_metadata.is_reviewed"]),
            "columns_class_not_set": f("columns_class_not_set", r.get("not_set"), "Observed")}


def pii_tables_fact(n: int, scope: Dict[str, Any], now: str, connection_id: str) -> Fact:
    return Fact(fact_key="pii_tables", value=n, label="Derived", unit="tables", scope=dict(scope), observed_at=now,
                source={"table": "semantic_column_metadata", "key": {"connection_id": connection_id}},
                formula="tables with at least one column confirmed or suggested as personal data",
                input_fact_ids=["pii_columns_reviewed", "pii_columns_candidate"])


# --------------------------------------------------------------: SAR-13's security and privacy evidence

def collect_security(tenant_id: str, connection_id: str, now: str
                     ) -> Tuple[Dict[str, Fact], Dict[str, List[Dict[str, Any]]]]:
    """(facts, registers) for SAR-13: how MagnifyData reaches the source (encryption in transit, login method, the
    stored login encrypted or not, SSH tunnel) -- from connections.describe(), which never returns a secret -- and
    the classification evidence: each table's classification (the highest of its columns) and the personal-data columns, confirmed
    or suggested. No host, user name or secret goes into the document."""
    import connections
    import engines.registry as registry
    p = {"t": tenant_id, "c": connection_id}
    scope = {"tenant_id": tenant_id, "connection_id": connection_id}
    d = connections.describe(connection_id, tenant_id)
    row = database.fetch_one("SELECT type FROM connection_metadata WHERE tenant_id = :t AND connection_id = :c", p)
    try:
        registry.resolve(row["type"])
        is_db = True
    except Exception:  # files, object storage, SaaS: no TLS mode of their own here
        is_db = False
    mode = str(d.get("tls") or "")
    if not is_db:
        tls_text, weak = "not applicable (not a database connection)", 0
    else:
        tls_text = registry.TLS_MODES.get(mode, "not set (the driver's default)")
        weak = 0 if mode == "verify" else 1
    stored = "none stored" if not d.get("credential_set") else (
        "stored encrypted" if d.get("credential_encrypted") else "stored without encryption")
    regs: Dict[str, List[Dict[str, Any]]] = {"connection_security": [{
        "Connection": d.get("connection_name"), "Engine": d.get("engine"), "Encryption in transit": tls_text,
        "Login method": str(d.get("login_method") or "not recorded").replace("_", " "),
        "Login kept by MagnifyData": stored, "SSH tunnel": "yes" if d.get("ssh") else "no"}]}

    tables = database.fetch_all("SELECT table_id, table_name, classification FROM table_metadata "
                                "WHERE tenant_id = :t AND connection_id = :c AND active_flag IS TRUE "
                                "ORDER BY table_name", p)
    pii_rows = _pii_rows(p)
    per_table: Dict[str, int] = {}
    for r in pii_rows:
        per_table[r["table_name"]] = per_table.get(r["table_name"], 0) + 1
    regs["table_sensitivity"] = [{"Table": t["table_name"], "Classification": table_class(t["classification"]),
                                  "Personal-data columns": per_table.get(t["table_name"], 0)} for t in tables]
    regs["personal_data"] = [{"Table": r["table_name"], "Column": r["column_name"], "Category": r["pii_category"],
                              "Status": "confirmed" if r["is_reviewed"] else "suggested",
                              "Classification": column_class(r["classification"], r["is_reviewed"])}
                             for r in pii_rows]

    conn_src = {"table": "connection_metadata", "key": {"connection_id": connection_id}}
    tm = {"table": "table_metadata", "key": {"connection_id": connection_id}}
    sem = {"table": "semantic_column_metadata", "key": {"connection_id": connection_id}}

    def fact(name, value, label, unit, source, **extra):
        return Fact(fact_key=name, value=value, label=label, unit=unit, scope=dict(scope), observed_at=now,
                    source=source, **extra)
    classified = sum(1 for t in tables if str(t["classification"] or "").strip())
    facts = {
        "tls_mode": fact("tls_mode", tls_text, "Observed", None, conn_src),
        "tls_weak": fact("tls_weak", weak, "Observed", "connections", conn_src),
        "credential_encrypted": fact("credential_encrypted", 1 if stored == "stored encrypted" else 0, "Observed",
                                     "connections", conn_src),
        "credential_unencrypted": fact("credential_unencrypted", 1 if stored == "stored without encryption" else 0,
                                       "Observed", "connections", conn_src),
        "pii_tables": pii_tables_fact(len(per_table), scope, now, connection_id),
        "tables_classified": fact("tables_classified", classified, "Observed", "tables", tm),
        "tables_unclassified": fact("tables_unclassified", len(tables) - classified, "Observed", "tables", tm),
        **column_class_facts(p, scope, now, connection_id),
    }
    return facts, regs


# --------------------------------------------------------------: SAR-14's governance evidence

# (A10): both mean a PERSON approved -- counted alike (SAR-14, SAR-17: the rubric is unchanged)
PERSON_APPROVALS = ("approved by a person", "approved by the author only")
_PERSON_IDS: Dict[str, str] = {}


def _person_key(who: Optional[str]) -> str:
    """One key per person: a user id and that user's e-mail give the same key; anything else, itself (lower case)."""
    w = str(who or "").strip().lower()
    if not w or w.startswith("system:"):
        return w
    if w not in _PERSON_IDS:
        try:
            r = database.fetch_one("SELECT user_id FROM app_user WHERE lower(user_id) = :w OR lower(email) = :w", {"w": w})
        except Exception:  # noqa: BLE001 -- no user table here: the text itself
            r = None
        _PERSON_IDS[w] = (r or {}).get("user_id", w).lower() if r else w
    return _PERSON_IDS[w]


def approval_state(status: Optional[str], reviewed_by: Optional[str], is_reviewed: bool,
                   author: Optional[str] = None) -> str:
    """THE one calculation of a quality rule's approval (SAR-14 and SAR-17 both use it): approved or
    active by a person / approved automatically (a system actor such as system:auto_dq_standard) / approved with
    no recorded approver (never counted as a person's) / reviewed but not approved / suggested.
    (A10): approved by the person who MADE it -> "approved by the author only" (no independent
    review -- still a person's approval in every count)."""
    if status in ("approved", "active"):
        if not reviewed_by:
            return "approved, approver not recorded"     # never counted as a person's approval
        if str(reviewed_by).startswith("system:"):
            return "approved automatically"
        if author and _person_key(author) == _person_key(reviewed_by):
            return "approved by the author only"
        return "approved by a person"
    return "reviewed, not approved" if is_reviewed else "suggested"


def _share(n: int, of: int) -> str:
    return f"{n} of {of}" + (f" ({round(100 * n / of)}%)" if of else "")


def collect_governance(tenant_id: str, connection_id: str, now: str
                       ) -> Tuple[Dict[str, Fact], Dict[str, List[Dict[str, Any]]]]:
    """(facts, registers) for SAR-14: who is recorded as owner and steward of each table, how complete the catalog
    is, the quality rules MagnifyData holds with their latest results and open issues, the schema changes it
    recorded, and governance KPIs computed now (values only -- targets are asked)."""
    p = {"t": tenant_id, "c": connection_id}
    scope = {"tenant_id": tenant_id, "connection_id": connection_id}
    blank = "NULLIF(btrim(COALESCE({0}, '')), '') IS NULL"
    tables = database.fetch_all(
        "SELECT table_id, table_name, business_domain, data_owner, data_steward, classification, "
        f"({blank.format('description')} AND {blank.format('comments')}) AS no_desc FROM table_metadata "
        "WHERE tenant_id = :t AND connection_id = :c AND active_flag IS TRUE ORDER BY table_name", p)
    names = {t["table_id"]: t["table_name"] for t in tables}
    n = len(tables)
    cols = database.fetch_one(f"SELECT count(*) n, count(*) FILTER (WHERE {blank.format('source_comment')}) none "
                              f"FROM column_metadata WHERE table_id IN ({_TABLES})", p) or {"n": 0, "none": 0}

    def has(key):
        return sum(1 for t in tables if str(t[key] or "").strip())
    owners, stewards, domains, classes = has("data_owner"), has("data_steward"), has("business_domain"), \
        has("classification")
    described = sum(1 for t in tables if not t["no_desc"])
    regs: Dict[str, List[Dict[str, Any]]] = {
        "stewardship": [{"Table": t["table_name"], "Business domain": t["business_domain"] or None,
                         "Owner": t["data_owner"] or None, "Steward": t["data_steward"] or None} for t in tables],
        "catalog_completeness": [
            {"Metadata": m, "Recorded": rec, "Missing": of - rec, "Of": f"{of} {unit}"}
            for m, rec, of, unit in (("Table description", described, n, "tables"), ("Owner", owners, n, "tables"),
                                     ("Steward", stewards, n, "tables"), ("Business domain", domains, n, "tables"),
                                     ("Sensitivity class", classes, n, "tables"),
                                     ("Column comment", int(cols["n"] or 0) - int(cols["none"] or 0),
                                      int(cols["n"] or 0), "columns"))]}

    rules = quality_rules(p)   # ONE rule query, shared with DOC-035
    run = [r for r in rules if r["pass_pct"] is not None]
    failing = [r for r in run if (r["failed"] or 0) > 0]

    def _state(r):
        return approval_state(r["status"], r["reviewed_by"], r["is_reviewed"], author=r.get("created_by"))
    regs["quality_rules"] = [{
        "Table": names.get(r["table_id"]), "Column": r["column_name"] or WHOLE_TABLE, "Rule": r["rule_name"],
        "Type": rule_type_words(r["rule_type"]), "Severity": r["severity"],
        "Status": approval_state(r["status"], r["reviewed_by"], r["is_reviewed"], author=r.get("created_by")),   # one calculation
        "Owner": r["owner"] or None,
        "Latest result": "not run" if r["pass_pct"] is None else f"{float(r['pass_pct']):.1f}% passed",
        "Open issue": "yes" if r["open_issue"] else "no"} for r in rules]

    changes = database.fetch_all(
        "SELECT a.detected_on, a.table_id, a.column_name, a.drift_type, a.action_taken FROM schema_audit_log a "
        f"WHERE a.table_id IN ({_TABLES}) ORDER BY a.detected_on DESC, a.audit_id DESC", p)
    regs["schema_changes"] = [{"Detected": _R.human_time(c["detected_on"]), "Table": names.get(c["table_id"]),
                               "Column": c["column_name"], "Change": str(c["drift_type"]).replace("_", " "),
                               "Action": str(c["action_taken"] or "").replace("_", " ") or None}
                              for c in changes[:50]]
    regs["governance_kpis"] = [
        {"KPI": "Tables with an owner", "Definition": "tables with an owner recorded / active tables",
         "Current value": _share(owners, n), "Source": _R.PLAIN_SOURCES["table_metadata"], "Target": "to be set (Q-007)"},
        {"KPI": "Tables with a steward", "Definition": "tables with a steward recorded / active tables",
         "Current value": _share(stewards, n), "Source": _R.PLAIN_SOURCES["table_metadata"], "Target": "to be set (Q-007)"},
        {"KPI": "Tables described", "Definition": "tables with a description or a database comment / active tables",
         "Current value": _share(described, n), "Source": _R.PLAIN_SOURCES["table_metadata"], "Target": "to be set (Q-007)"},
        {"KPI": "Columns commented", "Definition": "columns with a database comment / columns",
         "Current value": _share(int(cols["n"] or 0) - int(cols["none"] or 0), int(cols["n"] or 0)),
         "Source": _R.PLAIN_SOURCES["column_metadata"], "Target": "to be set (Q-007)"},
        {"KPI": "Quality rules approved by a person", "Definition": "rules approved or active by a person (not a "
                                                                 "system actor) / rules in use",
         "Current value": _share(sum(1 for r in rules if _state(r) in PERSON_APPROVALS), len(rules)),
         "Source": _R.PLAIN_SOURCES["dq_rule"],
         "Target": "to be set (Q-007)"},
        {"KPI": "Quality rules passing", "Definition": "rules with no failed record on their latest run / rules run",
         "Current value": _share(len(run) - len(failing), len(run)), "Source": _R.PLAIN_SOURCES["dq_result"],
         "Target": "to be set (Q-007)"}]

    tm = {"table": "table_metadata", "key": {"connection_id": connection_id}}
    dq = {"table": "dq_rule", "key": {"connection_id": connection_id}}
    dqr = {"table": "dq_result", "key": {"connection_id": connection_id}, "rules_version": "latest run per rule"}
    sal = {"table": "schema_audit_log", "key": {"connection_id": connection_id}}

    def fact(name, value, label, unit, source):
        return Fact(fact_key=name, value=int(value or 0), label=label, unit=unit, scope=dict(scope),
                    observed_at=now, source=source)
    facts = {
        "tables_without_steward": fact("tables_without_steward", n - stewards, "Observed", "tables", tm),
        "tables_without_domain": fact("tables_without_domain", n - domains, "Observed", "tables", tm),
        "tables_classified": fact("tables_classified", classes, "Observed", "tables", tm),
        "tables_unclassified": fact("tables_unclassified", n - classes, "Observed", "tables", tm),
        "dq_rules": fact("dq_rules", len(rules), "Observed", "rules", dq),
        "dq_rules_human_approved": fact("dq_rules_human_approved",
                                        sum(1 for r in rules if _state(r) in PERSON_APPROVALS), "Observed",
                                        "rules", dq),
        "dq_rules_auto_approved": fact("dq_rules_auto_approved",
                                       sum(1 for r in rules if _state(r) == "approved automatically"), "Observed",
                                       "rules", dq),
        "dq_rules_approver_unknown": fact("dq_rules_approver_unknown",
                                          sum(1 for r in rules if _state(r) == "approved, approver not recorded"),
                                          "Observed", "rules", dq),
        "dq_rules_review_only": fact("dq_rules_review_only",
                                     sum(1 for r in rules if _state(r) == "reviewed, not approved"), "Observed",
                                     "rules", dq),
        "dq_rules_suggested": fact("dq_rules_suggested", sum(1 for r in rules if _state(r) == "suggested"),
                                   "Observed", "rules", dq),
        "dq_rules_without_owner": fact("dq_rules_without_owner", sum(1 for r in rules if not r["owner"]),
                                       "Observed", "rules", dq),
        "dq_rules_run": fact("dq_rules_run", len(run), "Measured", "rules", dqr),
        "dq_rules_failing": fact("dq_rules_failing", len(failing), "Measured", "rules", dqr),
        "dq_issues_open": fact("dq_issues_open", sum(1 for r in rules if r["open_issue"]), "Measured", "rules",
                               {"table": "dq_issue", "key": {"connection_id": connection_id}}),
        "schema_changes": fact("schema_changes", len(changes), "Observed", "changes", sal),
    }
    return facts, regs


# --------------------------------------------------------------: DOC-022's data dictionary

UNREADABLE = {"unsupported": "not readable from this kind of source",
              "unknown": "not established for this kind of source"}
NO_COMMENT = "no database comment"


def collect_dictionary(tenant_id: str, connection_id: str, now: str
                       ) -> Tuple[Dict[str, Fact], Dict[str, List[Dict[str, Any]]]]:
    """(facts, registers) for DOC-022: every table and column with its type, whether it is required, its key or the
    column it references, its business MEANING, what MagnifyData measured it holds, personal data, the table's
    classification (the enforced one) and the quality rules held on it with their approval state.

    The meaning is the database's OWN comment only: MagnifyData's drafted descriptions are not used -- no
    review of a description as such is recorded. Whether comments can be read at all comes from the engine capability
    map (F4): where the engine keeps none, or that is not established, the meaning says so and the comment counts
    are left out (the document then says "not assessed") -- a missing comment is never inferred."""
    import readiness
    p = {"t": tenant_id, "c": connection_id}
    scope = {"tenant_id": tenant_id, "connection_id": connection_id}
    row = database.fetch_one("SELECT type FROM connection_metadata WHERE tenant_id = :t AND connection_id = :c", p)
    try:
        import engines.registry as registry
        family = registry.resolve((row or {}).get("type")).family
    except Exception:  # files, SaaS or an unknown type: not established
        family = None
    cap = readiness.engine_capability(family)
    t_cap, c_cap = cap["table_comments"], cap["column_comments"]

    def meaning(text: Optional[str], state: str) -> str:
        if state != "supported":
            return UNREADABLE[state]
        return (text or "").strip() or NO_COMMENT

    tables = database.fetch_all(
        "SELECT tm.table_id, tm.table_name, tm.table_type, tm.comments, tm.classification, tm.data_owner, "
        "tm.primary_key_columns, (SELECT row_count FROM table_profile tp WHERE tp.table_id = tm.table_id ORDER BY "
        "tp.profiled_at DESC, tp.profile_id DESC LIMIT 1) AS row_count FROM table_metadata tm WHERE tm.tenant_id = :t "
        "AND tm.connection_id = :c AND tm.active_flag IS TRUE ORDER BY tm.table_name", p)
    names = {t["table_id"]: t["table_name"] for t in tables}
    cols = database.fetch_all(
        "SELECT cm.table_id, cm.column_name, cm.data_type, cm.nullable, cm.is_primary_key, cm.source_comment, "
        "ce.kind, sc.pii_category, sc.is_reviewed, sc.classification FROM column_metadata cm "
        "LEFT JOIN column_evidence ce ON "
        "ce.table_id = cm.table_id AND ce.column_name = cm.column_name LEFT JOIN semantic_column_metadata sc ON "
        f"sc.table_id = cm.table_id AND sc.column_name = cm.column_name WHERE cm.table_id IN ({_TABLES}) "
        "ORDER BY cm.table_id, cm.ordinal_position, cm.column_name", p)
    refs: Dict[Tuple[str, str], List[str]] = {}
    for r in references(p):   # the one reference query (SAR-12, DOC-022, DOC-077)
        if r["target_table_id"] in names:
            target = f"{names[r['target_table_id']]}.{r['target_column']}"
            if target not in refs.setdefault((r["source_table_id"], r["source_column"]), []):
                refs[(r["source_table_id"], r["source_column"])].append(target)
    rules: Dict[Tuple[str, Optional[str]], List[str]] = {}
    for r in database.fetch_all(
            "SELECT table_id, column_name, rule_name, status, reviewed_by, is_reviewed FROM dq_rule WHERE "
            f"tenant_id = :t AND table_id IN ({_TABLES}) AND active_flag IS TRUE AND status NOT IN "
            "('rejected', 'inactive') ORDER BY table_id, column_name, rule_name", p):
        rules.setdefault((r["table_id"], r["column_name"]), []).append(
            f"{r['rule_name']} ({approval_state(r['status'], r['reviewed_by'], r['is_reviewed'], author=r.get('created_by'))})")

    by_table: Dict[str, List[Dict[str, Any]]] = {}
    for c in cols:
        by_table.setdefault(c["table_id"], []).append(c)
    t_rows, c_rows = [], []
    for t in tables:
        tcols = by_table.get(t["table_id"], [])
        keys = [c["column_name"] for c in tcols if c["is_primary_key"]] or \
            [k.strip() for k in str(t["primary_key_columns"] or "").split(",") if k.strip()]
        t_rows.append({"Table": t["table_name"], "Object": (t["table_type"] or "table").lower(),
                       "Meaning": meaning(t["comments"], t_cap), "Columns": len(tcols),
                       "Rows": t["row_count"] if t["row_count"] is not None else "not measured",
                       "Primary key": ", ".join(keys) or "none declared",
                       "Classification": table_class(t["classification"]), "Owner": t["data_owner"] or None,
                       "Table rules": "; ".join(rules.get((t["table_id"], None), [])) or "none held"})
        for c in tcols:
            key = (["primary key"] if c["is_primary_key"] else []) + \
                  [f"references {x}" for x in refs.get((t["table_id"], c["column_name"]), [])]
            pii = c["pii_category"]
            c_rows.append({"Table": t["table_name"], "Column": c["column_name"], "Type": c["data_type"],
                           "Required": "no" if c["nullable"] else "yes", "Key": "; ".join(key) or "no",
                           "Meaning": meaning(c["source_comment"], c_cap), "Holds": c["kind"] or "not measured",
                           "Personal data": f"{pii} ({'confirmed' if c['is_reviewed'] else 'suggested'})" if pii
                           else "none found",
                           "Classification": column_class(c["classification"], c["is_reviewed"]),
                           "Quality rules": "; ".join(rules.get((t["table_id"], c["column_name"]), [])) or "none held"})

    tm = {"table": "table_metadata", "key": {"connection_id": connection_id}}
    cm = {"table": "column_metadata", "key": {"connection_id": connection_id}}
    capsrc = {"table": "engine capability map", "key": {"engine": family or "not a known database engine"},
              "rules_version": "doc_templates/rubric/engine_capabilities.json"}

    def fact(name, value, label, unit, source, **extra):
        return Fact(fact_key=name, value=int(value or 0), label=label, unit=unit, scope=dict(scope),
                    observed_at=now, source=source, **extra)
    states = {t_cap, c_cap}
    how = {"formula": "the engine capability map's state for table and column comments of this kind of source",
           "input_fact_ids": ["engine_capabilities.table_comments", "engine_capabilities.column_comments"]}
    facts = {
        "comments_unsupported": fact("comments_unsupported", "unsupported" in states, "Derived", "connections",
                                     capsrc, **how),
        "comments_unknown": fact("comments_unknown", "unsupported" not in states and "unknown" in states, "Derived",
                                 "connections", capsrc, **how),
        "columns_with_rules": fact("columns_with_rules", len({k for k in rules if k[1] is not None}), "Observed",
                                   "columns", {"table": "dq_rule", "key": {"connection_id": connection_id}}),
    }
    facts.update(column_class_facts(p, scope, now, connection_id))
    if t_cap == "supported":
        facts["tables_without_meaning"] = fact(
            "tables_without_meaning", sum(1 for t in tables if not (t["comments"] or "").strip()), "Observed",
            "tables", tm)
    if c_cap == "supported":
        facts["columns_without_meaning"] = fact(
            "columns_without_meaning", sum(1 for c in cols if not (c["source_comment"] or "").strip()), "Observed",
            "columns", cm)
    return facts, {"dictionary_tables": t_rows, "dictionary_columns": c_rows}


# --------------------------------------------------------------: DOC-023's data asset inventory

def collect_inventory(tenant_id: str, connection_id: str, now: str
                      ) -> Tuple[Dict[str, Fact], Dict[str, List[Dict[str, Any]]]]:
    """(facts, registers) for DOC-023: one row per data asset (table or view) of the connection -- identity and
    accountability (source system, schema, kind, business domain, owner, steward, criticality), protection
    (classification -- the enforced one, -- and personal-data columns: the same query as SAR-13) and volume and freshness (rows, when
    MagnifyData last measured it, when it last landed, the latest result of a FRESHNESS quality rule).

    Criticality is recorded nowhere MagnifyData reads: every row says "to be set" with its question, never a guess.
    The data's OWN freshness (the newest record) is not measured in this edition: profiling keeps maximum values for
    numeric columns only -- the document says so instead of presenting the measuring time as the data's age."""
    p = {"t": tenant_id, "c": connection_id}
    scope = {"tenant_id": tenant_id, "connection_id": connection_id}
    conn = database.fetch_one("SELECT connection_name, type FROM connection_metadata WHERE tenant_id = :t AND "
                              "connection_id = :c", p) or {}
    try:
        import engines.registry as registry
        engine = registry.resolve(conn.get("type")).name
    except Exception:  # files, SaaS: the stored type, as recorded
        engine = conn.get("type") or "type not recorded"
    system = f"{conn.get('connection_name') or connection_id} ({engine})"
    tables = database.fetch_all(
        "SELECT tm.table_id, tm.table_name, tm.source_schema, tm.table_type, tm.business_domain, tm.data_owner, "
        "tm.data_steward, tm.classification, tm.last_landed_at, p.row_count, p.profiled_at "
        "FROM table_metadata tm LEFT JOIN LATERAL (SELECT row_count, profiled_at FROM table_profile tp WHERE "
        "tp.table_id = tm.table_id ORDER BY tp.profiled_at DESC, tp.profile_id DESC LIMIT 1) p ON TRUE "
        "WHERE tm.tenant_id = :t AND tm.connection_id = :c AND tm.active_flag IS TRUE ORDER BY tm.table_name", p)
    pii: Dict[str, List[bool]] = {}
    for r in _pii_rows(p):
        pii.setdefault(r["table_name"], []).append(bool(r["is_reviewed"]))
    fresh: Dict[str, Dict[str, Any]] = {}
    for r in database.fetch_all(
            "SELECT r.table_id, r.rule_name, r.status, r.reviewed_by, r.is_reviewed, e.at, res.failed_records "
            "FROM dq_rule r LEFT JOIN LATERAL (SELECT x.execution_id, COALESCE(x.completed_at, x.started_at) AS at "
            "FROM dq_rule_execution x WHERE x.rule_id = r.rule_id AND x.status = 'success' ORDER BY "
            "COALESCE(x.completed_at, x.started_at) DESC LIMIT 1) e ON TRUE LEFT JOIN dq_result res ON "
            f"res.execution_id = e.execution_id WHERE r.tenant_id = :t AND r.table_id IN ({_TABLES}) AND "
            "r.active_flag IS TRUE AND upper(r.rule_type) = 'FRESHNESS' AND r.status NOT IN ('rejected', 'inactive') "
            "ORDER BY r.table_id, e.at DESC NULLS LAST, r.rule_name", p):
        fresh.setdefault(r["table_id"], r)          # the most recently run freshness rule of each asset

    def when(ts: Any) -> str:
        return _R.human_time(ts)

    def check(r: Optional[Dict[str, Any]]) -> str:
        if not r:
            return "no freshness rule"
        state = approval_state(r["status"], r["reviewed_by"], r["is_reviewed"], author=r.get("created_by"))
        if r["at"] is None:
            return f"{r['rule_name']}: not run ({state})"
        result = "failed" if (r["failed_records"] or 0) > 0 else "passed"
        return f"{r['rule_name']}: {result} on {_R.human_time(r['at'], with_time=False)} ({state})"

    reg, prot, fr = [], [], []
    for t in tables:
        name = t["table_name"]
        flags = pii.get(name, [])
        reg.append({"Asset": name, "Kind": (t["table_type"] or "table").lower(), "Source system": system,
                    "Schema": t["source_schema"] or None, "Business domain": t["business_domain"] or None,
                    "Owner": t["data_owner"] or None, "Steward": t["data_steward"] or None,
                    "Criticality": "to be set (Q-004)"})
        prot.append({"Asset": name, "Classification": table_class(t["classification"]),
                     "Personal-data columns": f"{len(flags)} ({sum(flags)} confirmed, {len(flags) - sum(flags)} "
                                              "suggested)" if flags else "none found"})
        fr.append({"Asset": name, "Rows": t["row_count"] if t["row_count"] is not None else "not measured",
                   "Last measured": when(t["profiled_at"]) if t["profiled_at"] else "not measured",
                   "Last landed": when(t["last_landed_at"]) if t["last_landed_at"] else "not landed",
                   "Freshness check": check(fresh.get(t["table_id"]))})
    ran = [r for r in fresh.values() if r["at"] is not None]
    tp = {"table": "table_profile", "key": {"connection_id": connection_id}}
    dqr = {"table": "dq_result", "key": {"connection_id": connection_id, "rule_type": "FRESHNESS"},
           "rules_version": "latest run per rule"}
    facts = {
        "pii_tables": pii_tables_fact(len(pii), scope, now, connection_id),
        "assets_not_measured": Fact(fact_key="assets_not_measured",
                                    value=sum(1 for t in tables if t["profiled_at"] is None), label="Observed",
                                    unit="tables", scope=dict(scope), observed_at=now, source=tp),
        "assets_with_freshness_check": Fact(fact_key="assets_with_freshness_check", value=len(ran), label="Measured",
                                            unit="tables", scope=dict(scope), observed_at=now, source=dqr),
        "assets_freshness_failing": Fact(fact_key="assets_freshness_failing",
                                         value=sum(1 for r in ran if (r["failed_records"] or 0) > 0),
                                         label="Measured", unit="tables", scope=dict(scope), observed_at=now,
                                         source=dqr),
    }
    return facts, {"asset_register": reg, "asset_protection": prot, "asset_freshness": fr}


# --------------------------------------------------------------: DOC-027's metadata coverage

def collect_coverage(tenant_id: str, connection_id: str, now: str
                     ) -> Tuple[Dict[str, Fact], Dict[str, List[Dict[str, Any]]]]:
    """(facts, registers) for DOC-027: how much of the connection's metadata is recorded -- per element ("x of y
    (z%)", where it comes from, whether it counts toward a COMPLETE table) and per table (what it lacks, most
    missing first).

    "Described" is the database's own comment only, not SAR-14's "a description or a comment": MagnifyData's
    descriptions are not counted. Elements the engine cannot expose (comments, primary keys -- the capability map,
    F4) read "not readable" / "not established" and are LEFT OUT of "complete", never counted as missing. Links
    to business terms are not assessable in this edition (SAR-17's S3.4). Targets are asked, never set."""
    import readiness
    p = {"t": tenant_id, "c": connection_id}
    scope = {"tenant_id": tenant_id, "connection_id": connection_id}
    row = database.fetch_one("SELECT type FROM connection_metadata WHERE tenant_id = :t AND connection_id = :c", p)
    try:
        import engines.registry as registry
        family = registry.resolve((row or {}).get("type")).family
    except Exception:
        family = None
    cap = readiness.engine_capability(family)
    tables = database.fetch_all(
        "SELECT tm.table_id, tm.table_name, tm.comments, tm.data_owner, tm.data_steward, tm.business_domain, "
        "tm.classification, tm.primary_key_columns, EXISTS (SELECT 1 FROM column_metadata k WHERE "
        "k.table_id = tm.table_id AND k.is_primary_key) AS col_key, EXISTS (SELECT 1 FROM table_profile tp WHERE "
        "tp.table_id = tm.table_id) AS profiled, EXISTS (SELECT 1 FROM dq_rule r WHERE r.table_id = tm.table_id AND "
        "r.active_flag IS TRUE AND r.status NOT IN ('rejected', 'inactive')) AS ruled FROM table_metadata tm "
        "WHERE tm.tenant_id = :t AND tm.connection_id = :c AND tm.active_flag IS TRUE ORDER BY tm.table_name", p)
    cols: Dict[str, List[bool]] = {}
    for r in database.fetch_all(f"SELECT table_id, source_comment FROM column_metadata WHERE table_id IN ({_TABLES})",
                                p):
        cols.setdefault(r["table_id"], []).append(bool((r["source_comment"] or "").strip()))
    evid = {r["table_id"]: r["n"] for r in database.fetch_all(
        f"SELECT table_id, count(*) n FROM column_evidence WHERE tenant_id = :t AND table_id IN ({_TABLES}) "
        "GROUP BY table_id", p)}

    def filled(v: Any) -> bool:
        return bool(str(v or "").strip())
    # (element, how a table has it, source, capability key or None) -- the elements that make a table COMPLETE
    checks = [("comment", "Table comment (in the database)", lambda t: filled(t["comments"]), "the database's catalog",
               "table_comments"),
              ("owner", "Owner", lambda t: filled(t["data_owner"]), "recorded in MagnifyData", None),
              ("steward", "Steward", lambda t: filled(t["data_steward"]), "recorded in MagnifyData", None),
              ("business domain", "Business domain", lambda t: filled(t["business_domain"]), "recorded in MagnifyData",
               None),
              ("classification", "Classification (highest of its columns)", lambda t: filled(t["classification"]),
               "set by MagnifyData from its columns", None),
              ("primary key", "Primary key declared", lambda t: t["col_key"] or filled(t["primary_key_columns"]),
               "the database's catalog", "primary_keys")]
    readable = {short: (key is None or cap[key] == "supported") for short, _, _, _, key in checks}
    n = len(tables)
    all_cols = sum(len(v) for v in cols.values())
    target = "to be set (Q-002)"

    def unreadable(key: Optional[str]) -> str:
        return UNREADABLE["unsupported" if cap[key] == "unsupported" else "unknown"]
    elements = []
    for short, label, has, source, key in checks:
        share = _share(sum(1 for t in tables if has(t)), n) if readable[short] else unreadable(key)
        elements.append({"Metadata": label, "Level": "table", "Share": share, "Source": source,
                         "Counts toward complete": "yes" if readable[short] else "no (not readable)",
                         "Target": target})
    col_ok = cap["column_comments"] == "supported"
    elements.append({"Metadata": "Column comment (in the database)", "Level": "column",
                     "Share": _share(sum(sum(v) for v in cols.values()), all_cols) if col_ok
                     else unreadable("column_comments"), "Source": "the database's catalog",
                     "Counts toward complete": "yes" if col_ok else "no (not readable)", "Target": target})
    elements += [
        {"Metadata": "Profiled by MagnifyData", "Level": "table", "Share": _share(sum(1 for t in tables if t["profiled"]), n),
         "Source": "measured by MagnifyData", "Counts toward complete": "no", "Target": target},
        {"Metadata": "Column with a measured verdict", "Level": "column", "Share": _share(sum(evid.values()), all_cols),
         "Source": "measured by MagnifyData", "Counts toward complete": "no", "Target": target},
        {"Metadata": "At least one quality rule", "Level": "table", "Share": _share(sum(1 for t in tables if t["ruled"]), n),
         "Source": "held by MagnifyData", "Counts toward complete": "no", "Target": target},
        {"Metadata": "Business term linked", "Level": "column", "Share": "not available in this version",
         "Source": "not available in this version", "Counts toward complete": "no",
         "Target": "not applicable until it can be measured"}]

    gaps, complete = [], 0
    for t in tables:
        tc = cols.get(t["table_id"], [])
        missing = [short for short, _, has, _, _ in checks if readable[short] and not has(t)]
        if col_ok and not all(tc):
            missing.append("column comments")
        complete += 0 if missing else 1
        gaps.append({"Table": t["table_name"], "Missing": ", ".join(missing) or "nothing",
                     "Columns commented": f"{sum(tc)} of {len(tc)}" if col_ok else "not readable",
                     "_n": len(missing)})
    gaps.sort(key=lambda g: (-g["_n"], g["Table"]))
    for g in gaps:
        del g["_n"]
    incomplete = Fact(fact_key="tables_incomplete", value=n - complete, label="Derived", unit="tables",
                      scope=dict(scope), observed_at=now,
                      source={"table": "table_metadata", "key": {"connection_id": connection_id}},
                      formula="active tables minus complete tables", input_fact_ids=["tables", "tables_complete"])
    facts = {"tables_incomplete": incomplete, "tables_complete": Fact(
        fact_key="tables_complete", value=complete, label="Derived", unit="tables", scope=dict(scope),
        observed_at=now, source={"table": "table_metadata", "key": {"connection_id": connection_id}},
        formula="tables with every readable element recorded: database comment, owner, steward, business domain, "
                "classification, primary key, and a comment on every column",
        input_fact_ids=["table_metadata", "column_metadata", "engine_capabilities"])}
    return facts, {"coverage_elements": elements, "coverage_gaps": gaps}


# --------------------------------------------------------------: DOC-053's classification register

def _levels() -> Tuple[str, ...]:
    import security
    return tuple(reversed(security.CLASSIFICATION_LEVELS))   # the one list, highest first


LEVELS = _levels()
UNKNOWN_LEVEL = "Restricted -- not a level masking knows"


def enforced_as(value: Any) -> str:
    """What security.py's masking does with a column's class (security.effective_level): the four levels as
    they are; no class -> Internal; any other value -> Restricted (fail closed -- before it was ranked Public)."""
    import security
    v = str(value or "").strip()
    if v and v not in LEVELS:
        return UNKNOWN_LEVEL
    return security.effective_level(v)


def collect_classification(tenant_id: str, connection_id: str, now: str
                           ) -> Tuple[Dict[str, Fact], Dict[str, List[Dict[str, Any]]]]:
    """(facts, registers) for DOC-053, on the ENFORCED basis: the class values in use with what each is
    enforced as and how many tables and columns carry it (confirmed / suggested), every table's class (the highest
    of its columns, derived) with its columns by class, and every column's class, enforced level, kind of sensitive
    data and personal-data state. Two objective hazards are counted: personal-data columns enforced as Public, and
    class values masking does not know (it treats them as Restricted, so they hide data until fixed). What each level MEANS and how it must be handled
    is the customer's policy -- asked, and Enterprise."""
    p = {"t": tenant_id, "c": connection_id}
    scope = {"tenant_id": tenant_id, "connection_id": connection_id}
    tables = database.fetch_all("SELECT table_id, table_name, classification FROM table_metadata WHERE tenant_id = :t "
                                "AND connection_id = :c AND active_flag IS TRUE ORDER BY table_name", p)
    names = {t["table_id"]: t["table_name"] for t in tables}
    cols = database.fetch_all(
        "SELECT cm.table_id, cm.column_name, sc.classification, sc.sensitivity_category, sc.pii_category, "
        "sc.is_reviewed FROM column_metadata cm LEFT JOIN semantic_column_metadata sc ON sc.table_id = cm.table_id "
        f"AND sc.column_name = cm.column_name WHERE cm.table_id IN ({_TABLES}) "
        "ORDER BY cm.table_id, cm.ordinal_position, cm.column_name", p)

    def value(c):
        return str(c["classification"] or "").strip() or "not set"
    seen = [value(c) for c in cols] + [str(t["classification"] or "").strip() or "not set" for t in tables]
    order = [x for x in LEVELS] + sorted({v for v in seen if v not in LEVELS and v != "not set"}) + ["not set"]
    levels = []
    for lv in order:
        cs = [c for c in cols if value(c) == lv]
        nt = sum(1 for t in tables if (str(t["classification"] or "").strip() or "not set") == lv)
        if lv not in LEVELS and lv != "not set" and not cs and not nt:
            continue
        levels.append({"Level": lv, "Enforced as": "Internal" if lv == "not set" else enforced_as(lv), "Tables": nt,
                       "Columns": len(cs),
                       "Confirmed by a person": sum(1 for c in cs if lv != "not set" and c["is_reviewed"]),
                       "Suggested": sum(1 for c in cs if lv != "not set" and not c["is_reviewed"])})
    by_table: Dict[str, List[Dict[str, Any]]] = {}
    for c in cols:
        by_table.setdefault(c["table_id"], []).append(c)
    t_rows, c_rows = [], []
    for t in tables:
        tc = by_table.get(t["table_id"], [])
        counts = {lv: sum(1 for c in tc if value(c) == lv) for lv in order}
        t_rows.append({"Table": t["table_name"], "Classification": table_class(t["classification"]),
                       "Columns by class": ", ".join(f"{lv} {n}" for lv, n in counts.items() if n) or "no columns",
                       "Confirmed by a person": f"{sum(1 for c in tc if value(c) != 'not set' and c['is_reviewed'])} "
                                                f"of {len(tc)}",
                       "Personal-data columns": sum(1 for c in tc if (c["pii_category"] or "").strip())})
        for c in tc:
            pii = (c["pii_category"] or "").strip()
            c_rows.append({"Table": t["table_name"], "Column": c["column_name"],
                           "Classification": column_class(c["classification"], c["is_reviewed"]),
                           "Enforced as": enforced_as(c["classification"]),
                           "Kind of sensitive data": (c["sensitivity_category"] or "").strip() or "none recorded",
                           "Personal data": f"{pii} ({'confirmed' if c['is_reviewed'] else 'suggested'})" if pii
                           else "none found"})
    src = {"table": "semantic_column_metadata", "key": {"connection_id": connection_id, "field": "classification"},
           "rules_version": "security.effective_level (unknown value -> Restricted, #500; none -> Internal)"}

    def fact(name, n):
        return Fact(fact_key=name, value=n, label="Observed", unit="columns", scope=dict(scope), observed_at=now,
                    source=src)
    facts = {
        "pii_columns_public": fact("pii_columns_public", sum(
            1 for c in cols if (c["pii_category"] or "").strip()
            and enforced_as(c["classification"]) == "Public")),
        "columns_class_unknown_level": fact("columns_class_unknown_level", sum(
            1 for c in cols if enforced_as(c["classification"]) == UNKNOWN_LEVEL)),
        **column_class_facts(p, scope, now, connection_id),
    }
    return facts, {"classification_levels": levels, "classified_tables": t_rows, "classified_columns": c_rows}


# --------------------------------------------------------------: DOC-043's personal data inventory

def collect_personal_data(tenant_id: str, connection_id: str, now: str
                          ) -> Tuple[Dict[str, Fact], Dict[str, List[Dict[str, Any]]]]:
    """(facts, registers) for DOC-043: where each kind of personal data lives, how much, and who sees it unmasked in
    MagnifyData -- COUNTS AND CATEGORIES ONLY: only metadata is read, never a value of any row.

    A kind is the recorded personal-data category, trimmed and lower-cased (so "Email" and "email " are one kind).
    Who confirmed a column: the latest pii_review_event. Enforced level: security.effective_level.
    Who sees it unmasked: security.get_visibility for every role named in the table's access policies; because every
    role has at least an Internal ceiling, a Public / Internal personal-data column is open to EVERY role. Landing
    encryption: pii_encryption.column_policy (a person's "none" turns it off). Access at the source itself, outside
    MagnifyData, is not assessed here."""
    import pii_encryption
    import security
    p = {"t": tenant_id, "c": connection_id}
    scope = {"tenant_id": tenant_id, "connection_id": connection_id}
    tables = database.fetch_all(
        "SELECT tm.table_id, tm.table_name, (SELECT row_count FROM table_profile tp WHERE tp.table_id = tm.table_id "
        "ORDER BY tp.profiled_at DESC, tp.profile_id DESC LIMIT 1) AS row_count FROM table_metadata tm "
        "WHERE tm.tenant_id = :t AND tm.connection_id = :c AND tm.active_flag IS TRUE ORDER BY tm.table_name", p)
    tname = {t["table_id"]: t["table_name"] for t in tables}
    trows = {t["table_id"]: t["row_count"] for t in tables}
    cols = database.fetch_all(
        "SELECT sc.table_id, sc.column_name, sc.pii_category, sc.classification, sc.is_reviewed, sc.pii_encryption "
        "FROM semantic_column_metadata sc JOIN column_metadata cm ON cm.table_id = sc.table_id AND cm.column_name = "
        f"sc.column_name WHERE sc.table_id IN ({_TABLES}) AND NULLIF(btrim(COALESCE(sc.pii_category, '')), '') "
        "IS NOT NULL ORDER BY sc.table_id, cm.ordinal_position, sc.column_name", p)
    last = {(r["table_id"], r["column_name"]): r for r in database.fetch_all(
        "SELECT DISTINCT ON (table_id, column_name) table_id, column_name, decision, reviewed_by, reviewed_at "
        f"FROM pii_review_event WHERE tenant_id = :t AND table_id IN ({_TABLES}) "
        "ORDER BY table_id, column_name, reviewed_at DESC, event_id DESC", p)}
    enc: Dict[str, Dict[str, str]] = {}
    seen: Dict[str, Dict[str, bool]] = {}
    for tid in sorted({c["table_id"] for c in cols}):
        enc[tid] = pii_encryption.column_policy(tenant_id, tid)
        roles = sorted({str((x.get("policy_expression") or {}).get("role")) for x in
                        security.get_policies_for_table(tid, tenant_id=tenant_id)
                        if (x.get("policy_expression") or {}).get("role")})
        seen[tid] = {r: security.get_visibility(r, tid, tenant_id=tenant_id) for r in roles}

    def kind(c):
        return " ".join(str(c["pii_category"]).split()).lower()

    def status(c):
        if not c["is_reviewed"]:
            return "suggested, not reviewed"
        e = last.get((c["table_id"], c["column_name"]))
        if not e or e["decision"] == "rejected":
            return "confirmed (no review record)"
        return f"confirmed by {e['reviewed_by']} on {_R.human_time(e['reviewed_at'], with_time=False)}"

    def who(c):
        level = security.effective_level(c["classification"])
        if security._CLASSIFICATION_RANK[level] <= security._CLASSIFICATION_RANK[security.DEFAULT_MAX_CLASSIFICATION]:
            return "every role"
        names = [r for r, vis in seen.get(c["table_id"], {}).items() if vis.get(c["column_name"])]
        return ", ".join(names) or "no role (masked for everyone)"

    col_rows, by_kind = [], {}
    for c in cols:
        mode = enc.get(c["table_id"], {}).get(c["column_name"])
        off = (c["pii_encryption"] or "").strip() == pii_encryption.NONE
        col_rows.append({"Table": tname[c["table_id"]], "Column": c["column_name"], "Kind of personal data": kind(c),
                         "Status": status(c), "Enforced as": security.effective_level(c["classification"]),
                         "Visible unmasked to": who(c),
                         "Encrypted when landed": f"yes ({mode})" if mode else
                         ("no -- turned off by a person" if off else "no")})
        by_kind.setdefault(kind(c), []).append(c)
    order = ("Restricted", "Confidential", "Internal", "Public")
    kinds = []
    for k in sorted(by_kind):
        cs = by_kind[k]
        tids = sorted({c["table_id"] for c in cs})
        levels = [security.effective_level(c["classification"]) for c in cs]
        rows = [trows[t] for t in tids if trows.get(t) is not None]
        kinds.append({"Kind of personal data": k, "Tables": len(tids), "Columns": len(cs),
                      "Confirmed by a person": sum(1 for c in cs if c["is_reviewed"]),
                      "Suggested": sum(1 for c in cs if not c["is_reviewed"]),
                      "Rows in the tables holding it": sum(rows) if rows else "not measured",
                      "Enforced as": ", ".join(f"{lv} {levels.count(lv)}" for lv in sorted(
                          set(levels), key=lambda x: order.index(x) if x in order else 9))})
    src = {"table": "semantic_column_metadata", "key": {"connection_id": connection_id, "field": "pii_category"}}

    def fact(name, n, unit, source=src, label="Observed", **extra):
        return Fact(fact_key=name, value=n, label=label, unit=unit, scope=dict(scope), observed_at=now,
                    source=source, **extra)
    facts = {
        "pii_categories": fact("pii_categories", len(by_kind), "kinds"),
        "pii_columns_open": fact("pii_columns_open", sum(1 for r in col_rows if r["Visible unmasked to"] == "every role"),
                                 "columns", {"table": "semantic_column_metadata", "key": {
                                     "connection_id": connection_id, "field": "classification"},
                                     "rules_version": "security: every role's ceiling is at least Internal"}),
        "pii_columns_encryption_off": fact("pii_columns_encryption_off",
                                           sum(1 for c in cols if (c["pii_encryption"] or "").strip()
                                               == pii_encryption.NONE), "columns",
                                           {"table": "semantic_column_metadata",
                                            "key": {"connection_id": connection_id, "field": "pii_encryption"}}),
        "pii_tables": pii_tables_fact(len({r["table_name"] for r in _pii_rows(p)}), scope, now, connection_id),
    }
    return facts, {"personal_data_map": kinds, "personal_data_columns": col_rows}


# --------------------------------------------------------------: DOC-035's quality rules catalogue

STATE_ORDER = ("approved by a person", "approved by the author only", "approved automatically", "approved, approver not recorded",
               "reviewed, not approved", "suggested")
_PARAMETER_TYPES = {"VALID_FORMAT", "MIN", "MAX", "RANGE", "ALLOWED_VALUES"}


def collect_quality_catalogue(tenant_id: str, connection_id: str, now: str
                              ) -> Tuple[Dict[str, Fact], Dict[str, List[Dict[str, Any]]]]:
    """(facts, registers) for DOC-035, from the shared rule query (quality_rules): every rule in use with what it
    checks as a plain sentence (plain_rule) -- its values WITHHELD on a personal-data
    column, since a pattern or a list of values can reveal the data --, where it came from, its approval state
    owner, steward, severity, latest run and open issue; and the rules by approval state. The counts by state
    are SAR-14's facts (collect_governance), read from the same rules."""
    p = {"t": tenant_id, "c": connection_id}
    scope = {"tenant_id": tenant_id, "connection_id": connection_id}
    names = {r["table_id"]: r["table_name"] for r in database.fetch_all(
        "SELECT table_id, table_name FROM table_metadata WHERE tenant_id = :t AND connection_id = :c", p)}
    personal = {(r["table_id"], r["column_name"]) for r in database.fetch_all(
        f"SELECT table_id, column_name FROM semantic_column_metadata WHERE table_id IN ({_TABLES}) AND "
        "NULLIF(btrim(COALESCE(pii_category, '')), '') IS NOT NULL", p)}
    rules = quality_rules(p)
    all_names = {x["table_id"]: x["table_name"] for x in database.fetch_all(   # a reference may cross connections
        "SELECT table_id, table_name FROM table_metadata WHERE tenant_id = :t", p)}

    def checks(r):
        try:
            d = json.loads(r["rule_definition"] or "{}")
        except (TypeError, ValueError):
            d = {}
        return plain_rule(r["rule_type"], r["column_name"], d, lambda i: all_names.get(i, i),
                          personal=(r["table_id"], r["column_name"]) in personal)   # a sentence

    def origin(r):
        if (r["suggested_by"] or "") == "profiling":
            return "suggested from the profile"
        if r["suggested_by"]:
            return f"suggested by {r['suggested_by']}"
        return f"written by {r['created_by']}" if r["created_by"] else "written by a person (name not recorded)"

    def latest(r):
        if r["pass_pct"] is None:
            return "not run"
        day = _R.human_time(r["at"], with_time=False) if r["at"] else "an unrecorded date"
        if (r["failed"] or 0) > 0:
            return f"{r['failed']} of {r['total']} failed on {day}"
        return f"passed on {day}"
    cat = [{"Table": names.get(r["table_id"]), "Column": r["column_name"] or WHOLE_TABLE, "Rule": r["rule_name"],
            "What it checks": checks(r), "Severity": r["severity"], "Origin": origin(r),
            "Status": approval_state(r["status"], r["reviewed_by"], r["is_reviewed"], author=r.get("created_by")),
            "Owner": r["owner"] or None, "Steward": r["steward"] or None, "Latest run": latest(r),
            "Open issue": "yes" if r["open_issue"] else "no"} for r in rules]
    by_state = []
    for st in STATE_ORDER:
        rs = [r for r, c in zip(rules, cat) if c["Status"] == st]
        if rs:
            ran = [r for r in rs if r["pass_pct"] is not None]
            by_state.append({"State": st, "Rules": len(rs), "Run": len(ran),
                             "Failing on the latest run": sum(1 for r in ran if (r["failed"] or 0) > 0)})
    facts = {"dq_rules_from_profile": Fact(
        fact_key="dq_rules_from_profile", value=sum(1 for r in rules if (r["suggested_by"] or "") == "profiling"),
        label="Observed", unit="rules", scope=dict(scope), observed_at=now,
        source={"table": "dq_rule", "key": {"connection_id": connection_id, "suggested_by": "profiling"}})}
    return facts, {"rules_by_state": by_state, "quality_rule_catalogue": cat}


# --------------------------------------------------------------: DOC-036's profiling and quality assessment

DIMENSIONS = (("Completeness", {"NOT_NULL"}), ("Uniqueness", {"UNIQUE"}),
              ("Validity", {"VALID_FORMAT", "MIN", "MAX", "RANGE", "ALLOWED_VALUES"}),
              ("Consistency", {"REFERENCE_EXISTS"}), ("Timeliness", {"FRESHNESS"}), ("Volume", {"ROW_COUNT"}))


def collect_profile_assessment(tenant_id: str, connection_id: str, now: str
                               ) -> Tuple[Dict[str, Fact], Dict[str, List[Dict[str, Any]]]]:
    """(facts, registers) for DOC-036: what MagnifyData MEASURED -- per table (rows, duplicate rows, columns
    profiled and fully filled, the least-filled column), per column (share filled, empty values, distinct values,
    what it holds), rule results by quality dimension (each rule type mapped to one dimension; all six shown so a
    dimension with no rule is visible) from the shared rule query, and the unresolved quality issues.

    COUNTS ONLY: profiling also keeps minimum, maximum and mean values, which are data -- they are never read here.
    Per column the latest measurement of each count is used (an older run is superseded)."""
    p = {"t": tenant_id, "c": connection_id}
    scope = {"tenant_id": tenant_id, "connection_id": connection_id}
    tables = database.fetch_all(
        "SELECT tm.table_id, tm.table_name, tp.row_count, tp.duplicate_rows, tp.profiled_at FROM table_metadata tm "
        "LEFT JOIN LATERAL (SELECT row_count, duplicate_rows, profiled_at FROM table_profile x WHERE x.table_id = "
        "tm.table_id ORDER BY x.profiled_at DESC, x.profile_id DESC LIMIT 1) tp ON TRUE WHERE tm.tenant_id = :t AND "
        "tm.connection_id = :c AND tm.active_flag IS TRUE ORDER BY tm.table_name", p)
    names = {t["table_id"]: t["table_name"] for t in tables}
    latest: Dict[Tuple[str, str], Dict[str, str]] = {}
    for r in database.fetch_all(   # counts only -- never min_value / max_value / mean / median / samples
            "SELECT DISTINCT ON (table_id, column_name, attribute_id) table_id, column_name, attribute_id, "
            f"attribute_value FROM profiling_results WHERE tenant_id = :t AND table_id IN ({_TABLES}) AND "
            "attribute_id IN ('null_count', 'row_count', 'distinct_count') "
            "ORDER BY table_id, column_name, attribute_id, profiled_at DESC, result_id DESC", p):
        latest.setdefault((r["table_id"], r["column_name"]), {})[r["attribute_id"]] = r["attribute_value"]
    order = {(r["table_id"], r["column_name"]): (r["ordinal_position"] or 0, r["kind"]) for r in database.fetch_all(
        "SELECT cm.table_id, cm.column_name, cm.ordinal_position, ce.kind FROM column_metadata cm LEFT JOIN "
        "column_evidence ce ON ce.table_id = cm.table_id AND ce.column_name = cm.column_name "
        f"WHERE cm.table_id IN ({_TABLES})", p)}

    def num(v):
        try:
            return float(v)
        except (TypeError, ValueError):
            return None
    cols, per_table = [], {}
    for (tid, col), m in sorted(latest.items(), key=lambda kv: (names.get(kv[0][0], ""),
                                                               order.get(kv[0], (0, None))[0], kv[0][1])):
        if tid not in names:
            continue
        nulls, rows, distinct = num(m.get("null_count")), num(m.get("row_count")), num(m.get("distinct_count"))
        share = None if nulls is None or not rows else 100.0 * (rows - nulls) / rows
        cols.append({"Table": names[tid], "Column": col,
                     "Share filled": f"{share:.1f}%" if share is not None else "not measured",
                     "Empty values": int(nulls) if nulls is not None else "not measured",
                     "Distinct values": int(distinct) if distinct is not None else "not measured",
                     "Holds": order.get((tid, col), (0, None))[1] or "not measured", "_share": share})
        per_table.setdefault(tid, []).append(cols[-1])
    t_rows = []
    for t in tables:
        cs = per_table.get(t["table_id"], [])
        measured = [c for c in cs if c["_share"] is not None]
        low = min(measured, key=lambda c: (c["_share"], c["Column"])) if measured else None
        t_rows.append({"Table": t["table_name"],
                       "Rows": t["row_count"] if t["row_count"] is not None else "not profiled",
                       "Duplicate rows": (t["duplicate_rows"] if t["duplicate_rows"] is not None else "not checked")
                       if t["profiled_at"] else "not profiled",
                       "Columns profiled": len(cs), "Columns fully filled": sum(1 for c in measured
                                                                                if c["_share"] >= 100.0),
                       "Least-filled column": f"{low['Column']} ({low['_share']:.1f}% filled)" if low and
                       low["_share"] < 100.0 else ("none -- every profiled column is filled" if low else
                                                   "not profiled"),
                       "Profiled": _R.human_time(t["profiled_at"], with_time=False) if t["profiled_at"] else "not profiled"})
    for c in cols:
        del c["_share"]
    rules = quality_rules(p)
    dims = []
    for dim, types in DIMENSIONS:
        rs = [r for r in rules if str(r["rule_type"]).upper() in types]
        ran = [r for r in rs if r["pass_pct"] is not None]
        bad = [r for r in ran if (r["failed"] or 0) > 0]
        dims.append({"Dimension": dim, "Checks": "; ".join(sorted(rule_type_words(x) for x in types)),
                     "Rules": len(rs), "Run": len(ran),
                     "Passing": len(ran) - len(bad), "Failing": len(bad),
                     "Failed records": sum(int(r["failed"] or 0) for r in bad)})
    issues = database.fetch_all(
        "SELECT i.severity, i.status, i.owner, i.created_at, r.rule_name, r.table_id, r.column_name FROM dq_issue i "
        f"JOIN dq_rule r ON r.rule_id = i.rule_id WHERE i.tenant_id = :t AND r.table_id IN ({_TABLES}) AND "
        "i.status NOT IN ('resolved', 'dismissed') ORDER BY i.created_at DESC, i.issue_id", p)
    iss = [{"Table": names.get(i["table_id"]), "Column": i["column_name"] or WHOLE_TABLE, "Rule": i["rule_name"],
            "Severity": i["severity"], "Status": i["status"], "Opened": _R.human_time(i["created_at"], with_time=False),
            "Owner": i["owner"] or None} for i in issues]
    pr = {"table": "profiling_results", "key": {"connection_id": connection_id},
          "rules_version": "latest null_count / row_count per column"}

    def fact(name, n, unit, source, label="Measured"):
        return Fact(fact_key=name, value=n, label=label, unit=unit, scope=dict(scope), observed_at=now, source=source)
    measured_cols = [c for c in cols if c["Share filled"] != "not measured"]
    facts = {
        "columns_profiled": fact("columns_profiled", len(measured_cols), "columns", pr),
        "columns_fully_filled": fact("columns_fully_filled", sum(1 for c in measured_cols
                                                                 if c["Share filled"] == "100.0%"), "columns", pr),
        "dq_issues_unresolved": fact("dq_issues_unresolved", len(iss), "issues",
                                     {"table": "dq_issue", "key": {"connection_id": connection_id}}, "Observed"),
    }
    return facts, {"table_quality": t_rows, "column_completeness": cols, "quality_by_dimension": dims,
                   "unresolved_issues": iss}


# --------------------------------------------------------------: DOC-078's reference data register

def collect_reference_data(tenant_id: str, connection_id: str, now: str
                           ) -> Tuple[Dict[str, Fact], Dict[str, List[Dict[str, Any]]]]:
    """(facts, registers) for DOC-078 (code lists found -- allowed values, small value sets). A column is a
    code list when its database comment lists codes (evidence_description.parse_code_labels -- SAR-11's parser), an
    allowed-values rule is in use on it (the shared quality_rules), or MagnifyData measured it holds codes
    (column_evidence kind "code"). Values seen = the latest captured value set (_distinct_values, SAR-12's reader);
    comparison by evidence_description.code_key / check_labels (SAR-12's). A personal-data column's values are never
    shown -- only that it is a code list."""
    import evidence_description as ed
    p = {"t": tenant_id, "c": connection_id}
    scope = {"tenant_id": tenant_id, "connection_id": connection_id}
    cols = database.fetch_all(
        "SELECT tm.table_id, tm.table_name, cm.column_name, cm.source_comment, ce.kind, sc.pii_category "
        "FROM column_metadata cm JOIN table_metadata tm ON tm.table_id = cm.table_id LEFT JOIN column_evidence ce "
        "ON ce.table_id = cm.table_id AND ce.column_name = cm.column_name LEFT JOIN semantic_column_metadata sc ON "
        "sc.table_id = cm.table_id AND sc.column_name = cm.column_name WHERE tm.tenant_id = :t AND "
        "tm.connection_id = :c AND tm.active_flag IS TRUE ORDER BY tm.table_name, cm.ordinal_position, "
        "cm.column_name", p)
    rules: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for r in quality_rules(p):
        if str(r["rule_type"]).upper() == "ALLOWED_VALUES" and r["column_name"]:
            rules.setdefault((r["table_id"], r["column_name"]), r)
    values = _distinct_values(tenant_id, sorted({c["table_id"] for c in cols}))
    lists, rows = [], []
    unlisted = no_meaning = rule_suggested = 0
    for c in cols:
        key = (c["table_id"], c["column_name"])
        labels = ed.parse_code_labels(c["source_comment"])
        rule = rules.get(key)
        measured = (c["kind"] or "") == "code"
        if not (labels or rule or measured):
            continue
        found = (["database comment"] if labels else []) + \
            ([f"quality rule ({approval_state(rule['status'], rule['reviewed_by'], rule['is_reviewed'], author=rule.get('created_by'))})"]
             if rule else []) + (["measured as codes"] if measured else [])
        personal = bool((c["pii_category"] or "").strip())
        if rule and approval_state(rule["status"], rule["reviewed_by"], rule["is_reviewed"], author=rule.get("created_by")) == "suggested":
            rule_suggested += 1
        no_meaning += 0 if labels else 1
        row = {"Table": c["table_name"], "Column": c["column_name"], "Found by": "; ".join(found)}
        if personal:
            row.update({"Values listed": "not shown: personal-data column",
                        "Values seen": "not shown: personal-data column", "Seen but not listed": "not shown",
                        "Listed but not seen": "not shown"})
            lists.append(row)
            continue
        try:
            rule_vals = [str(v) for v in (json.loads(rule["rule_definition"] or "{}").get("values") or [])] \
                if rule else []
        except (TypeError, ValueError):
            rule_vals = []
        seen = values.get(key)
        listed = {ed.code_key(k): k for k in list(labels) + rule_vals}
        seen_k = {ed.code_key(v): str(v).strip() for v in seen} if seen is not None else None
        if labels and seen is not None and ed.check_labels(labels, seen)["unlabelled"]:
            unlisted += 1
        row.update({"Values listed": len(listed), "Values seen": len(seen_k) if seen_k is not None else "not captured",
                    "Seen but not listed": (sum(1 for k in seen_k if k not in listed) if listed else "n/a")
                    if seen_k is not None else "not captured",
                    "Listed but not seen": sum(1 for k in listed if k not in seen_k) if seen_k is not None and listed
                    else ("n/a" if not listed else "not captured")})
        lists.append(row)
        meanings = {ed.code_key(k): v for k, v in labels.items()}
        in_rule = {ed.code_key(v) for v in rule_vals}
        allk = list(listed) + [k for k in (seen_k or {}) if k not in listed]
        for k in allk:
            shown = listed.get(k) or (seen_k or {}).get(k)
            rows.append({"Table": c["table_name"], "Column": c["column_name"], "Value": shown,
                         "Meaning": meanings.get(k, "no meaning recorded"),
                         "In the comment": "yes" if k in meanings else "no",
                         "In the rule": "yes" if k in in_rule else "no",
                         "Seen in the data": "not captured" if seen_k is None else ("yes" if k in seen_k else "no")})
    src = {"table": "column_metadata", "key": {"connection_id": connection_id},
           "rules_version": "comment code lists, allowed-values rules, column_evidence kind code"}

    def fact(name, n, label="Observed", source=src):
        return Fact(fact_key=name, value=n, label=label, unit="columns", scope=dict(scope), observed_at=now,
                    source=source)
    facts = {
        "code_lists": fact("code_lists", len(lists)),
        "code_lists_without_meanings": fact("code_lists_without_meanings", no_meaning),
        "code_lists_with_unlisted_values": fact("code_lists_with_unlisted_values", unlisted, "Measured",
                                                {"table": "profiling_results", "key": {
                                                    "connection_id": connection_id, "attribute": "distinct_values"}}),
        "code_list_rules_suggested": fact("code_list_rules_suggested", rule_suggested, "Observed",
                                          {"table": "dq_rule", "key": {"connection_id": connection_id,
                                                                       "rule_type": "ALLOWED_VALUES"}}),
    }
    return facts, {"reference_lists": lists, "reference_values": rows}


# --------------------------------------------------------------: DOC-085's AI exposure report

AI_PURPOSES = (("nl2sql", "Answering questions", True), ("description_generation", "Writing descriptions", True),
               ("analytics", "Analytics", False), ("rag", "Searching documents", False))   # (key, words, checked)


def collect_ai_exposure(tenant_id: str, connection_id: str, now: str
                        ) -> Tuple[Dict[str, Fact], Dict[str, List[Dict[str, Any]]]]:
    """(facts, registers) for DOC-085, on what MagnifyData ENFORCES: the workspace ceilings
    (governance.get_llm_mode, governance.sample_data_allowed), each table's AI switch (semantic_table_metadata.
    ai_enabled -- governed_context's hard gate; no row = on, its default), and each column's per-purpose approvals
    (governance.get_ai_approval's fields) with who and when. "Answering questions" (nl2sql) and "writing
    descriptions" are checked by features (governance.is_ai_usable); "analytics" and "searching documents" (rag) are
    checked by none yet -- the report says so. The column-level ai_enabled flag is checked by nothing and not shown."""
    import governance
    p = {"t": tenant_id, "c": connection_id}
    scope = {"tenant_id": tenant_id, "connection_id": connection_id}
    mode = governance.get_llm_mode(tenant_id)
    samples = governance.sample_data_allowed(tenant_id)
    tables = database.fetch_all(
        "SELECT tm.table_id, tm.table_name, COALESCE(st.ai_enabled, TRUE) AS ai_on FROM table_metadata tm "
        "LEFT JOIN semantic_table_metadata st ON st.table_id = tm.table_id WHERE tm.tenant_id = :t AND "
        "tm.connection_id = :c AND tm.active_flag IS TRUE ORDER BY tm.table_name", p)
    on = {t["table_id"]: bool(t["ai_on"]) for t in tables}
    sel = ", ".join(f"sc.ai_approved_{k}, sc.ai_approved_{k}_by, sc.ai_approved_{k}_at" for k, _, _ in AI_PURPOSES)
    cols = database.fetch_all(
        f"SELECT sc.table_id, sc.column_name, sc.pii_category, sc.classification, sc.is_reviewed, {sel} "
        "FROM semantic_column_metadata sc JOIN column_metadata cm ON cm.table_id = sc.table_id AND cm.column_name = "
        f"sc.column_name WHERE sc.table_id IN ({_TABLES}) ORDER BY sc.table_id, cm.ordinal_position, sc.column_name", p)
    names = {t["table_id"]: t["table_name"] for t in tables}
    approved_cols, unattributed, no_effect, unused = [], 0, 0, 0
    per_table: Dict[str, Dict[str, int]] = {}
    for c in cols:
        if not any(c[f"ai_approved_{k}"] for k, _, _ in AI_PURPOSES):
            continue
        row = {"Table": names[c["table_id"]], "Column": c["column_name"]}
        for k, words, checked in AI_PURPOSES:
            if not c[f"ai_approved_{k}"]:
                row[words] = "no"
                continue
            per_table.setdefault(c["table_id"], {}).setdefault(words, 0)
            per_table[c["table_id"]][words] += 1
            by = (c[f"ai_approved_{k}_by"] or "").strip()
            cell = f"approved by {by} on {_R.human_time(c[f'ai_approved_{k}_at'], with_time=False)}" if by \
                else "approved, approver not recorded"
            unattributed += 0 if by else 1
            if not on.get(c["table_id"], True):
                cell += " (no effect: the table's AI switch is off)"
                no_effect += 1
            elif not checked:
                cell += " (not used by any feature yet)"
                unused += 1
            row[words] = cell
        pii = (c["pii_category"] or "").strip()
        row["Personal data"] = f"{pii} ({'confirmed' if c['is_reviewed'] else 'suggested'})" if pii else "none found"
        row["Classification"] = column_class(c["classification"], c["is_reviewed"])
        row["_pii"], row["_sens"] = bool(pii), _enforced_rank(c["classification"]) >= 2
        approved_cols.append(row)
    t_rows = [{"Table": t["table_name"], "AI switch": "on" if t["ai_on"] else "off",
               **{w: per_table.get(t["table_id"], {}).get(w, 0) for _, w, _ in AI_PURPOSES}} for t in tables]
    pii_n = sum(1 for r in approved_cols if r["_pii"])
    sens_n = sum(1 for r in approved_cols if r["_sens"])
    either = sum(1 for r in approved_cols if r["_pii"] or r["_sens"])
    for r in approved_cols:
        del r["_pii"], r["_sens"]
    ten = {"table": "tenant settings", "key": {"tenant_id": tenant_id}}
    sem = {"table": "semantic_column_metadata", "key": {"connection_id": connection_id, "field": "ai_approved_*"}}

    def fact(name, n, unit, source, label="Observed"):
        return Fact(fact_key=name, value=int(n), label=label, unit=unit, scope=dict(scope), observed_at=now,
                    source=source)
    facts = {
        "llm_disabled": fact("llm_disabled", mode == "DISABLED", "settings", ten),
        "llm_metadata_only": fact("llm_metadata_only", mode == "METADATA_ONLY", "settings", ten),
        "llm_with_samples": fact("llm_with_samples", mode == "METADATA_AND_SAMPLES", "settings", ten),
        "samples_allowed": fact("samples_allowed", samples, "settings", ten),
        "samples_not_allowed": fact("samples_not_allowed", not samples, "settings", ten),
        "tables_ai_on": fact("tables_ai_on", sum(1 for t in tables if t["ai_on"]), "tables",
                             {"table": "semantic_table_metadata", "key": {"connection_id": connection_id,
                                                                         "field": "ai_enabled"}}),
        "ai_columns": fact("ai_columns", len(approved_cols), "columns", sem),
        "ai_pii_columns": fact("ai_pii_columns", pii_n, "columns", sem),
        "ai_sensitive_class_columns": fact("ai_sensitive_class_columns", sens_n, "columns", sem),
        "ai_sensitive_columns": fact("ai_sensitive_columns", either, "columns", sem),
        "ai_unattributed_approvals": fact("ai_unattributed_approvals", unattributed, "approvals", sem),
        "ai_no_effect_approvals": fact("ai_no_effect_approvals", no_effect, "approvals", sem),
        "ai_unused_purpose_approvals": fact("ai_unused_purpose_approvals", unused, "approvals", sem),
    }
    return facts, {"ai_tables": t_rows, "ai_columns": approved_cols}


def _enforced_rank(value: Any) -> int:
    import security
    return security._CLASSIFICATION_RANK[security.effective_level(value)]


# --------------------------------------------------------------: DOC-021's business glossary (workspace)

TERM_SOURCES = {"human": "written by a person", "llm": "suggested by an AI model", "reference": "from a reference glossary"}
LINK_SOURCES = {"human": "a person", "llm": "suggested by an AI model", "deterministic": "matched by MagnifyData"}
LINK_STATES = {"confirmed": "confirmed", "pending": "waiting for review"}


def collect_glossary(tenant_id: str, now: str) -> Tuple[Dict[str, Fact], Dict[str, List[Dict[str, Any]]]]:
    """(facts, registers) for DOC-021, for the WHOLE workspace (draft terms): every active term with its
    definition, synonyms, domain, source and review state, and every link from a term to a table or column with its
    own review state -- confirmed or waiting for review; rejected links are left out, and only confirmed links are
    used by MagnifyData. The glossary has no owner field: owners are asked, never inferred."""
    p = {"t": tenant_id}
    scope = {"tenant_id": tenant_id}
    terms = database.fetch_all(
        "SELECT glossary_id, term, definition, synonyms, business_domain, term_source, is_reviewed, reviewed_by, "
        "reviewed_at FROM business_glossary WHERE tenant_id = :t AND active_flag IS TRUE ORDER BY lower(term), term", p)
    links = database.fetch_all(
        "SELECT m.glossary_id, m.column_name, m.status, m.source, m.reviewed_by, m.reviewed_at, tm.table_name, "
        "COALESCE(cn.connection_name, cn.connection_id) AS connection FROM glossary_term_mapping m JOIN table_metadata "
        "tm ON tm.table_id = m.table_id LEFT JOIN connection_metadata cn ON cn.connection_id = tm.connection_id "
        "WHERE m.tenant_id = :t AND m.status IN ('confirmed', 'pending') AND tm.active_flag IS TRUE "
        "ORDER BY tm.table_name, m.column_name NULLS FIRST", p)
    names = {t["glossary_id"]: t["term"] for t in terms}
    confirmed: Dict[str, List[str]] = {}
    l_rows = []
    for l in links:
        if l["glossary_id"] not in names:
            continue
        col = l["column_name"] or WHOLE_TABLE
        if l["status"] == "confirmed":
            confirmed.setdefault(l["glossary_id"], []).append(
                f"{l['table_name']}.{l['column_name']}" if l["column_name"] else f"{l['table_name']} ({WHOLE_TABLE})")
        l_rows.append({"Term": names[l["glossary_id"]], "Connection": l["connection"], "Table": l["table_name"],
                       "Column": col, "Link status": LINK_STATES[l["status"]],
                       "Linked by": LINK_SOURCES.get(l["source"], l["source"]),
                       "Reviewed": (f"by {l['reviewed_by']} on {_R.human_time(l['reviewed_at'], with_time=False)}"
                                    if l["reviewed_by"] else "not recorded")})
    l_rows.sort(key=lambda r: (r["Term"].lower(), r["Table"], r["Column"]))

    def status(t):
        if not t["is_reviewed"]:
            return "draft, not reviewed"
        if t["reviewed_by"]:
            return f"reviewed by {t['reviewed_by']} on {_R.human_time(t['reviewed_at'], with_time=False)}"
        return "reviewed, reviewer not recorded"
    t_rows = [{"Term": t["term"], "Definition": (t["definition"] or "").strip() or "no definition yet",
               "Synonyms": (t["synonyms"] or "").strip() or None, "Business domain": t["business_domain"] or None,
               "Source": TERM_SOURCES.get(t["term_source"], t["term_source"]), "Status": status(t),
               "Linked data": ", ".join(confirmed.get(t["glossary_id"], [])) or "none confirmed"} for t in terms]
    src = {"table": "business_glossary", "key": {"tenant_id": tenant_id}}
    lsrc = {"table": "glossary_term_mapping", "key": {"tenant_id": tenant_id}}

    def fact(name, n, unit, source=src):
        return Fact(fact_key=name, value=int(n), label="Observed", unit=unit, scope=dict(scope), observed_at=now,
                    source=source)
    facts = {
        "glossary_terms": fact("glossary_terms", len(terms), "terms"),
        "glossary_terms_draft": fact("glossary_terms_draft", sum(1 for t in terms if not t["is_reviewed"]), "terms"),
        "glossary_terms_no_definition": fact("glossary_terms_no_definition",
                                             sum(1 for t in terms if not (t["definition"] or "").strip()), "terms"),
        "glossary_terms_ai": fact("glossary_terms_ai", sum(1 for t in terms if t["term_source"] == "llm"), "terms"),
        "glossary_terms_unlinked": fact("glossary_terms_unlinked",
                                        sum(1 for t in terms if t["glossary_id"] not in confirmed), "terms", lsrc),
        "glossary_links_confirmed": fact("glossary_links_confirmed",
                                         sum(1 for r in l_rows if r["Link status"] == "confirmed"), "links", lsrc),
        "glossary_links_pending": fact("glossary_links_pending",
                                       sum(1 for r in l_rows if r["Link status"] == "waiting for review"), "links",
                                       lsrc),
    }
    return facts, {"glossary_terms": t_rows, "glossary_links": l_rows}


# --------------------------------------------------------------: DOC-032's lineage inside the database

def collect_view_lineage(tenant_id: str, connection_id: str, now: str
                         ) -> Tuple[Dict[str, Fact], Dict[str, List[Dict[str, Any]]]]:
    """(facts, registers) for DOC-032 (inside the database only -- which views read which tables), from what the
    scan stored: source_evidence rows of kind view_definition (reader; only catalogued views, cut at
    source_evidence.MAX_VIEW_CHARS) parsed with source_evidence.tables_in against the connection's catalogued tables.
    Nothing is read from the source here. Each view says whether its definition was read, cut short, names no
    catalogued table, or is not available; the connection says whether view definitions were read, are not exposed by
    its kind of database (engines.packs.supports(pack, "views")), were not read yet, or could not be read."""
    import source_evidence as se
    p = {"t": tenant_id, "c": connection_id}
    scope = {"tenant_id": tenant_id, "connection_id": connection_id}
    conn = database.fetch_one("SELECT connection_name, type FROM connection_metadata WHERE tenant_id = :t AND "
                              "connection_id = :c", p) or {}
    objs = database.fetch_all("SELECT table_name, upper(COALESCE(table_type, 'TABLE')) AS kind FROM table_metadata "
                              "WHERE tenant_id = :t AND connection_id = :c AND active_flag IS TRUE ORDER BY table_name", p)
    names = [o["table_name"] for o in objs]
    views = [o["table_name"] for o in objs if "VIEW" in o["kind"]]
    ev_rows = database.fetch_all("SELECT table_name, kind, content, collected_at FROM source_evidence WHERE tenant_id = :t "
                                 "AND connection_id = :c AND kind IN ('view_definition', 'reader_status') "
                                 "ORDER BY collected_at DESC", p)
    defs = {}
    for r in ev_rows:
        if r["kind"] == "view_definition" and r["table_name"] not in defs:
            defs[r["table_name"]] = r
    problem = next((r for r in ev_rows if r["kind"] == "reader_status"), None)
    any_evidence = database.fetch_one("SELECT max(collected_at) AS at, count(*) AS n FROM source_evidence WHERE "
                                      "tenant_id = :t AND connection_id = :c AND provided_by IS NULL", p) or {}
    try:
        from engines import packs, registry
        pack = registry.resolve((conn.get("type") or "").lower()).dialect.pack
        exposed = bool(pack) and packs.supports(pack, "views")
    except Exception:
        exposed = False
    if problem:
        text = str(problem["content"]).split(":", 1)[-1].strip() if ":" in str(problem["content"]) else problem["content"]
        state = f"could not be read on {_R.human_time(problem['collected_at'], with_time=False)}: {text}"
    elif not exposed:
        state = "not exposed to MagnifyData by this kind of database"
    elif not any_evidence.get("n"):
        state = "not read yet"
    else:
        state = f"read on {_R.human_time(any_evidence['at'], with_time=False)}"
    source_rows = [{"Connection": conn.get("connection_name") or connection_id, "View definitions": state,
                    "Views catalogued": len(views), "Definitions read": sum(1 for v in views if v in defs)}]

    cut = f"cut short at {_R.number(se.MAX_VIEW_CHARS)} characters: other tables it reads may be missing"
    v_rows, readers, links, cut_n, unknown_n = [], {}, 0, 0, 0
    for v in views:
        d = defs.get(v)
        if not d:
            v_rows.append({"View": v, "Reads": "not known", "Definition": "not available"})
            continue
        reads = sorted(t for t in se.tables_in(d["content"] or "", names) if t != v)
        is_cut = len(d["content"] or "") >= se.MAX_VIEW_CHARS
        cut_n += 1 if is_cut else 0
        unknown_n += 0 if reads else 1
        links += len(reads)
        for t in reads:
            readers.setdefault(t, []).append(v)
        v_rows.append({"View": v, "Reads": ", ".join(reads) or "no catalogued table",
                       "Definition": cut if is_cut else "read"})
    r_rows = [{"Table": t, "Read by views": ", ".join(sorted(vs)), "Views": len(vs)} for t, vs in sorted(readers.items())]
    src = {"table": "source_evidence", "key": {"connection_id": connection_id, "kind": "view_definition"},
           "rules_version": "source_evidence.tables_in over the catalogued table names"}

    def fact(name, n, unit, label="Observed"):
        return Fact(fact_key=name, value=int(n), label=label, unit=unit, scope=dict(scope), observed_at=now,
                    source=src)
    facts = {
        "views": fact("views", len(views), "views"),
        "views_with_definition": fact("views_with_definition", sum(1 for v in views if v in defs), "views"),
        "view_links": fact("view_links", links, "links"),
        "views_cut_short": fact("views_cut_short", cut_n, "views"),
        "views_reading_unknown": fact("views_reading_unknown", unknown_n, "views"),
        "views_unresolved": fact("views_unresolved", cut_n + unknown_n, "views"),
    }
    return facts, {"lineage_source": source_rows, "view_lineage": v_rows, "table_readers": r_rows}


# --------------------------------------------------------------: DOC-077's master data candidates

def collect_master_candidates(tenant_id: str, connection_id: str, now: str
                              ) -> Tuple[Dict[str, Fact], Dict[str, List[Dict[str, Any]]]]:
    """(facts, registers) for DOC-077 by the rule agreed with the user: a table is a CANDIDATE when at least one
    other table refers to it (references(): declared foreign keys or person-confirmed relationships) and it has a
    primary key -- a single reference is enough (a gender table). MagnifyData does not decide: each candidate carries
    the evidence a person needs -- the tables that refer to it, its recorded role (semantic_table_metadata.table_role),
    rows (latest profile), whether it refers to other tables itself, and whether it holds codes (DOC-078's
    definition: collect_reference_data). Tables referred to but without a primary key are listed apart."""
    p = {"t": tenant_id, "c": connection_id}
    scope = {"tenant_id": tenant_id, "connection_id": connection_id}
    tables = database.fetch_all(
        "SELECT tm.table_id, tm.table_name, tm.primary_key_columns, st.table_role, EXISTS (SELECT 1 FROM column_metadata k "
        "WHERE k.table_id = tm.table_id AND k.is_primary_key) AS col_key, (SELECT row_count FROM table_profile tp "
        "WHERE tp.table_id = tm.table_id ORDER BY tp.profiled_at DESC, tp.profile_id DESC LIMIT 1) AS row_count "
        "FROM table_metadata tm LEFT JOIN semantic_table_metadata st ON st.table_id = tm.table_id "
        "WHERE tm.tenant_id = :t AND tm.connection_id = :c AND tm.active_flag IS TRUE", p)
    by_id = {t["table_id"]: t for t in tables}
    referred_by: Dict[str, set] = {}
    refers_to: Dict[str, set] = {}
    links = 0
    for r in references(p):
        s_id, t_id = r["source_table_id"], r["target_table_id"]
        if t_id not in by_id or s_id == t_id:
            continue
        links += 1
        referred_by.setdefault(t_id, set()).add(by_id[s_id]["table_name"])
        refers_to.setdefault(s_id, set()).add(by_id[t_id]["table_name"])
    _, ref = collect_reference_data(tenant_id, connection_id, now)
    with_codes = {r["Table"] for r in ref["reference_lists"]}

    def has_key(t):
        return bool(t["col_key"]) or bool(str(t["primary_key_columns"] or "").strip())

    def by_text(names):
        n = len(names)
        return f"{n} {'table' if n == 1 else 'tables'}: " + ", ".join(sorted(names))
    cand, nokey = [], []
    for t_id, names in referred_by.items():
        t = by_id[t_id]
        if not has_key(t):
            nokey.append({"Table": t["table_name"], "Referenced by": by_text(names),
                          "Why it is not a candidate": "no primary key"})
            continue
        own = refers_to.get(t_id)
        cand.append({"Table": t["table_name"], "Referenced by": by_text(names),
                     "Recorded role": t["table_role"] or "not recorded",
                     "Rows": t["row_count"] if t["row_count"] is not None else "not measured",
                     "Refers to other tables": f"yes: {', '.join(sorted(own))}" if own else "no",
                     "Holds codes": "yes" if t["table_name"] in with_codes else "no",
                     "Status": "candidate, to be confirmed", "_n": len(names)})
    cand.sort(key=lambda r: (-r["_n"], r["Table"]))
    for r in cand:
        del r["_n"]
    nokey.sort(key=lambda r: r["Table"])
    src = {"table": "table_relationship_metadata", "key": {"connection_id": connection_id},
           "rules_version": "candidate = referred to by at least one other table (declared or person-confirmed) "
                            "and has a primary key (#513)"}

    def fact(name, n, unit, label="Derived"):
        return Fact(fact_key=name, value=int(n), label=label, unit=unit, scope=dict(scope), observed_at=now,
                    source=src, **({"formula": src["rules_version"],
                                    "input_fact_ids": ["table_relationship_metadata", "column_metadata"]}
                                   if label == "Derived" else {}))
    facts = {"master_candidates": fact("master_candidates", len(cand), "tables"),
             "referenced_without_key": fact("referenced_without_key", len(nokey), "tables", "Observed"),
             "references_found": fact("references_found", links, "links", "Observed")}
    return facts, {"master_candidates": cand, "referenced_without_key": nokey}


# --------------------------------------------------------------: DOC-028 and DOC-074 (workspace)

LOCAL_LANDING = "MagnifyData's own storage (local landing)"


def _workspace_systems(tenant_id: str) -> Dict[str, Any]:
    """ONE reading of the workspace's connections for DOC-028 and DOC-074: each connection with its kind
    (the engine's name, else the type as recorded), role, database, tables catalogued, active state, its landing
    schedule from the scheduler (`schedule` -- `ingestion_schedule` is read by nothing), where its data lands
    (metadata.get_effective_target_connection_id: table, else connection, else workspace default, else local) and the
    tables that land somewhere else; plus the layer-build schedules and the workspace time zone."""
    scheduler = None  # the default survives the open release
    pass  # (full-version code removed in the open edition)
    p = {"t": tenant_id}
    conns = database.fetch_all(
        "SELECT c.connection_id, c.connection_name, c.type, c.connection_role, c.database, c.active_flag, "
        "c.target_connection_id, (SELECT count(*) FROM table_metadata tm WHERE tm.connection_id = c.connection_id "
        "AND tm.active_flag IS TRUE) AS tables FROM connection_metadata c WHERE c.tenant_id = :t "
        "ORDER BY lower(COALESCE(c.connection_name, c.connection_id))", p)
    tenant = database.fetch_one("SELECT default_target_connection_id FROM tenant_metadata WHERE tenant_id = :t", p) or {}
    names = {c["connection_id"]: c["connection_name"] or c["connection_id"] for c in conns}
    sched = {}
    pass  # (full-version code removed in the open edition)
    overrides: Dict[str, List[str]] = {}
    for r in database.fetch_all("SELECT tm.connection_id, tm.table_name, tm.target_connection_id FROM table_metadata tm "
                                "WHERE tm.tenant_id = :t AND tm.active_flag IS TRUE AND tm.target_connection_id IS NOT "
                                "NULL ORDER BY tm.table_name", p):
        c = next((x for x in conns if x["connection_id"] == r["connection_id"]), None)
        # the table's own target wins (metadata.get_effective_target_connection_id's order) -- listed when it differs
        if c and r["target_connection_id"] != (c["target_connection_id"] or tenant.get("default_target_connection_id")):
            overrides.setdefault(r["connection_id"], []).append(
                f"{r['table_name']} lands in {names.get(r['target_connection_id'], r['target_connection_id'])}")

    def kind(t):
        try:
            import engines.registry as registry
            return registry.resolve((t or "").lower()).name
        except Exception:
            return t or "not recorded"
    out = []
    for c in conns:
        target = c["target_connection_id"] or tenant.get("default_target_connection_id")
        out.append({**c, "kind": kind(c["type"]), "is_source": (c["connection_role"] or "").upper() != "TARGET",
                    "landing": sched.get(("landing", c["connection_id"])),
                    "lands_in": names.get(target, target) if target else LOCAL_LANDING,
                    "overrides": overrides.get(c["connection_id"], [])})
    return {"connections": out, "layers": [r for (k, _), r in sched.items() if k == "layers"],
            "zone": scheduler.tenant_zone(tenant_id) if scheduler else "UTC"}   # scheduling off -> default zone


def _schedule_words(r: Optional[Dict[str, Any]]) -> str:
    if not r:
        return "none"
    if r.get("stopped_reason"):
        return f"{r['spec']} (stopped: {r['stopped_reason']})"
    return f"{r['spec']} (paused)" if r.get("paused") else r["spec"]


def _state(r: Optional[Dict[str, Any]]) -> str:
    if not r:
        return "no schedule"
    if r.get("stopped_reason"):
        return "stopped"
    return "paused" if r.get("paused") else "scheduled"


def _last_run(r: Optional[Dict[str, Any]]) -> str:
    if not r or not r.get("last_run_at"):
        return "never run"
    return f"{r.get('last_status') or 'ran'} on {_R.human_time(r['last_run_at'], with_time=False)}"


def collect_systems(tenant_id: str, now: str) -> Tuple[Dict[str, Fact], Dict[str, List[Dict[str, Any]]]]:
    """(facts, registers) for DOC-028: every connection of the workspace as a system. Owners and business functions
    are recorded nowhere: asked."""
    w = _workspace_systems(tenant_id)
    rows = [{"System": c["connection_name"] or c["connection_id"], "Kind of system": c["kind"],
             "Role": "data source" if c["is_source"] else "landing target", "Database": c["database"] or None,
             "Tables catalogued": int(c["tables"] or 0), "Landing schedule": _schedule_words(c["landing"])
             if c["is_source"] else "not applicable", "Status": "in use" if c["active_flag"] else "switched off"}
            for c in w["connections"]]
    src = {"table": "connection_metadata", "key": {"tenant_id": tenant_id}}
    sc = {"table": "schedule", "key": {"tenant_id": tenant_id, "kind": "landing"}}

    def fact(name, n, source=src):
        return Fact(fact_key=name, value=int(n), label="Observed", unit="systems", scope={"tenant_id": tenant_id},
                    observed_at=now, source=source)
    cs = w["connections"]
    facts = {"systems": fact("systems", len(cs)),
             "systems_sources": fact("systems_sources", sum(1 for c in cs if c["is_source"])),
             "systems_targets": fact("systems_targets", sum(1 for c in cs if not c["is_source"])),
             "systems_off": fact("systems_off", sum(1 for c in cs if not c["active_flag"])),
             "sources_unscheduled": fact("sources_unscheduled", sum(1 for c in cs if c["is_source"] and not c["landing"]),
                                         sc)}
    return facts, {"systems": rows}


def collect_interfaces(tenant_id: str, now: str) -> Tuple[Dict[str, Fact], Dict[str, List[Dict[str, Any]]]]:
    """(facts, registers) for DOC-074: every flow MagnifyData runs -- each source in use to where it lands, how
    often, its state and last run, and the tables that land somewhere else; plus the layer build. Owners asked."""
    w = _workspace_systems(tenant_id)
    zone = w["zone"]
    rows = []
    for c in w["connections"]:
        if not c["is_source"] or not c["active_flag"]:
            continue
        r = c["landing"]
        rows.append({"From": c["connection_name"] or c["connection_id"], "To": c["lands_in"],
                     "What": f"{int(c['tables'] or 0)} {'table' if int(c['tables'] or 0) == 1 else 'tables'}",
                     "How often": f"{r['spec']} ({zone})" if r else "on demand only", "State": _state(r),
                     "Last run": _last_run(r),
                     "Tables with their own target": f"{len(c['overrides'])}: " + ", ".join(c["overrides"])
                     if c["overrides"] else "none"})
    for r in w["layers"]:
        rows.append({"From": "landed data", "To": "the data layers", "What": "the layer queries",
                     "How often": f"{r['spec']} ({zone})", "State": _state(r), "Last run": _last_run(r),
                     "Tables with their own target": "not applicable"})
    src = {"table": "schedule", "key": {"tenant_id": tenant_id}}

    def fact(name, n):
        return Fact(fact_key=name, value=int(n), label="Observed", unit="flows", scope={"tenant_id": tenant_id},
                    observed_at=now, source=src)
    facts = {"flows": fact("flows", len(rows)),
             "flows_paused": fact("flows_paused", sum(1 for r in rows if r["State"] in ("paused", "stopped"))),
             "flows_failed": fact("flows_failed", sum(1 for r in rows if r["Last run"].startswith("failed"))),
             "flows_unscheduled": fact("flows_unscheduled", sum(1 for r in rows if r["State"] == "no schedule"))}
    return facts, {"interfaces": rows}


# --------------------------------------------------------------: DOC-038's issue log

_SEVERITY_ORDER = {"critical": 0, "high": 1, "medium": 2, "low": 3}


def _rows_words(n: Any) -> str:
    """"1 row" / "100 rows" -- the count agreeing with its noun."""
    try:
        one = float(n) == 1
    except (TypeError, ValueError):
        one = False
    return f"{_R.number(n)} {'row' if one else 'rows'}"


def collect_issue_log(tenant_id: str, connection_id: str, now: str
                      ) -> Tuple[Dict[str, Fact], Dict[str, List[Dict[str, Any]]]]:
    """(facts, registers) for DOC-038 (findings as the initial issue list). Each part comes from the reader
    that already computes it: quality issues not resolved (dq_issue); rules failing on their latest run with
    no issue open (quality_rules, described by plain_rule); objective profile findings -- tables with
    duplicate rows and columns holding no value at all (collect_profile_assessment, DOC-036) and code lists holding
    values their comment does not list (collect_reference_data, DOC-078). No threshold is invented: a finding has no
    severity until a person sets one."""
    p = {"t": tenant_id, "c": connection_id}
    scope = {"tenant_id": tenant_id, "connection_id": connection_id}
    names = {r["table_id"]: r["table_name"] for r in database.fetch_all(
        "SELECT table_id, table_name FROM table_metadata WHERE tenant_id = :t", p)}
    personal = {(r["table_id"], r["column_name"]) for r in database.fetch_all(
        f"SELECT table_id, column_name FROM semantic_column_metadata WHERE table_id IN ({_TABLES}) AND "
        "NULLIF(btrim(COALESCE(pii_category, '')), '') IS NOT NULL", p)}

    def where(tid, col):
        return f"{names.get(tid, tid)}.{col}" if col else names.get(tid, tid)

    def what(r):
        try:
            d = json.loads(r["rule_definition"] or "{}")
        except (TypeError, ValueError):
            d = {}
        sentence = plain_rule(r["rule_type"], r["column_name"], d, lambda i: names.get(i, i),
                              personal=(r["table_id"], r["column_name"]) in personal)
        return f"{sentence}: {_R.number(r['failed'])} of {_rows_words(r['total'])} failed"

    rules = {r["rule_id"]: r for r in quality_rules(p)}
    issues = database.fetch_all(
        "SELECT i.issue_id, i.rule_id, i.severity, i.status, i.owner, i.created_at FROM dq_issue i JOIN dq_rule r ON "
        f"r.rule_id = i.rule_id WHERE i.tenant_id = :t AND r.table_id IN ({_TABLES}) AND i.status NOT IN ('resolved', 'dismissed') "
        "ORDER BY i.created_at, i.issue_id", p)
    entries = []
    with_issue = set()
    for i in sorted(issues, key=lambda x: (_SEVERITY_ORDER.get(str(x["severity"]).lower(), 9), str(x["created_at"]))):
        r = rules.get(i["rule_id"])
        with_issue.add(i["rule_id"])
        if not r:
            continue
        entries.append({"Kind of entry": "quality issue", "Where": where(r["table_id"], r["column_name"]),
                        "What": what(r) if r["pass_pct"] is not None else r["rule_name"],
                        "Severity": i["severity"] or "not set", "Status": i["status"],
                        "Opened": _R.human_time(i["created_at"], with_time=False),
                        "Owner": i["owner"] or r["owner"] or "not set"})
    failing = [r for r in rules.values() if r["pass_pct"] is not None and (r["failed"] or 0) > 0
               and r["rule_id"] not in with_issue]
    for r in sorted(failing, key=lambda x: (_SEVERITY_ORDER.get(str(x["severity"]).lower(), 9),
                                            where(x["table_id"], x["column_name"]))):
        entries.append({"Kind of entry": "failing rule, no issue opened", "Where": where(r["table_id"], r["column_name"]),
                        "What": what(r), "Severity": r["severity"] or "not set", "Status": "no issue opened",
                        "Opened": _R.human_time(r["at"], with_time=False) if r["at"] else "not recorded",
                        "Owner": r["owner"] or "not set"})
    n_issue, n_fail = len(entries) - len(failing), len(failing)
    _, prof = collect_profile_assessment(tenant_id, connection_id, now)
    _, refd = collect_reference_data(tenant_id, connection_id, now)
    findings = []
    for t in prof["table_quality"]:
        if isinstance(t["Duplicate rows"], int) and t["Duplicate rows"] > 0:
            d = t["Duplicate rows"]
            findings.append((t["Table"], f"{_R.number(d)} of {_rows_words(t['Rows'])} "
                             f"{'is a duplicate' if d == 1 else 'are duplicates'}", t["Profiled"]))
    rows_of = {t["Table"]: t["Rows"] for t in prof["table_quality"]}
    for c in prof["column_completeness"]:
        if c["Share filled"] == "0.0%":
            n = rows_of.get(c["Table"])
            findings.append((f"{c['Table']}.{c['Column']}", "the column holds no value in its only row" if n == 1
                             else f"the column holds no value in any of {_rows_words(n)}", None))
    for l in refd["reference_lists"]:
        n = l.get("Seen but not listed")
        if isinstance(n, int) and n > 0 and "database comment" in l["Found by"]:
            findings.append((f"{l['Table']}.{l['Column']}", f"{n} {'value' if n == 1 else 'values'} in the data "
                             f"{'is' if n == 1 else 'are'} not among the codes its comment lists", None))
    for w, text, at in findings:
        entries.append({"Kind of entry": "profile finding", "Where": w, "What": text, "Severity": "not set",
                        "Status": "finding", "Opened": at or "not recorded", "Owner": "not set"})
    for n, e in enumerate(entries, 1):
        e["Ref"] = f"L-{n}"
    rows = [{"Ref": e["Ref"], **{k: v for k, v in e.items() if k != "Ref"}} for e in entries]
    src = {"table": "dq_issue", "key": {"connection_id": connection_id},
           "rules_version": "open issues, failing rules without an issue, profile findings"}

    def fact(name, n):
        return Fact(fact_key=name, value=int(n), label="Observed", unit="entries", scope=dict(scope), observed_at=now,
                    source=src)
    facts = {"log_entries": fact("log_entries", len(rows)), "log_issues": fact("log_issues", n_issue),
             "log_failing_rules": fact("log_failing_rules", n_fail), "log_findings": fact("log_findings", len(findings)),
             "log_no_owner": fact("log_no_owner", sum(1 for r in rows if r["Owner"] == "not set"))}
    return facts, {"issue_log": rows}


# --------------------------------------------------------------: DOC-029's current data architecture (workspace)

OUTPUT_STATES = {"draft": "draft", "proposed": "waiting for approval", "attention": "needs attention",
                 "approved": "approved", "held": "held", "rejected": "rejected"}


def collect_architecture(tenant_id: str, now: str) -> Tuple[Dict[str, Fact], Dict[str, List[Dict[str, Any]]]]:
    """(facts, registers) for DOC-029 (current state only): the layered picture as MagnifyData runs it
    the data sources in use and where they land (_workspace_systems, the reading DOC-028 / DOC-074 use), then
    each data layer in its order (data_layer: description, where it is stored -- its target connection, else
    MagnifyData's own storage --, default format and retention) with its outputs (layer_query: state, hold reason, last
    run, rows)."""
    p = {"t": tenant_id}
    w = _workspace_systems(tenant_id)
    names = {c["connection_id"]: c["connection_name"] or c["connection_id"] for c in w["connections"]}
    sources = [c for c in w["connections"] if c["is_source"] and c["active_flag"]]
    layers, outputs = [], []   # data layers are full-version -- the open edition shows the sources only
    pass  # (full-version code removed in the open edition)
    per_layer: Dict[str, List[Dict[str, Any]]] = {}
    for o in outputs:
        per_layer.setdefault(o["layer_id"], []).append(o)

    def systems_words(cs):
        n = len(cs)
        return f"{n} {'system' if n == 1 else 'systems'}: " + ", ".join(c["connection_name"] or c["connection_id"]
                                                                       for c in cs) if cs else "none in use"
    landed_in = sorted({c["lands_in"] for c in sources})
    stages = [{"Stage": "Data sources", "What it is for": "the systems MagnifyData copies data from",
               "Holds": systems_words(sources), "Stored in": "the systems themselves", "Format": "as the system keeps it",
               "Kept for": "as the system keeps it"},
              {"Stage": "Landing", "What it is for": "copies of the source tables, as landed",
               "Holds": (lambda n: f"{n} {'table' if n == 1 else 'tables'}")(sum(int(c['tables'] or 0) for c in sources)),
               "Stored in": "; ".join(landed_in) or "nothing landed yet", "Format": "as each target keeps it",
               "Kept for": "as each connection's retention says"}]
    for i, l in enumerate(layers, 1):
        outs = per_layer.get(l["layer_id"], [])
        n = len(outs)
        stages.append({"Stage": f"Layer {i}: {l['layer_name']}",
                       "What it is for": (l["description"] or "").strip() or "not described",
                       "Holds": f"{n} {'output' if n == 1 else 'outputs'}",
                       "Stored in": names.get(l["target_connection_id"], l["target_connection_id"])
                       if l["target_connection_id"] else "MagnifyData's own storage",
                       "Format": l["default_storage_format"] or "not set",
                       "Kept for": f"{l['default_retention_days']} days" if l["default_retention_days"] else "not set"})
    layer_name = {l["layer_id"]: l["layer_name"] for l in layers}
    out_rows = []
    for o in outputs:
        if o["layer_id"] not in layer_name:
            continue
        state = OUTPUT_STATES.get(o["status"], o["status"])
        if o["status"] == "held" and (o["hold_reason"] or "").strip():
            state = f"held: {o['hold_reason'].strip()}"
        out_rows.append({"Layer": layer_name[o["layer_id"]], "Output": o["output_name"], "State": state,
                         "Last run": _R.human_time(o["last_run_at"], with_time=False) if o["last_run_at"] else "never run",
                         "Rows": o["last_run_rows"] if o["last_run_rows"] is not None else "not run"})
    out_rows.sort(key=lambda r: ([l["layer_name"] for l in layers].index(r["Layer"]), r["Output"]))
    src = {"table": "data_layer", "key": {"tenant_id": tenant_id}}

    def fact(name, n, unit):
        return Fact(fact_key=name, value=int(n), label="Observed", unit=unit, scope={"tenant_id": tenant_id},
                    observed_at=now, source=src)
    st = [o["status"] for o in outputs if o["layer_id"] in layer_name]
    facts = {"arch_sources": fact("arch_sources", len(sources), "systems"),
             "arch_layers": fact("arch_layers", len(layers), "layers"),
             "arch_layers_undescribed": fact("arch_layers_undescribed",
                                             sum(1 for l in layers if not (l["description"] or "").strip()), "layers"),
             "arch_outputs": fact("arch_outputs", len(st), "outputs"),
             "arch_outputs_approved": fact("arch_outputs_approved", st.count("approved"), "outputs"),
             "arch_outputs_held": fact("arch_outputs_held", st.count("held"), "outputs"),
             "arch_outputs_pending": fact("arch_outputs_pending", sum(1 for x in st if x in ("draft", "proposed",
                                                                                             "attention")), "outputs")}
    return facts, {"architecture_stages": stages, "layer_outputs": out_rows}
