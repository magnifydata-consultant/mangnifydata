-- query: can_write
-- params: schemas
-- Whether this login can change anything in the scope (a SOURCE login should be read-only).
SELECT (r.rolsuper OR w.tables OR w.create_schema) AS can_write,
       CASE WHEN r.rolsuper THEN 'the login is a superuser'
            WHEN w.tables THEN 'the login can insert, update or delete in tables of the scope'
            WHEN w.create_schema THEN 'the login can create objects in the scope'
            ELSE 'read-only in the scope' END AS reason
FROM pg_catalog.pg_roles r
CROSS JOIN (
  SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
                 WHERE n.nspname IN :schemas AND c.relkind IN ('r', 'p')
                   AND pg_catalog.has_table_privilege(c.oid, 'INSERT, UPDATE, DELETE, TRUNCATE')) AS tables,
         EXISTS (SELECT 1 FROM pg_catalog.pg_namespace n
                 WHERE n.nspname IN :schemas AND pg_catalog.has_schema_privilege(n.oid, 'CREATE')) AS create_schema
) w
WHERE r.rolname = current_user
