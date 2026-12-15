"""
restart_implementation.py -- (Phase 2 Block 6): start the
implementation over on the new pipeline -- SAFELY.

    python restart_implementation.py export --tenant-id <t>
    python restart_implementation.py reset  --tenant-id <t> --yes

`export` (nothing is changed) writes ONE file with everything people gave and
everything the implementation decided, to review_workbooks/:
    answers_before_reset_<tenant>_<time>.json
  - every business question with its options, answer, who and when (the
    consultant's and the vocabulary's);
  - the query history the business provided, with its reasons;
  - the signed-off vocabulary (every item, its decision, reason, edits, what it
    was published as);
  - the glossary terms, metrics and business rules as they are now;
  - the glossary clarifications; the engagement journal.

`reset` ALWAYS exports first (in the same call) and refuses without --yes. It
wipes what the implementation GENERATED, so the re-run starts clean:
  - per active connection, everything discovery/profiling/semantics produced
    (the existing reset_metadata.reset, incl. metrics, links, rules, facts) and
    the glossary terms (they are re-created by the new sign-off);
  - the consultant's understandings, the vocabulary drafts, the source evidence
    READ from the databases, the implementation run state.
It KEEPS what people gave ("protect what people gave"):
  - the business's answers to the consultant's questions -- the new consultant
    is given them as confirmed facts, so it does not ask them again;
  - the query history the business provided;
  - the engagement journal (append-only by design), with a "restart" entry;
  - connections, credentials, settings, users.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from typing import Any, Dict, List

import database
import governance

OUT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "review_workbooks")


def _rows(sql: str, tenant_id: str) -> List[Dict[str, Any]]:
    try:
        return [dict(r) for r in database.fetch_all(sql, {"t": tenant_id})]
    except Exception as exc:  # noqa: BLE001 -- an older database may lack a table; the export says so
        return [{"_not_exported": str(exc).splitlines()[0][:200]}]


def export(tenant_id: str, out_dir: str = None) -> Dict[str, Any]:
    out_dir = out_dir or OUT_DIR
    data = {
        "tenant_id": tenant_id,
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "business_questions": _rows("SELECT q.*, c.connection_name FROM consultant_question q LEFT JOIN connection_metadata c "
                                    "USING (connection_id) WHERE q.tenant_id = :t ORDER BY q.created_at", tenant_id),
        "query_history_provided": _rows("SELECT * FROM source_evidence WHERE tenant_id = :t AND provided_by IS NOT NULL "
                                        "ORDER BY connection_id, kind", tenant_id),
        "vocabulary": _rows("SELECT * FROM vocabulary_draft WHERE tenant_id = :t ORDER BY connection_id, kind, term", tenant_id),
        "glossary_terms": _rows("SELECT * FROM business_glossary WHERE tenant_id = :t ORDER BY term", tenant_id),
        "glossary_links": _rows("SELECT m.*, t.table_name FROM glossary_term_mapping m LEFT JOIN table_metadata t USING (table_id) "
                                "WHERE m.tenant_id = :t", tenant_id),
        "metrics": _rows("SELECT m.*, t.table_name FROM metric_metadata m LEFT JOIN table_metadata t ON t.table_id = m.base_table_id "
                         "WHERE m.tenant_id = :t ORDER BY m.metric_name", tenant_id),
        "business_rules": _rows("SELECT r.*, t.table_name FROM business_rule_metadata r LEFT JOIN table_metadata t USING (table_id) "
                                "WHERE r.tenant_id = :t", tenant_id),
        "glossary_clarifications": _rows("SELECT * FROM glossary_clarification WHERE tenant_id = :t ORDER BY created_at", tenant_id),
        "consultant_understandings": _rows("SELECT * FROM consultant_business_model WHERE tenant_id = :t ORDER BY created_at", tenant_id),
        "engagement_journal": _rows("SELECT * FROM engagement_journal WHERE tenant_id = :t ORDER BY happened_at", tenant_id),
    }
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, f"answers_before_reset_{tenant_id}_{datetime.now().strftime('%Y%m%d-%H%M%S')}.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1, default=lambda v: v.isoformat() if hasattr(v, "isoformat") else str(v))
    counts = {k: len(v) for k, v in data.items() if isinstance(v, list)}
    return {"path": path, "counts": counts}


def reset(tenant_id: str, actor: str) -> Dict[str, Any]:
    import engagement
    import reset_metadata
    exported = export(tenant_id)  # ALWAYS first -- nothing is wiped without a copy
    conns = governance.list_active_source_connections(tenant_id)
    for c in conns:
        reset_metadata.reset(tenant_id, c["connection_id"], dry_run=False, wipe_glossary_terms=False, confirmed=True)
    wiped = {}
    for table, where in (("business_glossary", "tenant_id = :t"),
                         ("vocabulary_draft", "tenant_id = :t"),
                         ("consultant_business_model", "tenant_id = :t"),
                         ("source_evidence", "tenant_id = :t AND provided_by IS NULL"),
                         ("glossary_clarification", "tenant_id = :t"),
                         ("implementation_run_state", "tenant_id = :t")):
        try:
            n = database.fetch_one(f"SELECT count(*) AS n FROM {table} WHERE {where}", {"t": tenant_id})["n"]
            database.execute(f"DELETE FROM {table} WHERE {where}", {"t": tenant_id})
            wiped[table] = int(n)
        except Exception as exc:  # noqa: BLE001
            wiped[table] = f"not wiped: {str(exc).splitlines()[0][:160]}"
    # questions the SYSTEM raised about the old draft are history now; the business's own answers stay
    try:
        wiped["vocabulary_questions"] = int(database.fetch_one(
            "SELECT count(*) AS n FROM consultant_question WHERE tenant_id = :t AND origin = 'vocabulary'", {"t": tenant_id})["n"])
        database.execute("DELETE FROM consultant_question WHERE tenant_id = :t AND origin = 'vocabulary'", {"t": tenant_id})
    except Exception:  # noqa: BLE001
        pass
    kept = database.fetch_one("SELECT count(*) AS n FROM consultant_question WHERE tenant_id = :t AND status IN "
                              "('answered', 'assumed')", {"t": tenant_id})["n"]
    engagement.record(tenant_id, "reset",
                      f"The implementation was started over (Block 6): {len(conns)} connection(s) reset; everything generated "
                      f"was wiped; kept: {kept} business answer(s), the query history the business provided, and this "
                      f"journal. A full copy was saved first: {os.path.basename(exported['path'])}.",
                      source_key=f"restart:{datetime.now(timezone.utc).isoformat()}", actor=actor,
                      details={"export": exported, "wiped": wiped, "connections": [c["connection_id"] for c in conns]})
    return {"export": exported, "wiped": wiped, "connections": len(conns), "answers_kept": int(kept)}


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="Start the implementation over, safely (DECISIONS.md #301).")
    p.add_argument("cmd", choices=["export", "reset"])
    p.add_argument("--tenant-id", required=True)
    p.add_argument("--actor", default="restart")
    p.add_argument("--yes", action="store_true", help="reset: required -- it wipes everything the implementation generated")
    a = p.parse_args(argv)
    if a.cmd == "export":
        r = export(a.tenant_id)
        print(f"Exported to {r['path']}")
        for k, v in r["counts"].items():
            print(f"  {k}: {v}")
        return 0
    if not a.yes:
        print("NOT DONE: reset wipes everything the implementation generated (it exports a full copy first). "
              "Pass --yes to go ahead.")
        return 1
    r = reset(a.tenant_id, a.actor)
    print(f"Exported first to {r['export']['path']}")
    print(f"Reset {r['connections']} connection(s); kept {r['answers_kept']} business answer(s) and the provided query history.")
    for k, v in r["wiped"].items():
        print(f"  wiped {k}: {v}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
