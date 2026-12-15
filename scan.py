"""(Scan 1.0 build 3, phase 4i part b): one command for a whole scan.

Plain words: give it a database to read -- it creates the workspace (or uses one), registers the connection (the
password is asked for, never typed on the command line), reads the structure, profiles the data, finds relationships
by matching values, measures the joins, collects the evidence, raises the questions, writes every document and the
Scan report. No AI: every step here is deterministic (the AI options are chosen afterwards, AI Configuration).

    python scan.py --admin you@example.com --workspace "Sales scan" --engine postgresql --host db.example.com \
                   --database sales --schema public --user reader [--port 5432] [--out exports/scan] [--by mustafa]
    python scan.py --admin you@example.com --tenant-id tenant_sales --connection-id conn_x      (scan again)

The password: typed when asked, or piped on standard input with --password-stdin. Each step's output goes to
<out>/scan_log.txt; the screen shows one line per step. Exit: 0 report written, every step fine; 1 report written,
some step did not finish (named -- the documents say what could not be assessed); 2 nothing scanned (refused input,
the connection does not work, or no table found).
"""
from __future__ import annotations

import argparse
import getpass
import os
import subprocess
import sys
import time
from typing import List, Optional

import database

HERE = os.path.dirname(os.path.abspath(__file__))

# The deterministic pipeline, in order (the Synthea run book, without the AI steps and without landing).
STEPS = [
    ("Reading the structure and profiling", ["flow_controller.py", "--tenant-id", "{t}", "--scope", "sources",
                                             "--skip-ingestion", "--connection-id", "{c}"]),
    ("Profiling the rows", ["profiling.py", "--tenant-id", "{t}", "--connection-id", "{c}"]),
    ("Preparing the governed context", ["update_ai_layer.py", "--tenant-id", "{t}", "--compile-only"]),
    ("Finding relationships by matching values", ["find_value_links.py", "find", "--tenant-id", "{t}",
                                                  "--connection-id", "{c}"]),
    ("Measuring the joins", ["join_measurement.py", "--tenant-id", "{t}", "--connection-id", "{c}"]),
    ("Collecting the source's own evidence", ["source_evidence.py", "collect", "--tenant-id", "{t}",
                                              "--connection-id", "{c}"]),
    ("Deciding column roles from the evidence", ["evidence_roles.py", "apply", "--tenant-id", "{t}"]),
    ("Raising the questions the evidence raises", ["question_rules.py", "raise", "--tenant-id", "{t}",
                                                   "--connection-id", "{c}", "--yes"]),
]


def _run(label: str, argv: List[str], log) -> bool:
    start = time.time()
    log.write(f"\n===== {label}: {' '.join(argv)}\n")
    log.flush()
    r = subprocess.run([sys.executable] + argv, cwd=HERE, stdout=log, stderr=subprocess.STDOUT, text=True)
    ok = r.returncode == 0
    print(f"  {'done' if ok else 'NOT FINISHED'}  {label} ({time.time() - start:.0f} s)"
          + ("" if ok else " -- see scan_log.txt"))
    return ok


def _tables(connection_id: str) -> int:
    r = database.fetch_one("SELECT count(*) AS n FROM table_metadata WHERE connection_id = :c AND active_flag IS TRUE",
                           {"c": connection_id})
    return int(r["n"]) if r else 0


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Scan one database: workspace, connection, evidence, documents, report.")
    ap.add_argument("--admin", required=True, help="an administrator's email (workspaces and connections are theirs)")
    ap.add_argument("--workspace", help="a NEW workspace with this name (or --tenant-id for an existing one)")
    ap.add_argument("--tenant-id", help="an existing workspace")
    ap.add_argument("--time-zone", default=None, help="for a new workspace, e.g. Asia/Karachi")
    ap.add_argument("--connection-id", help="scan this existing connection again (no new connection is made)")
    ap.add_argument("--engine", help="the database type, e.g. postgresql, mysql, sqlserver, oracle, sqlite")
    ap.add_argument("--name", help="the connection's name (default: the database name)")
    ap.add_argument("--host")
    ap.add_argument("--port", type=int)
    ap.add_argument("--database")
    ap.add_argument("--schema", help="the scope (schema) to read")
    ap.add_argument("--user")
    ap.add_argument("--password-stdin", action="store_true", help="read the password from standard input")
    ap.add_argument("--tls", default=None, help="the connection's TLS mode, e.g. require (default: the engine's)")
    ap.add_argument("--out", default=None, help="the report folder (default: exports/scan_<workspace id>)")
    ap.add_argument("--by", default=None, help="who ran the scan (kept with each document version)")
    ap.add_argument("--formats", default="html,pdf,docx,md")
    a = ap.parse_args(argv)

    import connections
    import workspaces
    if bool(a.workspace) == bool(a.tenant_id):
        print("Give --workspace NAME (a new workspace) or --tenant-id ID (an existing one) -- one of them.")
        return 2
    if not a.connection_id and not (a.engine and a.database):
        print("Give the database to scan (--engine and --database, with --host / --user for a server), or "
              "--connection-id to scan an existing connection again.")
        return 2
    try:
        tenant_id = a.tenant_id or workspaces.create_workspace(a.workspace, a.admin, time_zone=a.time_zone)
    except (ValueError, PermissionError) as exc:
        print(f"Not scanned: {exc}")
        return 2
    if a.tenant_id and not database.fetch_one("SELECT 1 AS x FROM tenant_metadata WHERE tenant_id = :t", {"t": tenant_id}):
        print(f"Not scanned: there is no workspace '{tenant_id}' (python workspaces.py list).")
        return 2
    print(f"Workspace: {tenant_id}")

    connection_id = a.connection_id
    if not connection_id:
        credential = {}
        if a.user:
            credential["username"] = a.user
            pw = sys.stdin.readline().rstrip("\r\n") if a.password_stdin else getpass.getpass(f"Password for {a.user}: ")
            if pw:
                credential["password"] = pw
        try:
            r = connections.create_connection(tenant_id, a.admin, name=a.name or a.database, engine=a.engine,
                                              host=a.host, port=a.port, database_name=a.database, schema=a.schema,
                                              tls=a.tls, test=True, credential=credential)
        except PermissionError as exc:
            print(f"Not scanned: {exc}")
            return 2
        except ValueError as exc:
            print(f"Not scanned: the connection was refused -- {exc}")
            return 2
        connection_id = r["connection_id"]
        test = r.get("test") or {}
        if test and not test.get("ok", True):
            print(f"Not scanned: the connection {connection_id} was saved but does not work -- "
                  f"{test.get('message') or 'see Connections'}.")
            return 2
    print(f"Connection: {connection_id}")

    out = a.out or os.path.join("exports", f"scan_{tenant_id}")
    os.makedirs(out, exist_ok=True)
    failed = []
    with open(os.path.join(out, "scan_log.txt"), "a", encoding="utf-8") as log:
        for label, args in STEPS:
            if not _run(label, [x.format(t=tenant_id, c=connection_id) for x in args], log):
                failed.append(label)
            if label.startswith("Reading") and not _tables(connection_id):
                print("Not scanned: no table was found in that database and scope -- check --schema and the "
                      "login's rights to read.")
                return 2
        import scan_report
        print("  ...    Writing the documents and the report")
        r = scan_report.build(tenant_id, out, by=a.by, formats=tuple(x for x in a.formats.split(",") if x))
        # the question register gathers every document's questions once they exist; SAR-08 is written again from it
        _run("Gathering every document's questions", ["question_register.py", "--tenant-id", tenant_id, "--backfill"],
             log)
        r = scan_report.build(tenant_id, out, by=a.by, formats=tuple(x for x in a.formats.split(",") if x))
    for p in r["problems"]:
        failed.append(f"{p['document_id']} ({p['connection_id'] or 'workspace'})")
    print(f"Report: {os.path.join(out, 'index.html')} -- open it in a browser (also in the app: Documents -> Scan report).")
    if failed:
        print("Not finished: " + "; ".join(failed) + ". The report says what could not be assessed.")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
