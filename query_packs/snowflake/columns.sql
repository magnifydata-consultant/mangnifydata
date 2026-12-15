-- query: columns
-- params: schemas
-- data_type is rebuilt with its precision / length, as Snowflake declares it.
SELECT table_schema AS schema_name, table_name AS table_name, column_name AS column_name,
       ordinal_position AS ordinal_position,
       CASE WHEN data_type = 'NUMBER' AND numeric_precision IS NOT NULL
                 THEN 'NUMBER(' || numeric_precision || ',' || COALESCE(numeric_scale, 0) || ')'
            WHEN data_type = 'TEXT' AND character_maximum_length IS NOT NULL
                 THEN 'VARCHAR(' || character_maximum_length || ')'
            ELSE data_type END AS data_type,
       CASE WHEN data_type = 'ARRAY' THEN 'array' WHEN data_type IN ('OBJECT', 'VARIANT') THEN 'other'
            ELSE 'base' END AS type_kind,
       CAST(NULL AS VARCHAR) AS base_type, CAST(NULL AS VARCHAR) AS element_kind,
       is_nullable = 'YES' AS is_nullable, column_default AS column_default, FALSE AS is_generated,
       CAST(NULL AS VARCHAR) AS collation_name, CAST(NULL AS VARCHAR) AS character_set
FROM information_schema.columns
WHERE table_schema IN :schemas
ORDER BY table_schema, table_name, ordinal_position
