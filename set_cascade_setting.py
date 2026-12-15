"""
set_cascade_setting.py -- run as:
    python set_cascade_setting.py storage_format tenant <tenant_id> iceberg
    python set_cascade_setting.py storage_format connection <connection_id> parquet
    python set_cascade_setting.py storage_format table <table_id> csv

    python set_cascade_setting.py target_connection_id tenant <tenant_id> <target_conn_id>
    python set_cascade_setting.py target_connection_id connection <connection_id> <target_conn_id>
    python set_cascade_setting.py target_connection_id table <table_id> <target_conn_id>

    # Clear a level (fall back to whatever's above it in the cascade):
    python set_cascade_setting.py storage_format table <table_id> --clear
    python set_cascade_setting.py target_connection_id connection <connection_id> --clear

One tool for BOTH settings from the table -> connection -> tenant cascade
(see) -- they share the exact same shape (most-specific
wins: table overrides connection, connection overrides tenant), just
different column names per level and different valid values, so one
generic script handles both rather than maintaining near-duplicate ones.

  FIELD                 | TENANT COLUMN                  | CONNECTION COLUMN     | TABLE COLUMN
  storage_format         | default_storage_format          | storage_format          | storage_format
  target_connection_id   | default_target_connection_id    | target_connection_id    | target_connection_id

storage_format values: parquet, csv, iceberg (local landing only -- see
module docstring in metadata.py's resolve_hierarchical_setting()).
target_connection_id values: any real, active connection_id -- validated
against connection_metadata before writing, so a typo fails loudly here
rather than silently at ingestion time.

Setting target_connection_id at ANY level makes storage_format irrelevant
for whatever it covers -- ingestion._write_target() checks target_conn
first; if it resolves to something, storage_format is never even read.
Check with list_tables.py first if you're not sure which one is actually
in effect for a given table.
"""
import sys

import database

_LEVELS = {
    "tenant": ("tenant_metadata", "tenant_id"),
    "connection": ("connection_metadata", "connection_id"),
    "table": ("table_metadata", "table_id"),
}

_FIELD_COLUMNS = {
    "storage_format": {"tenant": "default_storage_format", "connection": "storage_format", "table": "storage_format"},
    "target_connection_id": {"tenant": "default_target_connection_id", "connection": "target_connection_id", "table": "target_connection_id"},
}

_VALID_STORAGE_FORMATS = {"parquet", "csv", "iceberg"}


def main():
    if len(sys.argv) < 4:
        print("Usage: python set_cascade_setting.py <storage_format|target_connection_id> <tenant|connection|table> <id> <value|--clear>")
        sys.exit(1)

    field, level, id_value = sys.argv[1], sys.argv[2], sys.argv[3]
    value = sys.argv[4] if len(sys.argv) > 4 else "--clear"

    if field not in _FIELD_COLUMNS:
        print(f"field must be one of: {sorted(_FIELD_COLUMNS)}")
        sys.exit(1)
    if level not in _LEVELS:
        print(f"level must be one of: {sorted(_LEVELS)}")
        sys.exit(1)

    table, id_column = _LEVELS[level]
    field_column = _FIELD_COLUMNS[field][level]

    if value == "--clear":
        new_value = None
    elif field == "storage_format":
        if value.lower() not in _VALID_STORAGE_FORMATS:
            print(f"storage_format must be one of: {sorted(_VALID_STORAGE_FORMATS)}")
            sys.exit(1)
        new_value = value.lower()
    else:  # target_connection_id -- validate it actually exists before writing
        target = database.fetch_one(
            "SELECT connection_id FROM connection_metadata WHERE connection_id = :id AND active_flag = TRUE", {"id": value}
        )
        if target is None:
            print(f"target_connection_id '{value}' does not point to an existing, active connection_metadata row.")
            sys.exit(1)
        new_value = value

    row = database.fetch_one(f"SELECT {id_column} FROM {table} WHERE {id_column} = :id", {"id": id_value})
    if row is None:
        print(f"No {table} row with {id_column} = '{id_value}'.")
        sys.exit(1)

    database.execute(
        f"UPDATE {table} SET {field_column} = :val WHERE {id_column} = :id",
        {"val": new_value, "id": id_value},
    )
    print(f"Set {table}.{field_column} = {new_value!r} for {id_column} = '{id_value}'.")
    print("Run ingestion for the affected connection(s) to see this take effect.")


if __name__ == "__main__":
    main()
