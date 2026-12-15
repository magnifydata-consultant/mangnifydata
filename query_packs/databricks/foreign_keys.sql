-- query: foreign_keys
-- params: schemas
SELECT k.table_schema AS schema_name, k.table_name AS table_name, k.constraint_name AS constraint_name,
       k.column_name AS column_name, k.ordinal_position AS key_position,
       u.table_schema AS referenced_schema, u.table_name AS referenced_table, u.column_name AS referenced_column
FROM information_schema.key_column_usage k
JOIN information_schema.referential_constraints r
  ON r.constraint_schema = k.constraint_schema AND r.constraint_name = k.constraint_name
JOIN information_schema.key_column_usage u
  ON u.constraint_schema = r.unique_constraint_schema AND u.constraint_name = r.unique_constraint_name
 AND u.ordinal_position = k.position_in_unique_constraint
WHERE k.table_schema IN :schemas
ORDER BY k.table_schema, k.table_name, k.constraint_name, k.ordinal_position
