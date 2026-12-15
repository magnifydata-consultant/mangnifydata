"""what the table-aware classification WOULD suggest for a workspace's columns, beside what is stored.

Plain words: read-only. It changes nothing -- stored and reviewed classifications stay as they are (a new suggestion
never replaces a stored one). Use it to see, on an existing workspace, which columns the new rules see differently.

    python tools/preview_classification.py --tenant-id tenant_demo            (only the columns that differ)
    python tools/preview_classification.py --tenant-id tenant_demo --all      (every column)
"""
import argparse
import os
import sys
from collections import defaultdict

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import column_classifier  # noqa: E402
import database  # noqa: E402


def preview(tenant_id: str):
    rows = database.fetch_all(
        "SELECT t.table_id, t.table_name, c.column_name, s.classification, s.is_reviewed "
        "FROM table_metadata t JOIN column_metadata c ON c.table_id = t.table_id "
        "LEFT JOIN semantic_column_metadata s ON s.table_id = c.table_id AND s.column_name = c.column_name "
        "WHERE t.tenant_id = :t AND t.active_flag = TRUE ORDER BY t.table_name, c.ordinal_position", {"t": tenant_id})
    by_table = defaultdict(list)
    for r in rows:
        by_table[(r["table_id"], r["table_name"])].append(r)
    out = []
    for (_, table_name), cols in by_table.items():
        suggested = column_classifier.classify_table(table_name, [c["column_name"] for c in cols])
        for c in cols:
            s = suggested[c["column_name"]]
            out.append({"table": table_name, "column": c["column_name"], "stored": c["classification"] or "(none)",
                        "reviewed": bool(c["is_reviewed"]), "suggested": s["classification"], "reason": s["reason"]})
    return out


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="Preview the table-aware classification (#527); read-only.")
    p.add_argument("--tenant-id", required=True)
    p.add_argument("--all", action="store_true", help="every column, not only those that differ")
    a = p.parse_args(argv)
    rows = preview(a.tenant_id)
    shown = rows if a.all else [r for r in rows if r["stored"] != r["suggested"]]
    for r in shown:
        print(f"{r['table']}.{r['column']}: stored {r['stored']}{' (reviewed)' if r['reviewed'] else ''} -> "
              f"suggested {r['suggested']} -- {r['reason']}")
    print(f"{len(rows)} column(s); {sum(r['stored'] != r['suggested'] for r in rows)} would be suggested differently. "
          f"Nothing was changed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
