-- query: tables
-- params: schemas
-- Tables (ordinary, partitioned, unlogged) and views of the scope. Materialized views and foreign tables
-- are not included (as discovery has always done).
SELECT n.nspname AS schema_name, c.relname AS table_name,
       CASE WHEN c.relkind = 'v' THEN 'view' ELSE 'table' END AS table_kind,
       CASE WHEN c.relkind = 'v' OR c.reltuples < 0 THEN NULL ELSE c.reltuples::bigint END AS estimated_rows
FROM pg_catalog.pg_class c
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname IN :schemas
  AND c.relkind IN ('r', 'p', 'v')
  AND c.relpersistence IN ('p', 'u')
ORDER BY n.nspname, c.relname
