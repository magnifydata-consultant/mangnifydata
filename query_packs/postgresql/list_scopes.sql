-- query: list_scopes
-- The schemas this login can use -- what a connection's scope is chosen from. (.12,
-- an extension's own machinery is not customer data and is left out -- any schema an extension
-- created (pg_depend, deptype 'e'), and by name TimescaleDB's (_timescaledb_*, timescaledb_*) and Citus's
-- (citus, citus_internal, columnar, columnar_internal) for installations where the dependency is not recorded.
SELECT n.nspname AS scope_name, 'schema' AS scope_kind
FROM pg_catalog.pg_namespace n
WHERE n.nspname NOT IN ('pg_catalog', 'information_schema')
  AND n.nspname NOT LIKE 'pg\_toast%' AND n.nspname NOT LIKE 'pg\_temp\_%'
  AND pg_catalog.has_schema_privilege(n.oid, 'USAGE')
  AND NOT EXISTS (SELECT 1 FROM pg_catalog.pg_depend d
                  WHERE d.classid = 'pg_catalog.pg_namespace'::pg_catalog.regclass AND d.objid = n.oid
                    AND d.deptype = 'e')
  AND n.nspname NOT LIKE '\_timescaledb\_%' AND n.nspname NOT LIKE 'timescaledb\_%'
  AND n.nspname NOT IN ('citus', 'citus_internal', 'columnar', 'columnar_internal')
ORDER BY n.nspname
