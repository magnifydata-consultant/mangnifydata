-- query: views
-- params: schemas
-- View definitions. pg_get_viewdef also answers for a login that does not own the view.
SELECT n.nspname AS schema_name, c.relname AS view_name, pg_catalog.pg_get_viewdef(c.oid) AS definition
FROM pg_catalog.pg_class c
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
WHERE c.relkind = 'v' AND n.nspname IN :schemas
ORDER BY n.nspname, c.relname
