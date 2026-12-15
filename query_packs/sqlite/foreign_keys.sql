-- query: foreign_keys
-- params: schemas
SELECT 'main' AS schema_name, m.name AS table_name, 'fk_' || m.name || '_' || f.id AS constraint_name,
       f."from" AS column_name, f.seq + 1 AS key_position, 'main' AS referenced_schema, f."table" AS referenced_table,
       COALESCE(f."to", (SELECT p.name FROM pragma_table_info(f."table") p WHERE p.pk = f.seq + 1)) AS referenced_column
FROM sqlite_master m JOIN pragma_foreign_key_list(m.name) f
WHERE m.type = 'table' AND 'main' IN :schemas
ORDER BY m.name, f.id, f.seq
