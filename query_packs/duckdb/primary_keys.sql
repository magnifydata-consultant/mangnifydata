-- query: primary_keys
-- params: schemas
SELECT schema_name, table_name, constraint_name, unnest(constraint_column_names) AS column_name,
       unnest(range(1, len(constraint_column_names) + 1)) AS key_position
FROM duckdb_constraints()
WHERE database_name = current_database() AND constraint_type = 'PRIMARY KEY' AND schema_name IN :schemas
ORDER BY 1, 2, 5
