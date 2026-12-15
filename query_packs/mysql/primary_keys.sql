-- query: primary_keys
-- params: schemas
SELECT k.TABLE_SCHEMA AS schema_name, k.TABLE_NAME AS table_name, k.CONSTRAINT_NAME AS constraint_name,
       k.COLUMN_NAME AS column_name, k.ORDINAL_POSITION AS key_position
FROM information_schema.KEY_COLUMN_USAGE k
WHERE k.TABLE_SCHEMA IN :schemas AND k.CONSTRAINT_NAME = 'PRIMARY'
ORDER BY k.TABLE_SCHEMA, k.TABLE_NAME, k.ORDINAL_POSITION
