-- query: views
-- params: schemas
SELECT schema_name, view_name, sql AS definition
FROM duckdb_views() WHERE database_name = current_database() AND NOT internal AND schema_name IN :schemas
ORDER BY 1, 2
