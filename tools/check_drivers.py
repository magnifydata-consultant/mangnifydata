"""
tools/check_drivers.py -- (.1, digest rules 58 and 59). Shows, for THIS installation, whether
every database, file format and file location MagnifyData offers has its library -- one row each, with the version.

Plain words: run it after every deploy that rebuilt an image. A row "MISSING" means the image does not have what that
connection needs (the old image is still running, or the library is missing from the requirement files).

Usage (from the backend folder):
    docker compose exec app python tools/check_drivers.py
    docker compose exec ui python /app/tools/check_drivers.py        (the UI container runs backend code too)
Exit code 0 = everything offered can load; 1 = at least one row is MISSING.
"""
from __future__ import annotations

import os
import sys

# runnable as a plain script from any folder and in either container: put the backend folder on the path itself
# (auth.py relied on app.py for this and could not run as documented)
_BACKEND = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _BACKEND not in sys.path:
    sys.path.insert(0, _BACKEND)

import warnings  # noqa: E402

warnings.filterwarnings("ignore")  # a library's own import-time warnings are not this check's business

from engines import drivers  # noqa: E402


def main() -> int:
    rows = drivers.report()
    width = max(len(r["name"]) for r in rows)
    kind_width = max(len(r["kind"]) for r in rows)
    print(f"{'Kind':<{kind_width}}  {'Name':<{width}}  Status   Library")
    for r in rows:
        status = "ok     " if r["ok"] else "MISSING"
        detail = r["libraries"] if r["ok"] else r["problem"]
        print(f"{r['kind']:<{kind_width}}  {r['name']:<{width}}  {status}  {detail}")
    missing = [r for r in rows if not r["ok"]]
    print()
    if missing:
        print(f"{len(missing)} of {len(rows)} cannot load here -- see the rows marked MISSING.")
        return 1
    print(f"All {len(rows)} offered databases, file formats and file locations can load here.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
