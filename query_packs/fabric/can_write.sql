-- query: can_write
-- params: schemas
SELECT CAST(CASE WHEN EXISTS (SELECT 1 FROM sys.schemas s WHERE s.name IN :schemas
                               AND (HAS_PERMS_BY_NAME(s.name, 'SCHEMA', 'INSERT') = 1
                                    OR HAS_PERMS_BY_NAME(s.name, 'SCHEMA', 'DELETE') = 1)) THEN 1 ELSE 0 END AS BIT) AS can_write,
       CASE WHEN EXISTS (SELECT 1 FROM sys.schemas s WHERE s.name IN :schemas
                         AND (HAS_PERMS_BY_NAME(s.name, 'SCHEMA', 'INSERT') = 1
                              OR HAS_PERMS_BY_NAME(s.name, 'SCHEMA', 'DELETE') = 1))
            THEN 'the login can insert or delete in the scope' ELSE 'read-only in the scope' END AS reason
