-- query: primary_keys
-- params: schemas
SELECT k.table_schema AS schema_name, k.table_name AS table_name, k.constraint_name AS constraint_name,
       k.column_name AS column_name, k.ordinal_position AS key_position
FROM information_schema.key_column_usage k
JOIN information_schema.table_constraints c
  ON c.constraint_schema = k.constraint_schema AND c.constraint_name = k.constraint_name
WHERE k.table_schema IN :schemas AND c.constraint_type = 'PRIMARY KEY'
ORDER BY k.table_schema, k.table_name, k.ordinal_position
