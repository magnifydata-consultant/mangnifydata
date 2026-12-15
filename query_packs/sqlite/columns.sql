-- query: columns
-- params: schemas
SELECT 'main' AS schema_name, m.name AS table_name, p.name AS column_name, p.cid + 1 AS ordinal_position,
       p.type AS data_type, 'base' AS type_kind, NULL AS base_type, NULL AS element_kind,
       (p."notnull" = 0 AND p.pk = 0) AS is_nullable, p.dflt_value AS column_default, 0 AS is_generated,
       NULL AS collation_name, NULL AS character_set
FROM sqlite_master m JOIN pragma_table_info(m.name) p
WHERE m.type IN ('table', 'view') AND m.name NOT LIKE 'sqlite\_%' ESCAPE '\' AND 'main' IN :schemas
ORDER BY m.name, p.cid
