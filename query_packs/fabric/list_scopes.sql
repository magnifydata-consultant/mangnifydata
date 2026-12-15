-- query: list_scopes
SELECT name AS scope_name, 'schema' AS scope_kind
FROM sys.schemas
WHERE name NOT IN ('sys', 'INFORMATION_SCHEMA', 'guest', 'queryinsights') AND name NOT LIKE 'db[_]%'
ORDER BY name
