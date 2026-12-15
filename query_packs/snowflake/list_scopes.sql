-- query: list_scopes
-- The schemas of the connection's database this role can see.
SELECT schema_name AS scope_name, 'schema' AS scope_kind
FROM information_schema.schemata
WHERE schema_name <> 'INFORMATION_SCHEMA'
ORDER BY schema_name
