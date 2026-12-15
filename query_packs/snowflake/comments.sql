-- query: comments
-- params: schemas
SELECT table_schema AS schema_name, table_name AS table_name, CAST(NULL AS VARCHAR) AS column_name, comment AS comment
FROM information_schema.tables
WHERE table_schema IN :schemas AND comment IS NOT NULL AND comment <> ''
UNION ALL
SELECT table_schema, table_name, column_name, comment
FROM information_schema.columns
WHERE table_schema IN :schemas AND comment IS NOT NULL AND comment <> ''
