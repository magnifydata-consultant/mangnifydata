-- query: enums
-- params: schemas
-- Columns typed ENUM('a', 'b'): the values in their declared order.
SELECT schema_name, table_name, column_name, 'enum' AS type_name,
       replace(substr(data_type, 6, length(data_type) - 6), '''', '') AS allowed_values
FROM duckdb_columns()
WHERE database_name = current_database() AND NOT internal AND data_type LIKE 'ENUM(%' AND schema_name IN :schemas
ORDER BY schema_name, table_name, column_index
