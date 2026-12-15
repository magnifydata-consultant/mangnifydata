-- query: check_constraints
-- params: schemas
SELECT schema_name, table_name, constraint_name, constraint_text AS definition
FROM duckdb_constraints()
WHERE database_name = current_database() AND constraint_type = 'CHECK' AND schema_name IN :schemas
ORDER BY 1, 2, 3
