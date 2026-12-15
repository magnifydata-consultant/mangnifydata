-- query: can_write
-- params: schemas
-- MagnifyData opens a SQLite file READ-ONLY (mode=ro).
SELECT 0 AS can_write, 'read-only in the scope (the file is opened read-only)' AS reason
