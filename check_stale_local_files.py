"""
check_stale_local_files.py -- run as: python check_stale_local_files.py [connection_id]

For every table on a connection, reports:
  - whether a local Parquet/CSV file exists at its target_path (possibly
    stale, if the table now routes to a database target instead)
  - what it's CURRENTLY configured to route through (via the same 3-tier
    cascade ingestion.py actually uses -- metadata.
    get_effective_target_connection_id/get_effective_storage_format)

A local file existing AND the table currently routing to a database
target is NOT a live double-write bug -- ingestion.py's _write_target()
is a single if/else per run, it only ever writes to one place per call.
It means the file is a LEFTOVER from an earlier run, before the routing
was reconfigured. This script tells you which files are stale so you can
decide whether to delete them.
"""
import os
import sys

import database
import metadata

if len(sys.argv) < 2:  # no built-in connection
    sys.exit("usage: python check_stale_local_files.py <connection_id>")
connection_id = sys.argv[1]

connection = database.fetch_one(
    "SELECT * FROM connection_metadata WHERE connection_id = :cid AND active_flag = TRUE", {"cid": connection_id}
)
if connection is None:
    print(f"Connection '{connection_id}' not found or inactive.")
    sys.exit(1)

tables = database.fetch_all(
    "SELECT * FROM table_metadata WHERE connection_id = :cid AND active_flag = TRUE ORDER BY table_name",
    {"cid": connection_id},
)

print(f"{'TABLE':<25} {'LOCAL FILE EXISTS':<20} {'CURRENTLY ROUTES TO':<40} STATUS")
for t in tables:
    target_path = t.get("target_path")
    file_exists = False
    checked_paths = []
    if target_path:
        for ext in (".parquet", ".csv"):
            p = target_path if target_path.endswith(ext) else f"{target_path}{ext}"
            checked_paths.append(p)
            if os.path.exists(p):
                file_exists = True
                break

    effective_target = metadata.get_effective_target_connection_id(t, connection)
    effective_format = metadata.get_effective_storage_format(t, connection)

    if effective_target:
        routing = f"database target ({effective_target})"
    elif (effective_format or "").lower() == "iceberg":
        routing = "iceberg"
    else:
        routing = f"local file ({effective_format or 'deployment default'})"

    if file_exists and effective_target:
        status = "STALE FILE -- table now routes to a database target, this file is leftover"
    elif file_exists and (effective_format or "").lower() == "iceberg":
        status = "STALE FILE -- table now routes to Iceberg, this Parquet/CSV file is leftover"
    elif file_exists:
        status = "current (still routes locally)"
    else:
        status = "no local file"

    print(f"{t['table_name']:<25} {str(file_exists):<20} {routing:<40} {status}")
