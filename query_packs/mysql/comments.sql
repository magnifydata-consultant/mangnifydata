-- query: comments
-- params: schemas
-- Table comments (column_name NULL) and column comments; MySQL stores "no comment" as an empty string.
SELECT schema_name, table_name, column_name, comment FROM (
  SELECT t.TABLE_SCHEMA AS schema_name, t.TABLE_NAME AS table_name, CAST(NULL AS CHAR) AS column_name,
         t.TABLE_COMMENT AS comment, 0 AS ord
  FROM information_schema.TABLES t
  WHERE t.TABLE_SCHEMA IN :schemas AND t.TABLE_TYPE = 'BASE TABLE' AND t.TABLE_COMMENT <> ''
  UNION ALL
  SELECT c.TABLE_SCHEMA, c.TABLE_NAME, c.COLUMN_NAME, c.COLUMN_COMMENT, c.ORDINAL_POSITION
  FROM information_schema.COLUMNS c
  WHERE c.TABLE_SCHEMA IN :schemas AND c.COLUMN_COMMENT <> ''
) x
ORDER BY schema_name, table_name, ord
