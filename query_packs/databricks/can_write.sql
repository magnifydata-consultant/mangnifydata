-- query: can_write
-- params: schemas
-- MODIFY on a table of the scope (granted to this user directly).
SELECT (SELECT COUNT(*) FROM information_schema.table_privileges
        WHERE grantee = current_user() AND table_schema IN :schemas AND privilege_type IN ('MODIFY', 'ALL PRIVILEGES')) > 0 AS can_write,
       CASE WHEN (SELECT COUNT(*) FROM information_schema.table_privileges
                  WHERE grantee = current_user() AND table_schema IN :schemas
                    AND privilege_type IN ('MODIFY', 'ALL PRIVILEGES')) > 0
            THEN 'the user can modify tables of the scope'
            ELSE 'read-only in the scope (privileges through groups are not listed here)' END AS reason
