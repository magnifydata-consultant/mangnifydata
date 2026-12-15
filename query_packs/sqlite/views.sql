-- query: views
-- params: schemas
SELECT 'main' AS schema_name, name AS view_name, sql AS definition
FROM sqlite_master WHERE type = 'view' AND 'main' IN :schemas ORDER BY name
