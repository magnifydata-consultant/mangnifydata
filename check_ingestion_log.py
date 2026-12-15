# (C2): open -- landing runs are recorded in the open edition too.
"""
check_ingestion_log.py -- run as: python check_ingestion_log.py <table_name> [connection_id]

Shows the most recent etl_run_logs entry for a table -- status, row
counts, and (if it failed) the actual error message. ingestion.py catches
per-table exceptions and logs them here rather than crashing the whole
run, so a single failing table can be easy to miss in scrollback -- this
checks directly instead of guessing from terminal output.
"""
import sys

import database

table_name = sys.argv[1]
if len(sys.argv) < 3:  # no built-in connection
    sys.exit("usage: python check_ingestion_log.py <table_name> <connection_id>")
connection_id = sys.argv[2]

table = database.fetch_one(
    "SELECT table_id, storage_format FROM table_metadata WHERE connection_id = :cid AND table_name = :tn AND active_flag = TRUE",
    {"cid": connection_id, "tn": table_name},
)
if table is None:
    print(f"No active table named '{table_name}' on connection '{connection_id}'.")
    sys.exit(1)

print(f"table_id: {table['table_id']}, storage_format: {table['storage_format']!r}")
print()

logs = database.fetch_all(
    "SELECT * FROM etl_run_logs WHERE table_id = :tid ORDER BY dateandtime DESC LIMIT 5",
    {"tid": table["table_id"]},
)
if not logs:
    print("No etl_run_logs entries found for this table_id -- ingestion may never have run for it at all.")
    sys.exit(0)

for log in logs:
    print(log)
