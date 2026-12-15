-- query: columns
-- params: schemas
-- Every column of every table and view in the scope. data_type is COLUMN_TYPE ("decimal(5,4) unsigned");
-- column_default is written the way SHOW CREATE TABLE writes it; character_set / collation_name only where
-- SHOW CREATE TABLE writes them on the column. CHAR(39) is a quote, CHAR(92) a backslash -- the same under any
-- sql_mode.
SELECT c.TABLE_SCHEMA AS schema_name, c.TABLE_NAME AS table_name, c.COLUMN_NAME AS column_name,
       c.ORDINAL_POSITION AS ordinal_position, c.COLUMN_TYPE AS data_type,
       CASE WHEN c.DATA_TYPE = 'enum' THEN 'enum' ELSE 'base' END AS type_kind,
       CAST(NULL AS CHAR) AS base_type, CAST(NULL AS CHAR) AS element_kind,
       (c.IS_NULLABLE = 'YES') AS is_nullable,
       CASE WHEN c.COLUMN_DEFAULT IS NULL THEN NULL
            WHEN c.EXTRA LIKE '%DEFAULT_GENERATED%' THEN
                 CONCAT(CASE WHEN UPPER(c.COLUMN_DEFAULT) REGEXP '^CURRENT_TIMESTAMP([(][0-9]+[)])?$'
                             THEN c.COLUMN_DEFAULT ELSE CONCAT('(', c.COLUMN_DEFAULT, ')') END,
                        CASE WHEN c.EXTRA LIKE '%on update %'
                             THEN CONCAT(' ON UPDATE ', SUBSTRING(c.EXTRA, LOCATE('on update ', c.EXTRA) + 10))
                             ELSE '' END)
            WHEN c.DATA_TYPE = 'bit' THEN c.COLUMN_DEFAULT
            ELSE CONCAT(CHAR(39),
                        REPLACE(REPLACE(c.COLUMN_DEFAULT, CHAR(92), CONCAT(CHAR(92), CHAR(92))),
                                CHAR(39), CONCAT(CHAR(39), CHAR(39))),
                        CHAR(39)) END AS column_default,
       (c.GENERATION_EXPRESSION IS NOT NULL AND c.GENERATION_EXPRESSION <> '') AS is_generated,
       CASE WHEN c.COLLATION_NAME IS NULL OR t.TABLE_TYPE = 'VIEW' THEN NULL
            WHEN c.CHARACTER_SET_NAME <> tc.CHARACTER_SET_NAME THEN c.COLLATION_NAME
            WHEN c.COLLATION_NAME <> cs.DEFAULT_COLLATE_NAME THEN c.COLLATION_NAME END AS collation_name,
       CASE WHEN c.CHARACTER_SET_NAME IS NULL OR t.TABLE_TYPE = 'VIEW' THEN NULL
            WHEN c.CHARACTER_SET_NAME <> tc.CHARACTER_SET_NAME THEN c.CHARACTER_SET_NAME END AS character_set
FROM information_schema.COLUMNS c
JOIN information_schema.TABLES t ON t.TABLE_SCHEMA = c.TABLE_SCHEMA AND t.TABLE_NAME = c.TABLE_NAME
LEFT JOIN information_schema.COLLATION_CHARACTER_SET_APPLICABILITY tc ON tc.COLLATION_NAME = t.TABLE_COLLATION
LEFT JOIN information_schema.CHARACTER_SETS cs ON cs.CHARACTER_SET_NAME = c.CHARACTER_SET_NAME
WHERE c.TABLE_SCHEMA IN :schemas AND t.TABLE_TYPE IN ('BASE TABLE', 'VIEW')
ORDER BY c.TABLE_SCHEMA, c.TABLE_NAME, c.ORDINAL_POSITION
