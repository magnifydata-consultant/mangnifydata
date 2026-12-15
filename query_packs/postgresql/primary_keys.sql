-- query: primary_keys
-- params: schemas
SELECT n.nspname AS schema_name, c.relname AS table_name, con.conname AS constraint_name,
       a.attname AS column_name, k.ord AS key_position
FROM pg_catalog.pg_constraint con
JOIN pg_catalog.pg_class c ON c.oid = con.conrelid
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
CROSS JOIN LATERAL unnest(con.conkey) WITH ORDINALITY AS k(attnum, ord)
JOIN pg_catalog.pg_attribute a ON a.attrelid = c.oid AND a.attnum = k.attnum
WHERE con.contype = 'p' AND n.nspname IN :schemas
ORDER BY n.nspname, c.relname, k.ord
