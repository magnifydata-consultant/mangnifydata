-- query: list_scopes
-- DuckDB marks its built-in "main" schema internal, so internal is not a filter here.
SELECT schema_name AS scope_name, 'schema' AS scope_kind
FROM duckdb_schemas()
WHERE database_name = current_database() AND schema_name NOT IN ('information_schema', 'pg_catalog')
ORDER BY schema_name
