-- query: unique_keys
-- params: schemas
SELECT schema_name, table_name, constraint_name, array_to_string(constraint_column_names, ', ') AS columns,
       constraint_text AS definition
FROM duckdb_constraints()
WHERE database_name = current_database() AND constraint_type = 'UNIQUE' AND schema_name IN :schemas
ORDER BY 1, 2, 3
