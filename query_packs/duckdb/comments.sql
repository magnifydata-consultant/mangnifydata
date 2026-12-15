-- query: comments
-- params: schemas
SELECT schema_name, table_name, CAST(NULL AS VARCHAR) AS column_name, comment
FROM duckdb_tables() WHERE database_name = current_database() AND comment IS NOT NULL AND schema_name IN :schemas
UNION ALL
SELECT schema_name, table_name, column_name, comment
FROM duckdb_columns() WHERE database_name = current_database() AND NOT internal AND comment IS NOT NULL
  AND schema_name IN :schemas
ORDER BY 1, 2, 3 NULLS FIRST
