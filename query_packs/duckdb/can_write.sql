-- query: can_write
-- params: schemas
-- A local DuckDB file is opened READ-ONLY by MagnifyData; MotherDuck answers from its own access mode.
SELECT (current_setting('access_mode') = 'read_write') AS can_write,
       CASE WHEN current_setting('access_mode') = 'read_only' THEN 'read-only in the scope (the file is opened read-only)'
            ELSE 'the connection may write' END AS reason
