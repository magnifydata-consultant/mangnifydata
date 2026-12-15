-- query: session_encrypted
-- status answer: nonempty
-- Whether THIS session is encrypted (TLS): the session's Ssl_cipher -- empty = not encrypted.
-- (.7): SHOW SESSION STATUS needs no privilege (performance_schema.session_status does
-- TiDB refused it to a plain reader), and MariaDB / TiDB answer it too.
SHOW SESSION STATUS LIKE 'Ssl_cipher'
