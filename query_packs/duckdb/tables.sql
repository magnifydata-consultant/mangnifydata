-- query: tables
-- params: schemas
SELECT schema_name, table_name, 'table' AS table_kind, estimated_size AS estimated_rows
FROM duckdb_tables() WHERE database_name = current_database() AND NOT internal AND schema_name IN :schemas
UNION ALL
SELECT schema_name, view_name, 'view', NULL
FROM duckdb_views() WHERE database_name = current_database() AND NOT internal AND schema_name IN :schemas
ORDER BY 1, 2
