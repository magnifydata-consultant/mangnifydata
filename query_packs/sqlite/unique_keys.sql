-- query: unique_keys
-- params: schemas
SELECT 'main' AS schema_name, m.name AS table_name, il.name AS constraint_name,
       (SELECT group_concat(ii.name, ', ') FROM pragma_index_info(il.name) ii) AS columns,
       'UNIQUE (' || (SELECT group_concat(ii.name, ', ') FROM pragma_index_info(il.name) ii) || ')' AS definition
FROM sqlite_master m JOIN pragma_index_list(m.name) il
WHERE m.type = 'table' AND il.origin = 'u' AND 'main' IN :schemas
ORDER BY m.name, il.name
