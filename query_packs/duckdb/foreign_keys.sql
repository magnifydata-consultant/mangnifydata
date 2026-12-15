-- query: foreign_keys
-- params: schemas
-- DuckDB's foreign keys point within the same schema.
SELECT schema_name, table_name, constraint_name, unnest(constraint_column_names) AS column_name,
       unnest(range(1, len(constraint_column_names) + 1)) AS key_position, schema_name AS referenced_schema,
       referenced_table, unnest(referenced_column_names) AS referenced_column
FROM duckdb_constraints()
WHERE database_name = current_database() AND constraint_type = 'FOREIGN KEY' AND schema_name IN :schemas
ORDER BY 1, 2, 3, 5
