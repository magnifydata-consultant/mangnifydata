-- query: comments
-- params: schemas
-- Table comments (column_name NULL) and column comments.
SELECT n.nspname AS schema_name, c.relname AS table_name, CAST(NULL AS name) AS column_name,
       pg_catalog.obj_description(c.oid, 'pg_class') AS comment
FROM pg_catalog.pg_class c
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname IN :schemas AND c.relkind IN ('r', 'p', 'v')
  AND pg_catalog.obj_description(c.oid, 'pg_class') IS NOT NULL
UNION ALL
SELECT n.nspname, c.relname, a.attname, pg_catalog.col_description(c.oid, a.attnum)
FROM pg_catalog.pg_class c
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
JOIN pg_catalog.pg_attribute a ON a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped
WHERE n.nspname IN :schemas AND c.relkind IN ('r', 'p', 'v')
  AND pg_catalog.col_description(c.oid, a.attnum) IS NOT NULL
ORDER BY 1, 2, 3 NULLS FIRST
