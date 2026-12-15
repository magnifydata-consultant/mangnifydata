"""
tools/round1_checks.py: the round-1 checklist items a COMMAND can prove, in one run, each ending
PASS / FAIL / SKIPPED with the reason. The items only a person can judge (49, 51, the UI half) are the click list in

Items: 72 (a Delta table sent as a zip), 73 (a connection created from the command line), 67 (plain one-sentence
errors), the golden questions (tools/golden_check.py), and 52 (facts follow your rules) LAST, because it recomputes the
analytical facts (review them afterwards on the Facts page, as item 52 says).

Before running, the stand-ins package's round1 block copies its samples to <backend>/files/round1/ (= /app/files/round1
in the container): returns_delta.zip and sqlite_shop.db.

Usage (from the backend folder):
    docker compose exec -T app python tools/round1_checks.py --tenant-id tenant_demo --admin you@example.com
Exit code 0 = nothing FAILED.
"""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import warnings
from typing import Callable, Dict, List, Tuple

_BACKEND = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _BACKEND not in sys.path:
    sys.path.insert(0, _BACKEND)
warnings.filterwarnings("ignore")

SAMPLES = os.path.join(_BACKEND, "files", "round1")
Result = Tuple[str, str]      # (PASS / FAIL / SKIPPED, one plain line)


def _py(args: List[str], env_extra: Dict[str, str] = None, timeout: int = 900) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env.update(env_extra or {})
    return subprocess.run([sys.executable] + args, cwd=_BACKEND, env=env, capture_output=True, text=True,
                          timeout=timeout)


def item_72_delta_zip(tenant_id: str, admin: str) -> Result:
    import database
    import files
    zip_path = os.path.join(SAMPLES, "returns_delta.zip")
    if not os.path.exists(zip_path):
        return "SKIPPED", f"the sample {zip_path} is missing -- run the round1 block from the stand-ins folder"
    tgt = database.fetch_one("SELECT connection_id FROM connection_metadata WHERE tenant_id = :t AND active_flag = TRUE "
                             "AND connection_role = 'TARGET' ORDER BY connection_id LIMIT 1", {"t": tenant_id})
    if not tgt:
        return "SKIPPED", "no active TARGET connection to name as the landing target"
    name = "Round 1 -- Delta zip (#426)"
    row = database.fetch_one("SELECT connection_id FROM connection_metadata WHERE tenant_id = :t AND type = 'files' "
                             "AND connection_name = :n", {"t": tenant_id, "n": name})
    cid = row["connection_id"] if row else files.create_file_connection(
        tenant_id, admin, name=name, landing_target_id=tgt["connection_id"], landing_schema="round1_check",
        stable_seconds=0)
    f = files.folders(tenant_id, cid)
    for d in (f["inbox"], f["archive"]):           # a clean start every run
        for n in os.listdir(d):
            p = os.path.join(d, n)
            shutil.rmtree(p) if os.path.isdir(p) else os.remove(p)
    shutil.copy(zip_path, os.path.join(f["inbox"], "returns_delta.zip"))
    ex = files.explore(tenant_id, cid)
    tables = {t["table"]: t for t in ex["tables"]}
    t = tables.get("returns_delta")
    archived = any(n.endswith("returns_delta.zip") for n in os.listdir(f["archive"]))
    if t and t["format"]["type"] == "delta" and archived and not ex["unreadable"]:
        return "PASS", (f"returns_delta read as a Delta table ({len(t['columns'])} columns); the zip moved to archive/ "
                        f"(file connection {cid})")
    return "FAIL", f"tables={sorted(tables)} unreadable={ex['unreadable']} zip archived={archived}"


def item_73_create(tenant_id: str, admin: str) -> Result:
    import database
    db = os.path.join(SAMPLES, "sqlite_shop.db")
    if not os.path.exists(db):
        return "SKIPPED", f"the sample {db} is missing -- run the round1 block from the stand-ins folder"
    name = "Round 1 -- SQLite from the command line (#426)"
    row = database.fetch_one("SELECT connection_id FROM connection_metadata WHERE tenant_id = :t AND connection_name = :n",
                             {"t": tenant_id, "n": name})
    if row:   # created by an earlier run: test it again instead of creating a second one
        q = _py(["source.py", "test", "--tenant-id", tenant_id, "--connection-id", row["connection_id"]], timeout=180)
        out = (q.stdout + q.stderr).strip()
        return ("PASS" if q.returncode == 0 and "The connection works" in out else "FAIL"), \
            f"{row['connection_id']} (created by an earlier run) -- {out.splitlines()[0] if out else ''}"
    p = _py(["connections.py", "create", "--tenant-id", tenant_id, "--admin", admin, "--engine", "sqlite",
             "--name", name, "--file", db, "--schema", "main", "--tls", "none"], timeout=180)
    out = (p.stdout + p.stderr).strip()
    if p.returncode == 0 and "Created conn_" in out and "The connection works" in out:
        return "PASS", out.splitlines()[0]
    return "FAIL", out[-400:]


def item_67_plain_errors(tenant_id: str, admin: str) -> Result:
    p = _py(["connections.py", "list", "--tenant-id", tenant_id], {"BYOD_DB_HOST": "magnifydata-no-such-host.invalid"},
            timeout=120)
    out = (p.stdout + p.stderr).strip()
    if "Traceback" in out or "Cannot reach the metadata database at" not in out:
        return "FAIL", f"metadata database unreachable: {out[-400:]}"
    q = _py(["source.py", "catalog", "--tenant-id", tenant_id, "--connection-id", "conn_test_oracle"], timeout=180)
    out2 = (q.stdout + q.stderr).strip()
    if "Traceback" in out2:
        return "FAIL", f"Oracle catalog (stand-in stopped): {out2[-400:]}"
    return "PASS", f"{out.splitlines()[-1]} | Oracle stopped: {out2.splitlines()[-1] if out2 else '(no output)'}"


def golden(tenant_id: str, admin: str) -> Result:
    p = _py([os.path.join("tools", "golden_check.py"), "--tenant-id", tenant_id], timeout=3600)
    out = (p.stdout + p.stderr).strip()
    print(out)
    total = next((ln for ln in out.splitlines() if " correct, " in ln), "")
    if not total:
        return "FAIL", out[-400:]
    return ("PASS" if p.returncode == 0 else "FAIL"), total


def item_52_facts(tenant_id: str, admin: str) -> Result:
    import json
    p = _py(["facts_layer.py", "--tenant-id", tenant_id, "--job", "analytical"], timeout=3600)
    warnings_ = [ln for ln in p.stderr.splitlines() if ln.startswith("WARNING:")]
    try:
        total = json.loads(p.stdout[p.stdout.index("{"):])["total"]
    except (ValueError, KeyError):
        return "FAIL", (p.stdout + p.stderr)[-400:]
    failed = int(total.get("dimensions_failed") or 0)
    if failed == 0 or warnings_:
        return "PASS", (f"dimensions_failed: {failed}" + (f"; {len(warnings_)} WARNING line(s) name them"
                                                         if warnings_ else "") +
                        " -- now review the facts on the Facts page and re-embed (click list)")
    return "FAIL", f"dimensions_failed: {failed} with no WARNING line naming them"


CHECKS: List[Tuple[str, Callable[[str, str], Result]]] = [
    ("72 Delta table as a zip", item_72_delta_zip),
    ("73 Create a connection from the command line", item_73_create),
    ("67 Plain one-sentence errors", item_67_plain_errors),
    ("Golden questions (19)", golden),
    ("52 Facts follow your rules (recomputes facts -- last)", item_52_facts),
]


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="Round 1's command-checkable items, in one run.")
    p.add_argument("--tenant-id", required=True)
    p.add_argument("--admin", required=True)
    p.add_argument("--only", help="run one check, by its number (72, 73, 67, golden, 52)")
    a = p.parse_args(argv)
    rows = []
    for title, fn in CHECKS:
        if a.only and not title.lower().startswith(a.only.lower()):
            continue
        print(f"\n>>> {title}", flush=True)
        try:
            verdict, line = fn(a.tenant_id, a.admin)
        except Exception as exc:  # noqa: BLE001 -- one failing check never stops the others
            verdict, line = "FAIL", f"{type(exc).__name__}: {str(exc).strip().splitlines()[0][:300] if str(exc).strip() else ''}"
        print(f"    {verdict}: {line}", flush=True)
        rows.append((title, verdict, line))
    print("\n================ ROUND 1 -- COMMAND CHECKS ================")
    for title, verdict, line in rows:
        print(f"{verdict:<8} {title}")
    print("\nStill by hand (IMPLEMENTATION.md, 'Round 1 click list'): items 49, 51, the Facts review after 52, the UI half.")
    return 1 if any(v == "FAIL" for _, v, _ in rows) else 0


if __name__ == "__main__":
    sys.exit(main())
