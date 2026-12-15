"""
reset_iceberg_tables.py -- run as:
    python reset_iceberg_tables.py <connection_id>                  # all EFFECTIVELY-iceberg tables on this connection
    python reset_iceberg_tables.py <connection_id> --table-name X   # just one

Drops the Iceberg CATALOG ENTRY (not the underlying data files, which
become orphaned but harmless) for tables whose metadata_location was
baked in with a broken relative path. Re-running
ingestion afterward creates the table fresh (catalog.create_table(), not
load_table()), baking in the corrected ABSOLUTE path this time.

CASCADE-AWARE, not a direct table_metadata.storage_format filter -- an
earlier version of this script checked storage_format='iceberg' directly
on the table's own row, which misses every table that's ONLY iceberg via
a connection- or tenant-level default (metadata.get_effective_
storage_format() -- see). That version would silently
find nothing and do nothing for exactly the setup this script exists to
fix, printing a false "no Iceberg tables found" instead of an error. Uses
the SAME resolver ingestion.py itself uses, so this script's idea of
"is this table iceberg" can never disagree with what ingestion actually
does.

Why dropping is genuinely required, not optional -- verified directly in
this session: simply re-running ingestion against an ALREADY-EXISTING
table does NOT heal a broken location. write_iceberg_table() calls
load_table() first (since the table already exists in the catalog), which
tries to open the EXISTING, still-broken metadata_location before it ever
gets to writing anything new -- so it fails exactly the same way a query
does. Only dropping the catalog entry first makes the next write path go
through create_table() instead, which is what actually re-computes the
location from current config.

Safe: this only removes catalog TRACKING rows (in byod_manager, via the
pyiceberg SqlCatalog), not table_metadata or any of this project's own
metadata. The old data files on disk become unreferenced but are not
deleted -- clean them up manually under config.ICEBERG_WAREHOUSE_PATH if
you want to reclaim the space, at your own discretion.
"""
import sys

import database
import iceberg_target as it
import metadata
from pyiceberg.exceptions import NoSuchTableError


def main():
    if len(sys.argv) < 2:
        print("Usage: python reset_iceberg_tables.py <connection_id> [--table-name X]")
        sys.exit(1)

    connection_id = sys.argv[1]
    table_name = None
    if len(sys.argv) > 3 and sys.argv[2] == "--table-name":
        table_name = sys.argv[3]

    connection = database.fetch_one(
        "SELECT * FROM connection_metadata WHERE connection_id = :cid AND active_flag = TRUE", {"cid": connection_id}
    )
    if connection is None:
        print(f"Connection '{connection_id}' not found or inactive.")
        sys.exit(1)

    if table_name:
        candidates = database.fetch_all(
            "SELECT * FROM table_metadata WHERE connection_id = :cid AND table_name = :tn AND active_flag = TRUE",
            {"cid": connection_id, "tn": table_name},
        )
    else:
        candidates = database.fetch_all(
            "SELECT * FROM table_metadata WHERE connection_id = :cid AND active_flag = TRUE",
            {"cid": connection_id},
        )

    # Resolve EFFECTIVE storage_format per table (table -> connection ->
    # tenant cascade), not just what's set directly on the table's own row.
    tables = [t for t in candidates if (metadata.get_effective_storage_format(t, connection) or "").lower() == "iceberg"]

    if not tables:
        print(
            f"No effectively-iceberg tables found for connection_id='{connection_id}'"
            + (f", table_name='{table_name}'" if table_name else "")
            + f" (checked {len(candidates)} table(s) via the table/connection/tenant cascade)."
        )
        return

    catalog = it.get_catalog()
    print(f"Found {len(tables)} effectively-iceberg table(s):")
    for t in tables:
        identifier = it.table_identifier({"tenant_id": t["tenant_id"], "table_id": t["table_id"]})
        # Deliberately NOT catalog.table_exists() first -- it calls
        # load_table() internally, which tries to OPEN the metadata file,
        # exactly the operation that's broken for these tables (the same
        # crash the user hit). drop_table() only touches the SQL catalog
        # row, never the file, so it's safe to call directly and catch
        # NoSuchTableError for the "nothing to drop" case instead.
        try:
            catalog.drop_table(identifier)
            print(f"  DROPPED catalog entry: {t['table_name']} ({identifier})")
        except NoSuchTableError:
            print(f"  SKIPPED (no catalog entry to drop): {t['table_name']} ({identifier})")

    print("\nDone. Re-run ingestion now -- these tables will be created fresh with the corrected absolute path.")


if __name__ == "__main__":
    main()
