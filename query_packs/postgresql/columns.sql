-- query: columns
-- params: schemas
-- Every column of every table and view in the scope. data_type is format_type() -- the type as PostgreSQL
-- writes it; a domain's own NOT NULL and default count, as PostgreSQL enforces them. collation_name is
-- written as in DDL (quoted where needed; schema-qualified when not on the search path).
SELECT n.nspname AS schema_name, c.relname AS table_name, a.attname AS column_name,
       a.attnum AS ordinal_position,
       pg_catalog.format_type(a.atttypid, a.atttypmod) AS data_type,
       CASE WHEN t.typtype = 'd' THEN 'domain'
            WHEN t.typtype = 'e' THEN 'enum'
            WHEN pg_catalog.format_type(a.atttypid, NULL) LIKE '%[]' THEN 'array'
            WHEN t.typtype = 'c' THEN 'composite'
            WHEN t.typtype IN ('r', 'm') THEN 'range'
            WHEN t.typtype = 'b' THEN 'base'
            ELSE 'other' END AS type_kind,
       CASE WHEN t.typtype = 'd' THEN pg_catalog.format_type(t.typbasetype, t.typtypmod)
            WHEN pg_catalog.format_type(a.atttypid, NULL) LIKE '%[]' THEN pg_catalog.format_type(t.typelem, NULL) END AS base_type,
       CASE WHEN pg_catalog.format_type(a.atttypid, NULL) NOT LIKE '%[]' THEN NULL
            WHEN et.typtype = 'd' THEN 'domain' WHEN et.typtype = 'e' THEN 'enum'
            WHEN et.typtype = 'c' THEN 'composite' WHEN et.typtype IN ('r', 'm') THEN 'range'
            WHEN et.typtype = 'b' THEN 'base' ELSE 'other' END AS element_kind,
       NOT (a.attnotnull OR (t.typtype = 'd' AND t.typnotnull)) AS is_nullable,
       CASE WHEN a.attgenerated <> '' THEN NULL
            ELSE COALESCE(pg_catalog.pg_get_expr(d.adbin, d.adrelid),
                          CASE WHEN t.typtype = 'd' THEN t.typdefault END) END AS column_default,
       (a.attgenerated <> '') AS is_generated,
       CASE WHEN a.attcollation <> 0 AND a.attcollation <> t.typcollation THEN
            CASE WHEN pg_catalog.pg_collation_is_visible(co.oid) THEN pg_catalog.quote_ident(co.collname)
                 ELSE pg_catalog.quote_ident(cn.nspname) || '.' || pg_catalog.quote_ident(co.collname) END
       END AS collation_name,
       CAST(NULL AS text) AS character_set
FROM pg_catalog.pg_class c
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
JOIN pg_catalog.pg_attribute a ON a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped
JOIN pg_catalog.pg_type t ON t.oid = a.atttypid
LEFT JOIN pg_catalog.pg_type et ON et.oid = t.typelem
LEFT JOIN pg_catalog.pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
LEFT JOIN pg_catalog.pg_collation co ON co.oid = a.attcollation
LEFT JOIN pg_catalog.pg_namespace cn ON cn.oid = co.collnamespace
WHERE n.nspname IN :schemas
  AND c.relkind IN ('r', 'p', 'v')
  AND c.relpersistence IN ('p', 'u')
ORDER BY n.nspname, c.relname, a.attnum
