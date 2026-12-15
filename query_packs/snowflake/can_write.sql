-- query: can_write
-- params: schemas
-- Whether the current role holds a write privilege on a table of the scope.
SELECT (SELECT COUNT(*) FROM information_schema.table_privileges
        WHERE grantee = CURRENT_ROLE() AND table_schema IN :schemas
          AND privilege_type IN ('INSERT', 'UPDATE', 'DELETE', 'TRUNCATE')) > 0 AS can_write,
       CASE WHEN (SELECT COUNT(*) FROM information_schema.table_privileges
                  WHERE grantee = CURRENT_ROLE() AND table_schema IN :schemas
                    AND privilege_type IN ('INSERT', 'UPDATE', 'DELETE', 'TRUNCATE')) > 0
            THEN 'the role can insert, update or delete in tables of the scope'
            ELSE 'read-only in the scope' END AS reason
