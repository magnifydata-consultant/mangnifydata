"""
audit.py
=========

The append-only half of provenance -- `governance_audit_log`. The other
half (fast-access reviewed_by/reviewed_at, ai_approved_*_by/_at columns) 
lives directly on semantic_column_metadata/semantic_table_metadata/
table_relationship_metadata for quick single-row reads; this module is for
the complete history, e.g. "show me everything that ever happened to this
column," which no single row of current-state columns can answer.

Every function in semantic.py/relationships.py/governance.py/security.py
that changes a review/approval/ownership/policy state calls log_event()
here in addition to updating its own table's fast-access columns. This
module has no opinion on WHAT actions exist -- callers pass whatever action
string is meaningful to them (see the CHECK-free `action` column in
schema.sql for the informal vocabulary in use).
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import database


def log_event(
    tenant_id: str,
    action: str,
    actor: str,
    table_id: Optional[str] = None,
    column_name: Optional[str] = None,
    details: Optional[str] = None,
) -> None:
    """Record one provenance event. Never raises on its own account failing
    to log something is a real problem, but callers should treat this as
    best-effort logging, not a transaction guard -- see the try/except
    pattern used in metadata_populate.py for failing soft on secondary work."""
    database.execute(
        """
        INSERT INTO governance_audit_log (tenant_id, table_id, column_name, action, actor, details, created_at)
        VALUES (:tenant_id, :table_id, :column_name, :action, :actor, :details, :now)
        """,
        {
            "tenant_id": tenant_id, "table_id": table_id, "column_name": column_name,
            "action": action, "actor": actor, "details": details, "now": datetime.now(timezone.utc),
        },
    )


def get_events_for_table(table_id: str, limit: int = 100) -> List[Dict[str, Any]]:
    return database.fetch_all(
        "SELECT * FROM governance_audit_log WHERE table_id = :id ORDER BY created_at DESC LIMIT :limit",
        {"id": table_id, "limit": limit},
    )


def get_events_for_column(table_id: str, column_name: str, limit: int = 50) -> List[Dict[str, Any]]:
    return database.fetch_all(
        """
        SELECT * FROM governance_audit_log
        WHERE table_id = :id AND column_name = :col
        ORDER BY created_at DESC LIMIT :limit
        """,
        {"id": table_id, "col": column_name, "limit": limit},
    )
