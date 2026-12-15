"""
list_tables.py -- quick diagnostic, run as: python list_tables.py <tenant_id>

Lists every table for a tenant, plus what it's actually configured to
route through: local landing (and storage_format if set), a per-connection
target database, or the tenant-level default target database. This is
exactly the "what does this table actually do" question that's been the
source of the last few support threads -- run this before assuming
anything about where a table's data lands.
"""
import sys

import database

if len(sys.argv) < 2:  # no built-in tenant -- say which one
    sys.exit("usage: python list_tables.py <tenant_id>")
tenant_id = sys.argv[1]

tenant = database.fetch_one(
    "SELECT tenant_id, default_target_connection_id FROM tenant_metadata WHERE tenant_id = :tid",
    {"tid": tenant_id},
)
print(f"Tenant: {tenant}")
print()

tables = database.fetch_all(
    """
    SELECT t.table_id, t.table_name, t.storage_format, t.target_path,
           c.connection_id, c.target_connection_id
    FROM table_metadata t
    JOIN connection_metadata c ON c.connection_id = t.connection_id
    WHERE t.tenant_id = :tid AND t.active_flag = TRUE
    ORDER BY t.table_name
    """,
    {"tid": tenant_id},
)

for t in tables:
    own_target = t["target_connection_id"]
    tenant_default = tenant["default_target_connection_id"] if tenant else None
    effective = own_target or tenant_default

    if effective:
        source = "connection's own setting" if own_target else "tenant default"
        routing = f"-> DATABASE TARGET ({effective}, via {source})"
    else:
        fmt = t["storage_format"] or "parquet/csv (deployment default)"
        routing = f"-> local landing, storage_format={fmt}"

    print(f"{t['table_id']:<25} {t['table_name']:<25} {routing}")
