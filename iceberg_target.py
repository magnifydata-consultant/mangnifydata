"""
iceberg_target.py
===================

Opt-in Iceberg table writer for the local-landing fallback path (see
ingestion._write_target()'s docstring) -- used ONLY when a specific
table's `table_metadata.storage_format = 'iceberg'`, never by default.
See sql/schema.sql's comment on that column, and, for why:
PyIceberg's write path is real and was verified working end-to-end in
this session (create/append/overwrite/merge all tested against a real
catalog), but it's newer and less battle-tested than the plain Parquet
writer this deployment defaults to -- so this is additive, opt-in per
table, not a replacement for the existing fallback.

Catalog: a pyiceberg SqlCatalog backed by THIS SAME byod_manager database
-- reuses config.load_config().database_url(), the identical connection
string database.py's own engine uses. Table metadata/snapshot pointers
live alongside the rest of BYOD's own metadata; no separate catalog
service to run or configure. Only the actual Iceberg data files (Parquet
underneath, managed by Iceberg) live on local disk, under
config.ICEBERG_WAREHOUSE_PATH.

Namespace = tenant_id, table name = table_id -- not table_name, which
could collide across connections or contain characters Iceberg's
identifier rules reject. table_id is already the stable, unique,
identifier-safe key this project uses as a primary key everywhere else.

Write modes mirror ingestion.py's existing Parquet/CSV fallback exactly
(overwrite/append/merge), so a table can switch storage_format without
its write_mode semantics changing:
  - overwrite: table.overwrite(arrow_table) -- replaces the current snapshot.
  - append:    table.append(arrow_table) -- adds a new snapshot on top.
  - merge:     read existing (table.scan().to_pandas()), concat + dedupe
               on primary_key_columns (identical logic to the Parquet
               path's merge), then table.overwrite(combined). PyIceberg
               has no simple, version-stable upsert primitive to rely on
               here, so this matches the existing merge semantics rather
               than inventing new ones specific to Iceberg.
"""

from __future__ import annotations

import logging
import re
from functools import lru_cache
from typing import Any, Dict

import pandas as pd
import pyarrow as pa
from pyiceberg.catalog import Catalog
from pyiceberg.catalog.sql import SqlCatalog

import config

logger = logging.getLogger("byod.iceberg_target")

_IDENTIFIER_UNSAFE = re.compile(r"[^a-zA-Z0-9_]")


def _safe_identifier(value: str) -> str:
    """Iceberg namespace/table identifiers are more restrictive than arbitrary strings -- sanitize defensively."""
    return _IDENTIFIER_UNSAFE.sub("_", value)


@lru_cache(maxsize=1)
def get_catalog() -> Catalog:
    """
    Process-wide cached Iceberg catalog -- same lru_cache pattern as
    database.get_engine(). Backed by the SAME connection string as the
    rest of BYOD's own metadata; see module docstring.

    ICEBERG_WAREHOUSE_PATH is resolved through config.resolve_local_path()
    -- NOT used as a bare relative path -- because "." means something
    different in every container that might run this code (see
    config.LOCAL_DATA_BASE_PATH's docstring /). Setting
    BYOD_LOCAL_DATA_BASE correctly for a given container is enough; no
    separate override of BYOD_ICEBERG_WAREHOUSE_PATH is needed.
    """
    cfg = config.load_config()
    warehouse_path = config.resolve_local_path(cfg.ICEBERG_WAREHOUSE_PATH).rstrip("/")
    warehouse_uri = warehouse_path if "://" in warehouse_path else f"file://{warehouse_path}"
    logger.info("Creating Iceberg SqlCatalog -> warehouse=%s", warehouse_uri)
    return SqlCatalog("byod", **{"uri": cfg.database_url(), "warehouse": warehouse_uri})


def table_identifier(table_row: Dict[str, Any]) -> str:
    """'<namespace>.<table>' identifier for this table_row -- namespace=tenant_id, table=table_id (see module docstring)."""
    namespace = _safe_identifier(table_row["tenant_id"])
    table_name = _safe_identifier(table_row["table_id"])
    return f"{namespace}.{table_name}"


def _get_or_create_table(catalog: Catalog, table_row: Dict[str, Any], arrow_schema: pa.Schema):
    identifier = table_identifier(table_row)
    namespace = identifier.split(".", 1)[0]
    if not catalog.namespace_exists(namespace):
        catalog.create_namespace(namespace)
    if catalog.table_exists(identifier):
        return catalog.load_table(identifier)
    logger.info("Creating new Iceberg table %s", identifier)
    return catalog.create_table(identifier, schema=arrow_schema)


def drop_iceberg_table(table_row: Dict[str, Any]) -> bool:
    """
    purges a local-landing Iceberg table's actual data
    (and its catalog registration) -- used when connection_metadata.
    retain_landed_data=FALSE, AFTER profiling+DQ have already run against
    it. Only ever called for LOCAL LANDING tables (no real
    target_connection_id) -- never for a deliberately materialized real
    target, which this function has no involvement with at all.

    Returns True if a table was actually dropped, False if it didn't
    exist (already purged, or never wrote any data -- e.g. an empty
    source table) -- not an error either way.
    """
    catalog = get_catalog()
    identifier = table_identifier(table_row)
    if not catalog.table_exists(identifier):
        return False
    catalog.drop_table(identifier)
    logger.info("Dropped local-landing Iceberg table %s (retain_landed_data=FALSE)", identifier)
    return True


def _to_iceberg_safe_arrow_table(df: pd.DataFrame) -> pa.Table:
    """
    Converts a pandas DataFrame to an Arrow table that PyIceberg can
    actually create/write a table from -- pandas -> pyarrow conversion
    alone produces two shapes PyIceberg rejects, both hit for real against
    this project's actual sample data (not hypothetical):

    1. An all-NULL column infers as pa.null() in pyarrow, which Iceberg
       has no way to represent as a column type at all ("Null type is not
       supported... Requires format-version=3+ or a concrete type"). Fix:
       cast any pa.null()-typed column to pa.string() -- always safe and
       lossless, since every value in it is NULL regardless of the
       declared type.
    2. A DB timestamp column reads into pandas as datetime64[ns] (numpy's
       native precision), which pyarrow preserves as timestamp[ns, ...] --
       but Iceberg only supports microsecond precision. Fix: downcast every
       datetime column from ns to us BEFORE the pandas->arrow conversion
       (not after -- pyarrow's schema inference already failed by then).
    """
    df = df.copy()
    for col in df.columns:
        if pd.api.types.is_datetime64_any_dtype(df[col]):
            df[col] = df[col].dt.as_unit("us")

    import arrow_util  # the shared Arrow-safety helper (open), not the full-version ingestion module
    table = pa.Table.from_pandas(arrow_util.arrow_safe(df), preserve_index=False)

    null_typed = [f.name for f in table.schema if pa.types.is_null(f.type)]
    if null_typed:
        new_fields, new_columns = [], []
        for i, field in enumerate(table.schema):
            if pa.types.is_null(field.type):
                new_fields.append(pa.field(field.name, pa.string()))
                new_columns.append(table.column(i).cast(pa.string()))
            else:
                new_fields.append(field)
                new_columns.append(table.column(i))
        logger.info("Cast all-NULL column(s) %s to string for Iceberg compatibility", null_typed)
        table = pa.Table.from_arrays(new_columns, schema=pa.schema(new_fields))

    return table


def write_iceberg_table(df: pd.DataFrame, table_row: Dict[str, Any]) -> int:
    """
    Writes `df` to this table's Iceberg table, honoring write_mode
    (append/overwrite/merge) the same way ingestion.py's Parquet/CSV
    fallback does. Returns the row count in the table after the write.
    """
    identifier = table_identifier(table_row)
    catalog = get_catalog()
    arrow_table = _to_iceberg_safe_arrow_table(df)
    table = _get_or_create_table(catalog, table_row, arrow_table.schema)

    write_mode = (table_row.get("write_mode") or "overwrite").lower()

    if write_mode == "overwrite":
        table.overwrite(arrow_table)
        logger.info("Overwrote Iceberg table %s (%d rows)", identifier, len(df))
        return len(df)

    if write_mode == "merge":
        existing = table.scan().to_pandas()
        pk_cols = [c.strip() for c in (table_row.get("primary_key_columns") or "").split(",") if c.strip()]
        combined = pd.concat([existing, df], ignore_index=True)
        if pk_cols and all(c in combined.columns for c in pk_cols):
            combined = combined.drop_duplicates(subset=pk_cols, keep="last")
        else:
            combined = combined.drop_duplicates(keep="last")
        table.overwrite(_to_iceberg_safe_arrow_table(combined))
        logger.info("Merged into Iceberg table %s (%d rows total)", identifier, len(combined))
        return len(combined)

    # append -- also the fallback for any write_mode value not explicitly
    # handled above, matching the Parquet path's own default behavior.
    table.append(arrow_table)
    new_total = len(table.scan().to_pandas())
    logger.info("Appended to Iceberg table %s (%d rows total)", identifier, new_total)
    return new_total


def read_iceberg_table(table_row: Dict[str, Any]) -> pd.DataFrame:
    """Reads the full current snapshot of this table's Iceberg table as a DataFrame."""
    catalog = get_catalog()
    table = catalog.load_table(table_identifier(table_row))
    return table.scan().to_pandas()
