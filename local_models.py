"""(Scan 1.0 build 5): which open-source models this machine can run, for which job.

Plain words: MagnifyData looks at what it can use -- the memory Docker gives it, the processors, the free disk, a
graphics card the setup declared, and whether the model service (Ollama) is running -- and sorts the catalogue's
models for each job (the consultant, answering, search) into "fits", "tight" and "too large", saying why. Nothing is
downloaded here, and a model is "recommended" only after it has been MEASURED on this installation
the best measured model that fits, at RECOMMEND_MIN or above; until then it says "not yet measured" -- the person
chooses. The consultant has no automatic measure (no answer key for business understanding): a person judges it.

    python local_models.py measure --tenant-id tenant_synthea --role answers --tag qwen3:8b
    python local_models.py measure --tenant-id tenant_synthea --role answers            (the workspace's own model)

    python local_models.py scan            the machine and the choices, in plain words
    python local_models.py scan --json     the same as data (for the page)
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional

HERE = os.path.dirname(os.path.abspath(__file__))
CATALOG = os.path.join(HERE, "local_models_catalog.json")
INDEX_DIMENSIONS = 1536          # the search index's vector size (sql/schema.sql); smaller ones are padded (build 6)
RESERVE_GB = 1.5                 # left for MagnifyData itself and its database
MEMINFO = "/proc/meminfo"
CGROUP_LIMITS = ["/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory/memory.limit_in_bytes"]
DEFAULT_OLLAMA = "http://ollama:11434"
_GB = 1024 ** 3


def catalog() -> Dict[str, Any]:
    with open(CATALOG, encoding="utf-8") as f:
        return json.load(f)


# ------------------------------------------------------------------------------------------------ the machine
def memory_gb() -> float:
    """The memory this container may use: the machine's (or Docker Desktop's virtual machine's), or the container's
    own limit when that is smaller."""
    total = None
    try:
        with open(MEMINFO, encoding="utf-8") as f:
            for line in f:
                if line.startswith("MemTotal:"):
                    total = int(line.split()[1]) * 1024
                    break
    except OSError:
        pass
    for path in CGROUP_LIMITS:
        try:
            raw = open(path, encoding="utf-8").read().strip()
        except OSError:
            continue
        if raw.isdigit() and int(raw) < (total or 1 << 62):
            total = int(raw)
    return round((total or 0) / _GB, 1)


def cpus() -> int:
    try:
        n = len(os.sched_getaffinity(0))
    except (AttributeError, OSError):
        n = os.cpu_count() or 1
    try:
        quota, period = open("/sys/fs/cgroup/cpu.max", encoding="utf-8").read().split()
        if quota != "max":
            n = min(n, max(1, int(int(quota) / int(period))))
    except (OSError, ValueError):
        pass
    return n


def disk_free_gb(path: str = "/") -> float:
    try:
        return round(shutil.disk_usage(path).free / _GB, 1)
    except OSError:
        return 0.0


def gpu() -> Optional[str]:
    """A graphics card the setup declared (-Gpu / --gpu sets BYOD_LOCAL_AI_GPU) -- the app's own container cannot see
    the card; the model service uses it."""
    return (os.environ.get("BYOD_LOCAL_AI_GPU") or "").strip().lower() or None


def ollama(url: Optional[str] = None, timeout: int = 3) -> Dict[str, Any]:
    url = (url or os.environ.get("BYOD_OLLAMA_URL") or DEFAULT_OLLAMA).rstrip("/")
    out = {"url": url, "reachable": False, "version": None, "installed": [], "message": ""}
    try:
        with urllib.request.urlopen(url + "/api/version", timeout=timeout) as r:
            out["version"] = json.loads(r.read().decode() or "{}").get("version")
        out["reachable"] = True
        with urllib.request.urlopen(url + "/api/tags", timeout=timeout) as r:
            names = [m.get("name", "") for m in json.loads(r.read().decode() or "{}").get("models", [])]
        out["installed"] = sorted(n[:-len(":latest")] if n.endswith(":latest") else n for n in names if n)
        out["message"] = f"The model service is running (Ollama {out['version']})."
    except (urllib.error.URLError, OSError, ValueError):
        out["message"] = ("The model service is not running -- run the setup with -LocalAI (Windows) or --local-ai; on "
                          "a Mac install Ollama itself and set BYOD_OLLAMA_URL=http://host.docker.internal:11434.")
    return out


def machine() -> Dict[str, Any]:
    return {"memory_gb": memory_gb(), "cpus": cpus(), "gpu": gpu(), "disk_free_gb": disk_free_gb(), "ollama": ollama()}


# ------------------------------------------------------------------------------------------------ fitting
def fit(model: Dict[str, Any], m: Dict[str, Any]) -> Dict[str, str]:
    budget = round(m["memory_gb"] - RESERVE_GB, 1)
    if model["download_gb"] + 1 > m["disk_free_gb"]:
        return {"fit": "too large", "why": f"needs about {model['download_gb']} GB on disk; {m['disk_free_gb']} GB is free"}
    if model["memory_gb"] <= budget * 0.85:
        return {"fit": "fits", "why": f"needs about {model['memory_gb']} GB of memory; about {budget} GB is available"}
    if model["memory_gb"] <= budget:
        return {"fit": "tight", "why": f"needs about {model['memory_gb']} GB of memory; about {budget} GB is available "
                                       f"-- it may be slow or fail when the machine is busy"}
    return {"fit": "too large", "why": f"needs about {model['memory_gb']} GB of memory; about {max(budget, 0)} GB is "
                                      f"available"}


_STATUS_RANK = {"recommended": 0, "measured": 1, "not yet measured": 2, "won't fit": 3}
_FIT_RANK = {"fits": 0, "tight": 1, "too large": 2}


RECOMMEND_MIN = 0.6     # "recommended" needs at least this score -- the best of a bad lot is not


def measured_results() -> Dict[tuple, Dict[str, Any]]:
    """{(tag, role): {score, passed, total, measured_at}} -- the LATEST measurement of each model for each job on this
    installation."""
    try:
        import database
        rows = database.fetch_all("SELECT DISTINCT ON (tag, role) tag, role, score, passed, total, measured_at "
                                  "FROM local_model_measurement ORDER BY tag, role, measured_at DESC")
    except Exception:  # noqa: BLE001 -- before apply_schema: nothing measured
        return {}
    return {(r["tag"], r["role"]): {"score": float(r["score"]), "passed": r["passed"], "total": r["total"],
                                    "measured_at": r["measured_at"]} for r in rows}


def choices(m: Dict[str, Any], measured: Optional[Dict[tuple, Dict[str, Any]]] = None,
            cat: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    cat = cat or catalog()
    measured = measured_results() if measured is None else measured
    installed = set((m.get("ollama") or {}).get("installed") or [])
    roles: Dict[str, List[Dict[str, Any]]] = {}
    for role in cat["roles"]:
        rows = []
        for model in cat["models"]:
            if role not in model["roles"]:
                continue
            f = fit(model, m)
            meas = measured.get((model["tag"], role))
            status = "won't fit" if f["fit"] == "too large" else ("measured" if meas else "not yet measured")
            rows.append({"tag": model["tag"], "name": model["name"], "licence": model["licence"],
                         "memory_gb": model["memory_gb"], "download_gb": model["download_gb"], "fit": f["fit"],
                         "why": f["why"], "installed": model["tag"] in installed, "status": status,
                         "score": meas["score"] if meas else None, "note": model.get("note") or ""})
        best = max((r for r in rows if r["status"] == "measured" and r["score"] >= RECOMMEND_MIN),
                   key=lambda r: r["score"], default=None)
        if best:
            best["status"] = "recommended"
        rows.sort(key=lambda r: (_STATUS_RANK[r["status"]], -(r["score"] or 0), _FIT_RANK[r["fit"]], -r["memory_gb"]))
        roles[role] = rows
    hints = []
    if m["memory_gb"] < 8:
        hints.append(f"Docker Desktop gives MagnifyData about {m['memory_gb']} GB. To run a 4-8B model, raise it under "
                     f"Docker Desktop -> Settings -> Resources (8 GB or more, if the machine has it).")
    if not (m.get("ollama") or {}).get("reachable"):
        hints.append((m.get("ollama") or {}).get("message") or "The model service is not running.")
    if not m.get("gpu"):
        hints.append("No graphics card is used: models run on the processor, so answers take longer.")
    tags = {x["tag"] for x in cat["models"]}
    baselines = [{"tag": t, "role": r, "score": v["score"], "passed": v.get("passed"), "total": v.get("total")}
                 for (t, r), v in sorted(measured.items()) if t not in tags]       # the cloud model, to compare
    return {"machine": m, "roles": roles, "role_words": cat["roles"], "hints": hints, "baselines": baselines,
            "licence_checked": cat.get("licence_checked")}



# ----------------------------------------------------------------------------------------------: download
def chat_endpoint(url: Optional[str] = None) -> str:
    return (url or os.environ.get("BYOD_OLLAMA_URL") or DEFAULT_OLLAMA).rstrip("/") + "/v1/chat/completions"


def _record(tag: str, **f) -> None:
    import database
    database.execute(
        "INSERT INTO local_model_install (tag, status, completed_bytes, total_bytes, size_bytes, message, started_by) "
        "VALUES (:tag, :status, :completed, :total, :size, :message, :by) ON CONFLICT (tag) DO UPDATE SET "
        "status = EXCLUDED.status, completed_bytes = COALESCE(EXCLUDED.completed_bytes, local_model_install.completed_bytes), "
        "total_bytes = COALESCE(EXCLUDED.total_bytes, local_model_install.total_bytes), "
        "size_bytes = COALESCE(EXCLUDED.size_bytes, local_model_install.size_bytes), message = EXCLUDED.message, "
        "started_by = COALESCE(EXCLUDED.started_by, local_model_install.started_by), updated_at = now()",
        {"tag": tag, "status": f.get("status"), "completed": f.get("completed"), "total": f.get("total"),
         "size": f.get("size"), "message": f.get("message"), "by": f.get("by")})


def installs() -> Dict[str, Dict[str, Any]]:
    import database
    return {r["tag"]: r for r in database.fetch_all("SELECT * FROM local_model_install")}


def _entry(tag: str) -> Optional[Dict[str, Any]]:
    return next((m for m in catalog()["models"] if m["tag"] == tag), None)


def install(tag: str, actor: Optional[str] = None, progress=None) -> Dict[str, Any]:
    """Download one catalogue model through the model service, with progress; refuses (nothing downloaded) a model
    that is not in the catalogue, does not fit this machine, or when the service is not running."""
    say = progress or (lambda s: None)
    model = _entry(tag)
    if not model:
        return {"ok": False, "message": f"'{tag}' is not in the catalogue of openly licensed models -- nothing downloaded."}
    m = machine()
    if not (m.get("ollama") or {}).get("reachable"):
        return {"ok": False, "message": (m.get("ollama") or {}).get("message") or "The model service is not running."}
    f = fit(model, m)
    if f["fit"] == "too large":
        return {"ok": False, "message": f"{model['name']} is too large for this machine: {f['why']} -- nothing downloaded."}
    url = m["ollama"]["url"]
    _record(tag, status="downloading", message="starting", by=actor)
    req = urllib.request.Request(url + "/api/pull", data=json.dumps({"model": tag, "stream": True}).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    last_pct = -1
    try:
        with urllib.request.urlopen(req, timeout=3600) as resp:
            for raw in resp:
                line = json.loads(raw.decode() or "{}")
                if line.get("error"):
                    raise RuntimeError(line["error"])
                total, done = line.get("total"), line.get("completed")
                if total and done is not None:
                    pct = int(done * 100 / total)
                    if pct != last_pct and (pct % 5 == 0 or pct == 100):
                        say(f"{model['name']}: {pct}% of {round(total / _GB, 2)} GB")
                        _record(tag, status="downloading", completed=done, total=total, message=line.get("status"))
                        last_pct = pct
                elif line.get("status"):
                    say(f"{model['name']}: {line['status']}")
    except (urllib.error.URLError, OSError, ValueError, RuntimeError) as exc:
        _record(tag, status="failed", message=str(getattr(exc, "reason", exc))[:300])
        return {"ok": False, "message": f"The download of {model['name']} stopped: {getattr(exc, 'reason', exc)}"}
    size = next((x.get("size") for x in _tags(url) if x.get("name") in (tag, tag + ":latest")), None)
    _record(tag, status="installed", size=size, message="installed")
    gb = f"{round(size / _GB, 2)} GB" if size else "size unknown"
    return {"ok": True, "message": f"{model['name']} is installed ({gb}).", "size_bytes": size}


def _tags(url: str) -> List[Dict[str, Any]]:
    try:
        with urllib.request.urlopen(url.rstrip("/") + "/api/tags", timeout=5) as r:
            return json.loads(r.read().decode() or "{}").get("models", [])
    except (urllib.error.URLError, OSError, ValueError):
        return []


def install_in_background(tag: str, actor: Optional[str]) -> Dict[str, Any]:
    """For the page: start the download in a thread; the page shows its progress from local_model_install."""
    import threading
    if _entry(tag) is None:
        return {"ok": False, "message": f"'{tag}' is not in the catalogue."}
    threading.Thread(target=install, args=(tag, actor), daemon=True).start()
    return {"ok": True, "message": f"Downloading {_entry(tag)['name']} -- this page shows its progress."}


# ----------------------------------------------------------------------------------------------: choosing
_CONFIG = {"consultant": "chat_provider_config", "answers": "sql_agent_provider_config",
           "search": "embedding_provider_config"}
_VECTOR_TABLES = ("governed_context_table", "governed_context_column", "metric_metadata", "intelligence_fact")


def use(tenant_id: str, role: str, tag: str, admin: Optional[str]) -> Dict[str, Any]:
    """An administrator chooses an INSTALLED catalogue model for one job in one workspace. The other configurations
    for that job are switched off (the oldest active one used to win). Choosing a search model clears the workspace's
    stored search vectors -- vectors from two models must never be compared -- and says how to rebuild them."""
    import database
    user = database.fetch_one("SELECT email, role, active_flag FROM app_user WHERE user_id = :a OR lower(email) = "
                              "lower(:a)", {"a": admin or ""}) if admin else None
    if not user or not user["active_flag"] or user["role"] != "admin":
        raise PermissionError("Only an administrator can choose a model for a workspace.")
    model = _entry(tag)
    if not model:
        raise ValueError(f"'{tag}' is not in the catalogue.")
    if role not in _CONFIG:
        raise ValueError(f"'{role}' is not a job here (consultant, answers, search).")
    if role not in model["roles"]:
        raise ValueError(f"{model['name']} is not for {role} -- it is for: {', '.join(model['roles'])}.")
    o = ollama()
    if not o["reachable"]:
        raise ValueError(o["message"])
    if tag not in o["installed"]:
        raise ValueError(f"{model['name']} is not installed yet -- download it first (python local_models.py install --tag {tag}).")
    table = _CONFIG[role]
    database.execute(f"UPDATE {table} SET active_flag = FALSE, updated_at = now() WHERE tenant_id = :t", {"t": tenant_id})
    nxt = ""
    if role == "consultant":
        import setup_chat_provider
        setup_chat_provider.upsert_chat_provider_config(tenant_id, "ollama", tag, chat_endpoint(o["url"]), "none")
    elif role == "answers":
        import setup_sql_agent_provider
        setup_sql_agent_provider.upsert_sql_agent_provider_config(tenant_id, "ollama", tag, chat_endpoint(o["url"]), "none")
    else:
        import setup_embedding_provider
        setup_embedding_provider.upsert_provider_config(tenant_id, "ollama", tag, INDEX_DIMENSIONS, "none")
        for t in _VECTOR_TABLES:
            database.execute(f"UPDATE {t} SET embedding_vector = NULL, embedding_provider = NULL, embedding_model = NULL "
                             f"WHERE tenant_id = :t", {"t": tenant_id})
        nxt = (f"Search vectors were cleared (they came from another model). Rebuild them: "
               f"python run_embeddings.py --tenant-id {tenant_id}")
    database.execute("INSERT INTO governance_audit_log (tenant_id, action, actor, details) VALUES (:t, "
                     "'local_model_chosen', :u, :d)", {"t": tenant_id, "u": user["email"],
                                                         "d": json.dumps({"role": role, "tag": tag})})
    return {"ok": True, "message": f"{model['name']} now does '{role}' for this workspace.", "next": nxt}



# ----------------------------------------------------------------------------------------------: measuring
MEASURE_SETS = os.path.join(HERE, "measure_sets")


def question_set(name: str = "synthea") -> Dict[str, Any]:
    with open(os.path.join(MEASURE_SETS, f"{name}.json"), encoding="utf-8") as f:
        return json.load(f)


def _numbers(rows) -> List[tuple]:
    """Each row's numbers in order, rounded to 2 decimals -- labels, names and masked values ignored."""
    from decimal import Decimal
    out = []
    for r in rows or []:
        vals = r.values() if isinstance(r, dict) else r
        out.append(tuple(round(float(v), 2) for v in vals
                         if isinstance(v, (int, float, Decimal)) and not isinstance(v, bool)))
    return sorted(out)


def same_result(model_rows, reference_rows) -> bool:
    """The harness's rule: judged by the RESULT, not the SQL -- the same rows count and the same numbers."""
    return len(model_rows or []) == len(reference_rows or []) and _numbers(model_rows) == _numbers(reference_rows)


def _workspace_tables(tenant_id: str) -> Dict[str, Dict[str, Any]]:
    import database
    rows = database.fetch_all(
        "SELECT t.table_id, lower(t.table_name) AS name, t.connection_id FROM table_metadata t JOIN connection_metadata c "
        "ON c.connection_id = t.connection_id WHERE t.tenant_id = :t AND t.active_flag IS TRUE AND c.active_flag IS TRUE",
        {"t": tenant_id})
    return {r["name"]: r for r in rows}


def _check_set(tenant_id: str, qs: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    tables = _workspace_tables(tenant_id)
    missing = [t for t in qs["needs_tables"] if t not in tables]
    if missing:
        raise ValueError(f"The question set '{qs['name']}' needs the tables {', '.join(missing)} in this workspace -- "
                         f"measure on a workspace that holds Synthea.")
    return tables


def _store(tenant_id, tag, role, qs, details, started, actor) -> Dict[str, Any]:
    import time
    import uuid
    import database
    passed = sum(1 for d in details if d["ok"])
    total = len(details)
    m = machine()
    database.execute(
        "INSERT INTO local_model_measurement (measurement_id, tenant_id, tag, role, question_set, passed, total, score, "
        "details, duration_s, machine, measured_by) VALUES (:id, :t, :tag, :role, :qs, :p, :n, :score, CAST(:d AS JSONB), "
        ":dur, CAST(:m AS JSONB), :by)",
        {"id": f"meas_{uuid.uuid4().hex[:12]}", "t": tenant_id, "tag": tag, "role": role, "qs": qs["name"], "p": passed,
         "n": total, "score": round(passed / total, 4) if total else 0, "d": json.dumps(details, default=str),
         "dur": round(time.time() - started, 1),
         "m": json.dumps({k: m[k] for k in ("memory_gb", "cpus", "gpu")}), "by": actor})
    return {"tag": tag, "role": role, "passed": passed, "total": total, "score": round(passed / total, 4) if total else 0,
            "details": details, "duration_s": round(time.time() - started, 1)}


def measure_answers(tenant_id: str, tag: Optional[str] = None, actor: Optional[str] = None, ask=None,
                    set_name: str = "synthea") -> Dict[str, Any]:
    """Ask's real pipeline answers every question of the set with the model being measured (a catalogue tag, or the
    workspace's own model when none is given); each result is compared with the reference query's result."""
    import time
    import chat_llm
    import layer5_execution as L5
    qs = question_set(set_name)
    tables = _check_set(tenant_id, qs)
    if tag:
        if _entry(tag) is None or "answers" not in _entry(tag)["roles"]:
            raise ValueError(f"'{tag}' is not a catalogue model for answers.")
        o = ollama()
        if tag not in o["installed"]:
            raise ValueError(f"'{tag}' is not installed -- download it first." if o["reachable"] else o["message"])
        config = {"provider": "ollama", "model": tag, "endpoint": chat_endpoint(o["url"]), "api_key": None}
        label = tag
    else:
        config = chat_llm.get_active_sql_agent_config(tenant_id)
        label = f"{config['provider']}/{config['model']}"
    ask = ask or L5.run
    started = time.time()
    details = []
    with chat_llm.measuring_sql_agent(config):
        for item in qs["questions"]:
            ids = [tables[t]["table_id"] for t in item["tables"]]
            ref = L5.execute_validated_sql(ids[0], tenant_id, item["sql"], max_rows=1000, also_table_ids=ids[1:])["rows"]
            r = ask(tenant_id, None, item["q"])
            ok = r.get("status") == "success" and same_result(r.get("rows"), ref)
            details.append({"q": item["q"], "ok": ok, "status": r.get("status"),
                            "why": "" if ok else (r.get("reason") or r.get("error") or "a different result")[:200]})
    return _store(tenant_id, label, "answers", qs, details, started, actor)


def _cosine(a, b) -> float:
    import math
    dot = sum(x * y for x, y in zip(a, b))
    na, nb = math.sqrt(sum(x * x for x in a)), math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


def measure_search(tenant_id: str, tag: Optional[str] = None, actor: Optional[str] = None, embed=None,
                   set_name: str = "synthea") -> Dict[str, Any]:
    """In memory only (nothing stored in the workspace): the model embeds every table's description and each
    question; a question counts when one of its tables is in the model's top three."""
    import time
    import database
    qs = question_set(set_name)
    _check_set(tenant_id, qs)
    if embed is None:
        import run_embeddings
        if tag:
            if _entry(tag) is None or "search" not in _entry(tag)["roles"]:
                raise ValueError(f"'{tag}' is not a catalogue model for search.")
            embed = lambda texts: run_embeddings.ollama_embed(texts, tag, INDEX_DIMENSIONS)[0]  # noqa: E731
        else:
            import credential_security
            cfg = run_embeddings.get_active_provider_config(tenant_id)
            key = credential_security.decrypt_credential(cfg["credential"])
            tag = f"{cfg['provider']}/{cfg['model']}"
            embed = lambda texts: run_embeddings.embed_batch(texts, key, cfg["model"], cfg["dimensions"],  # noqa: E731
                                                             provider=cfg["provider"])[0]
    rows = database.fetch_all(
        "SELECT lower(t.table_name) AS name, coalesce(gc.compiled_summary, t.table_name) AS text FROM table_metadata t "
        "LEFT JOIN governed_context_table gc ON gc.table_id = t.table_id JOIN connection_metadata c ON "
        "c.connection_id = t.connection_id WHERE t.tenant_id = :t AND t.active_flag IS TRUE AND c.active_flag IS TRUE",
        {"t": tenant_id})
    started = time.time()
    vecs = embed([r["text"] for r in rows])
    details = []
    for item in qs["questions"]:
        qv = embed([item["q"]])[0]
        top = [rows[i]["name"] for i in sorted(range(len(rows)), key=lambda i: -_cosine(qv, vecs[i]))[:3]]
        ok = any(t in top for t in item["tables"])
        details.append({"q": item["q"], "ok": ok, "top3": top, "why": "" if ok else f"found {', '.join(top)}"})
    return _store(tenant_id, tag, "search", qs, details, started, actor)


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Which open-source models this machine can run, for which job.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("scan", help="check the machine and list the choices")
    s.add_argument("--json", action="store_true")
    i = sub.add_parser("install", help="download one catalogue model (#538)")
    i.add_argument("--tag", required=True)
    i.add_argument("--by", default=None)
    u = sub.add_parser("use", help="choose an installed model for one job in a workspace (administrators, #538)")
    u.add_argument("--tenant-id", required=True)
    u.add_argument("--role", required=True, choices=["consultant", "answers", "search"])
    u.add_argument("--tag", required=True)
    u.add_argument("--admin", required=True)
    me = sub.add_parser("measure", help="measure a model on a question set with known answers (#539)")
    me.add_argument("--tenant-id", required=True, help="a workspace that holds Synthea")
    me.add_argument("--role", required=True, choices=["answers", "search"])
    me.add_argument("--tag", default=None, help="a catalogue model; left out: the workspace's own model (to compare)")
    me.add_argument("--by", default=None)
    a = ap.parse_args(argv)
    if a.cmd == "measure":
        try:
            fn = measure_answers if a.role == "answers" else measure_search
            r = fn(a.tenant_id, a.tag, a.by)
        except (ValueError, RuntimeError, SystemExit) as exc:
            print(f"Not measured: {exc}")
            return 1
        for d in r["details"]:
            print(f"  {'right' if d['ok'] else 'wrong':<6} {d['q']}" + ("" if d["ok"] else f" -- {d['why']}"))
        print(f"{r['tag']} for {r['role']}: {r['passed']} of {r['total']} right ({round(100 * r['score'])} %), "
              f"{r['duration_s']} s.")
        if a.tag:
            print("Recommended" if r["score"] >= RECOMMEND_MIN else
                  f"Below {round(100 * RECOMMEND_MIN)} % -- shown as measured, not recommended.")
        return 0
    if a.cmd == "install":
        r = install(a.tag, a.by, progress=print)
        print(r["message"])
        return 0 if r["ok"] else 1
    if a.cmd == "use":
        try:
            r = use(a.tenant_id, a.role, a.tag, a.admin)
        except (ValueError, PermissionError) as exc:
            print(f"Not changed: {exc}")
            return 1
        print(r["message"])
        if r["next"]:
            print(r["next"])
        return 0
    c = choices(machine())
    if a.json:
        print(json.dumps(c, indent=1, default=str))
        return 0
    m = c["machine"]
    print(f"This machine, as MagnifyData sees it: {m['memory_gb']} GB of memory, {m['cpus']} processor"
          f"{'' if m['cpus'] == 1 else 's'}, "
          f"{m['disk_free_gb']} GB free on disk, graphics card: {m['gpu'] or 'none declared'}.")
    print((m.get("ollama") or {}).get("message", ""))
    for role, rows in c["roles"].items():
        print(f"\n{c['role_words'][role]}:")
        for r in rows:
            print(f"  {r['name']:<24} {r['status']:<17} {r['fit']:<10} {r['licence']:<11} "
                  f"{'installed  ' if r['installed'] else ''}{r['why']}")
    for b in c.get("baselines") or []:
        print(f"\nCompared with this workspace's own model {b['tag']} for {b['role']}: {round(100 * b['score'])} %"
              + (f" ({b['passed']} of {b['total']})" if b.get("total") else ""))
    if c["hints"]:
        print()
        for h in c["hints"]:
            print("Note: " + h)
    print(f"\nLicences checked {c['licence_checked']}; sizes are approximate until a model is downloaded.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
