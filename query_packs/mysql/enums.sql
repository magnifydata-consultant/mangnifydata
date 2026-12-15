-- query: enums
-- params: schemas
-- ENUM columns with their values in the declared order, read from COLUMN_TYPE ("enum('a','b')"). A value
-- that itself contains "','" would be split -- recorded as a known limit.
SELECT c.TABLE_SCHEMA AS schema_name, c.TABLE_NAME AS table_name, c.COLUMN_NAME AS column_name,
       'enum' AS type_name,
       REPLACE(REPLACE(SUBSTRING(c.COLUMN_TYPE, 7, CHAR_LENGTH(c.COLUMN_TYPE) - 8),
                       CONCAT(CHAR(39), ',', CHAR(39)), ', '),
               CONCAT(CHAR(39), CHAR(39)), CHAR(39)) AS allowed_values
FROM information_schema.COLUMNS c
WHERE c.TABLE_SCHEMA IN :schemas AND c.DATA_TYPE = 'enum'
ORDER BY c.TABLE_SCHEMA, c.TABLE_NAME, c.ORDINAL_POSITION
