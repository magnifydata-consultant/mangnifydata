"""
metadata.py
===========

The BYOD metadata repository service.

Where `source.py` *discovers* information from a customer's source system,
this module *stores and manages* that information in the BYOD PostgreSQL
metadata repository (`connection_metadata`, `table_metadata`,
`column_metadata`, `column_metadata_snapshot`, `schema_audit_log`, ...).

Nothing in this module talks to a source system directly, and nothing in
`source.py` talks to PostgreSQL directly -- `database.py` is the only place
that issues SQL, and this module is the only place that decides *what* SQL
to run for metadata CRUD and schema comparison.
"""

from __future__ import annotations

import logging
import editions
import uuid
from dataclasses import asdict
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Sequence

if TYPE_CHECKING:  # only named in an annotation
    import pandas as pd

import audit
import database
from source import ColumnInfo, build_source_connection, map_data_type, open_engine

logger = logging.getLogger("byod.metadata")

DriftType = str  # "new_column" | "removed_column" | "type_changed"


# ---------------------------------------------------------------------------
# connection_metadata
# ---------------------------------------------------------------------------
def get_connection(connection_id: str) -> Optional[Dict[str, Any]]:
    """
    Load a `connection_metadata` row by `connection_id`.

    Returns None if not found -- callers (e.g. `metadata_populate.py`) are
    expected to raise a descriptive ValueError themselves so the error
    message can reference the calling context.
    """
    return database.fetch_one(
        """
        SELECT *
        FROM connection_metadata
        WHERE connection_id = :connection_id
          AND active_flag = TRUE
        """,
        {"connection_id": connection_id},
    )


def resolve_hierarchical_setting(
    table_row: Dict[str, Any], connection_row: Dict[str, Any],
    table_field: str, connection_field: str, tenant_field: str,
    layer_row: Optional[Dict[str, Any]] = None, layer_field: Optional[str] = None,
    column_row: Optional[Dict[str, Any]] = None, column_field: Optional[str] = None,
) -> Optional[Any]:
    """
    Generic cascade: a column's own value wins if set (when a column_row/
    column_field pair is given, the first setting in
    this project to cascade below the table level), else the table's own
    value, else (when a layer_row/layer_field pair is given) the table's
    assigned layer's default, else the connection's, else the owning
    tenant's, else None (meaning "use whatever deployment-wide default the
    caller falls back to" -- local landing for target_connection_id,
    config.LOCAL_TARGET_FILE_FORMAT for storage_format,
    LOW_CARDINALITY_THRESHOLD for low_cardinality_threshold).

    Both the layer tier and the column tier are OPTIONAL and off by
    default -- target_connection_id/storage_format have no per-column
    concept and never pass column_row/column_field, so this remains
    exactly the earlier cascade for them; low_cardinality_threshold is
    the first caller to use the column tier (see
    get_effective_low_cardinality_threshold() below).

    THE SINGLE PLACE either cascade is resolved -- ingestion.py and
    explorer_target_resolver.py both call the two thin wrappers below
    rather than each reading these fields directly, so the two settings
    (and the two call sites) can never drift apart on how the hierarchy
    resolves. See for why both settings share one
    resolver instead of two near-identical ad-hoc lookups, for the
    layer tier, and for the column tier.
    """
    if column_row and column_field:
        value = column_row.get(column_field)
        if value:
            return value

    value = table_row.get(table_field)
    if value:
        return value

    if layer_row and layer_field:
        value = layer_row.get(layer_field)
        if value:
            return value

    value = connection_row.get(connection_field)
    if value:
        return value

    tenant_id = connection_row.get("tenant_id") or table_row.get("tenant_id")
    if not tenant_id:
        return None
    tenant = database.fetch_one(
        f"SELECT {tenant_field} FROM tenant_metadata WHERE tenant_id = :tid AND active_flag = TRUE",
        {"tid": tenant_id},
    )
    return tenant[tenant_field] if tenant else None


# hard ceiling on low_cardinality_threshold at every
# tier (column/table/connection/tenant) -- distinct_values (profiling.py
# is the single most governance-sensitive metric this project
# computes (close to a full value enumeration for a qualifying column,
# not a boundary scalar), so no tier may push its capture size past this
# regardless of who sets it. Enforced at BOTH write time (the setters
# below all validate through _validate_cardinality_threshold) and
# resolve time (get_effective_low_cardinality_threshold() clamps again,
# defensively, in case a row was ever written some other way) -- same
# "check every level independently, never trust a prior check" posture
# already established elsewhere in this project.
MAX_LOW_CARDINALITY_THRESHOLD = 50


def _validate_cardinality_threshold(value: Any) -> Optional[int]:
    """Raises ValueError for anything outside 1..MAX_LOW_CARDINALITY_THRESHOLD; None passes through unchanged (means 'clear the override, defer to the next tier up')."""
    if value is None:
        return None
    try:
        value = int(value)
    except (TypeError, ValueError):
        raise ValueError(f"low_cardinality_threshold must be an integer, got {value!r}")
    if not (1 <= value <= MAX_LOW_CARDINALITY_THRESHOLD):
        raise ValueError(
            f"low_cardinality_threshold must be between 1 and {MAX_LOW_CARDINALITY_THRESHOLD}, got {value}"
        )
    return value


def get_effective_low_cardinality_threshold(
    column_row: Optional[Dict[str, Any]], table_row: Dict[str, Any], connection_row: Dict[str, Any],
) -> Optional[int]:
    """
    column's own low_cardinality_threshold (its
    semantic_column_metadata row), else the table's (table_metadata),
    else the connection's (connection_metadata), else the tenant's
    default_low_cardinality_threshold (tenant_metadata), else None --
    profiling.py applies its own LOW_CARDINALITY_THRESHOLD=20 constant as
    the final deployment-wide fallback when this returns None, same
    relationship get_effective_storage_format() has to
    config.LOCAL_TARGET_FILE_FORMAT.

    Clamped to MAX_LOW_CARDINALITY_THRESHOLD defensively before
    returning -- see that constant's comment for why this check is
    deliberately redundant with the setters' own validation.
    """
    value = resolve_hierarchical_setting(
        table_row, connection_row,
        table_field="low_cardinality_threshold", connection_field="low_cardinality_threshold",
        tenant_field="default_low_cardinality_threshold",
        column_row=column_row, column_field="low_cardinality_threshold",
    )
    if value is None:
        return None
    try:
        value = int(value)
    except (TypeError, ValueError):
        return None
    return min(value, MAX_LOW_CARDINALITY_THRESHOLD)


def get_effective_target_connection_id(table_row: Dict[str, Any], connection_row: Dict[str, Any]) -> Optional[str]:
    """Table's own target_connection_id, else the connection's, else the tenant's default_target_connection_id. None means local landing.

    SOURCE-ONLY as -- used by ingestion.py and
    explorer_target_resolver.py. transformation.py no longer calls this;
    see get_effective_transformation_target() below, a deliberately
    SEPARATE cascade (reversing unification on purpose)."""
    return resolve_hierarchical_setting(
        table_row, connection_row,
        table_field="target_connection_id", connection_field="target_connection_id", tenant_field="default_target_connection_id",
    )


def get_effective_transformation_target(layer_row: Optional[Dict[str, Any]], tenant_row: Dict[str, Any]) -> Optional[str]:
    """
    a transformation's execution target is resolved
    through its OWN cascade, deliberately separate from
    get_effective_target_connection_id() above -- a transformation's
    layer (not the tenant, not the table) is the primary driver.

    layer's target_connection_id, else the tenant's
    default_transformation_connection_id, else None (local landing).
    NOT resolve_hierarchical_setting() -- that function is table/
    connection/tenant-shaped; this is layer/tenant-shaped, a genuinely
    different cascade, not a variant of the same one.

    Unlike get_effective_target_connection_id(), this does NOT check
    connection_role on whatever it resolves to -- confirmed explicitly as
    a deliberate reopening of the asymmetry closed for the OLD
    cascade. Callers (transformation.py) must not add that check back in
    without an explicit decision to reverse this reversal.
    """
    if layer_row and layer_row.get("target_connection_id"):
        return layer_row["target_connection_id"]
    return tenant_row.get("default_transformation_connection_id")


def get_effective_storage_format(table_row: Dict[str, Any], connection_row: Dict[str, Any]) -> Optional[str]:
    """
    Table's own storage_format, else its assigned layer's default_storage_format
    (see), else the connection's, else the tenant's
    default_storage_format. None means the deployment-wide
    config.LOCAL_TARGET_FILE_FORMAT default.
    """
    layer_row = get_data_layer(table_row["layer_id"]) if table_row.get("layer_id") else None
    return resolve_hierarchical_setting(
        table_row, connection_row,
        table_field="storage_format", connection_field="storage_format", tenant_field="default_storage_format",
        layer_row=layer_row, layer_field="default_storage_format",
    )


def get_effective_retention_days(table_row: Dict[str, Any], connection_row: Dict[str, Any]) -> Optional[int]:
    """
    table's own retention_days_override, else its
    layer's default_retention_days, else the connection's retention_days,
    else the tenant's default_retention_days, else None (keep forever).

    Deliberately NOT built on resolve_hierarchical_setting() above --
    that helper uses `if value:` (truthy) at every tier, which is exactly
    right for target_connection_id/storage_format (both strings, where
    empty-string and unset both correctly mean "nothing here") but WRONG
    for retention_days: 0 is a real, meaningful, distinct value ("purge
    immediately") that must not be treated the same as "not set." Using
    the shared resolver unmodified would have silently swallowed a
    table-level override of exactly 0 and fallen through to the next
    tier -- a real bug caught by checking the resolver's actual
    implementation before reusing it, not assumed safe by analogy to the
    other two settings. Modifying the shared resolver's `if value:` to
    `is not None` instead was considered and rejected -- that would
    change behavior for target_connection_id/storage_format too (an
    empty string at the table tier would then incorrectly be treated as
    a real value instead of falling through), a regression risk not
    worth taking just to share one more function.
    """
    layer_row = get_data_layer(table_row["layer_id"]) if table_row.get("layer_id") else None

    if table_row.get("retention_days_override") is not None:
        return table_row["retention_days_override"]
    if layer_row is not None and layer_row.get("default_retention_days") is not None:
        return layer_row["default_retention_days"]
    if connection_row.get("retention_days") is not None:
        return connection_row["retention_days"]

    tenant_id = connection_row.get("tenant_id") or table_row.get("tenant_id")
    if not tenant_id:
        return None
    tenant = database.fetch_one(
        "SELECT default_retention_days FROM tenant_metadata WHERE tenant_id = :tid AND active_flag = TRUE",
        {"tid": tenant_id},
    )
    return tenant["default_retention_days"] if tenant else None


# ---------------------------------------------------------------------------
# Tenant-scoped listing continues further below (search "Tenant-scoped
# listing" again) -- consolidated there in one place to avoid the exact kind
# of accidental duplication this comment used to sit above.
# ---------------------------------------------------------------------------


def table_belongs_to_tenant(table_id: str, tenant_id: str) -> bool:
    """
    The actual boundary check -- used anywhere a request arrives with a
    table_id and the caller needs to verify it's allowed to touch it for
    the CURRENT tenant, rather than trusting the table_id alone. This is
    what turns tenant_id from "a column that happens to be consistent"
    into an enforced boundary.
    """
    row = database.fetch_one(
        "SELECT 1 AS ok FROM table_metadata WHERE table_id = :tid AND tenant_id = :tenant_id",
        {"tid": table_id, "tenant_id": tenant_id},
    )
    return row is not None


def resolve_column_name(table_id: str, column_name: Optional[str]) -> Optional[str]:
    """the real, discovered spelling of `column_name` on
    `table_id`, or None if the table has no such column.

    An exact match wins; otherwise a case-insensitive match is accepted only
    when it is unique (an LLM writing "ModifiedDate" for `modifieddate`).
    `glossary_term_mapping.column_name` has no foreign key to
    `column_metadata`, so this is the only thing standing between an
    LLM-invented column name and a link that silently never attaches to
    anything. Every glossary-link writer calls it.
    """
    if column_name is None:
        return None
    rows = database.fetch_all(
        "SELECT column_name FROM column_metadata WHERE table_id = :t AND LOWER(column_name) = LOWER(:c)",
        {"t": table_id, "c": str(column_name).strip()},
    )
    names = [r["column_name"] for r in rows]
    if str(column_name).strip() in names:
        return str(column_name).strip()
    return names[0] if len(names) == 1 else None


def connection_belongs_to_tenant(connection_id: str, tenant_id: str) -> bool:
    row = database.fetch_one(
        "SELECT 1 AS ok FROM connection_metadata WHERE connection_id = :cid AND tenant_id = :tenant_id",
        {"cid": connection_id, "tenant_id": tenant_id},
    )
    return row is not None


# ---------------------------------------------------------------------------
# byod_table_catalog
# ---------------------------------------------------------------------------
def make_catalog_id(connection_id: str, schema_name: Optional[str], table_name: str) -> str:
    """Identity strategy for catalog rows, mirroring `make_table_id`."""
    return f"{connection_id}_{schema_name or 'default'}_{table_name}"


def build_catalog_rows(
    connection: Dict[str, Any],
    table_names: Sequence[str],
    onboarded_table_names: Optional[Sequence[str]] = None,
) -> List[Dict[str, Any]]:
    """
    Build `byod_table_catalog` rows for every table discovered at the source,
    regardless of whether it goes on to be onboarded into `table_metadata`.
    This is the "what data exists in this source" inventory (section 2.1).
    """
    onboarded = set(onboarded_table_names or [])
    schema_name = connection.get("schema")
    now = datetime.now(timezone.utc)
    return [
        {
            "catalog_id": make_catalog_id(connection["connection_id"], schema_name, name),
            "tenant_id": connection.get("tenant_id"),
            "connection_id": connection["connection_id"],
            "schema_name": schema_name,
            "table_name": name,
            "onboarded_flag": name in onboarded,
            "discovered_at": now,
        }
        for name in table_names
    ]


def save_table_catalog(rows: Sequence[Dict[str, Any]]) -> int:
    """
    Upsert `byod_table_catalog` rows, keyed on `catalog_id` (the table's
    real PRIMARY KEY, deterministically derived from (connection_id,
    schema_name, table_name) by make_catalog_id() -- NOT the separate
    UNIQUE(connection_id, schema_name, table_name) constraint, even though
    that constraint covers the same logical identity.

    This distinction matters for real: since catalog_id is a deterministic
    function of those same three columns, re-discovering an
    already-catalogued table produces a row that conflicts on BOTH
    constraints simultaneously -- but Postgres only suppresses a conflict
    for the constraint actually named as the ON CONFLICT arbiter. Naming
    the OTHER (non-PK) unique constraint here left the PK conflict
    uncaught, so any re-discovery of an already-known connection raised a
    raw UniqueViolation on catalog_id instead of upserting. Found by
    actually testing re-discovery (flow_controller.py exercising the same
    connection twice, Phase 3.5) -- every prior test in this
    project's history only ever discovered a connection once, so this
    never surfaced before.
    """
    if not rows:
        return 0
    return database.execute_many(
        """
        INSERT INTO byod_table_catalog (
            catalog_id, tenant_id, connection_id, schema_name, table_name,
            onboarded_flag, discovered_at
        ) VALUES (
            :catalog_id, :tenant_id, :connection_id, :schema_name, :table_name,
            :onboarded_flag, :discovered_at
        )
        ON CONFLICT (catalog_id) DO UPDATE SET
            onboarded_flag = EXCLUDED.onboarded_flag,
            discovered_at  = EXCLUDED.discovered_at
        """,
        rows,
    )


# ---------------------------------------------------------------------------
# Identity / target-path helpers
# ---------------------------------------------------------------------------
def make_table_id(connection_id: str, table_name: str) -> str:
    """`table_id` identity strategy: `{connection_id}_{table_name}`."""
    return f"{connection_id}_{table_name}"


def build_target_path(
    path_type: str,
    table_name: str,
    target_db: Optional[str] = None,
    target_container: Optional[str] = None,
    target_account: Optional[str] = None,
    target_bucket: Optional[str] = None,
    target_mount: Optional[str] = None,
    target_prefix: Optional[str] = None,
    target_suffix: Optional[str] = None,
) -> str:
    """
    Build the physical target storage path for a table, consolidating the
    four path-type branches (`abfss`, `s3`, `dbfs`, local/default) into one
    function so callers never re-implement this logic.
    """
    object_name = table_name
    if target_prefix:
        object_name = f"{target_prefix}{object_name}"
    if target_suffix:
        object_name = f"{object_name}{target_suffix}"

    path_type = (path_type or "local").strip().lower()

    if path_type == "abfss":
        if not (target_container and target_account):
            raise ValueError("abfss target path requires target_container and target_account")
        db_part = f"{target_db}/" if target_db else ""
        return f"abfss://{target_container}@{target_account}.dfs.core.windows.net/{db_part}{object_name}"

    if path_type == "s3":
        if not target_bucket:
            raise ValueError("s3 target path requires target_bucket")
        db_part = f"{target_db}/" if target_db else ""
        return f"s3://{target_bucket}/{db_part}{object_name}"

    if path_type == "dbfs":
        db_part = f"{target_db}/" if target_db else "byod/"
        return f"dbfs:/mnt/{db_part}{object_name}"

    # local / default
    db_part = f"{target_db}/" if target_db else ""
    return f"./byod_data/{db_part}{object_name}"


# ---------------------------------------------------------------------------
# table_metadata
# ---------------------------------------------------------------------------
def build_table_metadata(
    connection: Dict[str, Any],
    table_name: str,
    *,
    table_type: str = "full",
    load_frequency: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Build a `table_metadata` row for a newly discovered source table, using
    the field defaults established by the current notebook.
    """
    table_id = make_table_id(connection["connection_id"], table_name)
    target_table_name = f"{connection.get('target_prefix') or ''}{table_name}{connection.get('target_suffix') or ''}"
    target_path = build_target_path(
        path_type=connection.get("target_path_type") or "local",
        table_name=table_name,
        target_db=connection.get("target_db"),
        target_container=connection.get("target_container"),
        target_account=connection.get("target_account"),
        target_bucket=connection.get("target_bucket"),
        target_mount=connection.get("target_mount"),
        target_prefix=connection.get("target_prefix"),
        target_suffix=connection.get("target_suffix"),
    )

    now = datetime.now(timezone.utc)
    return {
        "table_id": table_id,
        "tenant_id": connection.get("tenant_id"),
        "connection_id": connection["connection_id"],
        "table_name": table_name,
        "source_schema": connection.get("schema"),
        "table_call_name": table_name,
        "target_table_name": target_table_name,
        "table_type": table_type,
        "source_object_type": "table",
        "primary_key_columns": None,
        "watermark_column": None,
        "partition_column": None,
        "target_path": target_path,
        "load_frequency": load_frequency or "daily",
        "active_flag": True,
        "comments": None,
        "target_db": connection.get("target_db"),
        "onboarded_flag": False,
        "merge_schema": True,
        "allow_drop_cols": False,
        "allow_rename_cols": False,
        "allow_type_change": False,
        # Phase 3.5 /: every newly-discovered
        # SOURCE table defaults to the tenant's first active data layer
        # (sequence = 1), if one exists -- NULL otherwise. This is a
        # default assignment only, not a restriction; save_table_metadata's
        # ON CONFLICT DO NOTHING means this only ever applies on a table's
        # FIRST discovery, never overwrites a manual reassignment on
        # rediscovery.
        "layer_id": get_first_active_layer_id(connection.get("tenant_id")),
        "asset_type": "SOURCE",
        "schema_source": "SOURCE",
        "created_at": now,
        "updated_at": now,
    }


def save_table_metadata(rows: Sequence[Dict[str, Any]]) -> int:
    """
    Upsert `table_metadata` rows.

    Mirrors the notebook's "left-anti join against existing table_metadata,
    append only new tables" behavior via `ON CONFLICT (table_id) DO NOTHING`
    -- existing tables are left untouched rather than overwritten, since
    onboarding configuration (write_mode, partitioning, policies, ...) is
    expected to be hand-tuned after initial discovery.
    """
    if not rows:
        return 0
    return database.execute_many(
        """
        INSERT INTO table_metadata (
            table_id, tenant_id, connection_id, table_name, source_schema,
            table_call_name, target_table_name, table_type, source_object_type,
            primary_key_columns, watermark_column, partition_column,
            target_path, load_frequency, active_flag, comments, target_db,
            onboarded_flag, merge_schema, allow_drop_cols, allow_rename_cols,
            allow_type_change, layer_id, asset_type, schema_source, created_at, updated_at
        ) VALUES (
            :table_id, :tenant_id, :connection_id, :table_name, :source_schema,
            :table_call_name, :target_table_name, :table_type, :source_object_type,
            :primary_key_columns, :watermark_column, :partition_column,
            :target_path, :load_frequency, :active_flag, :comments, :target_db,
            :onboarded_flag, :merge_schema, :allow_drop_cols, :allow_rename_cols,
            :allow_type_change, :layer_id, :asset_type, :schema_source, :created_at, :updated_at
        )
        ON CONFLICT (table_id) DO NOTHING
        """,
        rows,
    )


def update_table_metadata_fields(table_id: str, updated_by: Optional[str] = None, **fields: Any) -> bool:
    """
    Human override for table_metadata's own human-editable columns --
    ownership/config fields that are never auto-suggested and have no
    semantic.py equivalent. Accepts any subset of: onboarded_flag,
    business_domain, data_owner, data_steward, comments, classification,
    allow_drop_cols, allow_rename_cols, allow_type_change.

    Unlike update_semantic_table()/update_semantic_column(), this does NOT
    set is_reviewed -- table_metadata has no such column (review/freeze
    tracking lives on semantic_table_metadata instead, see).
    `onboarded_flag` is the real "is this table actually active/in-scope"
    field found was previously never set TRUE anywhere.

    Returns False (no-op, nothing written) if `table_id` doesn't exist or
    no recognized field was passed; True if a row was actually updated.
    """
    allowed = {
        "onboarded_flag", "business_domain", "data_owner", "data_steward",
        "comments", "classification", "allow_drop_cols", "allow_rename_cols",
        "allow_type_change", "low_cardinality_threshold",
    }
    updates = {k: v for k, v in fields.items() if k in allowed}
    if not updates:
        return False
    if "low_cardinality_threshold" in updates:
        updates["low_cardinality_threshold"] = _validate_cardinality_threshold(updates["low_cardinality_threshold"])

    set_clause = ", ".join(f"{k} = :{k}" for k in updates)
    updates["table_id"] = table_id
    updates["updated_at"] = datetime.now(timezone.utc)
    rowcount = database.execute(
        f"UPDATE table_metadata SET {set_clause}, updated_at = :updated_at WHERE table_id = :table_id",
        updates,
    )
    if not rowcount:
        return False

    row = database.fetch_one("SELECT tenant_id FROM table_metadata WHERE table_id = :id", {"id": table_id})
    if row:
        audit.log_event(
            row["tenant_id"], "table_metadata_updated", updated_by or "unknown",
            table_id=table_id,
            details=str(sorted(k for k in updates if k not in ("table_id", "updated_at"))),
        )
    return True


def update_connection_fields(connection_id: str, updated_by: Optional[str] = None, **fields: Any) -> bool:
    """
    Human override for connection_metadata's own human-editable columns.
    the connection tier of low_cardinality_threshold.
    active_flag added -- this is the actual toggle
    whole finding was about (a human explicitly turning a
    connection off), previously reachable only via direct SQL/CLI, never
    the UI (connections.html displayed the status but had no button to
    change it). Allow-listed, not a generic passthrough, so this is easy
    to extend later without loosening what it accepts today.
    """
    allowed = {"low_cardinality_threshold", "active_flag"}
    updates = {k: v for k, v in fields.items() if k in allowed}
    if not updates:
        return False
    if "low_cardinality_threshold" in updates:
        updates["low_cardinality_threshold"] = _validate_cardinality_threshold(updates["low_cardinality_threshold"])

    set_clause = ", ".join(f"{k} = :{k}" for k in updates)
    updates["connection_id"] = connection_id
    rowcount = database.execute(
        f"UPDATE connection_metadata SET {set_clause} WHERE connection_id = :connection_id",
        updates,
    )
    if not rowcount:
        return False

    row = database.fetch_one("SELECT tenant_id FROM connection_metadata WHERE connection_id = :id", {"id": connection_id})
    if row:
        audit.log_event(
            row["tenant_id"], "connection_metadata_updated", updated_by or "unknown",
            details=str(sorted(k for k in updates if k != "connection_id")),
        )
    return True


def update_column_cardinality_threshold(
    table_id: str, column_name: str, value: Optional[int], updated_by: Optional[str] = None,
) -> bool:
    """
    the column tier of low_cardinality_threshold, on
    semantic_column_metadata (reusing that row rather than a new table --
    the column already carries every other per-column governance
    setting). Deliberately NOT routed through semantic.update_semantic_
    column() -- this is a config knob, not an auto-suggested/reviewed
    field, so it must not set is_reviewed the way editing business_name/
    semantic_type/etc. does. `value=None` clears the override (defers to
    the table tier).
    """
    value = _validate_cardinality_threshold(value)
    rowcount = database.execute(
        "UPDATE semantic_column_metadata SET low_cardinality_threshold = :value, updated_at = :now "
        "WHERE table_id = :table_id AND column_name = :column_name",
        {"value": value, "now": datetime.now(timezone.utc), "table_id": table_id, "column_name": column_name},
    )
    if not rowcount:
        return False

    row = database.fetch_one(
        "SELECT tenant_id FROM semantic_column_metadata WHERE table_id = :id AND column_name = :c",
        {"id": table_id, "c": column_name},
    )
    if row:
        audit.log_event(
            row["tenant_id"], "column_cardinality_threshold_updated", updated_by or "unknown",
            table_id=table_id, column_name=column_name, details=f"low_cardinality_threshold={value}",
        )
    return True


# ---------------------------------------------------------------------------
# column_metadata
# ---------------------------------------------------------------------------
def build_column_metadata(table_row: Dict[str, Any], columns: Sequence[ColumnInfo]) -> List[Dict[str, Any]]:
    """
    Turn discovered `ColumnInfo` objects into `column_metadata` rows for a
    given table, defaulting `target_column_name` to the source column name
    and mapping the source type to a target type.
    """
    rows = []
    for col in columns:
        rows.append(
            {
                "table_id": table_row["table_id"],
                "column_name": col.column_name,
                "ordinal_position": col.ordinal_position,
                "data_type": col.data_type,
                "target_type": map_data_type(col.data_type),
                "target_column_name": col.column_name,
                "nullable": col.nullable,
                "is_primary_key": col.is_primary_key,
                "default_value": col.default_value,
                "source_comment": col.source_comment,
            }
        )
    return rows


def save_column_metadata(rows: Sequence[Dict[str, Any]]) -> int:
    """
    Upsert `column_metadata` rows, keyed on (table_id, column_name).

    Requires a unique constraint on (table_id, column_name) in the schema;
    see the DDL note at the bottom of this module.
    """
    if not rows:
        return 0
    return database.execute_many(
        """
        INSERT INTO column_metadata (
            table_id, column_name, ordinal_position, data_type, target_type,
            target_column_name, nullable, is_primary_key, default_value, source_comment
        ) VALUES (
            :table_id, :column_name, :ordinal_position, :data_type, :target_type,
            :target_column_name, :nullable, :is_primary_key, :default_value, :source_comment
        )
        ON CONFLICT (table_id, column_name) DO UPDATE SET
            ordinal_position   = EXCLUDED.ordinal_position,
            data_type          = EXCLUDED.data_type,
            target_type        = EXCLUDED.target_type,
            target_column_name = EXCLUDED.target_column_name,
            nullable           = EXCLUDED.nullable,
            is_primary_key     = EXCLUDED.is_primary_key,
            default_value      = EXCLUDED.default_value,
            source_comment     = EXCLUDED.source_comment
        """,
        rows,
    )


def delete_column_metadata(table_id: str, column_names: Sequence[str]) -> int:
    """Remove specific columns from active `column_metadata` (used when a
    removed-column drift is permitted by `allow_drop_cols`)."""
    if not column_names:
        return 0
    return database.execute(
        """
        DELETE FROM column_metadata
        WHERE table_id = :table_id
          AND column_name = ANY(:column_names)
        """,
        {"table_id": table_id, "column_names": list(column_names)},
    )


def get_existing_columns(connection_id: str, table_id: Optional[str] = None) -> List[Dict[str, Any]]:
    """
    Retrieve the current active `column_metadata` for a connection (optionally
    scoped to a single `table_id`), joined with `table_metadata` to filter by
    `connection_id` -- mirrors the notebook's join.
    """
    query = """
        SELECT
            c.table_id,
            c.column_name,
            c.ordinal_position,
            c.data_type,
            c.target_type,
            c.target_column_name,
            c.nullable,
            c.is_primary_key
        FROM column_metadata c
        JOIN table_metadata t ON c.table_id = t.table_id
        WHERE t.connection_id = :connection_id
    """
    params: Dict[str, Any] = {"connection_id": connection_id}
    if table_id:
        query += " AND c.table_id = :table_id"
        params["table_id"] = table_id
    return database.fetch_all(query, params)


# ---------------------------------------------------------------------------
# column_metadata_snapshot
# ---------------------------------------------------------------------------
def save_column_snapshot(rows: Sequence[Dict[str, Any]], run_id: str) -> int:
    """
    Append a historical snapshot of column metadata for the current run.

    Every run writes a snapshot regardless of whether drift was detected --
    this is an append-only audit trail, never upserted.
    """
    if not rows:
        return 0
    captured_on = datetime.now(timezone.utc)
    snapshot_rows = [{**row, "run_id": run_id, "captured_on": captured_on} for row in rows]
    return database.execute_many(
        """
        INSERT INTO column_metadata_snapshot (
            table_id, column_name, ordinal_position, data_type, target_type,
            target_column_name, nullable, is_primary_key, default_value,
            source_comment, captured_on, run_id
        ) VALUES (
            :table_id, :column_name, :ordinal_position, :data_type, :target_type,
            :target_column_name, :nullable, :is_primary_key, :default_value,
            :source_comment, :captured_on, :run_id
        )
        """,
        snapshot_rows,
    )


# ---------------------------------------------------------------------------
# Schema comparison
# ---------------------------------------------------------------------------
def compare_schema(
    existing_columns: Sequence[Dict[str, Any]],
    current_columns: Sequence[Dict[str, Any]],
) -> Dict[str, List[Dict[str, Any]]]:
    """
    Compare BYOD's active schema (`existing_columns`) against the freshly
    discovered source schema (`current_columns`) and classify drift into the
    three categories the notebook implements:

    - **new**: column present in `current_columns` but not `existing_columns`
    - **removed**: column present in `existing_columns` but not `current_columns`
    - **type_changed**: column present in both, but `data_type` differs

    Both inputs may span multiple tables; comparison is always scoped to
    matching `table_id`.

    Returns
    -------
    dict with keys "new", "removed", "type_changed", each a list of dicts
    carrying at least `table_id`, `column_name`, and (for type_changed)
    `old_data_type` / `new_data_type`.
    """
    existing_index = {(row["table_id"], row["column_name"]): row for row in existing_columns}
    current_index = {(row["table_id"], row["column_name"]): row for row in current_columns}

    new_cols = [
        current_index[key]
        for key in current_index.keys() - existing_index.keys()
    ]
    removed_cols = [
        existing_index[key]
        for key in existing_index.keys() - current_index.keys()
    ]
    type_changed = []
    for key in existing_index.keys() & current_index.keys():
        old_row = existing_index[key]
        new_row = current_index[key]
        if (old_row.get("data_type") or "").strip().lower() != (new_row.get("data_type") or "").strip().lower():
            table_id, column_name = key
            type_changed.append(
                {
                    "table_id": table_id,
                    "column_name": column_name,
                    "old_data_type": old_row.get("data_type"),
                    "new_data_type": new_row.get("data_type"),
                }
            )

    return {"new": new_cols, "removed": removed_cols, "type_changed": type_changed}


# ---------------------------------------------------------------------------
# schema_audit_log
# ---------------------------------------------------------------------------
def _build_audit_rows(
    drift: Dict[str, List[Dict[str, Any]]],
    run_id: str,
    tenant_id: Optional[str],
    policy: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    """Translate a `compare_schema` result into `schema_audit_log` rows,
    recording the action BYOD actually took given the table's policy flags."""
    policy = policy or {}
    detected_on = datetime.now(timezone.utc)
    rows: List[Dict[str, Any]] = []

    for col in drift.get("new", []):
        rows.append(
            {
                "run_id": run_id,
                "tenant_id": tenant_id,
                "table_id": col["table_id"],
                "column_name": col["column_name"],
                "drift_type": "new_column",
                "details": f"New column detected: {col['column_name']} ({col.get('data_type')})",
                "detected_on": detected_on,
                "action_taken": "auto_added",
            }
        )

    for col in drift.get("removed", []):
        allowed = bool(policy.get("allow_drop_cols"))
        rows.append(
            {
                "run_id": run_id,
                "tenant_id": tenant_id,
                "table_id": col["table_id"],
                "column_name": col["column_name"],
                "drift_type": "removed_column",
                "details": f"Column no longer present at source: {col['column_name']}",
                "detected_on": detected_on,
                "action_taken": "removed" if allowed else "kept_metadata",
            }
        )

    for col in drift.get("type_changed", []):
        allowed = bool(policy.get("allow_type_change"))
        rows.append(
            {
                "run_id": run_id,
                "tenant_id": tenant_id,
                "table_id": col["table_id"],
                "column_name": col["column_name"],
                "drift_type": "type_changed",
                "details": f"Type changed from {col['old_data_type']} to {col['new_data_type']}",
                "detected_on": detected_on,
                "action_taken": "applied" if allowed else "audited",
            }
        )

    return rows


def save_schema_audit(
    drift: Dict[str, List[Dict[str, Any]]],
    run_id: str,
    tenant_id: Optional[str] = None,
    policy: Optional[Dict[str, Any]] = None,
) -> int:
    """
    Persist audit rows for every drift detected by `compare_schema`.

    IMPORTANT: `action_taken` must always describe what `apply_schema_changes`
    will actually do, or the audit trail lies. If `policy` is not supplied,
    it is looked up per-table from the live `table_metadata.allow_drop_cols`
    / `allow_type_change` flags (via `get_table_policy`) so the two functions
    can never disagree. Pass an explicit `policy` only when you intend to
    override the stored policy for this run (rare) -- doing so is the
    caller's responsibility to keep in sync with whatever it then calls
    `apply_schema_changes` with.
    """
    if policy is not None:
        rows = _build_audit_rows(drift, run_id, tenant_id, policy)
    else:
        # Group by table_id so each table's drift is audited against its
        # own stored policy (drift can span multiple tables in one run).
        table_ids = {
            col["table_id"]
            for bucket in drift.values()
            for col in bucket
        }
        rows = []
        for table_id in table_ids:
            table_policy = get_table_policy(table_id)
            per_table_drift = {
                key: [col for col in bucket if col["table_id"] == table_id]
                for key, bucket in drift.items()
            }
            rows.extend(_build_audit_rows(per_table_drift, run_id, tenant_id, table_policy))

    if not rows:
        return 0
    return database.execute_many(
        """
        INSERT INTO schema_audit_log (
            run_id, tenant_id, table_id, column_name, drift_type,
            details, detected_on, action_taken
        ) VALUES (
            :run_id, :tenant_id, :table_id, :column_name, :drift_type,
            :details, :detected_on, :action_taken
        )
        """,
        rows,
    )


# ---------------------------------------------------------------------------
# Applying drift according to table-level policy
# ---------------------------------------------------------------------------
def get_table_policy(table_id: str) -> Dict[str, Any]:
    """Read the schema-evolution policy flags for a table."""
    row = database.fetch_one(
        """
        SELECT allow_drop_cols, allow_rename_cols, allow_type_change
        FROM table_metadata
        WHERE table_id = :table_id
        """,
        {"table_id": table_id},
    )
    return row or {"allow_drop_cols": False, "allow_rename_cols": False, "allow_type_change": False}


def apply_schema_changes(
    table_row: Dict[str, Any],
    column_rows: Sequence[Dict[str, Any]],
    drift: Dict[str, List[Dict[str, Any]]],
) -> Dict[str, int]:
    """
    Apply detected drift to active `column_metadata`, honoring the table's
    `allow_drop_cols` / `allow_type_change` policy flags.

    - New columns: always upserted into `column_metadata`.
    - Removed columns: deleted only if `allow_drop_cols` is true; otherwise
      left untouched (metadata is kept even though the source no longer has
      the column).
    - Type-changed columns: the freshly discovered row (with the new type)
      is upserted only if `allow_type_change` is true; otherwise the existing
      row is left as-is and the drift is audit-only.

    Returns a summary dict of counts for logging/telemetry.
    """
    table_id = table_row["table_id"]
    policy = {
        "allow_drop_cols": table_row.get("allow_drop_cols", False),
        "allow_type_change": table_row.get("allow_type_change", False),
    }

    by_key = {(row["table_id"], row["column_name"]): row for row in column_rows}

    new_names = {c["column_name"] for c in drift.get("new", []) if c["table_id"] == table_id}
    to_upsert = [by_key[(table_id, name)] for name in new_names if (table_id, name) in by_key]

    if policy["allow_type_change"]:
        for c in drift.get("type_changed", []):
            if c["table_id"] == table_id and (table_id, c["column_name"]) in by_key:
                to_upsert.append(by_key[(table_id, c["column_name"])])

    upserted = save_column_metadata(to_upsert)

    removed_names = [
        c["column_name"] for c in drift.get("removed", []) if c["table_id"] == table_id
    ]
    deleted = 0
    if policy["allow_drop_cols"] and removed_names:
        deleted = delete_column_metadata(table_id, removed_names)

    logger.info(
        "apply_schema_changes table_id=%s upserted=%d deleted=%d (drop_cols=%s type_change=%s)",
        table_id,
        upserted,
        deleted,
        policy["allow_drop_cols"],
        policy["allow_type_change"],
    )
    return {"upserted": upserted, "deleted": deleted}


def new_run_id() -> str:
    """Generate a traceable run identifier, matching `run_id or uuid4()`."""
    return str(uuid.uuid4())


# ---------------------------------------------------------------------------
# data_layer (Phase 3 -- see)
# the open edition has no data_layer table -- listings join it only where layers exist
_LAYER_NAME, _LAYER_JOIN = "CAST(NULL AS TEXT) AS layer_name", ""
pass  # (full-version code removed in the open edition)
# ---------------------------------------------------------------------------
# Tenant-configurable logical layer (Bronze/Silver/Gold, or whatever a given
# tenant calls their layers -- layer_name/layer_type are free text, no fixed
# enum, per the phase's own "tenant configuration, not an assumed
# architecture" objective). CRUD lives here rather than a dedicated module:
# no evaluation engine, just configuration + a foreign key + display, same
# scale as the connection/tenant listing functions already in this file.
def get_data_layer(layer_id: str) -> Optional[Dict[str, Any]]:
    """Load a data_layer row by id, regardless of tenant. Internal use (e.g.
    get_effective_storage_format's cascade lookup) -- callers that received
    layer_id from a request must verify tenant ownership themselves first,
    same as every other tenant-scoped object in this module."""
    if not editions.enabled("transformations"):   # full-version (transformations)
        return None
    pass  # (full-version code removed in the open edition)


def data_layer_belongs_to_tenant(layer_id: str, tenant_id: str) -> bool:
    if not editions.enabled("transformations"):   # full-version (transformations)
        return False
    pass  # (full-version code removed in the open edition)


def list_data_layers(tenant_id: str, include_inactive: bool = False) -> List[Dict[str, Any]]:
    """Tenant's layers ordered for display -- `sequence` first (NULLs last), then name."""
    if not editions.enabled("transformations"):   # full-version (transformations)
        return []
    pass  # (full-version code removed in the open edition)


def create_data_layer(
    tenant_id: str, layer_name: str, description: Optional[str] = None,
    sequence: Optional[int] = None, layer_type: Optional[str] = None,
    default_storage_format: Optional[str] = None, target_connection_id: Optional[str] = None,
    default_retention_days: Optional[int] = None,
) -> str:
    """Create a tenant's data_layer row. Returns the new layer_id.

    Uses execute(), not fetch_one() with INSERT...RETURNING -- fetch_one()
    doesn't commit (data_quality.py bug), so the ID
    is generated here in Python instead, matching every other create_*
    function in this codebase (business_rules.create_business_rule(),
    governance's mapping_id, ...).

    target_connection_id is NOT validated against
    connection_role='TARGET' here, at the DB level, or anywhere in
    application code -- confirmed explicitly as a deliberate departure
    from this project's usual defense-in-depth pattern. Control is via UI
    only.

    default_retention_days is the LAYER tier of the
    retention cascade -- see metadata.get_effective_retention_days().
    """
    if not editions.enabled("transformations"):   # full-version (transformations)
        raise ValueError("Data layers are part of the full version.")
    pass  # (full-version code removed in the open edition)


def update_data_layer(layer_id: str, tenant_id: str, **fields: Any) -> None:
    """Update a data_layer row -- caller (app.py) must verify `layer_id`
    belongs to `tenant_id` via data_layer_belongs_to_tenant() BEFORE calling
    this, same tenant-boundary pattern as every other table-scoped route
    (see CLAUDE.md rule #1). The tenant_id filter in the WHERE clause below
    is a second, defense-in-depth check, not the only safeguard."""
    if not editions.enabled("transformations"):   # full-version (transformations)
        raise ValueError("Data layers are part of the full version.")
    pass  # (full-version code removed in the open edition)


def assign_table_layer(table_id: str, tenant_id: str, layer_id: Optional[str]) -> bool:
    """
    Assign (or clear, if layer_id is None) a table's layer. Returns False
    without writing anything if the table or the layer doesn't belong to
    `tenant_id` -- enforced HERE, not just left to the caller, since this
    is exactly the kind of cross-object write CLAUDE.md rule #1 warns
    about (a table_id from one tenant paired with a layer_id from another
    would otherwise silently link across the tenant boundary).
    """
    if not table_belongs_to_tenant(table_id, tenant_id):
        return False
    if layer_id is not None and not data_layer_belongs_to_tenant(layer_id, tenant_id):
        return False
    database.execute(
        "UPDATE table_metadata SET layer_id = :layer_id WHERE table_id = :table_id AND tenant_id = :tenant_id",
        {"layer_id": layer_id, "table_id": table_id, "tenant_id": tenant_id},
    )
    return True


def get_or_create_local_landing_connection(tenant_id: str) -> str:
    """
    Phase 3.5 /: a TRANSFORMED table has no
    source connection (nothing discovers it), but table_metadata.connection_id
    is NOT NULL with a real FK. Rather than loosen that constraint or
    require a real target connection to exist first, every tenant gets ONE
    synthetic connection_metadata row (type='local_landing', no host/port/
    credentials -- not a real, connectable target) that every transformed
    table's connection_id points at, unconditionally. Created lazily, the
    first time a tenant creates a transformation.

    THIS ROW IS NEVER CONSULTED BY get_effective_target_connection_id() /
    get_effective_storage_format() -- those keep resolving a transformed
    table's actual execution target exactly as they resolve any other
    table's, via target_connection_id/tenant_metadata.default_target_connection_id.
    This row's own target_connection_id/storage_format columns are left
    NULL/unset, so it cannot accidentally participate in that cascade. It
    exists purely so table_metadata.connection_id has something valid to
    point at for bookkeeping/identity/uniqueness purposes -- see
    for the full reasoning.
    """
    existing = database.fetch_one(
        "SELECT connection_id FROM connection_metadata WHERE tenant_id = :tid AND type = 'local_landing'",
        {"tid": tenant_id},
    )
    if existing:
        return existing["connection_id"]

    connection_id = f"local_{tenant_id}"
    database.execute(
        """
        INSERT INTO connection_metadata (connection_id, tenant_id, connection_name, type, connection_role)
        VALUES (:connection_id, :tenant_id, 'Local Landing (transformation target anchor)', 'local_landing', 'TARGET')
        ON CONFLICT (connection_id) DO NOTHING
        """,
        {"connection_id": connection_id, "tenant_id": tenant_id},
    )
    return connection_id


def get_connection_role(connection_id: str) -> Optional[str]:
    row = database.fetch_one("SELECT connection_role FROM connection_metadata WHERE connection_id = :id", {"id": connection_id})
    return row["connection_role"] if row else None


def get_target_connection_for_tenant(tenant_id: str) -> Optional[Dict[str, Any]]:
    """DEPRECATED as -- multiple TARGET connections
    per tenant are now legitimate (one per layer, or shared), so "the"
    target connection is no longer a well-defined concept. Kept only in
    case anything still imports it; returns AN ARBITRARY one of
    potentially several TARGET connections if more than one exists. New
    code should use list_target_connections_for_tenant() below instead."""
    return database.fetch_one(
        "SELECT * FROM connection_metadata WHERE tenant_id = :tid AND connection_role = 'TARGET' AND active_flag = TRUE",
        {"tid": tenant_id},
    )


def list_target_connections_for_tenant(tenant_id: str) -> List[Dict[str, Any]]:
    """ALL of a tenant's TARGET connections, since
    multiple are now legitimate (different data_layer rows may each have
    their own target_connection_id). Excludes the synthetic local-landing
    anchor (type='local_landing') -- that one is a bookkeeping row, not a
    real destination someone would pick from a UI list."""
    return database.fetch_all(
        "SELECT * FROM connection_metadata WHERE tenant_id = :tid AND connection_role = 'TARGET' "
        "AND active_flag = TRUE AND type <> 'local_landing' ORDER BY connection_name",
        {"tid": tenant_id},
    )


# ---------------------------------------------------------------------------
# Layer connection derivation
# ---------------------------------------------------------------------------
_LAYER_CONNECTION_IDENTITY_FIELDS = ("host", "port", "database", "username", "type")


def find_layer_connection_by_schema(tenant_id: str, base_connection_id: str, schema: str) -> Optional[Dict[str, Any]]:
    """
    does a connection already exist in this tenant with
    the SAME identity as base_connection_id (host/port/database/username/
    type -- deliberately NOT password/secret_reference, so this still
    matches correctly mid-credential-rotation, comparing WHO/WHERE, not
    the current credential value) but a DIFFERENT schema? If so, that's
    the row to reuse -- not a new one to create.

    Matches broadly across the whole tenant, not just rows that happen to
    trace back to this specific base_connection_id -- "same physical
    login + same schema" is a real duplicate no matter which earlier UI
    action first created it; no clone-lineage column was judged
    necessary to track that.
    """
    base = get_connection(base_connection_id)
    if base is None or base["tenant_id"] != tenant_id:
        return None
    params = {"tid": tenant_id, "schema": schema}
    where_parts = ["tenant_id = :tid", "active_flag = TRUE", "schema = :schema"]
    for field in _LAYER_CONNECTION_IDENTITY_FIELDS:
        # IS NOT DISTINCT FROM (not plain =) so a NULL identity field
        # (e.g. port genuinely unset for some connection type) matches
        # NULL correctly, rather than "column = NULL" silently never
        # matching anything, per normal SQL NULL semantics.
        where_parts.append(f"{field} IS NOT DISTINCT FROM :{field}")
        params[field] = base.get(field)
    return database.fetch_one(
        f"SELECT * FROM connection_metadata WHERE {' AND '.join(where_parts)}", params
    )


def clone_connection_with_schema(tenant_id: str, base_connection_id: str, schema: str, new_connection_id: str) -> str:
    """
    clones EVERY field from base_connection_id verbatim
    (including its current connection_name -- deliberately NOT auto-
    renamed; the person typing new_connection_id already gives this row a
    distinguishing identity, per direct instruction that only schema is
    editable, everything else is a straight copy) except `schema` (set to
    the requested value) and `connection_id` (the caller-supplied new
    one, NOT auto-generated -- per direct instruction, the person types
    this themselves).

    Raises ValueError if new_connection_id is already in use, or if
    base_connection_id doesn't belong to this tenant. Does NOT call
    find_layer_connection_by_schema() itself -- that's the caller's job
    (e.g. the UI route), kept separate so this function does exactly one
    thing (clone) and never silently reuses an existing row instead of
    creating the one it was explicitly asked to create.
    """
    base = get_connection(base_connection_id)
    if base is None or base["tenant_id"] != tenant_id:
        raise ValueError(f"Connection '{base_connection_id}' not found for this tenant.")
    if get_connection(new_connection_id) is not None:
        raise ValueError(f"connection_id '{new_connection_id}' already exists.")

    new_row = dict(base)
    new_row["connection_id"] = new_connection_id
    new_row["schema"] = schema
    new_row.pop("created_at", None)
    new_row.pop("updated_at", None)
    columns = list(new_row.keys())
    database.execute(
        f"INSERT INTO connection_metadata ({', '.join(columns)}) VALUES ({', '.join(f':{c}' for c in columns)})",
        new_row,
    )
    return new_connection_id


def resolve_table_read_target(table_row: Dict[str, Any]) -> Dict[str, Any]:
    """
    Resolves WHERE and HOW to read a table's real data, WITHOUT actually
    reading it -- the resolution half of fetch_table_dataframe(), split
    out so profiling.py can push aggregate computation down to SQL/DuckDB
    directly (never materializing full data in Python) while still
    sharing the exact same location-resolution logic fetch_table_dataframe()
    uses for callers that genuinely need a full DataFrame (data_quality.py's
    DataFrame fallback, transformation.py's local/Iceberg reads).

    Added after a real, serious gap found via production-scale stress
    testing: profiling.profile_table_id() was reading an ENTIRE table into
    memory via fetch_table_dataframe() just to compute aggregates
    (null/distinct counts, mean, median, etc.) -- exactly the same class
    of unbounded-memory bug fixed for ingestion, never fixed here,
    and now auto-triggered by every SOURCE-connection run via
    asset_building.py's profiling symmetry. Measured directly: 824MB
    peak RSS profiling a single 3-million-row table alone -- for a
    real 27-million-row table (the exact scale seen in actual production
    use), this would very likely OOM again, just at a different step.

    Returns one of:
      {"kind": "sql", "engine": <Engine>, "physical_name": str}
      {"kind": "duckdb_file", "path": str, "format": "parquet"|"csv"}
      {"kind": "iceberg", "table_row": dict}
    """
    connection_row = get_connection(table_row["connection_id"]) or {}

    if table_row.get("asset_type") == "TRANSFORMED":
        # see fetch_table_dataframe()'s own comment
        # identical reasoning, not repeated in full here.
        effective_connection_id = None if connection_row.get("type") == "local_landing" else table_row["connection_id"]
    else:
        effective_connection_id = get_effective_target_connection_id(table_row, connection_row)

    if effective_connection_id:
        real_conn = get_connection(effective_connection_id)
        if not real_conn:
            raise ValueError(f"Resolved connection '{effective_connection_id}' not found.")
        src = build_source_connection(real_conn)
        engine = open_engine(src)
        physical_name = table_row.get("target_table_name") or table_row["table_name"]
        return {"kind": "sql", "engine": engine, "physical_name": physical_name, "dialect": src.dialect}

    import config
    fmt = (get_effective_storage_format(table_row, connection_row) or "").lower()
    if fmt == "iceberg":
        return {"kind": "iceberg", "table_row": table_row}

    file_format = fmt or config.load_config().LOCAL_TARGET_FILE_FORMAT
    target_path = table_row.get("target_path") or (table_row.get("target_table_name") or table_row["table_name"])
    ext = f".{file_format}"
    path = target_path if target_path.endswith(ext) else f"{target_path}{ext}"
    resolved = config.resolve_local_path(path)
    return {"kind": "duckdb_file", "path": resolved, "format": file_format}


def fetch_table_dataframe(table_row: Dict[str, Any]) -> "pd.DataFrame":
    """
    THE SINGLE PLACE any module reads a table's ENTIRE data as a
    DataFrame, regardless of whether it's a SOURCE table or a TRANSFORMED
    one. For aggregate-only needs (profiling), see
    resolve_table_read_target() + profiling.py's SQL/DuckDB pushdown
    instead -- this function always materializes the full table in
    memory, which is exactly what profiling.py stopped doing after the
    gap described in resolve_table_read_target()'s docstring.

    data_quality.py's DataFrame-based fallback and transformation.py's
    local/Iceberg reads still use this -- both need actual row data, not
    just aggregates.
    """
    import pandas as pd
    import iceberg_target

    target = resolve_table_read_target(table_row)

    if target["kind"] == "sql":
        from sqlalchemy import text
        engine = target["engine"]
        try:
            return pd.read_sql(text(f"SELECT * FROM {target['physical_name']}"), engine)
        finally:
            engine.dispose()

    if target["kind"] == "iceberg":
        return iceberg_target.read_iceberg_table(table_row)

    # kind == "duckdb_file" -- local Parquet/CSV
    return pd.read_csv(target["path"]) if target["format"] == "csv" else pd.read_parquet(target["path"])


def get_first_active_layer_id(tenant_id: str) -> Optional[str]:
    """
    Phase 3.5 /: "the first active data
    layer" for default source-table assignment, defined literally as the
    active layer with sequence = 1 -- not just the lowest sequence value.
    Returns None if the tenant has no such layer (fully optional, matches
    data_layer's own "not a permanent restriction" design). The
    ux_data_layer_tenant_sequence_active unique index (schema.sql section
    10) guarantees at most one row can ever match.
    """
    if not editions.enabled("transformations"):   # full-version (transformations)
        return None
    pass  # (full-version code removed in the open edition)


# ---------------------------------------------------------------------------
# Tenant-scoped listing
# ---------------------------------------------------------------------------
# Centralized here deliberately: every list-view query a UI needs goes
# through one of these, rather than each caller (e.g. app.py) writing its
# own raw SQL and having to remember to add "WHERE tenant_id = ..." every
# single time. A forgotten filter in one ad hoc query is exactly how
# cross-tenant data leaks happen in practice.
def list_tenants() -> List[Dict[str, Any]]:
    return database.fetch_all("SELECT * FROM tenant_metadata WHERE active_flag = TRUE ORDER BY tenant_name")


LLM_MODES = ("DISABLED", "METADATA_ONLY", "METADATA_AND_SAMPLES")  # = governance._LLM_MODES (a test keeps them equal)


def _validate_consent(value: Any) -> bool:
    """a real bool, or the words a form sends ('true' / 'false'); anything else is refused."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.strip().lower() in ("true", "false"):
        return value.strip().lower() == "true"
    raise ValueError(f"sample_data_consent must be true or false, got {value!r}")


def update_tenant(tenant_id: str, **fields: Any) -> None:
    """
    Update a tenant's own settings -- the cascade defaults
    (`default_target_connection_id`, `default_storage_format`,
    `default_transformation_connection_id`, `default_retention_days`,
    and, `default_low_cardinality_threshold`) and,
    the AI settings `llm_mode` and
    `sample_data_consent`.
    Allow-listed the same way update_data_layer() is, not a generic
    column-name-from-request passthrough. A field it does not know is
    REFUSED -- it used to be dropped without a word, so a caller
    believed a setting was made that never was. All or nothing.
    """
    allowed = {
        "default_target_connection_id", "default_storage_format",
        "default_transformation_connection_id", "default_retention_days",
        "default_low_cardinality_threshold", "llm_mode", "sample_data_consent",
    }
    unknown = sorted(k for k in fields if k not in allowed)
    if unknown:
        raise ValueError(f"update_tenant: unknown setting(s) {', '.join(unknown)}")
    updates = dict(fields)
    if not updates:
        return
    if "default_low_cardinality_threshold" in updates:
        updates["default_low_cardinality_threshold"] = _validate_cardinality_threshold(
            updates["default_low_cardinality_threshold"]
        )
    if "llm_mode" in updates and updates["llm_mode"] not in LLM_MODES:
        raise ValueError(f"llm_mode must be one of {', '.join(LLM_MODES)}, got {updates['llm_mode']!r}")
    if "sample_data_consent" in updates:
        updates["sample_data_consent"] = _validate_consent(updates["sample_data_consent"])
    set_clause = ", ".join(f"{k} = :{k}" for k in updates)
    updates["tenant_id"] = tenant_id
    database.execute(f"UPDATE tenant_metadata SET {set_clause} WHERE tenant_id = :tenant_id", updates)


def list_connections(tenant_id: str) -> List[Dict[str, Any]]:
    return database.fetch_all(
        """
        SELECT c.*, COUNT(t.table_id) AS table_count
        FROM connection_metadata c
        LEFT JOIN table_metadata t ON t.connection_id = c.connection_id AND t.active_flag = TRUE
        WHERE c.tenant_id = :tid
        GROUP BY c.connection_id
        ORDER BY c.connection_name
        """,
        {"tid": tenant_id},
    )


def list_tables(tenant_id: str) -> List[Dict[str, Any]]:
    # follow-up: catalog list now includes business_name
    # (semantic_table_metadata) and table-level glossary terms
    # (glossary_term_mapping WHERE column_name IS NULL, per governance.py's
    # get_terms_for_table()) so the Catalog page can show/edit them inline
    # without a separate per-row query per table (a correlated subquery,
    # not a JOIN, so it can't inflate the column_count GROUP BY).
    return database.fetch_all(
        """
        SELECT t.table_id, t.table_name, t.connection_id, t.classification,  -- #498: the enforced class
               t.layer_id, """ + _LAYER_NAME + """,
               COUNT(DISTINCT c.column_name) AS column_count,
               st.business_name, st.business_description, st.tags,
               st.ai_business_description, st.ai_tags, st.ai_description_source,
               (SELECT STRING_AGG(g.term, ', ' ORDER BY g.term)
                FROM glossary_term_mapping m
                JOIN business_glossary g ON g.glossary_id = m.glossary_id
                WHERE m.table_id = t.table_id AND m.column_name IS NULL AND g.active_flag = TRUE
                  AND m.status = 'confirmed'  -- DECISIONS.md #197
               ) AS glossary_terms
        FROM table_metadata t
        LEFT JOIN column_metadata c ON c.table_id = t.table_id
        """ + _LAYER_JOIN + """
        LEFT JOIN semantic_table_metadata st ON st.table_id = t.table_id
        WHERE t.tenant_id = :tid AND t.active_flag = TRUE
        GROUP BY t.table_id, layer_name, st.business_name, st.business_description,
                 st.tags, st.ai_business_description, st.ai_tags, st.ai_description_source
        ORDER BY t.table_name
        """,
        {"tid": tenant_id},
    )


def list_schema_changes(tenant_id: str, limit: int = 100) -> List[Dict[str, Any]]:
    return database.fetch_all(
        "SELECT * FROM schema_audit_log WHERE tenant_id = :tid ORDER BY detected_on DESC LIMIT :limit",
        {"tid": tenant_id, "limit": limit},
    )


# run_metadata/etl_run_logs listing lives here (not ingestion.py) so the UI
# can read run history without importing ingestion.py's heavy dependencies
# (pandas, pyarrow) that are irrelevant for display.
def list_runs(tenant_id: str, limit: int = 25) -> List[Dict[str, Any]]:
    # (C2): landing runs are open
    return database.fetch_all(
        "SELECT * FROM run_metadata WHERE tenant_id = :tid ORDER BY dateandtime DESC LIMIT :limit",
        {"tid": tenant_id, "limit": limit},
    )


def list_etl_logs(tenant_id: str, limit: int = 50) -> List[Dict[str, Any]]:
    # (C2): landing runs are open
    return database.fetch_all(
        "SELECT * FROM etl_run_logs WHERE tenant_id = :tid ORDER BY dateandtime DESC LIMIT :limit",
        {"tid": tenant_id, "limit": limit},
    )


def get_run(run_id: str, tenant_id: str) -> Optional[Dict[str, Any]]:
    """Tenant-scoped single-run lookup, same pattern as every other
    tenant-boundary check in this codebase. Lives here rather than
    ingestion.py for the same reason list_runs()/list_etl_logs() do above
    -- the UI shouldn't need ingestion.py's heavier dependencies just to
    show run history."""
    # (C2): landing runs are open
    return database.fetch_one(
        "SELECT * FROM run_metadata WHERE run_id = :run_id AND tenant_id = :tid",
        {"run_id": run_id, "tid": tenant_id},
    )


def list_etl_logs_for_run(run_id: str, tenant_id: str) -> List[Dict[str, Any]]:
    """THIS run's own table-level results -- what a run detail page
    actually needs, as opposed to list_etl_logs()'s tenant-wide flat dump
    above (which has no way to tell which run any given row belongs to
    once displayed -- the confusing UI this was built to replace: a global
    run list shown next to an unrelated global log list, nothing
    connecting the two)."""
    # (C2): landing runs are open
    return database.fetch_all(
        "SELECT * FROM etl_run_logs WHERE run_id = :run_id AND tenant_id = :tid ORDER BY dateandtime",
        {"run_id": run_id, "tid": tenant_id},
    )


def get_table_scoped_to_tenant(table_id: str, tenant_id: str) -> Optional[Dict[str, Any]]:
    """
    Fetch a table_metadata row ONLY if it actually belongs to `tenant_id`.
    Returns None both when the table doesn't exist AND when it exists but
    belongs to a different tenant -- deliberately the same response for
    both, so a caller (e.g. a UI route) can't distinguish "doesn't exist"
    from "exists but isn't yours," which would itself leak information
    about other tenants' data.
    """
    return database.fetch_one(
        "SELECT * FROM table_metadata WHERE table_id = :id AND tenant_id = :tid",
        {"id": table_id, "tid": tenant_id},
    )
