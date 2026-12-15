-- query: session_encrypted
SELECT CAST(CASE WHEN encrypt_option = 'TRUE' THEN 1 ELSE 0 END AS BIT) AS encrypted
FROM sys.dm_exec_connections WHERE session_id = @@SPID
