"""MagnifyData open edition: exit 0 when an active administrator exists, else 1 (used by open_setup)."""
import sys

import database

sys.exit(0 if database.fetch_one("SELECT 1 AS x FROM app_user WHERE role = 'admin' AND active_flag") else 1)
