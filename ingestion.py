# (C2): OPEN -- landing to local files ships in the open edition. Landing into a target database,
# the Raw layer and encryption on landing stay full-version (feature 'landing_targets', marked blocks below).
"""
ingestion.py
=============

Actual source -> target data movement, driven entirely by BYOD metadata
(`connection_metadata`, `table_metadata`, `column_metadata`) -- never
hardcoded per-table logic.

Scope of this local implementation
-----------------------------------
The original notebook used Spark + Delta Lake for source -> target movement.
This local port keeps the same *shape* (full / incremental / merge,
watermark-driven, target_path from table_metadata, run_metadata /
etl_run_logs bookkeeping) but implements the actual read/write with
pandas + SQLAlchemy + Parquet instead of Spark/Delta, since `spark_utils.py`
isn't wired in yet. Swapping the storage engine later means changing only
`_read_source_rows` and `_write_target` -- orchestration, watermark
tracking, and logging stay the same.

This intentionally reads the whole table (or the whole incremental delta)
into memory via pandas -- appropriate for local/dev-scale data, not a
substitute for Spark+Delta at real production volume.

Usage
-----
    python ingestion.py --connection-id <connection>
    python ingestion.py --connection-id <connection> --table customer

    # or programmatically:
    from ingestion import run_ingestion
    run_id = run_ingestion("<connection_id>")
"""

from __future__ import annotations

import argparse
import decimal
import json
import logging
import os
import shutil
import sys
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional

import pandas as pd
from sqlalchemy import create_engine, text

import config
import database
import editions
import iceberg_target
import metadata
import source

logger = logging.getLogger("byod.ingestion")


# ---------------------------------------------------------------------------
# run_metadata / etl_run_logs bookkeeping
# ---------------------------------------------------------------------------
def _start_run(tenant_id: Optional[str], connection_id: str, ingest_mode: str, trigger_type: str = "manual") -> str:
    run_id = metadata.new_run_id()
    now = datetime.now(timezone.utc)
    database.execute(
        """
        INSERT INTO run_metadata (
            run_id, tenant_id, connection_id, dateandtime, "user",
            ingest_mode, status, start_time, trigger_type
        ) VALUES (
            :run_id, :tenant_id, :connection_id, :now, :user,
            :ingest_mode, 'running', :now, :trigger_type
        )
        """,
        {
            "run_id": run_id,
            "tenant_id": tenant_id,
            "connection_id": connection_id,
            "now": now,
            "user": os.environ.get("USERNAME") or os.environ.get("USER") or "byod",
            "ingest_mode": ingest_mode,
            "trigger_type": trigger_type,
        },
    )
    return run_id


def _finish_run(run_id: str, status: str, error: Optional[str] = None) -> None:
    database.execute(
        "UPDATE run_metadata SET status = :status, end_time = :end_time, error = :error WHERE run_id = :run_id",
        {"status": status, "end_time": datetime.now(timezone.utc), "error": error, "run_id": run_id},
    )


def _log_table_result(
    run_id: str,
    tenant_id: Optional[str],
    connection_id: str,
    table_id: str,
    table_name: str,
    mode: str,
    status: str,
    error: Optional[str] = None,
    target_table: Optional[str] = None,
    number_of_rows: Optional[int] = None,
    other_comments: Optional[Dict[str, Any]] = None,
    start_time: Optional[datetime] = None,
) -> None:
    database.execute(
        """
        INSERT INTO etl_run_logs (
            transaction_id, run_id, tenant_id, connection_id, table_id, table_name,
            dateandtime, start_time, mode, status, error, target_table, number_of_rows, other_comments
        ) VALUES (
            :transaction_id, :run_id, :tenant_id, :connection_id, :table_id, :table_name,
            :dateandtime, :start_time, :mode, :status, :error, :target_table, :number_of_rows, :other_comments
        )
        """,
        {
            "transaction_id": metadata.new_run_id(),
            "run_id": run_id,
            "start_time": start_time,
            "tenant_id": tenant_id,
            "connection_id": connection_id,
            "table_id": table_id,
            "table_name": table_name,
            "dateandtime": datetime.now(timezone.utc),
            "mode": mode,
            "status": status,
            "error": error,
            "target_table": target_table,
            "number_of_rows": number_of_rows,
            "other_comments": json.dumps(other_comments) if other_comments else None,
        },
    )
    if status == "successful":
        # last_landed_at is the reference point
        # connection_metadata.retention_days counts from -- updated here,
        # the single place a table's ingestion result (success or
        # failure) already gets logged, rather than a second call site
        # elsewhere that could drift out of sync with this one.
        database.execute(
            "UPDATE table_metadata SET last_landed_at = :now WHERE table_id = :id",
            {"now": datetime.now(timezone.utc), "id": table_id},
        )


def _get_last_watermark(table_id: str) -> Optional[str]:
    """
    Look up the most recent successful watermark value recorded for this
    table. Stashed as JSON in etl_run_logs.other_comments rather than a new
    column, so no schema change is required for incremental loads to work.
    Returns None if no prior successful incremental run exists (first run,
    or the table has no watermark_column at all).
    """
    row = database.fetch_one(
        """
        SELECT other_comments
        FROM etl_run_logs
        WHERE table_id = :table_id
          AND status = 'successful'
          AND other_comments IS NOT NULL
        ORDER BY dateandtime DESC
        LIMIT 1
        """,
        {"table_id": table_id},
    )
    if not row or not row.get("other_comments"):
        return None
    try:
        payload = json.loads(row["other_comments"])
        return payload.get("max_watermark")
    except (ValueError, TypeError):
        return None


# ---------------------------------------------------------------------------
# Reading from the source
# ---------------------------------------------------------------------------
def _touch_heartbeat(run_id: str) -> None:
    """Called after each chunk during a run -- if this stops being called
    (process killed via SIGKILL, container OOM), reap_stale_runs() below
    is what eventually notices, since the run itself has no way to."""
    database.execute(
        "UPDATE run_metadata SET last_heartbeat = :now WHERE run_id = :run_id",
        {"now": datetime.now(timezone.utc), "run_id": run_id},
    )


def reap_stale_runs(stale_after_minutes: int = 15) -> int:
    """
    A run stuck at status='running' with no heartbeat update in
    `stale_after_minutes` is presumed dead -- its process was killed
    outright (SIGKILL from an OOM kill, a crashed container) rather than
    having raised a catchable exception, which is the one failure class
    NO amount of try/except in this codebase can ever detect from inside
    the process itself. Found from a real user report where exactly this
    happened during a large ingestion run.

    Called defensively at the start of every run_ingestion() call (cheap,
    global -- not scoped to just the connection being run, since a stale
    run for ANY connection is worth cleaning up opportunistically) --
    matches the project's existing "master orchestrator is the happy
    path, defensive checks still run regardless of caller" posture

    Uses COALESCE(last_heartbeat, start_time) since a run that died
    before ever writing its first chunk (before _touch_heartbeat() was
    ever called even once) has no heartbeat at all -- start_time is the
    correct fallback staleness reference for that case.
    """
    rows = database.fetch_all(
        """
        SELECT run_id FROM run_metadata
        WHERE status = 'running'
          AND COALESCE(last_heartbeat, start_time) < :cutoff
        """,
        {"cutoff": datetime.now(timezone.utc) - timedelta(minutes=stale_after_minutes)},
    )
    for r in rows:
        logger.warning("Reaping stale run_id=%s -- no heartbeat in %d+ minutes, process likely killed", r["run_id"], stale_after_minutes)
        _finish_run(
            r["run_id"], "failed",
            error=f"No heartbeat update in {stale_after_minutes}+ minutes -- process was likely killed "
                  f"outright (e.g. an OOM kill) rather than raising a catchable exception.",
        )
    return len(rows)


def _iter_source_chunks(src: source.SourceConnection, table_row: Dict[str, Any], chunk_size: Optional[int] = None,
                        columns: Optional[List[str]] = None):
    """
    Chunked replacement for the old _read_source_rows() (which loaded an
    ENTIRE table into memory as one DataFrame before writing a single row
    -- found to cause a real OOM kill on a 3GB source table). Same query
    logic (full vs. incremental-by-watermark), but yields DataFrames of at
    most `chunk_size` rows via pandas' own chunksize support, so the whole
    table is never materialized in memory at once.

    The engine is disposed only once this generator is exhausted (the
    `finally` around `yield from` covers that) -- pandas' own chunked
    reader holds a live server-side cursor open across all chunks, so the
    connection must stay alive for the generator's entire lifetime, not
    just its first iteration.
    """
    chunk_size = chunk_size or config.load_config().INGESTION_CHUNK_SIZE
    engine = source.open_engine(src)
    qualified = source.qualified_table_name(src, table_row["table_name"])

    watermark_col = table_row.get("watermark_column")
    try:
        # stream_results=True is NOT optional here -- found by actually
        # testing at real scale (3M rows), not assumed: passing
        # chunksize= to pd.read_sql alone does NOT stream from the
        # database. psycopg2's default cursor buffers the ENTIRE result
        # set into memory first; chunksize only controls how pandas
        # slices that already-fully-buffered result afterward. Without
        # this option, the exact same OOM this whole fix exists to
        # prevent still happens, just one level deeper (psycopg2's own
        # "out of memory for query result", confirmed directly against a
        # 3M-row table under a constrained memory limit before this line
        # was added). This forces psycopg2 to use a named server-side
        # cursor, genuinely fetching in batches from Postgres itself.
        # Raw landing reads ONLY the chosen columns (a column left out is never read); and the
        # watermark is quoted the engine's way (it was PostgreSQL's double quotes for every engine -- MySQL refuses)
        select = ", ".join(source.quote_identifier(c, src.dialect) for c in columns) if columns else "*"
        with engine.connect().execution_options(stream_results=True) as conn:
            if watermark_col:
                last_wm = _get_last_watermark(table_row["table_id"])
                if last_wm is not None:
                    wm = source.quote_identifier(watermark_col, src.dialect)
                    query = text(f"SELECT {select} FROM {qualified} WHERE {wm} > :last_wm")
                    yield from pd.read_sql(query, conn, params={"last_wm": last_wm}, chunksize=chunk_size)
                    return
            yield from pd.read_sql(text(f"SELECT {select} FROM {qualified}"), conn, chunksize=chunk_size)
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# Writing to the target
# ---------------------------------------------------------------------------
# Types recognized by connection_metadata.type that mean "a database" (i.e.
# reachable via SQLAlchemy, same as source.py's supported source dialects).
#
# FUTURE TARGET TYPES -- same two-families distinction as source.py:
# Azure SQL is a small addition here (SQL Server dialect, just needs a new
# alias in this set + source.py's dialect maps). SFTP, Delta tables, S3,
# etc. are NOT a small addition -- they're file/object targets with no SQL
# connection to write through, structurally different from everything below.
# They'll need their own write function (e.g. _write_target_delta,
# _write_target_sftp) dispatched here by target_conn['type'], analogous to
# _write_target_database vs _write_target_local_file today. Nothing in
# ingest_table()/run_ingestion() needs to change when that happens -- this
# dispatch point is the only thing that grows.
_DATABASE_TARGET_TYPES = {"postgresql", "postgres", "mysql", "sqlserver", "mssql", "oracle"}


def _resolve_target_connection(table_row: Dict[str, Any], connection: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """
    Resolve the connection_metadata row to write into: this table's own
    `target_connection_id` if set, else its connection's, else the owning
    tenant's `default_target_connection_id` (see metadata.
    get_effective_target_connection_id() -- the single place this 3-tier
    cascade is resolved, shared with explorer_target_resolver.py and with
    the equivalent storage_format cascade -- see).
    Returns None if nothing is set at any level, meaning "use the
    file-based target_path/storage_format fields instead" (the original
    local/Parquet/Iceberg-opt-in behavior).

    Checked HERE, not just in transformation.py: the resolved connection
    must actually be tagged connection_role='TARGET'. Closes a real
    asymmetry found via a direct user question -- transformation.py has
    checked this, but ingestion.py never did, meaning a
    misconfigured target_connection_id (pointing at a SOURCE connection by
    mistake, or any arbitrary connection_id) would have been silently
    accepted here even though the equivalent case is correctly rejected
    on the Transformation side. Same defense-in-depth posture as every
    other connection_role check in this codebase: don't rely on the value
    having been set correctly elsewhere.
    """
    target_connection_id = metadata.get_effective_target_connection_id(table_row, connection)
    if not target_connection_id:
        return None
    target_conn = metadata.get_connection(target_connection_id)
    if target_conn is None:
        raise ValueError(
            f"Resolved target_connection_id='{target_connection_id}' "
            f"(from this table, its connection, or its tenant's default) does not point to an existing active connection"
        )
    if target_conn.get("connection_role") != "TARGET":
        raise ValueError(
            f"Resolved target_connection_id='{target_connection_id}' is not a TARGET connection "
            f"(connection_role='{target_conn.get('connection_role')}') -- refusing to write."
        )
    return target_conn


def _write_target(
    chunks: Iterable[pd.DataFrame],
    table_row: Dict[str, Any],
    target_conn: Optional[Dict[str, Any]],
    connection: Dict[str, Any],
    heartbeat_run_id: Optional[str] = None,
) -> int:
    """
    Write `chunks` (an iterable of DataFrames, not one big one -- see
    _iter_source_chunks()) to wherever this table's data is configured to
    land, honoring write_mode (append / overwrite / merge). Returns the
    row count in the target after the write.

    `heartbeat_run_id`, when given, is touched (_touch_heartbeat()) after
    each chunk is successfully written -- this is how a run whose process
    gets killed outright (OOM, container crash) becomes detectable at all
    (reap_stale_runs()), since no exception handler can ever catch a
    SIGKILL.

    Dispatches on `target_conn` exactly as before this rewrite -- only HOW
    each path consumes its input changed (chunk-by-chunk instead of one
    big DataFrame), not the dispatch logic itself.
    """
    if target_conn is None:
        return _write_target_local_file(chunks, table_row, connection, heartbeat_run_id)

    target_type = (target_conn.get("type") or "").strip().lower()
    pass  # (full-version code removed in the open edition)

    raise NotImplementedError(
        f"Target connection type '{target_conn.get('type')}' is not yet supported for ingestion "
        f"(currently supported: local Parquet via target_path, or a database target of type "
        f"{sorted(_DATABASE_TARGET_TYPES)})"
    )


def _write_target_local_file(
    chunks: Iterable[pd.DataFrame], table_row: Dict[str, Any], connection: Dict[str, Any],
    heartbeat_run_id: Optional[str] = None,
) -> int:
    """
    Local-file write path, used when no target_connection_id resolves at
    any level of the table -> connection -> tenant cascade.

    Streaming support is NOT uniform across formats/modes -- stated
    honestly rather than glossed over:
      - Iceberg (effective_format='iceberg'): NOT chunked in this pass --
        iceberg_target.write_iceberg_table() takes a single DataFrame, so
        chunks are accumulated in memory before calling it, same
        limitation as before this rewrite. Real streaming would need that
        function to support multiple incremental append calls (pyiceberg
        itself can do this) -- flagged as follow-up work, not attempted
        here to avoid an undertested change to a different module under
        time pressure.
      - Parquet, overwrite/append mode: genuinely streamed via
        pyarrow.parquet.ParquetWriter -- each chunk is written
        incrementally, never all held in memory at once.
      - CSV, overwrite/append mode: genuinely streamed via pandas'
        to_csv(mode='a') -- header written once, each chunk appended.
      - merge mode (either format): still reads the ENTIRE existing file
        into memory to deduplicate against incoming rows -- this is a
        real, PRE-EXISTING limitation (true before this rewrite too, not
        introduced by it) that chunking the INCOMING side doesn't fix,
        since deduplication fundamentally needs visibility into existing
        keys. A real fix would need an on-disk index or a switch to a
        format that supports it (e.g. Iceberg's own merge, or a real
        database target) -- flagged, not solved here.
    """
    effective_format = metadata.get_effective_storage_format(table_row, connection)
    write_mode = (table_row.get("write_mode") or "overwrite").lower()

    if (effective_format or "").lower() == "iceberg":
        df = pd.concat(list(chunks), ignore_index=True) if chunks else pd.DataFrame()
        return iceberg_target.write_iceberg_table(df, table_row)

    file_format = effective_format or config.load_config().LOCAL_TARGET_FILE_FORMAT
    target_path = table_row["target_path"]
    ext = f".{file_format}"
    joined = target_path if target_path.endswith(ext) else f"{target_path}{ext}"
    file_path = config.resolve_local_path(joined)
    parent_dir = os.path.dirname(file_path)
    if parent_dir:
        os.makedirs(parent_dir, exist_ok=True)

    if write_mode == "merge" and os.path.exists(file_path):
        existing = pd.read_csv(file_path) if file_format == "csv" else pd.read_parquet(file_path)
        incoming = pd.concat(list(chunks), ignore_index=True) if chunks else pd.DataFrame()
        pk_cols = [c.strip() for c in (table_row.get("primary_key_columns") or "").split(",") if c.strip()]
        combined = pd.concat([existing, incoming], ignore_index=True)
        if pk_cols and all(c in combined.columns for c in pk_cols):
            combined = combined.drop_duplicates(subset=pk_cols, keep="last")
        else:
            combined = combined.drop_duplicates(keep="last")
        if file_format == "csv":
            combined.to_csv(file_path, index=False)
        else:
            arrow_safe(combined).to_parquet(file_path, index=False)
        logger.info("Wrote local %s file: %s (%d rows total, merged)", file_format.upper(), os.path.abspath(file_path), len(combined))
        return len(combined)

    # overwrite (always truncates first) vs. append (preserves existing
    # file, true OS-level append -- actually BETTER than the original
    # behavior, which always read the whole existing file into memory
    # even for a plain append with no dedup need) -- both genuinely
    # streamed below, chunk by chunk.
    file_exists = os.path.exists(file_path)
    truncate_first = (write_mode == "overwrite") or not file_exists
    total_rows = 0
    # every write -- overwrite or append, CSV or Parquet -- goes to a temporary file that replaces
    # the landed one only once the LAST chunk is written. Found on Synthea: observations failed on its third chunk, the
    # two chunks already written stayed as the landed file, and the row-count rule then read 100,000 rows as complete.
    # A landing that fails partway now leaves the last good file exactly as it was, and no temporary file behind.
    tmp_path = f"{file_path}.tmp"
    try:
        if file_format == "csv":
            if not truncate_first:
                shutil.copyfile(file_path, tmp_path)  # an append extends a copy, never the landed file itself
            mode = "w" if truncate_first else "a"
            wrote_header = not truncate_first  # existing file (append case) already has its own header; a fresh overwrite does not yet
            for chunk in chunks:
                chunk.to_csv(tmp_path, index=False, mode=mode, header=not wrote_header)
                wrote_header = True
                mode = "a"
                total_rows += len(chunk)
                if heartbeat_run_id:
                    _touch_heartbeat(heartbeat_run_id)
            if total_rows == 0 and truncate_first:
                pd.DataFrame().to_csv(tmp_path, index=False)
            if not truncate_first:
                total_rows = len(pd.read_csv(tmp_path))  # true total after appending, for the return value
        else:
            import pyarrow.parquet as pq
            if truncate_first:
                writer = _ParquetChunkWriter(tmp_path)  # steady types across chunks
                try:
                    for chunk in chunks:
                        writer.write(to_arrow(chunk))
                        total_rows += len(chunk)
                        if heartbeat_run_id:
                            _touch_heartbeat(heartbeat_run_id)
                finally:
                    writer.close()
                if total_rows == 0 and not os.path.exists(tmp_path):
                    pd.DataFrame().to_parquet(tmp_path, index=False)
            else:
                # True streaming append to an EXISTING parquet file: pyarrow has no in-place append, so a fresh writer
                # first replays the existing file's row groups, then the new chunks -- every existing row is touched
                # once, but never more than one row group / one new chunk is held in memory at a time.
                existing_pf = pq.ParquetFile(file_path)
                writer = _ParquetChunkWriter(tmp_path, existing_pf.schema_arrow)
                try:
                    for i in range(existing_pf.num_row_groups):
                        writer.write(existing_pf.read_row_group(i))
                        total_rows += existing_pf.metadata.row_group(i).num_rows
                    for chunk in chunks:
                        writer.write(to_arrow(chunk))
                        total_rows += len(chunk)
                        if heartbeat_run_id:
                            _touch_heartbeat(heartbeat_run_id)
                finally:
                    writer.close()
        os.replace(tmp_path, file_path)
    except BaseException:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
        raise

    logger.info("Wrote local %s file: %s (%d rows)", file_format.upper(), os.path.abspath(file_path), total_rows)
    return total_rows


# values a database driver hands back as Python objects that Arrow cannot infer
# PostgreSQL's uuid (and uuid[] as a list of them), range types, bytea (memoryview) -- made landing into Parquet fail on
# EVERY Synthea table. Everything Arrow takes natively passes through untouched; a list is converted element by element;
# bytea becomes bytes; anything else becomes its text, which is exactly how the database prints it.
# these moved to the shared `arrow_util` (so the OPEN iceberg_target need not import this
# full-version module). Re-exported here for existing callers that use `ingestion.arrow_safe`.
from arrow_util import arrow_safe, _arrow_value, _needs_conversion  # noqa: F401,E402


def to_arrow(chunk: pd.DataFrame):
    """one chunk as an Arrow table whose types do not depend on what that chunk happens to hold.
    Found on Synthea's observations (107,622 rows, three chunks): PostgreSQL returns timestamptz in the session's time
    zone, pandas turned one chunk into UTC nanoseconds and left the others as +05:00 microseconds, and the file refused
    the third chunk. Every timestamp is therefore stored in microseconds (PostgreSQL's own precision -- nothing is
    lost) and every time-zone-aware one in UTC."""
    import pyarrow as pa
    table = pa.Table.from_pandas(arrow_safe(chunk), preserve_index=False)
    fields = []
    for f in table.schema:
        if pa.types.is_timestamp(f.type):
            fields.append(pa.field(f.name, pa.timestamp("us", tz="UTC" if f.type.tz else None), f.nullable))
        else:
            fields.append(f)
    target = pa.schema(fields, metadata=table.schema.metadata)
    return table if target.equals(table.schema) else table.cast(target, safe=False)


class _ParquetChunkWriter:
    """writes chunks to one Parquet file whose types stay steady. A chunk that only differs by being
    empty in a column (Arrow types an all-empty column "null") is cast to the file's types. A chunk that brings a
    wider type than the file has -- typically a column empty in every row of the FIRST chunk and filled later, as in a
    column added years after the oldest rows -- makes the file be rewritten once with the wider type (what was written
    so far is read back for that, so it costs one pass over the rows already written). Types that cannot be reconciled
    (text in one chunk, numbers in another) raise with both named."""

    def __init__(self, path: str, schema=None):
        self.path, self.schema, self._writer = path, schema, None

    def _open(self, schema) -> None:
        import pyarrow.parquet as pq
        self.schema, self._writer = schema, pq.ParquetWriter(self.path, schema)

    def write(self, table) -> None:
        import pyarrow as pa
        import pyarrow.parquet as pq
        if self._writer is None and self.schema is None:
            self._open(table.schema)
        elif self._writer is None:
            self._open(self.schema)
        if not table.schema.equals(self.schema, check_metadata=False):
            try:
                wider = pa.unify_schemas([self.schema, table.schema], promote_options="permissive")
            except (pa.ArrowInvalid, pa.ArrowTypeError) as exc:
                raise ValueError(f"A chunk's column types do not match the file's ({exc}); the file has "
                                 f"{self.schema.remove_metadata()}, the chunk {table.schema.remove_metadata()}") from exc
            wider = wider.with_metadata(self.schema.metadata)
            if not wider.equals(self.schema, check_metadata=False):
                self._writer.close()
                written = pq.read_table(self.path)
                self._open(wider)
                self._writer.write_table(written.cast(wider))
            table = table.cast(self.schema)
        self._writer.write_table(table)

    def close(self) -> None:
        if self._writer is not None:
            self._writer.close()


def _sanitize_json_columns(chunk: pd.DataFrame) -> pd.DataFrame:
    """
    Found from a real production run: a JSON/JSONB source column (e.g. a
    multilingual {'en': ..., 'ru': ...} field) gets deserialized by
    psycopg2 into a native Python dict inside the DataFrame on read.
    psycopg2 has no default adapter for a bare dict/list, so a later
    to_sql() INSERT fails outright with "can't adapt type 'dict'" --
    reproduced directly against a real JSONB column before this fix, and
    confirmed the fix works both against a freshly-created target (lands
    as TEXT containing valid JSON) and a pre-existing target with a real
    jsonb column (Postgres correctly casts the text parameter; JSONB
    operators like ->> still work against it afterward).

    Only rewrites columns that actually contain a dict/list value in this
    chunk (the .any() check) -- most chunks have no JSON columns at all,
    and this runs once per chunk in a hot path, so skipping untouched
    columns matters for tables with many columns and few JSON ones.
    """
    for col in chunk.columns:
        if chunk[col].apply(lambda v: isinstance(v, (dict, list))).any():
            chunk[col] = chunk[col].apply(lambda v: json.dumps(v) if isinstance(v, (dict, list)) else v)
    return chunk


pass  # (full-version code removed in the open edition)


def ingest_table(
    connection: Dict[str, Any],
    table_row: Dict[str, Any],
    src: source.SourceConnection,
    run_id: str,
) -> Dict[str, Any]:
    """
    Ingest a single table: read from source per its load mode (in chunks,
    not all at once -- see _iter_source_chunks(), added after a real OOM
    kill on a 3GB table), write to target, log the outcome to
    etl_run_logs, and (for watermark-driven tables) stash the new max
    watermark for next run's incremental filter.
    """
    table_id = table_row["table_id"]
    table_name = table_row["table_name"]
    mode = "incremental" if table_row.get("watermark_column") else "full"
    watermark_col = table_row.get("watermark_column")
    table_start = datetime.now(timezone.utc)

    # Found via real production-scale testing, a genuine data-loss bug:
    # `mode` (full/incremental, derived from watermark_column) and
    # `write_mode` (append/overwrite/merge, table_row's own separate
    # field) are independent, and NOTHING previously coupled them.
    # Reproduced directly: a table configured with watermark_column but
    # no explicit write_mode defaults write_mode to 'overwrite' -- the
    # incremental query correctly fetches only NEW rows, but then
    # OVERWRITES the target with just that delta, silently destroying
    # every previously-landed row on the very next run. There is no valid
    # use case for mode='incremental' + write_mode='overwrite' together --
    # that combination is always a mistake, never an intentional choice.
    # Corrected here, once, before dispatch, rather than in both
    # _write_target_local_file() and _write_target_database() separately.
    if mode == "incremental" and (table_row.get("write_mode") or "").lower() in ("", "overwrite"):
        if table_row.get("write_mode"):
            logger.warning(
                "Table '%s' has watermark_column set (incremental mode) but write_mode='overwrite', "
                "which would silently destroy previously-landed data on every incremental run. "
                "Overriding to 'append' for this run -- update the table's write_mode configuration "
                "to stop seeing this warning.",
                table_name,
            )
        table_row = dict(table_row)
        table_row["write_mode"] = "append"

    try:
        rows_fetched = 0
        max_watermark_val = None
        # landing into a Raw layer (a tenant with data layers) -- the chosen columns only, PII
        # encrypted, lineage columns on every row. Otherwise exactly as before.
        raw = False                       # the defaults survive the open release (no Raw layer)
        raw_cols = raw_policy = raw_erased = None
        pass  # (full-version code removed in the open edition)
        raw_skipped: Dict[str, int] = {}
        loaded_at = datetime.now(timezone.utc)

        def _tracked_chunks():
            nonlocal rows_fetched, max_watermark_val
            for chunk in _iter_source_chunks(src, table_row, columns=raw_cols):
                rows_fetched += len(chunk)
                if watermark_col and watermark_col in chunk.columns and len(chunk) > 0:
                    chunk_max = chunk[watermark_col].max()
                    if max_watermark_val is None or chunk_max > max_watermark_val:
                        max_watermark_val = chunk_max
                pass  # (full-version code removed in the open edition)
                yield chunk

        target_conn = _resolve_target_connection(table_row, connection)
        if target_conn is not None and not editions.enabled("landing_targets"):
            # never written somewhere else silently -- the open edition lands on this machine only
            raise ValueError(
                f"Not landed: '{table_name}' is set to land into the target connection "
                f"'{target_conn.get('connection_id')}'. Landing into a target database is part of the full version; "
                f"this edition lands to files on this machine. Clear the table's (or the workspace's) target "
                f"connection to land it here.")
        row_count = _write_target(_tracked_chunks(), table_row, target_conn, connection, heartbeat_run_id=run_id)
        snapshot = None
        pass  # (full-version code removed in the open edition)

        other_comments = None
        if watermark_col and max_watermark_val is not None:
            other_comments = {"max_watermark": str(max_watermark_val), "rows_this_run": rows_fetched}
        if target_conn is not None:
            other_comments = other_comments or {}
            other_comments["target_connection_id"] = target_conn["connection_id"]
        pass  # (full-version code removed in the open edition)

        _log_table_result(
            run_id,
            connection.get("tenant_id"),
            connection["connection_id"],
            table_id,
            table_name,
            mode=mode,
            status="successful",
            target_table=table_row.get("target_table_name"),
            number_of_rows=row_count,
            other_comments=other_comments,
            start_time=table_start,
        )
        logger.info(
            "Ingested '%s': %d row(s) fetched this run, %d row(s) now in target",
            table_name, rows_fetched, row_count,
        )
        return {"table_id": table_id, "table_name": table_name, "status": "successful",
                "rows_fetched": rows_fetched, "rows_in_target": row_count}

    except Exception as exc:
        logger.exception("Ingestion failed for table '%s'", table_name)
        _log_table_result(
            run_id,
            connection.get("tenant_id"),
            connection["connection_id"],
            table_id,
            table_name,
            mode=mode,
            status="failed",
            error=str(exc),
            target_table=table_row.get("target_table_name"),
            start_time=table_start,
        )
        return {"table_id": table_id, "table_name": table_name, "status": "failed", "error": str(exc)}


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------
def should_purge_now(table_row: Dict[str, Any], effective_retention_days: Optional[int], profiled_this_run: bool) -> bool:
    """
    the retention_days decision, kept separate from
    purge_landed_data() itself (which just deletes, unconditionally,
    once told to).

    `effective_retention_days` is the ALREADY-RESOLVED value from
    metadata.get_effective_retention_days() (table -> layer -> connection
    -> tenant cascade) -- this function doesn't resolve the cascade
    itself, it just applies the three-mode decision to whatever value the
    caller already resolved, so this stays a pure decision function, not
    a second place the cascade could be resolved differently.

    None -> never purge (keep forever, default).
    0 -> purge only on a run where profiling just actually succeeded for
      this table THIS run (profiled_this_run) -- matches the original
      "immediately after profiling+DQ" behavior exactly; never fires on a
      run where profiling was skipped or already-fresh data wasn't
      re-touched.
    N > 0 -> purge once that many days have passed since
      table_metadata.last_landed_at, REGARDLESS of whether profiling ran
      THIS run -- a day-based retention window can genuinely elapse on a
      run that never even touches this table's ingestion at all, so this
      check must not depend on profiled_this_run.
    """
    if effective_retention_days is None:
        return False
    if effective_retention_days == 0:
        return profiled_this_run
    last_landed_at = table_row.get("last_landed_at")
    if last_landed_at is None:
        return False  # never landed at all -- nothing to purge yet
    if isinstance(last_landed_at, str):
        last_landed_at = datetime.fromisoformat(last_landed_at)
    if last_landed_at.tzinfo is None:
        last_landed_at = last_landed_at.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - last_landed_at) >= timedelta(days=effective_retention_days)


def purge_landed_data(table_id: str) -> bool:
    """
    deletes the physical LOCAL-LANDING data for a
    table (Parquet/CSV file, or Iceberg table+catalog registration) --
    called from asset_building.py's SOURCE sweep once
    connection_metadata.retention_days says this table's landed data is
    due for purging (0 = immediately after profiling+DQ this run; N>0 =
    once N days have passed since table_metadata.last_landed_at -- see
    should_purge_now() below for that decision, kept separate from this
    function so purge_landed_data() itself only ever does exactly one
    thing: delete, unconditionally, once called).

    Scope, deliberately narrow: ONLY ever purges LOCAL LANDING data (no
    real target_connection_id resolved for this table) -- checked here
    directly via metadata.get_effective_target_connection_id(), not
    trusted to the caller, so this function is safe to call even if a
    caller's own check was wrong. A real, deliberately-configured target
    connection is NEVER touched by this function, full stop -- that's
    someone's actual materialized table, not landing scratch space.

    Every OTHER piece of metadata is left completely untouched --
    table_metadata/column_metadata rows, profiling_results, dq_rule and
    its results, the semantic layer, and (once built) governed_context_*
    all survive a purge exactly as they were. Only the raw row data
    itself is deleted -- that's the whole point: BYOD's value is the
    metadata, not a permanent shadow copy of someone else's database
    (strategic framing).

    Sets table_metadata.data_purged_at on success. Returns True if data
    was actually deleted, False if there was nothing to delete (already
    purged, or the table never landed any data -- e.g. empty source) --
    not an error either way.
    """
    table_row = database.fetch_one("SELECT * FROM table_metadata WHERE table_id = :id", {"id": table_id})
    if table_row is None:
        raise ValueError(f"table_id '{table_id}' not found in table_metadata.")

    connection_row = metadata.get_connection(table_row["connection_id"]) or {}
    effective_target = metadata.get_effective_target_connection_id(table_row, connection_row)
    if effective_target:
        raise ValueError(
            f"Table '{table_id}' resolves to a real target connection ('{effective_target}') -- "
            "purge_landed_data() only ever purges LOCAL LANDING data, refusing to touch a real target."
        )

    effective_format = (metadata.get_effective_storage_format(table_row, connection_row) or "").lower()
    deleted = False

    if effective_format == "iceberg":
        deleted = iceberg_target.drop_iceberg_table(table_row)
    else:
        file_format = effective_format or config.load_config().LOCAL_TARGET_FILE_FORMAT
        target_path = table_row.get("target_path")
        if target_path:
            ext = f".{file_format}"
            joined = target_path if target_path.endswith(ext) else f"{target_path}{ext}"
            file_path = config.resolve_local_path(joined)
            if os.path.exists(file_path):
                os.remove(file_path)
                deleted = True
                logger.info("Purged local-landing file %s (retain_landed_data=FALSE)", file_path)

    database.execute(
        "UPDATE table_metadata SET data_purged_at = :now WHERE table_id = :id",
        {"now": datetime.now(timezone.utc), "id": table_id},
    )
    return deleted


def run_ingestion(
    connection_id: str,
    table_name: Optional[str] = None,
    run_id: Optional[str] = None,
    trigger_type: str = "manual",
    expected_tenant_id: Optional[str] = None,
) -> str:
    """
    Ingest all active tables for a connection (or just one, if `table_name`
    is given). Wraps the whole pass in a single run_metadata row and returns
    its run_id.

    Pass `expected_tenant_id` when the caller knows which tenant it's acting
    on behalf of (e.g. a multi-tenant UI/API) -- if the connection actually
    belongs to a different tenant, this raises PermissionError instead of
    quietly ingesting it. This stops a caller from triggering ingestion on
    another tenant's connection just by guessing/enumerating connection_ids.
    Omit it (the default) for single-tenant CLI usage where there's no
    "acting tenant" to check against.

    Note: this selects on `table_metadata.active_flag = TRUE` only.
    `onboarded_flag` / `byod_table_catalog.onboarded_flag` gating ("we've
    discovered it" vs. "we've decided to actually ingest it") can be layered
    in later without changing this function's shape.
    """
    connection = metadata.get_connection(connection_id)
    if connection is None:
        raise ValueError(f"Connection '{connection_id}' not found in connection_metadata (or inactive)")

    # Defensive, opportunistic cleanup of anything left stuck from a
    # process that was killed outright (SIGKILL/OOM) on a PRIOR run --
    # cheap, and this is the only place anything ever notices such a run
    # exists to clean up ("Asset Building" enforcement
    # posture: defensive checks run regardless of caller, not relied on
    # to have been done elsewhere).
    reap_stale_runs()

    if expected_tenant_id is not None and connection.get("tenant_id") != expected_tenant_id:
        raise PermissionError(
            f"Connection '{connection_id}' belongs to a different tenant than expected_tenant_id="
            f"'{expected_tenant_id}'; refusing to ingest."
        )

    # same guard as metadata_populate.py's -- a TARGET
    # connection must never be treated as an ingestion origin, checked here
    # defensively regardless of caller.
    if connection.get("connection_role") == "TARGET":
        raise PermissionError(
            f"Connection '{connection_id}' is a TARGET connection and must never be used as an "
            f"ingestion source."
        )

    if table_name:
        rows = database.fetch_all(
            """
            SELECT * FROM table_metadata
            WHERE connection_id = :cid AND table_name = :tname AND active_flag = TRUE
            """,
            {"cid": connection_id, "tname": table_name},
        )
    else:
        rows = database.fetch_all(
            "SELECT * FROM table_metadata WHERE connection_id = :cid AND active_flag = TRUE",
            {"cid": connection_id},
        )

    if not rows:
        target = f" matching table_name='{table_name}'" if table_name else ""
        raise ValueError(f"No active tables found for connection '{connection_id}'{target}")

    ingest_mode = "incremental" if any(r.get("watermark_column") for r in rows) else "full"
    run_id = run_id or _start_run(connection.get("tenant_id"), connection_id, ingest_mode, trigger_type)
    logger.info("Starting ingestion run_id=%s connection_id=%s (%d table(s))", run_id, connection_id, len(rows))

    # Found via a real user report: nothing here previously caught an
    # unexpected crash (bad credentials, unreachable host, DNS failure
    # inside a container -- anything that fails BEFORE the first per-table
    # result). That left the run permanently stuck at status='running'
    # with zero etl_run_logs rows and no visible error anywhere in the
    # database -- only in whatever process/container log happened to
    # catch the traceback, easy to miss entirely. Mirrors
    # transformation.run_transformation()'s existing try/except that
    # always finishes the run, one way or the other.
    try:
        src = source.build_source_connection(connection)
        results: List[Dict[str, Any]] = [ingest_table(connection, table_row, src, run_id) for table_row in rows]
    except Exception as exc:
        logger.exception("Ingestion run_id=%s crashed before completing", run_id)
        _finish_run(run_id, "failed", error=str(exc))
        raise

    statuses = {r["status"] for r in results}
    overall_status = "successful" if statuses == {"successful"} else ("failed" if statuses == {"failed"} else "partial")
    _finish_run(run_id, overall_status)

    logger.info("Ingestion run_id=%s complete: %s (%d table(s))", run_id, overall_status, len(results))
    return run_id


# ---------------------------------------------------------------------------
# Tenant-scoped listing (for the UI's Runs & monitoring page)
# ---------------------------------------------------------------------------
def list_runs(tenant_id: str, limit: int = 25) -> List[Dict[str, Any]]:
    return database.fetch_all(
        "SELECT * FROM run_metadata WHERE tenant_id = :tenant_id ORDER BY dateandtime DESC LIMIT :limit",
        {"tenant_id": tenant_id, "limit": limit},
    )


def list_etl_logs(tenant_id: str, limit: int = 50) -> List[Dict[str, Any]]:
    return database.fetch_all(
        "SELECT * FROM etl_run_logs WHERE tenant_id = :tenant_id ORDER BY dateandtime DESC LIMIT :limit",
        {"tenant_id": tenant_id, "limit": limit},
    )


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def _parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Ingest data for a BYOD connection from source to target.")
    parser.add_argument("--connection-id", required=True, help="connection_id from connection_metadata")
    parser.add_argument("--table", default=None, help="Ingest only this table_name (default: all active tables)")
    parser.add_argument("--run-id", default=None, help="Optional run_id; a UUID is generated if omitted")
    parser.add_argument("--log-level", default="INFO", help="Logging level (default: INFO)")
    return parser.parse_args(argv)


def main(argv=None) -> int:
    args = _parse_args(argv)
    logging.basicConfig(level=args.log_level, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        run_id = run_ingestion(args.connection_id, table_name=args.table, trigger_type="manual")
    except Exception:
        logger.exception("Ingestion failed for connection_id=%s", args.connection_id)
        return 1

    # run_ingestion() deliberately does not raise on a per-table failure (one
    # bad table shouldn't kill the whole run) -- which means this CLI must
    # explicitly check the actual per-table outcomes itself, or a run where
    # every table failed would print a run_id and exit 0, looking identical
    # to a real success. Pull the real per-table results back out and report
    # them plainly instead of trusting "it didn't crash" as a proxy for
    # "it worked."
    log_rows = database.fetch_all(
        "SELECT table_name, status, number_of_rows, error, target_table "
        "FROM etl_run_logs WHERE run_id = :run_id ORDER BY table_name",
        {"run_id": run_id},
    )

    print(f"run_id={run_id}")
    print(f"{'TABLE':<25} {'STATUS':<12} {'ROWS':<8} DETAIL")
    any_failed = False
    for row in log_rows:
        status = row["status"]
        if status == "failed":
            any_failed = True
        rows_str = str(row["number_of_rows"]) if row["number_of_rows"] is not None else "-"
        detail = row["error"] if status == "failed" else (row["target_table"] or "")
        print(f"{row['table_name']:<25} {status:<12} {rows_str:<8} {detail}")

    if any_failed:
        print("\nOne or more tables FAILED to ingest -- see the error column above "
              "and/or schema_audit_log/etl_run_logs for full detail.")
        return 1

    return 0


if __name__ == "__main__":
    sys.exit(main())
