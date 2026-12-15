-- query: foreign_keys
-- params: schemas
-- Declared foreign keys of the scope's tables, one row per column pair, in key order.
SELECT n.nspname AS schema_name, c.relname AS table_name, con.conname AS constraint_name,
       a.attname AS column_name, k.ord AS key_position,
       rn.nspname AS referenced_schema, rc.relname AS referenced_table, ra.attname AS referenced_column
FROM pg_catalog.pg_constraint con
JOIN pg_catalog.pg_class c ON c.oid = con.conrelid
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
JOIN pg_catalog.pg_class rc ON rc.oid = con.confrelid
JOIN pg_catalog.pg_namespace rn ON rn.oid = rc.relnamespace
CROSS JOIN LATERAL unnest(con.conkey, con.confkey) WITH ORDINALITY AS k(attnum, refattnum, ord)
JOIN pg_catalog.pg_attribute a ON a.attrelid = c.oid AND a.attnum = k.attnum
JOIN pg_catalog.pg_attribute ra ON ra.attrelid = rc.oid AND ra.attnum = k.refattnum
WHERE con.contype = 'f' AND n.nspname IN :schemas
ORDER BY n.nspname, c.relname, con.conname, k.ord
