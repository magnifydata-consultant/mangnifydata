"""
explorer_target_resolver.py
=============================

Data Explorer Milestone 2 (see the uploaded implementation plan, section
11): resolves a `table_id` to a physical target the query engine can
actually read, WITHOUT ever exposing that physical path to user-facing SQL
(see explorer_duckdb_engine.py -- the file is read server-side into an
in-memory table; user SQL never sees a path or a file-reading function).

Deliberately isolated from ingestion.py: reads the same table_metadata/
connection_metadata rows ingestion.py itself writes, but never imports or
calls into ingestion.py -- Data Explorer consumes existing metadata, it
does not become entangled with the module that produces it (implementation
plan, section 27).

V1 SCOPE: CSV, Parquet, and Iceberg local-landing targets (Milestone 6 --
for why this reads via iceberg_target.
read_iceberg_table() rather than DuckDB's own iceberg extension). A
configured `target_connection_id` (a real database target) remains
explicitly OUT of scope -- rejected with a clear error, not silently
mishandled.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

import config
import database
import iceberg_target
import metadata

_SUPPORTED_FORMATS_V1 = {"csv", "parquet", "iceberg"}


class TargetResolutionError(ValueError):
    """Raised when a table_id can't be resolved to a Data-Explorer-usable target -- missing, inactive, wrong tenant, or unsupported format/location. Always a clear, user-facing message (see implementation plan section 24 on friendly errors)."""


@dataclass(frozen=True)
class ResolvedTarget:
    tenant_id: str
    table_id: str
    table_name: str
    target_format: str            # 'csv' | 'parquet' | 'iceberg'
    file_path: Optional[str]      # on-disk path INCLUDING extension, for csv/parquet only -- never exposed to the UI/user SQL. None for iceberg (see iceberg_target.read_iceberg_table(), which resolves its own storage location from tenant_id/table_id).


def _local_file_path(target_path: str, file_format: str) -> str:
    """
    Mirrors ingestion._write_target_local_file's exact extension logic,
    so Explorer reads the SAME file ingestion wrote -- then resolves it
    through config.resolve_local_path(), since target_path is stored as a
    relative path (see metadata.build_target_path()) and a bare relative
    path means something different in whichever container happens to be
    running this code (see config.LOCAL_DATA_BASE_PATH's docstring /
    this was a real bug, not a hypothetical one).
    """
    ext = f".{file_format}"
    joined = target_path if target_path.endswith(ext) else f"{target_path}{ext}"
    return config.resolve_local_path(joined)


def resolve_target(table_id: str, tenant_id: str) -> ResolvedTarget:
    """
    Raises TargetResolutionError on anything not cleanly resolvable.
    Tenant check is NOT optional here -- table_id alone is never trusted
    to belong to the caller's tenant (same defense-in-depth posture as
    security.get_policies_for_table's docstring elsewhere in this project).
    """
    table = database.fetch_one(
        "SELECT * FROM table_metadata WHERE table_id = :id AND tenant_id = :tid AND active_flag = TRUE",
        {"id": table_id, "tid": tenant_id},
    )
    if table is None:
        raise TargetResolutionError(f"'{table_id}' was not found, is inactive, or does not belong to this tenant.")

    connection = database.fetch_one(
        "SELECT * FROM connection_metadata WHERE connection_id = :id AND active_flag = TRUE",
        {"id": table["connection_id"]},
    )
    if connection is None:
        raise TargetResolutionError(f"The connection for '{table['table_name']}' was not found or is inactive.")

    effective_target_connection_id = metadata.get_effective_target_connection_id(table, connection)
    if effective_target_connection_id:
        raise TargetResolutionError(
            f"'{table['table_name']}' lands in a configured target database "
            f"(via table/connection/tenant setting) -- Data Explorer doesn't support database "
            f"targets yet. Query that database directly for now."
        )

    effective_storage_format = (metadata.get_effective_storage_format(table, connection) or "").strip().lower() or None
    file_format = effective_storage_format or config.load_config().LOCAL_TARGET_FILE_FORMAT
    if file_format not in _SUPPORTED_FORMATS_V1:
        raise TargetResolutionError(f"'{table['table_name']}' has an unsupported target format ('{file_format}').")

    if file_format == "iceberg":
        # Real existence check -- resolving successfully here must mean
        # "actually queryable right now," not just "configured to look
        # compatible." Without this, a table with storage_format='iceberg'
        # set but never actually ingested would resolve "successfully"
        # and only fail later, inside the query itself (NoSuchTableError
        # from iceberg_target.read_iceberg_table()) -- exactly the
        # trap list_explorable_tables() below exists to avoid.
        identifier = iceberg_target.table_identifier({"tenant_id": tenant_id, "table_id": table_id})
        if not iceberg_target.get_catalog().table_exists(identifier):
            raise TargetResolutionError(f"'{table['table_name']}' is configured for Iceberg but no data has been ingested yet. Run ingestion first.")
        return ResolvedTarget(
            tenant_id=tenant_id, table_id=table_id, table_name=table["table_name"],
            target_format="iceberg", file_path=None,
        )

    target_path = table.get("target_path")
    if not target_path:
        raise TargetResolutionError(f"'{table['table_name']}' has no target_path configured -- nothing has landed yet. Run ingestion first.")

    file_path = _local_file_path(target_path, file_format)
    if not os.path.exists(file_path):
        raise TargetResolutionError(f"'{table['table_name']}' is configured but no data file exists yet at its target path. Run ingestion first.")

    return ResolvedTarget(
        tenant_id=tenant_id, table_id=table_id, table_name=table["table_name"],
        target_format=file_format, file_path=file_path,
    )


def list_explorable_tables(tenant_id: str) -> List[Dict[str, Any]]:
    """
    Every table for this tenant Data Explorer can ACTUALLY query right
    now -- resolved through the full table -> connection -> tenant
    cascade (metadata.get_effective_target_connection_id/
    get_effective_storage_format), with real existence checks (a local
    file on disk, or a real row in the Iceberg catalog), not just
    "storage_format looks compatible."

    Deliberately reuses resolve_target() itself, table by table, rather
    than re-implementing a lighter-weight version of the same logic --
    this guarantees the list can never promise a table is queryable when
    clicking it would actually fail; there's only one place ("would
    resolve_target() succeed?") that can ever disagree with itself.

    N+1 query pattern (one resolve_target() call per table, each doing a
    handful of lookups) -- acceptable at this project's current scale;
    would need batching/caching if a tenant ever has hundreds of tables.
    """
    all_tables = database.fetch_all(
        "SELECT table_id, table_name FROM table_metadata WHERE tenant_id = :tid AND active_flag = TRUE ORDER BY table_name",
        {"tid": tenant_id},
    )
    explorable = []
    for t in all_tables:
        try:
            target = resolve_target(t["table_id"], tenant_id)
        except TargetResolutionError:
            continue
        explorable.append({"table_id": target.table_id, "table_name": target.table_name, "target_format": target.target_format})
    return explorable
