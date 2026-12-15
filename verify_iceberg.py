"""
verify_iceberg.py -- run as: python verify_iceberg.py <table_name> [connection_id]

Reads a table back through iceberg_target.read_iceberg_table() -- the
exact same function the rest of the app uses -- to confirm it actually
landed as a real Iceberg table, not just that storage_format got set.
"""
import sys

import database
from iceberg_target import read_iceberg_table

table_name = sys.argv[1]
if len(sys.argv) < 3:  # no built-in connection
    sys.exit("usage: python verify_iceberg.py <table_name> <connection_id>")
connection_id = sys.argv[2]

row = database.fetch_one(
    "SELECT * FROM table_metadata WHERE connection_id = :cid AND table_name = :tn AND active_flag = TRUE",
    {"cid": connection_id, "tn": table_name},
)
if row is None:
    print(f"No active table named '{table_name}' on connection '{connection_id}'.")
    sys.exit(1)

if (row.get("storage_format") or "").lower() != "iceberg":
    print(f"'{table_name}' has storage_format={row.get('storage_format')!r} -- not set to iceberg, nothing to verify.")
    sys.exit(1)

df = read_iceberg_table(row)
print(f"'{table_name}' is a real Iceberg table with {len(df)} row(s):")
print(df.head(10))
