-- query: columns
-- params: schemas
SELECT schema_name, table_name, column_name, column_index AS ordinal_position, data_type,
       CASE WHEN data_type LIKE '%[]' THEN 'array' WHEN data_type LIKE 'STRUCT%' OR data_type LIKE 'MAP%' THEN 'composite'
            WHEN data_type LIKE 'ENUM%' THEN 'enum' ELSE 'base' END AS type_kind,
       CAST(NULL AS VARCHAR) AS base_type, CAST(NULL AS VARCHAR) AS element_kind, is_nullable,
       column_default, FALSE AS is_generated, CAST(NULL AS VARCHAR) AS collation_name,
       CAST(NULL AS VARCHAR) AS character_set
FROM duckdb_columns()
WHERE database_name = current_database() AND NOT internal AND schema_name IN :schemas
ORDER BY schema_name, table_name, column_index
