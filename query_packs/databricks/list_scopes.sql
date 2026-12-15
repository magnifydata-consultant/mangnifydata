-- query: list_scopes
-- The schemas of the connection's catalog (Unity Catalog).
SELECT schema_name AS scope_name, 'schema' AS scope_kind
FROM information_schema.schemata
WHERE schema_name <> 'information_schema'
ORDER BY schema_name
