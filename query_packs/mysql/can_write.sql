-- query: can_write
-- params: schemas
-- Whether this login can change anything in the scope. Privileges that come only through a ROLE are not
-- listed in these information_schema tables, so a login with write rights through a role reads as read-only.
SELECT (g.global_w OR g.schema_w OR g.table_w) AS can_write,
       CASE WHEN g.global_w THEN 'the login has write privileges on every database'
            WHEN g.schema_w THEN 'the login can write in the scope'
            WHEN g.table_w THEN 'the login can write in some tables of the scope'
            ELSE 'read-only in the scope (privileges granted through roles are not visible here)' END AS reason
FROM (
  SELECT EXISTS (SELECT 1 FROM information_schema.USER_PRIVILEGES p
                 WHERE p.GRANTEE = CONCAT(CHAR(39), SUBSTRING_INDEX(CURRENT_USER(), '@', 1), CHAR(39), '@',
                                          CHAR(39), SUBSTRING_INDEX(CURRENT_USER(), '@', -1), CHAR(39))
                   AND p.PRIVILEGE_TYPE IN ('INSERT', 'UPDATE', 'DELETE', 'CREATE', 'DROP', 'ALTER')) AS global_w,
         EXISTS (SELECT 1 FROM information_schema.SCHEMA_PRIVILEGES p
                 WHERE p.GRANTEE = CONCAT(CHAR(39), SUBSTRING_INDEX(CURRENT_USER(), '@', 1), CHAR(39), '@',
                                          CHAR(39), SUBSTRING_INDEX(CURRENT_USER(), '@', -1), CHAR(39))
                   AND p.TABLE_SCHEMA IN :schemas
                   AND p.PRIVILEGE_TYPE IN ('INSERT', 'UPDATE', 'DELETE', 'CREATE', 'DROP', 'ALTER')) AS schema_w,
         EXISTS (SELECT 1 FROM information_schema.TABLE_PRIVILEGES p
                 WHERE p.GRANTEE = CONCAT(CHAR(39), SUBSTRING_INDEX(CURRENT_USER(), '@', 1), CHAR(39), '@',
                                          CHAR(39), SUBSTRING_INDEX(CURRENT_USER(), '@', -1), CHAR(39))
                   AND p.TABLE_SCHEMA IN :schemas
                   AND p.PRIVILEGE_TYPE IN ('INSERT', 'UPDATE', 'DELETE', 'CREATE', 'DROP', 'ALTER')) AS table_w
) g
