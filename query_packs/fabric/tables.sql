-- query: tables
-- params: schemas
SELECT TABLE_SCHEMA AS schema_name, TABLE_NAME AS table_name,
       CASE WHEN TABLE_TYPE = 'VIEW' THEN 'view' ELSE 'table' END AS table_kind,
       CAST(NULL AS BIGINT) AS estimated_rows
FROM INFORMATION_SCHEMA.TABLES
WHERE TABLE_SCHEMA IN :schemas
ORDER BY TABLE_SCHEMA, TABLE_NAME
