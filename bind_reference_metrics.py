"""
bind_reference_metrics.py -- DECISIONS.md #206/#207, Part 2 (binding half),
extended by #211 (Job 3b) to also bind across ONE confirmed relationship.
A ScriptStep in implementation_runner.STEPS, run AFTER Round 2
(round2_glossary_metrics_facts) -- binding needs CONFIRMED glossary links,
which only exist once that round has been reviewed (#197). Positioned
before suggest_business_rules (Round 3), so a newly bound, suggested metric
(is_reviewed=FALSE) shows up in Round 3's workbook automatically --
review_template.generate_review_template() always shows every currently
pending metric, not a round-specific subset, so no new review step or sheet
is needed (verified directly against review_template.py before this was
built, not assumed).

Single-table (unchanged, #207): for each table with a domain assigned, for
each STANDARDIZED reference metric in those domains, every {ref_term_id}
placeholder in the template must resolve to exactly one CONFIRMED,
column-level glossary link on THAT table. If every placeholder resolves,
the expression is composed and re-validated (facts_layer.build_metric_sql())
before a suggested metric_metadata row is created.

Cross-table (#211, Job 3b -- new): a reference metric whose placeholders
DON'T all resolve on one table is retried across every pair of tables
connected by a CONFIRMED table_relationship_metadata row. The relationship's
source ("child"/FK-holding) table becomes the metric's base_table_id; its
target ("parent") table becomes joined_table_id. facts_layer.
build_joined_metric_sql() enforces the real safety rule: only the base
(child) side may be aggregated, never the joined (parent) side, since
joining child->parent can duplicate a parent's value across matching
children but never duplicates a child row. A metric refused on safety
grounds is skipped and reported, never guessed.

Idempotent: a (reference_metric_id, base_table_id[, joined_table_id]) tuple
already bound is not re-created.

CLI:
  python bind_reference_metrics.py --tenant-id T [--connection-id C] [--dry-run]
"""
from __future__ import annotations

import argparse
import sys
from typing import Any, Dict, List, Optional

import database
import facts_layer
import metrics
import reference_glossary
from suggest_reference_metrics import extract_placeholders


def confirmed_column_for_term(tenant_id: str, table_id: str, ref_term_id: str) -> Optional[str]:
    """The one real column this table confirms for a reference term, or None
    if it isn't resolvable (not adopted, no confirmed column-level link, or
    ambiguous -- more than one, which the unique index on glossary_term_mapping
    already prevents per (glossary_id, table_id, column), so ambiguity here
    would mean two DIFFERENT adopted glossary_ids both claim this ref_term_id,
    which #197's own unique index on (tenant_id, reference_term_id) already
    rules out)."""
    row = database.fetch_one(
        """
        SELECT m.column_name FROM business_glossary g
        JOIN glossary_term_mapping m ON m.glossary_id = g.glossary_id
        WHERE g.tenant_id = :tid AND g.reference_term_id = :rid AND m.table_id = :table
          AND m.status = 'confirmed' AND m.column_name IS NOT NULL
          AND g.active_flag = TRUE  -- DECISIONS.md #229/#233: a deactivated term binds nothing, like every other reader
        """, {"tid": tenant_id, "rid": ref_term_id, "table": table_id})
    return row["column_name"] if row else None


def plan_cross_table(tenant_id: str, relationship: Dict[str, Any], table_by_id: Dict[str, Dict[str, Any]],
                     metrics_by_pack: Dict[str, List[Dict[str, Any]]]) -> List[Dict[str, Any]]:
    """DECISIONS.md #211, Job 3b: one CONFIRMED relationship, try to bind
    any standardized reference metric whose placeholders span BOTH of its
    tables. `relationship["source_table_id"]` always holds the foreign key
    (the "child"/"many" side, by this codebase's own convention,
    relationships.py) and becomes the new metric's base_table_id -- the
    only side build_joined_metric_sql() will allow inside an aggregate.
    `target_table_id` (the "parent"/"one" side) becomes joined_table_id.
    A metric whose placeholders all resolve on a single side is left to
    plan_table()'s ordinary single-table path -- this only returns
    candidates that genuinely need both tables."""
    base_id, joined_id = relationship["source_table_id"], relationship["target_table_id"]
    base_table, joined_table = table_by_id.get(base_id), table_by_id.get(joined_id)
    if not base_table or not joined_table:
        return []
    packs = (reference_glossary.effective_packs_for_table(tenant_id, base_id)["pack_ids"]
            + reference_glossary.effective_packs_for_table(tenant_id, joined_id)["pack_ids"])
    bindings = []
    for pack_id in set(packs):
        for rm in metrics_by_pack.get(pack_id, []):
            placeholders = extract_placeholders(rm["expression_template"])
            if len(placeholders) < 2:
                continue  # a single-placeholder metric never needs a second table
            side_of: Dict[str, tuple] = {}
            unresolved = False
            for ref_term_id in placeholders:
                c_base = confirmed_column_for_term(tenant_id, base_id, ref_term_id)
                c_joined = confirmed_column_for_term(tenant_id, joined_id, ref_term_id)
                if c_base and c_joined:
                    unresolved = True  # ambiguous -- confirmed on both sides, don't guess
                    break
                if c_base:
                    side_of[ref_term_id] = ("base", c_base)
                elif c_joined:
                    side_of[ref_term_id] = ("joined", c_joined)
                else:
                    unresolved = True
                    break
            if unresolved or {side for side, _ in side_of.values()} == {"base"} or \
                    {side for side, _ in side_of.values()} == {"joined"}:
                continue  # not resolvable this way, or resolvable on one table alone (plan_table() covers/reports that)
            expr = rm["expression_template"]
            for ref_term_id, (side, col) in side_of.items():
                expr = expr.replace("{" + ref_term_id + "}", f"{side}.{col}")
            bindings.append({"reference_metric": rm, "expression": expr, "base_table": base_table,
                             "joined_table": joined_table, "relationship": relationship})
    return bindings


def plan_table(tenant_id: str, table: Dict[str, Any], metrics_by_pack: Dict[str, List[Dict[str, Any]]]) -> Dict[str, Any]:
    plan = {"table": table, "bindings": [], "skipped": []}
    packs = reference_glossary.effective_packs_for_table(tenant_id, table["table_id"])
    for pack_id in packs["pack_ids"]:
        for rm in metrics_by_pack.get(pack_id, []):
            placeholders = extract_placeholders(rm["expression_template"])
            columns: Dict[str, str] = {}
            missing = []
            for ref_term_id in placeholders:
                col = confirmed_column_for_term(tenant_id, table["table_id"], ref_term_id)
                if col is None:
                    missing.append(ref_term_id)
                else:
                    columns[ref_term_id] = col
            if missing:
                plan["skipped"].append({"ref_metric_id": rm["ref_metric_id"], "name": rm["name"],
                                        "reason": f"no confirmed link on this table for: {', '.join(missing)}"})
                continue
            expr = rm["expression_template"]
            for ref_term_id, col in columns.items():
                expr = expr.replace("{" + ref_term_id + "}", col)
            plan["bindings"].append({"reference_metric": rm, "expression": expr, "columns": columns})
    return plan


def _create_bound_metric(tenant_id: str, rm: Dict[str, Any], table_name: str, summary: Dict[str, Any],
                         **fields: Any) -> bool:
    """DECISIONS.md #235: the ONE place a reference metric becomes a
    metric_metadata row. metric_name is UNIQUE per tenant, but the same
    pre-built metric legitimately binds to several tables ("Average Standard
    Cost" on product AND on productcosthistory), and an older suggested or
    human metric may already hold the name. Both create sites used to insert
    the bare name, so the second binding raised UniqueViolation and killed
    the whole pipeline step (the user's real run). Same rule as the
    suggester's #107: try the name, then "name (table)"; if both are taken,
    skip it with a stated reason. Returns True if a row was created."""
    import sqlalchemy.exc
    for name in (rm["name"], f"{rm['name']} ({table_name})"):
        if metrics.metric_name_exists(tenant_id, name):
            continue
        try:
            metrics.create_metric(tenant_id, name, business_description=rm["definition"],
                                  unit_of_measure=rm.get("unit_of_measure"), synonyms=rm.get("synonyms"),
                                  ai_eligible=False, is_reviewed=False, metric_source="reference",
                                  reference_metric_id=rm["ref_metric_id"], **fields)
            return True
        except sqlalchemy.exc.IntegrityError as exc:
            # ONLY the name constraint means "taken between the check and the insert";
            # anything else (a foreign key, a CHECK) is a real error and must surface.
            if "metric_metadata_tenant_id_metric_name_key" not in str(exc.orig):
                raise
            continue
    summary["skipped_name_taken"] += 1
    summary["skip_reasons"].append(f"{table_name}: {rm['name']} -- name already used by another metric, "
                                   f"even as '{rm['name']} ({table_name})'")
    return False


def run(tenant_id: str, connection_id: Optional[str] = None, dry_run: bool = False) -> Dict[str, Any]:
    import link_reference_glossary  # local: reuse its table-scoping helper, not a second copy

    summary = {"tables": 0, "already_bound": 0, "bound": 0, "skipped": 0, "invalid_expression": 0,
              "cross_table_bound": 0, "cross_table_invalid": 0, "skipped_name_taken": 0,
              "skip_reasons": [], "dry_run": dry_run}
    all_metrics = database.fetch_all(
        "SELECT * FROM reference_metric WHERE active_flag = TRUE AND standard_status = 'standardized'")
    metrics_by_pack: Dict[str, List[Dict[str, Any]]] = {}
    for rm in all_metrics:
        metrics_by_pack.setdefault(rm["pack_id"], []).append(rm)
    if not metrics_by_pack:
        summary["skip_reasons"].append("no standardized reference metrics exist yet -- run suggest_reference_metrics.py first")
        return summary

    tables_in_scope = link_reference_glossary._tables_in_scope(tenant_id, connection_id, None)
    for table in tables_in_scope:
        conn_row = database.fetch_one("SELECT type FROM connection_metadata WHERE connection_id = :c",
                                      {"c": table["connection_id"]})
        plan = plan_table(tenant_id, table, metrics_by_pack)
        if not plan["bindings"] and not plan["skipped"]:
            continue
        summary["tables"] += 1
        for s in plan["skipped"]:
            summary["skipped"] += 1
            summary["skip_reasons"].append(f"{table['table_name']}: {s['name']} -- {s['reason']}")
        for b in plan["bindings"]:
            rm = b["reference_metric"]
            existing = database.fetch_one(
                "SELECT metric_id FROM metric_metadata WHERE tenant_id = :tid AND base_table_id = :table "
                "AND reference_metric_id = :rmid", {"tid": tenant_id, "table": table["table_id"], "rmid": rm["ref_metric_id"]})
            if existing:
                summary["already_bound"] += 1
                continue
            try:
                facts_layer.build_metric_sql(b["expression"], table["table_name"], (conn_row["type"] or "").lower())
            except Exception as exc:  # noqa: BLE001 -- one metric failing structurally never blocks the table
                summary["invalid_expression"] += 1
                summary["skip_reasons"].append(f"{table['table_name']}: {rm['name']} -- composed expression invalid "
                                               f"on real columns: {exc}")
                continue
            if dry_run:
                summary["bound"] += 1
                continue
            if _create_bound_metric(tenant_id, rm, table["table_name"], summary,
                                    sql_expression=b["expression"], base_table_id=table["table_id"]):
                summary["bound"] += 1

    # DECISIONS.md #211, Job 3b: cross-table pass, over every CONFIRMED
    # relationship whose both tables are in scope. Runs after the
    # single-table pass above and never reconsiders a metric that pass
    # already bound single-table (plan_cross_table() skips any metric
    # resolvable on one side alone).
    table_by_id = {t["table_id"]: t for t in tables_in_scope}
    relationships = database.fetch_all(
        "SELECT * FROM table_relationship_metadata WHERE tenant_id = :tid AND is_reviewed = TRUE AND active_flag = TRUE",
        {"tid": tenant_id})
    for rel in relationships:
        bindings = plan_cross_table(tenant_id, rel, table_by_id, metrics_by_pack)
        for b in bindings:
            rm, base_t, joined_t = b["reference_metric"], b["base_table"], b["joined_table"]
            existing = database.fetch_one(
                "SELECT metric_id FROM metric_metadata WHERE tenant_id = :tid AND base_table_id = :base "
                "AND joined_table_id = :joined AND reference_metric_id = :rmid",
                {"tid": tenant_id, "base": base_t["table_id"], "joined": joined_t["table_id"], "rmid": rm["ref_metric_id"]})
            if existing:
                summary["already_bound"] += 1
                continue
            conn_row = database.fetch_one("SELECT type FROM connection_metadata WHERE connection_id = :c",
                                          {"c": base_t["connection_id"]})
            try:
                facts_layer.build_joined_metric_sql(
                    b["expression"], base_t["table_name"], "base", joined_t["table_name"], "joined",
                    rel["source_column"], rel["target_column"], (conn_row["type"] or "").lower())
            except Exception as exc:  # noqa: BLE001 -- one metric failing structurally never blocks another
                summary["cross_table_invalid"] += 1
                summary["skip_reasons"].append(f"{base_t['table_name']} x {joined_t['table_name']}: {rm['name']} -- "
                                               f"{exc}")
                continue
            if dry_run:
                summary["cross_table_bound"] += 1
                continue
            if _create_bound_metric(tenant_id, rm, base_t["table_name"], summary, sql_expression=b["expression"],
                                    base_table_id=base_t["table_id"], joined_table_id=joined_t["table_id"],
                                    join_relationship_id=rel["relationship_id"]):
                summary["cross_table_bound"] += 1
    return summary


def _parse_args(argv=None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Bind standardized reference metrics to a tenant's confirmed glossary links (DECISIONS.md #207).")
    p.add_argument("--tenant-id", required=True)
    p.add_argument("--connection-id", default=None)
    p.add_argument("--dry-run", action="store_true")
    return p.parse_args(argv)


def main(argv=None) -> int:
    a = _parse_args(argv)
    s = run(a.tenant_id, a.connection_id, dry_run=a.dry_run)
    print(f"{'DRY RUN -- ' if s['dry_run'] else ''}{s['tables']} table(s) considered: "
          f"{s['bound']} metric(s) bound single-table, {s['already_bound']} already bound, "
          f"{s['skipped']} skipped (unresolved placeholder), {s['invalid_expression']} skipped (invalid expression), "
          f"{s['skipped_name_taken']} skipped (name taken). "
          f"Cross-table (Job 3b, DECISIONS.md #211): {s['cross_table_bound']} bound, "
          f"{s['cross_table_invalid']} refused (see reasons below).")
    for r in s["skip_reasons"]:
        print(f"  {r}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
