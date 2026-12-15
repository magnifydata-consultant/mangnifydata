-- query: session_encrypted
-- Whether THIS session is encrypted (TLS) -- 'prefer' can silently fall back to plain.
SELECT COALESCE((SELECT s.ssl FROM pg_catalog.pg_stat_ssl s WHERE s.pid = pg_catalog.pg_backend_pid()), FALSE) AS encrypted
