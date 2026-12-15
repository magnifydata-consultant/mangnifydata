"""
relationships.py
==================

Discovers and auto-suggests table relationships (joins) for
`table_relationship_metadata`, following the exact same suggest -> review ->
freeze pattern as `semantic.py`:

1. **Auto-suggest**: two sources, in order of confidence:
   - **Real foreign keys** (`source.discover_foreign_keys`) -- the source
     database actually declares this relationship. High confidence (1.0).
   - **Name-based inference** -- a column named `customer_id` in `orders`
     probably references `customer.customer_id`, even with no FK
     constraint declared (very common in real-world schemas). Lower
     confidence (0.6), and only suggested when a plausible target table
     actually exists among the connection's discovered tables.

2. **Human review**: `confirm_relationship`/`reject_relationship`/
   `update_relationship` mark a row `is_reviewed = TRUE`, which freezes it
   against being silently regenerated or duplicated by a later discovery
   pass -- same protection `semantic.py` has for sensitivity corrections.

This is why NL2SQL (Phase 4) is blocked without this: an LLM generating SQL
cannot safely guess which columns join to which without this table existing
and being trustworthy, per the design doc's own reasoning (section 17/§13).
"""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence

import audit
import database
import metadata
import source

logger = logging.getLogger("byod.relationships")

_ID_SUFFIX = re.compile(r"_id$", re.IGNORECASE)


# ---------------------------------------------------------------------------
# Identity
# ---------------------------------------------------------------------------
def _relationship_key(source_table_id: str, source_column: str, target_table_id: str, target_column: str) -> str:
    """Stable natural key so re-running discovery upserts instead of duplicating."""
    return f"{source_table_id}.{source_column}->{target_table_id}.{target_column}"


def _candidate_target_names(column_name: str) -> List[str]:
    """'customer_id' -> ['customer', 'customers']; the two most common naming conventions."""
    if not _ID_SUFFIX.search(column_name):
        return []
    stem = _ID_SUFFIX.sub("", column_name)
    return [stem, f"{stem}s"]


# ---------------------------------------------------------------------------
# Auto-suggestion
# ---------------------------------------------------------------------------
def _unique_id(rows: List[Dict[str, Any]], base: str) -> str:
    """two declared foreign keys of one table that START with the same column (e.g. (order_no,
    region) and (order_no, region, parent_line)) used to get the same id and the second insert failed. The first
    keeps the id it always had; a later one gets _2, _3 ..."""
    taken = {r["relationship_id"] for r in rows}
    if base not in taken:
        return base
    n = 2
    while f"{base}_{n}" in taken:
        n += 1
    return f"{base}_{n}"


def suggest_relationships_for_table(
    table_row: Dict[str, Any],
    columns: Sequence[Dict[str, Any]],
    all_tables: Sequence[Dict[str, Any]],
    src: Optional["source.SourceConnection"] = None,
    catalog: Optional["source.Catalog"] = None,
) -> List[Dict[str, Any]]:
    """
    Build draft table_relationship_metadata rows for one table.

    `all_tables` is every table_metadata row under the same connection --
    needed so name-based inference can check whether a plausible target
    table (e.g. "customer" for a "customer_id" column) actually exists,
    rather than guessing blindly.
    """
    now = datetime.now(timezone.utc)
    rows: List[Dict[str, Any]] = []
    tables_by_name = {t["table_name"].lower(): t for t in all_tables}
    own_pk = {c["column_name"] for c in columns if c.get("is_primary_key")}

    # --- High confidence: real declared foreign keys ---------------------
    fk_covered_columns = set()
    if src is not None:
        for fk in source.discover_foreign_keys(src, table_row["table_name"], catalog=catalog):
            referred = tables_by_name.get((fk.get("referred_table") or "").lower())
            if not referred or not fk["constrained_columns"] or not fk["referred_columns"]:
                continue
            src_col = fk["constrained_columns"][0]
            tgt_col = fk["referred_columns"][0]
            fk_covered_columns.add(src_col)
            # (.13): a multi-column key keeps ALL its pairs -- measured on the tuple, not one column
            pairs = [[s_, t_] for s_, t_ in zip(fk["constrained_columns"], fk["referred_columns"])]
            rows.append({
                "column_pairs": json.dumps(pairs) if len(pairs) > 1 else None,
                "relationship_id": _unique_id(rows, f"rel_{table_row['table_id']}_{src_col}_fk"),
                "relationship_key": _relationship_key(table_row["table_id"], src_col, referred["table_id"], tgt_col),
                "tenant_id": table_row.get("tenant_id"),
                "source_table_id": table_row["table_id"],
                "source_column": src_col,
                "target_table_id": referred["table_id"],
                "target_column": tgt_col,
                "relationship_type": "foreign key",
                "cardinality": "N:1",
                "join_type": "INNER",
                "confidence_score": 1.0,
                "description": f"Declared foreign key: {table_row['table_name']}.{src_col} -> {fk['referred_table']}.{tgt_col}",
                "active_flag": True,
                "is_reviewed": False,
                "created_at": now,
                "updated_at": now,
            })

    # --- Lower confidence: name-based inference ---------------------------
    for col in columns:
        col_name = col["column_name"]
        if col_name in fk_covered_columns or col_name in own_pk:
            continue
        for candidate_name in _candidate_target_names(col_name):
            target = tables_by_name.get(candidate_name)
            if not target or target["table_id"] == table_row["table_id"]:
                continue
            rows.append({
                "column_pairs": None,
                "relationship_id": f"rel_{table_row['table_id']}_{col_name}_inferred",
                "relationship_key": _relationship_key(table_row["table_id"], col_name, target["table_id"], col_name),
                "tenant_id": table_row.get("tenant_id"),
                "source_table_id": table_row["table_id"],
                "source_column": col_name,
                "target_table_id": target["table_id"],
                "target_column": col_name,
                "relationship_type": "inferred",
                "cardinality": "N:1",
                "join_type": "INNER",
                "confidence_score": 0.6,
                "description": f"Inferred from naming convention: {table_row['table_name']}.{col_name} -> {target['table_name']}.{col_name}",
                "active_flag": True,
                "is_reviewed": False,
                "created_at": now,
                "updated_at": now,
            })
            break  # first plausible match wins; don't suggest both singular and plural
    return rows


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------
def save_relationships(rows: Sequence[Dict[str, Any]]) -> int:
    """
    Upsert table_relationship_metadata rows, keyed on relationship_key.
    Reviewed rows are frozen (WHERE ... is_reviewed = FALSE), same pattern
    as semantic.py's save_semantic_columns.
    """
    if not rows:
        return 0
    return database.execute_many(
        """
        INSERT INTO table_relationship_metadata (
            relationship_id, relationship_key, tenant_id, source_table_id, source_column,
            target_table_id, target_column, relationship_type, cardinality, join_type,
            confidence_score, description, active_flag, is_reviewed, created_at, updated_at
        ) VALUES (
            :relationship_id, :relationship_key, :tenant_id, :source_table_id, :source_column,
            :target_table_id, :target_column, :relationship_type, :cardinality, :join_type,
            :confidence_score, :description, :active_flag, :is_reviewed, :created_at, :updated_at
        )
        ON CONFLICT (relationship_key) DO UPDATE SET
            confidence_score = EXCLUDED.confidence_score,
            description      = EXCLUDED.description,
            updated_at       = EXCLUDED.updated_at
        WHERE table_relationship_metadata.is_reviewed = FALSE
        """,
        rows,
    ) + _save_column_pairs(rows)


def _save_column_pairs(rows: Sequence[Dict[str, Any]]) -> int:
    """the column pairs of a multi-column key are a fact of the source, not a judgment -- kept current even
    on a reviewed (frozen) relationship. Counts nothing towards the upsert (returns 0)."""
    pairs = [{"k": r["relationship_key"], "p": r.get("column_pairs")} for r in rows if "relationship_key" in r]
    if pairs:
        database.execute_many("UPDATE table_relationship_metadata SET column_pairs = CAST(:p AS JSONB) "
                              "WHERE relationship_key = :k AND column_pairs IS DISTINCT FROM CAST(:p AS JSONB)", pairs)
    return 0


def populate_relationships_for_connection(connection_id: str) -> Dict[str, Any]:
    """
    Main entry point: discover and suggest relationships across every active
    table under a connection. Relationships are inherently cross-table, so
    unlike semantic enrichment (per-table), this runs once for the whole
    connection after all its tables have been discovered.
    """
    connection = metadata.get_connection(connection_id)
    if connection is None:
        raise ValueError(f"Connection '{connection_id}' not found in connection_metadata (or inactive)")

    all_tables = database.fetch_all(
        "SELECT * FROM table_metadata WHERE connection_id = :cid AND active_flag = TRUE", {"cid": connection_id}
    )
    if not all_tables:
        return {"connection_id": connection_id, "tables": 0, "relationships": 0}

    src = None
    catalog = None
    try:
        src = source.build_source_connection(connection)
        catalog = source.read_catalog(src)  # one reading for every table below
    except Exception:
        src = None
        logger.warning("Could not read the source catalog for '%s'; skipping real FK discovery, "
                        "name-based inference only.", connection_id, exc_info=True)

    total_relationships = 0
    for table_row in all_tables:
        columns = database.fetch_all(
            "SELECT * FROM column_metadata WHERE table_id = :id", {"id": table_row["table_id"]}
        )
        suggestions = suggest_relationships_for_table(table_row, columns, all_tables, src, catalog)
        total_relationships += save_relationships(suggestions)

    logger.info(
        "Relationship discovery for '%s': %d table(s), %d relationship(s) suggested/updated",
        connection_id, len(all_tables), total_relationships,
    )
    return {"connection_id": connection_id, "tables": len(all_tables), "relationships": total_relationships}


# ---------------------------------------------------------------------------
# Human review
# ---------------------------------------------------------------------------
def confirm_relationship(relationship_id: str, reviewed_by: Optional[str] = None) -> None:
    """Confirm a suggested relationship as correct, freezing it as-is -- and ACTIVE (a proposal
    from matching values waits inactive until a person confirms it).
    See semantic.update_semantic_table for what `reviewed_by` means."""
    now = datetime.now(timezone.utc)
    database.execute(
        """UPDATE table_relationship_metadata SET is_reviewed = TRUE, active_flag = TRUE, updated_at = :now,
           reviewed_by = :reviewed_by, reviewed_at = :now WHERE relationship_id = :id""",
        {"id": relationship_id, "now": now, "reviewed_by": reviewed_by},
    )
    row = database.fetch_one(
        "SELECT tenant_id, source_table_id FROM table_relationship_metadata WHERE relationship_id = :id",
        {"id": relationship_id},
    )
    if row:
        audit.log_event(row["tenant_id"], "relationship_confirmed", reviewed_by or "unknown",
                         table_id=row["source_table_id"], details=relationship_id)


def reject_relationship(relationship_id: str, reviewed_by: Optional[str] = None) -> None:
    """
    Reject a suggested relationship (deactivate it, don't delete -- keeps
    the audit trail). Marked reviewed so discovery never re-suggests the
    exact same relationship_key again.
    """
    now = datetime.now(timezone.utc)
    database.execute(
        """UPDATE table_relationship_metadata SET active_flag = FALSE, is_reviewed = TRUE, updated_at = :now,
           reviewed_by = :reviewed_by, reviewed_at = :now
           WHERE relationship_id = :id""",
        {"id": relationship_id, "now": now, "reviewed_by": reviewed_by},
    )
    row = database.fetch_one(
        "SELECT tenant_id, source_table_id FROM table_relationship_metadata WHERE relationship_id = :id",
        {"id": relationship_id},
    )
    if row:
        audit.log_event(row["tenant_id"], "relationship_rejected", reviewed_by or "unknown",
                         table_id=row["source_table_id"], details=relationship_id)


def update_relationship(relationship_id: str, reviewed_by: Optional[str] = None, **fields: Any) -> None:
    """Human correction of a relationship's fields (e.g. fixing cardinality). Freezes it."""
    allowed = {"target_table_id", "target_column", "relationship_type", "cardinality",
               "join_type", "description", "active_flag"}
    updates = {k: v for k, v in fields.items() if k in allowed}
    set_clause = ", ".join(f"{k} = :{k}" for k in updates)
    if set_clause:
        set_clause += ", "
    updates["relationship_id"] = relationship_id
    updates["updated_at"] = datetime.now(timezone.utc)
    updates["reviewed_by"] = reviewed_by
    updates["reviewed_at"] = updates["updated_at"]
    database.execute(
        f"""UPDATE table_relationship_metadata SET {set_clause}is_reviewed = TRUE, updated_at = :updated_at,
            reviewed_by = :reviewed_by, reviewed_at = :reviewed_at
            WHERE relationship_id = :relationship_id""",
        updates,
    )


# ---------------------------------------------------------------------------
# Read helpers
# ---------------------------------------------------------------------------
def get_relationships_for_table(table_id: str) -> List[Dict[str, Any]]:
    """All relationships where this table is either the source or the target."""
    return database.fetch_all(
        """
        SELECT * FROM table_relationship_metadata
        WHERE (source_table_id = :id OR target_table_id = :id) AND active_flag = TRUE
        ORDER BY confidence_score DESC
        """,
        {"id": table_id},
    )


def get_relationships_for_connection(connection_id: str) -> List[Dict[str, Any]]:
    return database.fetch_all(
        """
        SELECT r.* FROM table_relationship_metadata r
        JOIN table_metadata t ON t.table_id = r.source_table_id
        WHERE t.connection_id = :cid AND r.active_flag = TRUE
        ORDER BY r.confidence_score DESC
        """,
        {"cid": connection_id},
    )
