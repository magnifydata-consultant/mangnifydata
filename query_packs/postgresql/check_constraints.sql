-- query: check_constraints
-- params: schemas
-- Table check constraints (a domain's own checks are not a table's).
SELECT n.nspname AS schema_name, c.relname AS table_name, con.conname AS constraint_name,
       pg_catalog.pg_get_constraintdef(con.oid) AS definition
FROM pg_catalog.pg_constraint con
JOIN pg_catalog.pg_class c ON c.oid = con.conrelid
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
WHERE con.contype = 'c' AND n.nspname IN :schemas
ORDER BY n.nspname, c.relname, con.conname
