"""
switch_to_iceberg.py -- run as:
    python switch_to_iceberg.py <connection> --all
    python switch_to_iceberg.py <connection> payment customer film

Two steps, in order:
  1. Clears connection_metadata.target_connection_id for the given
     connection_id -- so its tables fall back to local landing instead of
     routing to a database target (conn_my_target, in this case).
  2. Sets table_metadata.storage_format = 'iceberg' for either every
     table on that connection (--all) or a specific list of table NAMES
     (not table_ids -- easier to type from the list_tables.py output).

Does NOT touch the tenant-level default_target_connection_id -- if that's
also set, tables would still redirect to a database target regardless of
this script. Check with list_tables.py first if unsure.

Safe to re-run.
"""
import sys

import database

if len(sys.argv) < 3:
    print("Usage: python switch_to_iceberg.py <connection_id> --all")
    print("       python switch_to_iceberg.py <connection_id> <table_name1> <table_name2> ...")
    sys.exit(1)

connection_id = sys.argv[1]
selector = sys.argv[2:]

# Step 1: clear the connection's own database-target redirect.
database.execute(
    "UPDATE connection_metadata SET target_connection_id = NULL WHERE connection_id = :cid",
    {"cid": connection_id},
)
print(f"Cleared target_connection_id on '{connection_id}' -- its tables now fall back to local landing (unless the tenant has a default_target_connection_id set -- check separately).")

# Step 2: opt tables into Iceberg.
if selector == ["--all"]:
    result = database.execute(
        "UPDATE table_metadata SET storage_format = 'iceberg' WHERE connection_id = :cid AND active_flag = TRUE",
        {"cid": connection_id},
    )
    print(f"Set storage_format='iceberg' on ALL active tables for connection '{connection_id}'.")
else:
    for table_name in selector:
        row = database.fetch_one(
            "SELECT table_id FROM table_metadata WHERE connection_id = :cid AND table_name = :tn AND active_flag = TRUE",
            {"cid": connection_id, "tn": table_name},
        )
        if row is None:
            print(f"  SKIPPED '{table_name}' -- no active table with that name on this connection.")
            continue
        database.execute(
            "UPDATE table_metadata SET storage_format = 'iceberg' WHERE table_id = :id",
            {"id": row["table_id"]},
        )
        print(f"  Set storage_format='iceberg' on '{table_name}' ({row['table_id']}).")

print("\nDone. Run ingestion next: docker compose exec app python ingestion.py --connection-id " + connection_id)
