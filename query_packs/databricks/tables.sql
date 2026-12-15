-- query: tables
-- params: schemas
SELECT table_schema AS schema_name, table_name AS table_name,
       CASE WHEN table_type IN ('VIEW', 'MATERIALIZED_VIEW') THEN 'view' ELSE 'table' END AS table_kind,
       CAST(NULL AS BIGINT) AS estimated_rows
FROM information_schema.tables
WHERE table_schema IN :schemas
ORDER BY table_schema, table_name
