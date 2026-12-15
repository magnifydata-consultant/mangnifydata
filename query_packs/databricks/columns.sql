-- query: columns
-- params: schemas
SELECT table_schema AS schema_name, table_name AS table_name, column_name AS column_name,
       ordinal_position AS ordinal_position, full_data_type AS data_type,
       CASE WHEN data_type = 'ARRAY' THEN 'array' WHEN data_type IN ('STRUCT', 'MAP', 'VARIANT') THEN 'other'
            ELSE 'base' END AS type_kind,
       CAST(NULL AS STRING) AS base_type, CAST(NULL AS STRING) AS element_kind,
       is_nullable = 'YES' AS is_nullable, column_default AS column_default,
       is_generated = 'ALWAYS' AS is_generated,
       CAST(NULL AS STRING) AS collation_name, CAST(NULL AS STRING) AS character_set
FROM information_schema.columns
WHERE table_schema IN :schemas
ORDER BY table_schema, table_name, ordinal_position
