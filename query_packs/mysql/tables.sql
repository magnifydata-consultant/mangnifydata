-- query: tables
-- params: schemas
-- Tables and views of the scope. estimated_rows is InnoDB's estimate (may be stale).
SELECT TABLE_SCHEMA AS schema_name, TABLE_NAME AS table_name,
       CASE WHEN TABLE_TYPE = 'VIEW' THEN 'view' ELSE 'table' END AS table_kind,
       CASE WHEN TABLE_TYPE = 'VIEW' THEN NULL ELSE TABLE_ROWS END AS estimated_rows
FROM information_schema.TABLES
WHERE TABLE_SCHEMA IN :schemas AND TABLE_TYPE IN ('BASE TABLE', 'VIEW')
ORDER BY TABLE_SCHEMA, TABLE_NAME
