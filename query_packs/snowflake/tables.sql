-- query: tables
-- params: schemas
SELECT table_schema AS schema_name, table_name AS table_name,
       CASE WHEN table_type = 'VIEW' THEN 'view' ELSE 'table' END AS table_kind,
       row_count AS estimated_rows
FROM information_schema.tables
WHERE table_schema IN :schemas AND table_type IN ('BASE TABLE', 'VIEW')
ORDER BY table_schema, table_name
