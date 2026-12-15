-- query: list_scopes
-- The databases this login can see (MySQL has no schema separate from the database).: the
-- system databases are left out WHATEVER THEIR LETTER CASE -- TiDB reports INFORMATION_SCHEMA (and METRICS_SCHEMA,
-- PERFORMANCE_SCHEMA) in capitals, so the old lowercase-only list offered INFORMATION_SCHEMA as a scope.
SELECT SCHEMA_NAME AS scope_name, 'database' AS scope_kind
FROM information_schema.SCHEMATA
WHERE LOWER(SCHEMA_NAME) NOT IN ('mysql', 'information_schema', 'performance_schema', 'sys', 'metrics_schema')
ORDER BY SCHEMA_NAME
