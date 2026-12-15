#!/usr/bin/env python3
"""OPEN EVERY PAGE of the open edition on a fresh database.

Two uses, one walker:
  * the release gate -- make_open_source.py runs it on the GENERATED open tree (its own open schema);
  * the main app's test (tests/test_612_open_edition_tables.py) -- runs the MAIN app as the open edition with
    `--drop-fullver-tables`: the full schema is built, then every editions.FULLVER_TABLES table is dropped, so the
    database looks like the open edition's and any code that still reads a full-version table fails here.
It:
  1. creates a FRESH PostgreSQL database and builds the schema in it twice (apply_schema.py of the tree);
  2. starts the open app (BYOD_EDITION=open, sign-in off -- the shipped setting) in a child process;
  3. walks the FIRST RUN as a new user would: GET / -> "create your first workspace" -> create it -> Home;
  4. requests every GET page that needs no id; then, when a source is given (--source-url), registers it, runs
     discovery and requests every page whose ids it can fill from what discovery wrote (connection, table, column);
  5. fails on ANY server error (5xx) or an exception, naming each page and the error's last line.
The database is dropped afterwards. Exit 0 = every page opened; 1 = a page failed; 2 = could not run (loud).

Usage: open_page_walk.py <tree> [--drop-fullver-tables] [--source-url postgresql://u:p@host:port/db --source-schema s]
Needs: BYOD_DB_HOST/PORT/USER/PASSWORD of a PostgreSQL where it may create and drop a database.
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import uuid

CHILD = r'''
import json, os, re, sys, traceback
sys.path.insert(0, os.path.join(os.getcwd(), "ui")); sys.path.insert(0, os.getcwd())
import editions
assert editions.IS_OPEN, "the walk must run as the open edition"
import app as A
A.app.config["PROPAGATE_EXCEPTIONS"] = False
A.app.testing = False
c = A.app.test_client()
res = {"first_run": [], "pages": [], "skipped": [], "data": {}}
errors = []
import logging
class Grab(logging.Handler):
    def emit(self, rec):
        if rec.exc_info:
            e = rec.exc_info[1]
            errors.append(f"{type(e).__name__}: " + ((str(getattr(e, "orig", None) or e)).strip().splitlines() or [""])[0])
A.app.logger.addHandler(Grab())

def get(path, bucket):
    n = len(errors)
    try:
        r = c.get(path)
        code = r.status_code
    except Exception as exc:                      # noqa: BLE001 -- the gate reports, it does not hide
        code, errors_ = 599, None
        errors.append(f"{type(exc).__name__}: {exc}".splitlines()[0])
    err = errors[n] if len(errors) > n else ""
    res[bucket].append({"path": path, "status": code, "error": err,
                        "location": (r.headers.get("Location") if code in (301, 302, 303) else None) if code != 599 else None})
    return code

# 3. the first run
get("/", "first_run")
page = c.get("/workspaces/new")
res["first_run"].append({"path": "/workspaces/new", "status": page.status_code, "error": "", "location": None})
tok = re.search(r'name="_csrf" value="([^"]+)"', page.get_data(as_text=True))
if not tok:
    print(json.dumps({"fatal": "the first-run page offers no form to create a workspace"})); sys.exit(0)
tok = tok.group(1)
r = c.post("/workspaces/new", data={"_csrf": tok, "name": "Page walk", "time_zone": ""}, headers={"X-CSRF-Token": tok})
res["first_run"].append({"path": "POST /workspaces/new", "status": r.status_code, "error": "",
                         "location": r.headers.get("Location")})
get("/", "first_run")

import database
tenant = database.fetch_one("SELECT tenant_id FROM tenant_metadata ORDER BY created_at DESC LIMIT 1")["tenant_id"]

def no_arg_pages():
    for rule in A.app.url_map.iter_rules():
        if "GET" in rule.methods and not rule.arguments and not rule.rule.startswith("/static"):
            yield rule.rule

SKIP = {"/logout"}                                   # ends the session: walked last, on purpose
for p in sorted(set(no_arg_pages()) - SKIP):
    get(p, "pages")

# 4. with data: a real source, discovered
src = os.environ.get("WALK_SOURCE_URL")
if src:
    from urllib.parse import urlparse
    u = urlparse(src)
    import connections, asset_building
    cid = None
    try:
        cid = connections.create_connection(tenant, "local-admin", name="Walk source", engine="postgresql",
            host=u.hostname, port=u.port or 5432, database_name=u.path.lstrip("/"),
            schema=os.environ.get("WALK_SOURCE_SCHEMA") or "public", tls=None, test=False,
            credential={"username": u.username, "password": u.password})["connection_id"]
    except Exception as exc:                          # noqa: BLE001
        res["data"]["register_error"] = f"{type(exc).__name__}: {exc}"
    try:
        asset_building.build_source_connection(cid, expected_tenant_id=tenant)
    except Exception as exc:                          # noqa: BLE001
        res["data"]["discovery_error"] = f"{type(exc).__name__}: {exc}".splitlines()[0]
    tid = database.fetch_one("SELECT table_id FROM table_metadata WHERE connection_id = :c ORDER BY table_name LIMIT 1", {"c": cid})
    col = database.fetch_one("SELECT c.column_name FROM column_metadata c JOIN table_metadata t ON t.table_id = c.table_id "
                             "WHERE t.connection_id = :c ORDER BY c.table_id, c.ordinal_position LIMIT 1", {"c": cid})
    rel = database.fetch_one("SELECT relationship_id FROM table_relationship_metadata LIMIT 1")
    fill = {"connection_id": cid, "tenant_id": tenant, "table_id": tid and tid["table_id"],
            "column_name": col and col["column_name"], "relationship_id": rel and rel["relationship_id"]}
    res["data"]["tables"] = database.fetch_one("SELECT COUNT(*) AS n FROM table_metadata WHERE connection_id = :c", {"c": cid})["n"]
    for p in sorted(set(no_arg_pages()) - SKIP):
        get(p, "pages")
    for rule in A.app.url_map.iter_rules():
        if "GET" not in rule.methods or not rule.arguments or rule.rule.startswith("/static"):
            continue
        vals = {a: fill.get(a) for a in rule.arguments}
        if all(v is not None for v in vals.values()):
            path = rule.rule
            for a, v in vals.items():
                path = re.sub(r"<(?:[^:<>]+:)?%s>" % a, str(v), path)
            get(path, "pages")
        else:
            res["skipped"].append(rule.rule)
get("/logout", "pages")
print("WALK_JSON " + json.dumps(res))
'''


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("tree")
    ap.add_argument("--source-url")
    ap.add_argument("--source-schema", default="public")
    ap.add_argument("--keep-db", action="store_true")
    ap.add_argument("--drop-fullver-tables", action="store_true",
                    help="main-app use: after the full schema, drop every editions.FULLVER_TABLES table")
    a = ap.parse_args(argv)
    tree = os.path.abspath(a.tree)
    if not os.path.exists(os.path.join(tree, "ui", "app.py")):
        print(f"page walk: {tree} has no ui/app.py"); return 2
    import psycopg2
    host = os.environ.get("BYOD_DB_HOST", "localhost"); port = int(os.environ.get("BYOD_DB_PORT", "5432"))
    user = os.environ.get("BYOD_DB_USER", "byod"); pw = os.environ.get("BYOD_DB_PASSWORD", "")
    db = "byod_open_walk_" + uuid.uuid4().hex[:8]
    try:
        admin = psycopg2.connect(host=host, port=port, user=user, password=pw, dbname="postgres")
    except Exception as exc:  # noqa: BLE001
        print(f"page walk: cannot reach PostgreSQL to make a fresh database ({exc})"); return 2
    admin.autocommit = True
    admin.cursor().execute(f'CREATE DATABASE "{db}"')
    # since C2 a discovery run in the open edition also LANDS the data -- into a scratch folder, never
    # the code tree (the walk once left byod_data/*.parquet beside the code, and a release zip carried them)
    data_dir = tempfile.mkdtemp(prefix="page_walk_data_")
    env = dict(os.environ, BYOD_DB_NAME=db, BYOD_EDITION="open", BYOD_AUTH_DISABLED="true", BYOD_UI_EXPLORER="true",
               PYTHONDONTWRITEBYTECODE="1", BYOD_LOCAL_DATA_BASE=data_dir)
    if len(env.get("SECRET_KEY", "")) < 32:                # a walk-only session key, never a deployment's
        env["SECRET_KEY"] = "page-walk-only-" + uuid.uuid4().hex + uuid.uuid4().hex
    env.pop("BYOD_BACKEND_PATH", None)
    env["BYOD_BACKEND_PATH"] = tree
    if a.source_url:
        env["WALK_SOURCE_URL"] = a.source_url; env["WALK_SOURCE_SCHEMA"] = a.source_schema
    try:
        for i in (1, 2):                                   # the schema must build twice on a fresh database
            r = subprocess.run([sys.executable, "apply_schema.py"], cwd=tree, env=env, capture_output=True, text=True)
            if r.returncode != 0:
                print(f"page walk: the open schema did not build (run {i}):\n{(r.stdout + r.stderr)[-2000:]}"); return 2
        if a.drop_fullver_tables:
            sys.path.insert(0, tree)
            import editions
            with psycopg2.connect(host=host, port=port, user=user, password=pw, dbname=db) as cn:
                cn.cursor().execute("DROP TABLE IF EXISTS " + ", ".join(sorted(editions.FULLVER_TABLES)) + " CASCADE")
        r = subprocess.run([sys.executable, "-c", CHILD], cwd=tree, env=env, capture_output=True, text=True, timeout=1800)
        line = next((ln for ln in r.stdout.splitlines() if ln.startswith("WALK_JSON ")), None)
        if not line:
            print("page walk: the open app did not run:\n" + (r.stdout + r.stderr)[-3000:]); return 2
        res = json.loads(line[len("WALK_JSON "):])
    finally:
        if not a.keep_db:
            admin.cursor().execute(f"SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = '{db}'")
            admin.cursor().execute(f'DROP DATABASE IF EXISTS "{db}"')
        admin.close()
        shutil.rmtree(data_dir, ignore_errors=True)   # what the walk landed goes with it

    bad, shown = [], set()
    for p in res["first_run"] + res["pages"]:
        if (p["status"] >= 500 or p["error"]) and (p["path"], p["error"]) not in shown:
            shown.add((p["path"], p["error"])); bad.append(p)
    seen = {}
    for p in res["pages"]:
        seen[p["path"]] = p
    res["opened"] = len(seen)
    print(f"page walk: first run {[(p['path'], p['status']) for p in res['first_run']]}")
    print(f"page walk: {len(seen)} pages opened, {len(res['skipped'])} skipped (need an id the walk has no value for)")
    if res.get("data"):
        print(f"page walk: with data -- {json.dumps(res['data'])}")
    for p in bad:
        print(f"  FAILED {p['status']} {p['path']}: {p['error']}")
    print("WALK_RESULT " + json.dumps({"failed": [f"{p['status']} {p['path']}: {p['error']}" for p in bad],
                                       "opened": len(seen), "skipped": res["skipped"], "data": res.get("data", {}),
                                       "first_run": [[p["path"], p["status"]] for p in res["first_run"]]}))
    if res["first_run"] and not any(p["path"] == "POST /workspaces/new" and p["status"] == 302 for p in res["first_run"]):
        print("  FAILED the first run did not create a workspace"); return 1
    if res.get("data", {}).get("discovery_error") or res.get("data", {}).get("register_error"):
        print("  FAILED discovery on the open edition"); return 1
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
