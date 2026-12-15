"""(.1, digest) -- which Python package each thing the registry OFFERS needs, and a
check of what is really importable in THIS installation.

Plain words: every database, file format and file location MagnifyData offers needs a library. offered Oracle
through python-oracledb, but the library was in no requirements file -- it worked in the build sandbox only because it
had been installed there by hand, so Oracle could not connect on any real install (the trap again).
This map names the library for each offered item, so a test can check the requirement FILES name it (in both folders),
and `tools/check_drivers.py` can show, after a deploy, that the rebuilt image really has it (digest).

A registry entry with a driver missing from this map fails the guard test: a new engine, format or location must say
which library it needs before it can be offered.
"""
from __future__ import annotations

import importlib
from typing import Any, Dict, List, Optional, Tuple

# (import name, pip package -- None = part of Python itself, system driver the package needs -- None = none)
Need = Tuple[str, Optional[str], Optional[str]]

ODBC_18 = "ODBC Driver 18 for SQL Server"

# registry Transport.driver -> what it needs
ENGINE_DRIVERS: Dict[str, Need] = {
    "postgresql+psycopg2": ("psycopg2", "psycopg2-binary", None),
    "mysql+pymysql": ("pymysql", "pymysql", None),
    "mssql+pyodbc": ("pyodbc", "pyodbc", ODBC_18),
    "oracle+oracledb": ("oracledb", "oracledb", None),
    "snowflake": ("snowflake.connector", "snowflake-connector-python", None),
    "databricks": ("databricks.sql", "databricks-sql-connector", None),
    "fabric": ("pyodbc", "pyodbc", ODBC_18),
    "duckdb": ("duckdb", "duckdb", None),
    "sqlite": ("sqlite3", None, None),
}

# registry FORMATS id -> what reading it needs (files.py's readers); formats NOT offered are left out
FORMAT_READERS: Dict[str, List[Need]] = {
    "csv": [("csv", None, None)],
    "json": [("json", None, None)],
    "excel": [("openpyxl", "openpyxl", None)],
    "xls": [("xlrd", "xlrd", None)],
    "parquet": [("pyarrow.parquet", "pyarrow", None)],
    "orc": [("pyarrow.orc", "pyarrow", None)],
    "avro": [("fastavro", "fastavro", None)],
    "delta": [("deltalake", "deltalake", None)],
}

# registry LOCATIONS id -> what reaching it needs (files_remote.py's clients)
LOCATION_CLIENTS: Dict[str, List[Need]] = {
    "managed_folder": [],
    "sftp": [("paramiko", "paramiko", None)],
    "s3": [("boto3", "boto3", None)],
    "azure_blob": [("azure.storage.blob", "azure-storage-blob", None), ("azure.identity", "azure-identity", None)],
    "gcs": [("google.cloud.storage", "google-cloud-storage", None)],
}


def packages() -> Dict[str, List[str]]:
    """pip package -> what needs it (plain names), for every package in the three maps."""
    from engines import registry
    out: Dict[str, List[str]] = {}

    def add(need: Need, who: str) -> None:
        if need[1]:
            out.setdefault(need[1], []).append(who)

    for e in registry.all_engines():
        need = ENGINE_DRIVERS.get(e.transport.driver)
        if need:
            add(need, e.name)
    for fid, needs in FORMAT_READERS.items():
        for n in needs:
            add(n, f"{fid} files")
    for lid, needs in LOCATION_CLIENTS.items():
        for n in needs:
            add(n, registry.LOCATIONS[lid].name if lid in registry.LOCATIONS else lid)
    return out


def _version(package: Optional[str]) -> Optional[str]:
    if not package:
        return None
    try:
        from importlib.metadata import version
        return version(package)
    except Exception:  # noqa: BLE001 -- unknown distribution name: no version shown, never a failure
        return None


def _system_ok(system: Optional[str], module: Any) -> Tuple[bool, str]:
    if not system:
        return True, ""
    try:
        present = system in module.drivers()
    except Exception:  # noqa: BLE001
        present = False
    return present, "" if present else f"needs the system driver '{system}', which is not installed in this image"


def check(need: Need) -> Dict[str, Any]:
    """One library: importable here? Never raises -- a missing library is a row, not a crash."""
    module_name, package, system = need
    try:
        mod = importlib.import_module(module_name)
    except ImportError as exc:
        missing = getattr(exc, "name", None)
        if missing and (missing == module_name or module_name.startswith(missing + ".")):
            why = f"not installed ({package or module_name})"
        else:  # the package is there but something it loads is not (e.g. pyodbc without unixODBC)
            why = f"installed but cannot load: {str(exc).splitlines()[0][:120]}"
        return {"module": module_name, "package": package, "ok": False, "version": None, "problem": why}
    except Exception as exc:  # noqa: BLE001
        return {"module": module_name, "package": package, "ok": False, "version": None,
                "problem": f"installed but cannot load: {type(exc).__name__}"}
    ok, problem = _system_ok(system, mod)
    return {"module": module_name, "package": package, "ok": ok, "version": _version(package) or "built in",
            "problem": problem}


def report() -> List[Dict[str, Any]]:
    """One row per offered engine, file format and file location: kind, id, name, ok, versions, problem."""
    from engines import registry
    rows: List[Dict[str, Any]] = []

    def row(kind: str, rid: str, name: str, needs: List[Need]) -> None:
        checks = [check(n) for n in needs]
        rows.append({"kind": kind, "id": rid, "name": name, "ok": all(c["ok"] for c in checks),
                     "libraries": ", ".join(f"{c['package'] or c['module']} {c['version']}" for c in checks if c["ok"])
                     or ("nothing extra" if not checks else ""),
                     "problem": "; ".join(c["problem"] for c in checks if c["problem"])})

    for e in registry.all_engines():
        need = ENGINE_DRIVERS.get(e.transport.driver)
        if need is None:
            rows.append({"kind": "database", "id": e.id, "name": e.name, "ok": False, "libraries": "",
                         "problem": f"no library recorded for its driver '{e.transport.driver}'"})
        else:
            row("database", e.id, e.name, [need])
    for fid, f in registry.FORMATS.items():
        if f.status.state == registry.NOT_OFFERED:
            continue
        row("file format", fid, f.name, FORMAT_READERS.get(fid, []))
    for lid, loc in registry.LOCATIONS.items():
        row("file location", lid, loc.name, LOCATION_CLIENTS.get(lid, []))
    return rows
