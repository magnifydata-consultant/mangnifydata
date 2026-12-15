-- query: tables
-- params: schemas
SELECT 'main' AS schema_name, name AS table_name, CASE type WHEN 'view' THEN 'view' ELSE 'table' END AS table_kind,
       NULL AS estimated_rows
FROM sqlite_master
WHERE type IN ('table', 'view') AND name NOT LIKE 'sqlite\_%' ESCAPE '\' AND 'main' IN :schemas
ORDER BY name
