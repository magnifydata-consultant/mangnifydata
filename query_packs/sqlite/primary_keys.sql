-- query: primary_keys
-- params: schemas
SELECT 'main' AS schema_name, m.name AS table_name, 'pk_' || m.name AS constraint_name, p.name AS column_name,
       p.pk AS key_position
FROM sqlite_master m JOIN pragma_table_info(m.name) p
WHERE m.type = 'table' AND p.pk > 0 AND 'main' IN :schemas
ORDER BY m.name, p.pk
