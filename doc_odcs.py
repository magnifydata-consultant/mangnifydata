"""
doc_odcs.py: the machine-readable DATA CONTRACTS of SAR-12, in the Open Data Contract Standard
(ODCS) v3.2.0, one file per table plus ONE source-level file (C5).

PURE COMPUTATION apart from reading the vendored schema file. The files are built FROM THE STORED SAR-12
DOCUMENT'S REGISTERS (its tables in sections S05-S08), never from the live metadata -- so the document and the files
cannot become two sources of truth (the workbench's SAR-12 guide): the same stored version always gives the same files.

  Unit of contract   one ODCS file per table (`<table>.odcs.yaml`); the source's own terms (server, database, schema)
                     are stated ONCE in `<connection>.source.odcs.yaml`, which every table file names under
                     authoritativeDefinitions (type "sourceTerms") instead of repeating them.
  What goes in       only what the evidence states: columns, physical and logical types, required (not nullable),
                     primary key and its position, the column's comment, allowed values the database's comment lists
                     (only where no unlisted value was seen), references the database declares or a person confirmed,
                     personal data a person CONFIRMED (classification), the owner where the source records one.
  What stays out     anything not agreed: delivery commitments, quality thresholds, notice periods, sign-offs,
                     suggested (unconfirmed) personal data. Every file is status "draft".
  Traceability       every file carries the document id, version, fact-store hash and evidence cut-off.

  register helpers (used when the evidence is collected): stable_id, file_names, logical_type, server
  contracts(doc)        {file name: contract dict} from a stored SAR-12 document
  validate(contract)    [problem, ...] against the vendored schema; None when the validator library is missing
  to_yaml(contract)     the YAML text
  bundle(doc)           zip bytes: every file, plus VALIDATION.txt with the check run at download time
"""
from __future__ import annotations

import io
import json
import os
import re
import zipfile
from typing import Any, Dict, List, Optional, Tuple

import doc_model as dm

ODCS_VERSION = "v3.2.0"
STANDARD = f"ODCS {ODCS_VERSION}"
SCHEMA_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "doc_templates", "odcs",
                           f"odcs-json-schema-{ODCS_VERSION}.json")
VENDOR = "magnifydata"
# The SAR-12 template's sections that hold each register (doc_templates/open/SAR-12.json; a test pins them)
REGISTER_SECTIONS = {"contract_source": "SAR-12.S05", "contract_index": "SAR-12.S06", "contract_fields": "SAR-12.S07",
                     "allowed_values": "SAR-12.S08", "contract_files": "SAR-12.S16"}
_NOT_ID = re.compile(r"[\s.#/\\@!%&^]+")          # what an ODCS stable id may not contain (RFC-0026a)
_NOT_FILE = re.compile(r"[^A-Za-z0-9_-]+")        # a file name a reference may point to ([A-Za-z0-9._-/])


# ------------------------------------------------------------------ helpers for the registers

def stable_id(text: str) -> str:
    """An ODCS stable id: no '.', '#', '/', '\\', '@', '!', '%', '&', '^' or space (RFC-0026a)."""
    s = _NOT_ID.sub("_", str(text or "").strip()).strip("_")
    return s or "unnamed"


def file_names(tables: List[str]) -> Dict[str, str]:
    """{table: '<id>.odcs.yaml'}, unique even where two names reduce to the same id."""
    out: Dict[str, str] = {}
    used = set()
    for t in tables:
        base = _NOT_FILE.sub("_", str(t or "")).strip("_") or "table"
        name, n = base, 2
        while name.lower() in used:
            name, n = f"{base}_{n}", n + 1
        used.add(name.lower())
        out[t] = f"{name}.odcs.yaml"
    return out


def source_file_name(connection_id: str) -> str:
    return f"{_NOT_FILE.sub('_', str(connection_id)).strip('_') or 'source'}.source.odcs.yaml"


def logical_type(physical: Optional[str]) -> str:
    p = (physical or "").lower()
    if re.search(r"bool|^bit$", p):
        return "boolean"
    if re.search(r"timestamp|datetime", p):
        return "timestamp"
    if re.search(r"\bdate\b|^date", p):
        return "date"
    if re.search(r"^time\b|^time$", p):
        return "time"
    if re.search(r"\b(tiny|small|medium|big)?int(eger)?\b|^(big|small)?serial|^int\d", p):
        return "integer"
    if re.search(r"numeric|decimal|number|float|double|real|money", p):
        return "number"
    return "string"


_SERVER_TYPES = {  # registry family -> ODCS server type and the fields that type requires
    "postgresql": ("postgres", ("host", "port", "database", "schema")),
    "mysql": ("mysql", ("host", "port", "database")),
    "sqlserver": ("sqlserver", ("host", "database", "schema")),
    "oracle": ("oracle", ("host", "port", "serviceName")),
}


def server(family: Optional[str], conn: Dict[str, Any], schema: Optional[str]) -> Dict[str, Any]:
    """The ODCS server for a connection. A type is used only when everything it requires is recorded; otherwise
    "custom" with what is known (never a guessed host). Never a user name or a secret."""
    known = {"host": conn.get("host"), "port": conn.get("port"), "database": conn.get("database"),
             "schema": schema or conn.get("schema")}
    known = {k: v for k, v in known.items() if v not in (None, "")}
    kind, need = _SERVER_TYPES.get((family or "").lower(), ("custom", ()))
    fields = dict(known)
    if kind == "oracle" and "database" in fields:
        fields["serviceName"] = fields.pop("database")
    if any(k not in fields for k in need):
        kind, fields = "custom", dict(known)
    if "port" in fields:
        try:
            fields["port"] = int(fields["port"])
        except (TypeError, ValueError):
            fields.pop("port")
    return {"type": kind, **fields}


# ------------------------------------------------------------------ from a stored SAR-12 document

def registers(doc: dm.Document) -> Dict[str, List[Dict[str, Any]]]:
    by_section = {s.section_id: s for s in doc.sections}
    out = {}
    for name, sid in REGISTER_SECTIONS.items():
        s = by_section.get(sid)
        blocks = [b for b in (s.blocks if s else []) if b.type == "table"]
        out[name] = [dict(r) for r in (blocks[0].items if blocks else [])]
    return out


def _value(v: str, lt: str) -> Any:
    s = str(v).strip()
    if lt == "integer" and re.fullmatch(r"-?\d+", s):
        return int(s)
    if lt == "number" and re.fullmatch(r"-?\d+(\.\d+)?", s):
        return int(s) if re.fullmatch(r"-?\d+", s) else float(s)
    if lt == "boolean" and s.lower() in ("1", "0", "true", "false", "t", "f", "y", "n", "yes", "no"):
        return s.lower() in ("1", "true", "t", "y", "yes")
    return s


def _trace(doc: dm.Document) -> List[Dict[str, Any]]:
    return [{"property": k, "value": v, "vendor": VENDOR} for k, v in (
        ("documentId", doc.document_id), ("documentVersion", doc.version), ("factStoreVersion", doc.fact_store_version),
        ("evidenceCutoff", doc.source_cutoff_at))]


def contracts(doc: dm.Document) -> Dict[str, Dict[str, Any]]:
    """{file name: ODCS contract} for a stored SAR-12 document."""
    return contracts_from(registers(doc), doc.version, doc.source_cutoff_at, _trace(doc))


def contracts_from(regs: Dict[str, List[Dict[str, Any]]], doc_version: str, created: str,
                   trace: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """{file name: ODCS contract} -- the source-level file first, then one per table in the index's order."""
    if not regs.get("contract_source"):
        return {}
    src = regs["contract_source"][0]
    version = f"{doc_version}.0"
    common = {"apiVersion": ODCS_VERSION, "kind": "DataContract", "version": version, "status": "draft"}
    index = regs.get("contract_index") or []
    files = {r["Table"]: r["File"] for r in index}
    srv = {"id": "source", "server": stable_id(src["Source"]), "type": src["Server type"]}
    for k_reg, k_odcs in (("Host", "host"), ("Port", "port"), ("Database", "database"), ("Schema", "schema")):
        if src.get(k_reg) not in (None, ""):
            srv[k_odcs] = int(src[k_reg]) if k_odcs == "port" and str(src[k_reg]).isdigit() else str(src[k_reg])
    if srv["type"] == "oracle" and "database" in srv:
        srv["serviceName"] = srv.pop("database")
    out: Dict[str, Dict[str, Any]] = {src["File"]: {
        **common, "id": src["Source contract"], "name": str(src["Source"]),
        "description": {"purpose": "Source-level terms for every table contract of this source, stated once; each "
                                   "table's contract refers to this file instead of repeating them.",
                        "limitations": "Draft: the producer, owners, delivery commitments and change policy are not "
                                       "agreed yet (see SAR-12, What to confirm)."},
        "servers": [srv],
        "customProperties": list(trace) + [{"property": "tableContracts", "value": [r["File"] for r in index],
                                            "vendor": VENDOR}],
        "contractCreatedTs": created}}

    fields: Dict[str, List[Dict[str, Any]]] = {}
    for r in regs.get("contract_fields") or []:
        fields.setdefault(r["Table"], []).append(r)
    allowed: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
    for r in regs.get("allowed_values") or []:
        if str(r.get("In the contract") or "").startswith("yes"):
            allowed.setdefault((r["Table"], r["Column"]), []).append(r)
    sids = {r["Table"]: stable_id(r["Table"]) for r in index}

    for t in index:
        table = t["Table"]
        sid = sids[table]
        props = []
        position = 0
        for f in fields.get(table, []):
            lt = f.get("Logical type") or logical_type(f.get("Type"))
            p: Dict[str, Any] = {"id": stable_id(f["Column"]), "name": f["Column"], "logicalType": lt}
            if f.get("Type"):
                p["physicalType"] = str(f["Type"])
            p["required"] = f.get("Required") == "yes"
            if f.get("Key") == "primary key":
                position += 1
                p["primaryKey"] = True
                p["primaryKeyPosition"] = position
            if f.get("Comment"):
                p["description"] = str(f["Comment"])
            pd = str(f.get("Personal data") or "")
            if pd.endswith("(confirmed)"):
                p["classification"] = pd[: -len("(confirmed)")].strip()
            vals = allowed.get((table, f["Column"]))
            if vals:
                p["enum"] = [{"value": _value(v["Value"], lt), "label": str(v["Meaning"])} for v in vals]
            ref = f.get("References")
            if ref and "." in str(ref):
                rt, rc = str(ref).rsplit(".", 1)
                if rt in files:
                    target = f"schema/{sids[rt]}/properties/{stable_id(rc)}"
                    if rt != table:
                        target = f"{files[rt]}#/{target}"
                    p["relationships"] = [{"type": "foreignKey", "to": target}]
            props.append(p)
        obj: Dict[str, Any] = {"id": sid, "name": table, "logicalType": "object",
                               "physicalType": str(t.get("Object") or "table"), "properties": props}
        if t.get("Physical name"):
            obj["physicalName"] = str(t["Physical name"])
        if t.get("Comment"):
            obj["description"] = str(t["Comment"])
        c: Dict[str, Any] = {**common, "id": t["Contract"], "name": table,
                             "description": {"purpose": f"Data contract for the table {table}, drafted from the "
                                                        "source's catalog by MagnifyData.",
                                             "limitations": "Draft: delivery commitments, quality thresholds and "
                                                            "change policy are not agreed yet (see SAR-12)."},
                             "authoritativeDefinitions": [{"type": "sourceTerms", "url": src["File"],
                                                           "description": "The source's terms (server, database, "
                                                                          "schema), stated once for every table."}],
                             "schema": [obj]}
        if t.get("Owner"):
            c["team"] = {"members": [{"username": str(t["Owner"]), "role": "owner"}]}
        c["customProperties"] = list(trace)
        c["contractCreatedTs"] = created
        out[t["File"]] = c
    return out


# ------------------------------------------------------------------ checking and writing

_SCHEMA: Dict[str, Any] = {}


def validate(contract: Dict[str, Any]) -> Optional[List[str]]:
    """Problems found by the ODCS JSON schema ([] = passes), or None when the validator library is not installed."""
    try:
        import jsonschema
    except ImportError:
        return None
    if "v" not in _SCHEMA:
        with open(SCHEMA_PATH, encoding="utf-8") as f:
            _SCHEMA["v"] = jsonschema.Draft201909Validator(json.load(f))
    errs = sorted(_SCHEMA["v"].iter_errors(json.loads(json.dumps(contract, default=str))),
                  key=lambda e: list(map(str, e.absolute_path)))
    return [f"{'/'.join(map(str, e.absolute_path)) or '(top)'}: {e.message}" for e in errs]


def check_all(files: Dict[str, Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The contract_files register: one row per file with the check's result."""
    rows = []
    for name, c in files.items():
        problems = validate(c)
        check = ("not checked: the validator is not installed" if problems is None
                 else "passed" if not problems else f"failed: {problems[0]}")
        rows.append({"File": name, "Contract": c.get("id"), "Standard": STANDARD, "Check": check})
    return rows


def to_yaml(contract: Dict[str, Any]) -> str:
    import yaml
    return yaml.safe_dump(json.loads(json.dumps(contract, default=str)), sort_keys=False, allow_unicode=True,
                          width=120)


def bundle(doc: dm.Document) -> bytes:
    """A zip of every contract file (YAML) and VALIDATION.txt -- the check run now, on exactly these files."""
    files = contracts(doc)
    lines = [f"{doc.document_id} version {doc.version}, evidence hash {doc.fact_store_version}",
             f"Checked against the {STANDARD} JSON schema.", ""]
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, c in files.items():
            info = zipfile.ZipInfo(name, date_time=(2026, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            z.writestr(info, to_yaml(c))
            problems = validate(c)
            lines.append(f"{name}: " + ("not checked (validator not installed)" if problems is None else
                                        "passed" if not problems else "FAILED"))
            lines += [f"    {p}" for p in (problems or [])]
        info = zipfile.ZipInfo("VALIDATION.txt", date_time=(2026, 1, 1, 0, 0, 0))
        z.writestr(info, "\n".join(lines) + "\n")
    return buf.getvalue()


def zip_name(doc: dm.Document) -> str:
    return f"{doc.document_id}_v{doc.version}_ODCS.zip"
