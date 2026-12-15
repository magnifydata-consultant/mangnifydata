"""
files.py -- (files, block 1): file connections, the file engagement (explore -> propose
-> the customer confirms -> only then land), the FILE LEDGER, and landing into SQL.

A FILE CONNECTION is a connection_metadata row with type 'files' (created here, admin only). Its options hold the
location ('managed_folder'), the file pattern, how long a file must be unchanged before it is touched, the TARGET
connection it lands into and the landing schema. Its folder: files/<workspace>/<connection>/ with
  inbox/       where uploads and drops arrive (the upload screen is block 2)
  archive/     every processed original (audit, per-file undo)
  held/        files waiting for a person (a layout mismatch, a corrected re-send)
  quarantine/  files that could not be read
(base: BYOD_FILES_BASE, else <BYOD_LOCAL_DATA_BASE>/files).

THE ENGAGEMENT (item 7): `explore` reads every file deterministically -- no model -- and PROPOSES tables,
columns and types, each with its evidence, plus only the questions the evidence cannot settle (day/month order,
identifier or number, a total row without a label). The proposal is a DRAFT layout (JSON). A named person
CONFIRMS it (edited or not, questions answered) -> a versioned layout. Only then does `check` land files.

THE LEDGER (item 5): every (file, table) processed is recorded with the file's SHA-256 -- a workbook can feed
several tables -- and processed ONCE: same content again = duplicate (skipped); same name, new content = a corrected re-send -> the table's rule (hold / reprocess);
a file changed less than `stable_seconds` ago is left alone (still being written); a file that does not match its
confirmed layout is HELD for a person, never guessed; an unreadable file is QUARANTINED and the others carry on.

LANDING (item 12, option A of): into a schema on a PostgreSQL TARGET connection, one file = one
transaction, every row carrying `_source_file_id` and `_loaded_at` -> `undo` removes exactly one file's rows. The
landing schema is registered once as an ordinary PostgreSQL SOURCE connection (`<id>_landed`), so discovery,
profiling, the consultant, facts and Ask run on landed files unchanged.

Usage (python files.py ...):
  create  --tenant-id T --name N --landing-target C --landing-schema S [--pattern P] [--stable-seconds N] --admin E
  explore --tenant-id T --connection-id C
  layouts --tenant-id T --connection-id C
  export  --tenant-id T --connection-id C --table X [--out layout.json]
  confirm --tenant-id T --connection-id C --file layout.json --by E
  check   --tenant-id T --connection-id C --admin E
  undo    --tenant-id T --file-id F --admin E
  ledger  --tenant-id T --connection-id C
"""
from __future__ import annotations

import csv
import editions
import fnmatch
import hashlib
import io
import json
import logging
import os
import re
import shutil
import time
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, Iterable, List, Optional, Tuple

from sqlalchemy import text

import config
import connections
import database
import engagement
import source
from engines import registry

logger = logging.getLogger("byod.files")

ARROW_FORMATS = ("parquet", "avro", "orc", "delta")   # typed by the file, read through Arrow
TYPES = ("text", "integer", "decimal", "boolean", "date", "timestamp", "json")  # json -> JSONB
MODES = ("append", "replace", "merge")
ON_RESEND = ("hold", "reprocess")
SAMPLE = 5000                      # values per column the proposal is based on
_IDENT = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")
_TOTAL = re.compile(r"^\s*(grand\s+)?(sub\s*)?totals?\b|^\s*sum\b", re.IGNORECASE)
_ID_NAME = re.compile(r"(^|_)(id|code|no|num|number|nbr|ref)$")
_SQL_TYPE = {"text": "TEXT", "integer": "BIGINT", "decimal": "NUMERIC", "boolean": "BOOLEAN", "date": "DATE",
             "timestamp": "TIMESTAMP", "json": "JSONB"}


class FileError(ValueError):
    """A plain-words problem with a file or a layout."""


# ---------------------------------------------------------------------------
# Folders and the file connection
# ---------------------------------------------------------------------------
def base_dir() -> str:
    return os.environ.get("BYOD_FILES_BASE") or os.path.join(config.load_config().LOCAL_DATA_BASE_PATH, "files")


def folders(tenant_id: str, connection_id: str) -> Dict[str, str]:
    root = os.path.join(base_dir(), tenant_id, connection_id)
    out = {k: os.path.join(root, k) for k in ("inbox", "archive", "held", "quarantine")}
    for p in out.values():
        os.makedirs(p, exist_ok=True)
    return out


def _file_conn(connection_id: str, tenant_id: str) -> Dict[str, Any]:
    row = database.fetch_one("SELECT * FROM connection_metadata WHERE connection_id = :c AND tenant_id = :t",
                             {"c": connection_id, "t": tenant_id})
    if not row or row.get("type") != "files":
        raise FileError(f"'{connection_id}' is not a file connection in this workspace.")
    row["opts"] = source.connection_options(row)
    return row


def _location_setup(location: str, location_options: Optional[Dict[str, Any]], login_method: Optional[str],
                    credential: Optional[Dict[str, Any]], after_action: str) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """(the location's options, the credential columns) -- validated; secrets encrypted, never plaintext."""
    import credential_security
    FR = None  # the default survives the open release
    pass  # (full-version code removed in the open edition)
    loc = registry.LOCATIONS.get(location or "")
    if loc is None or loc.status.state == registry.NOT_OFFERED:
        raise FileError(f"'{location}' is not a file location offered here.")
    if location == "managed_folder":
        return {}, {"authentication_type": None, "username": None, "password": None, "credential_secret": None}
    if FR is None:   # remote folders are full-version only
        raise FileError("Remote file locations are not available in this version.")
    o = {k: (str(v).strip() if v is not None else "") for k, v in (location_options or {}).items()}
    missing = [label for f, label, req in FR.LOCATION_FIELDS[location] if req and not o.get(f)]
    if missing:
        raise FileError(f"Missing: {', '.join(missing)}.")
    out = {f: o[f] for f, _, _ in FR.LOCATION_FIELDS[location] if o.get(f)}
    if after_action not in FR.AFTER_ACTIONS:
        raise FileError("After processing, a remote file is left, moved or deleted.")
    out["after_action"] = after_action
    method = (login_method or "").strip()
    if method not in FR.LOCATION_LOGINS[location]:
        raise FileError(f"The login for {loc.name} is one of: "
                        + ", ".join(registry.LOGIN_METHODS[m].label for m in FR.LOCATION_LOGINS[location]) + ".")
    if method == "none" and not out.get("endpoint"):
        raise FileError("No login is only for an emulator or a public bucket with an endpoint.")
    lm = registry.LOGIN_METHODS[method]
    cred = credential or {}
    miss = [f.label for f in lm.fields if f.required and not (cred.get(f.name) or "").strip()]
    if miss:
        raise FileError(f"Missing for '{lm.label}': {', '.join(miss)}.")
    try:
        if method == "password":
            cols = {"authentication_type": "password", "username": cred["username"].strip(),
                    "password": credential_security.encrypt_credential(cred["password"]), "credential_secret": None}
        else:
            secrets = {f.name: cred[f.name] for f in lm.fields if f.secret and cred.get(f.name)}
            plain = {f.name: cred[f.name].strip() for f in lm.fields if not f.secret and cred.get(f.name)}
            cols = {"authentication_type": method, "username": plain.get("username"), "password": None,
                    "credential_secret": credential_security.encrypt_secret_fields(secrets) if secrets else None}
            if plain:
                out["login"] = plain
    except (RuntimeError, ValueError):
        raise FileError("Credentials cannot be saved: BYOD_CREDENTIAL_KEY is not set on the server, or it is not "
                        "a valid key.") from None
    return out, cols


def _remote_login(conn: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
    """(method, every field of the login) -- decrypted only here, for the adapter."""
    import credential_security
    method = conn.get("authentication_type") or "none"
    login = dict((conn["opts"].get("login") or {}))
    if conn.get("username"):
        login["username"] = conn["username"]
    if method == "password":
        login["password"] = credential_security.decrypt_credential(conn.get("password"))
    elif conn.get("credential_secret"):
        login.update(credential_security.decrypt_secret_fields(conn["credential_secret"]))
    return method, login


def create_file_connection(tenant_id: str, actor: str, *, name: str, landing_target_id: str, landing_schema: str,
                           pattern: str = "*", stable_seconds: int = 60, done_marker: Optional[str] = None,
                           location: str = "managed_folder", location_options: Optional[Dict[str, Any]] = None,
                           login_method: Optional[str] = None, credential: Optional[Dict[str, Any]] = None,
                           after_action: str = "leave") -> str:
    """A file connection (admin only). It lands into `landing_schema` on the PostgreSQL TARGET `landing_target_id`.
    Its files are in the managed folder, or on SFTP / S3 / Azure / GCS -- pulled into the inbox by `check`."""
    admin = connections.require_admin(actor)
    loc_opts, cred_cols = _location_setup(location, location_options, login_method, credential, after_action)
    name = (name or "").strip()
    if not name:
        raise FileError("A connection needs a name.")
    tgt = database.fetch_one("SELECT * FROM connection_metadata WHERE connection_id = :c AND tenant_id = :t",
                             {"c": landing_target_id, "t": tenant_id})
    if not tgt or (tgt.get("connection_role") or "") != "TARGET":
        raise FileError(f"'{landing_target_id}' is not a TARGET connection in this workspace.")
    try:
        if registry.resolve(tgt["type"]).id != "postgresql":
            raise FileError("Files land into a PostgreSQL target for now.")
    except registry.UnknownEngine:
        raise FileError("Files land into a PostgreSQL target for now.") from None
    if not _IDENT.match(landing_schema or ""):
        raise FileError("The landing schema must be lower-case letters, digits and _ (starting with a letter).")
    cid = connections._new_id(tenant_id, name)
    opts = {"location": location, "pattern": pattern or "*", "stable_seconds": int(stable_seconds),
            "landing_target": landing_target_id, "landing_schema": landing_schema, **loc_opts}
    if done_marker:
        opts["done_marker"] = done_marker
    database.execute(
        "INSERT INTO connection_metadata (connection_id, tenant_id, connection_name, type, connection_role, options, "
        "active_flag, authentication_type, username, password, credential_secret) VALUES (:c, :t, :n, 'files', "
        "'SOURCE', :o, TRUE, :auth, :user, :pw, :sec)",
        {"c": cid, "t": tenant_id, "n": name, "o": json.dumps(opts), "auth": cred_cols["authentication_type"],
         "user": cred_cols["username"], "pw": cred_cols["password"], "sec": cred_cols["credential_secret"]})
    folders(tenant_id, cid)
    connections._record(tenant_id, cid, "connection_created", admin,
                        f"File connection '{name}' created by {admin['email']} ({registry.LOCATIONS[location].name}; "
                        f"lands into {landing_target_id}.{landing_schema}).",
                        {"engine": "files", **{k: v for k, v in opts.items() if k != "login"}})
    return cid


# ---------------------------------------------------------------------------
# Reading files
# ---------------------------------------------------------------------------
def _tree_mtime(path: str) -> float:
    return max((os.path.getmtime(os.path.join(r, f)) for r, _, fs in os.walk(path) for f in fs),
               default=os.path.getmtime(path))


def _sha256(path: str) -> str:
    """The SHA-256 of a file -- or of a folder (a Delta table): every file's relative path and content, in order."""
    if os.path.isdir(path):
        h = hashlib.sha256()
        for r, _, fs in sorted(os.walk(path)):
            for f in sorted(fs):
                full = os.path.join(r, f)
                h.update(os.path.relpath(full, path).encode())
                h.update(_sha256(full).encode())
        return h.hexdigest()
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _decode(raw: bytes) -> Tuple[str, str, Optional[str]]:
    """(text, encoding, a note) -- strict UTF-8 first; otherwise Windows-1252, and say so."""
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw[3:].decode("utf-8"), "utf-8-sig", None
    try:
        return raw.decode("utf-8"), "utf-8", None
    except UnicodeDecodeError as exc:
        note = f"not valid UTF-8 (first unreadable byte at position {exc.start}); read as Windows-1252"
        try:
            return raw.decode("cp1252"), "cp1252", note
        except UnicodeDecodeError:
            return raw.decode("latin-1"), "latin-1", note.replace("Windows-1252", "Latin-1")


def _read_text(path: str, encoding: Optional[str] = None) -> Tuple[str, str, Optional[str]]:
    with open(path, "rb") as f:
        raw = f.read()
    if encoding:
        try:
            return raw.decode(encoding), encoding, None
        except UnicodeDecodeError as exc:
            raise FileError(f"the file is not in the confirmed encoding {encoding} (byte {exc.start})") from None
    return _decode(raw)


def _sniff_delimiter(sample: str) -> str:
    try:
        return csv.Sniffer().sniff(sample, delimiters=",;\t|").delimiter
    except csv.Error:
        lines = [l for l in sample.splitlines() if l.strip()][:30]
        best = max(",;\t|", key=lambda d: (sum(1 for l in lines if l.count(d)) , sum(l.count(d) for l in lines)))
        return best


def _csv_rows(text_: str, delimiter: str) -> List[List[Any]]:
    return [r for r in csv.reader(io.StringIO(text_), delimiter=delimiter, quotechar='"')]


def _blank(v: Any) -> bool:
    return v is None or (isinstance(v, str) and v.strip() == "")


def _nonblank(row: List[Any]) -> int:
    return sum(0 if _blank(v) else 1 for v in row)


def _excel_sheets(path: str) -> List[Dict[str, Any]]:
    """Every sheet: rows (values; formulas read as their saved values), hidden?, merged ranges, formula counts."""
    import openpyxl
    wb_v = openpyxl.load_workbook(path, data_only=True)
    wb_f = openpyxl.load_workbook(path, data_only=False)
    out = []
    for ws in wb_v.worksheets:
        wf = wb_f[ws.title]
        formulas, unsaved = 0, 0
        for row_f, row_v in zip(wf.iter_rows(), ws.iter_rows()):
            for cf, cv in zip(row_f, row_v):
                if cf.data_type == "f":
                    formulas += 1
                    if cv.value is None:
                        unsaved += 1
        out.append({"sheet": ws.title, "hidden": ws.sheet_state != "visible",
                    "rows": [list(r) for r in ws.iter_rows(values_only=True)],
                    "merged": [str(r) for r in ws.merged_cells.ranges], "formulas": formulas, "unsaved": unsaved})
    return out


def _blocks(rows: List[List[Any]]) -> List[Tuple[int, int]]:
    """(first, last) 0-based row ranges separated by fully empty rows. A block made only of one-cell rows (a title
    such as "Monthly sales report") belongs to the table below it, even across a blank row."""
    out, start = [], None
    for i, r in enumerate(rows):
        if _nonblank(r):
            start = i if start is None else start
        elif start is not None:
            out.append((start, i - 1))
            start = None
    if start is not None:
        out.append((start, len(rows) - 1))
    merged: List[Tuple[int, int]] = []
    carry = None
    for a, b in out:
        if all(_nonblank(rows[i]) <= 1 for i in range(a, b + 1)):
            carry = a if carry is None else carry
            continue
        merged.append((carry if carry is not None else a, b))
        carry = None
    return merged


def _structure(rows: List[List[Any]], offset: int = 0) -> Dict[str, Any]:
    """In one block of rows: title rows, the header row, data rows, labelled total rows at the end.
    Row numbers in the result are 1-based, as a person sees them in the file."""
    widths = [_nonblank(r) for r in rows]
    width = max(widths) if widths else 0
    i, titles = 0, []
    while i < len(rows) and width >= 2 and widths[i] <= 1:
        if widths[i] == 1:              # a blank row between a title and the table is not a title
            titles.append(offset + i + 1)
        i += 1
    header, has_header = None, False
    if i < len(rows):
        cand = rows[i]
        filled = [v for v in cand if not _blank(v)]
        if filled and len(filled) >= max(1, int(0.6 * width)) and all(isinstance(v, str) and _kind(v)[0] == "text"
                                                                       for v in filled):
            header, has_header = cand, True
            i += 1
    data = [r for r in rows[i:] if _nonblank(r)]
    totals = 0
    for r in reversed(data):
        first = next((v for v in r if not _blank(v)), None)
        if isinstance(first, str) and _TOTAL.match(first):
            totals += 1
        else:
            break
    ncols = max([len(r) for r in rows] or [0])
    while ncols and all(len(r) < ncols or _blank(r[ncols - 1]) for r in ([header] if header else []) + data):
        ncols -= 1
    skipped = i - (1 if has_header else 0)    # title and blank rows before the header
    return {"titles": titles, "header_row": (offset + skipped + 1) if has_header else None,
            "header": [("" if _blank(v) else str(v).strip()) for v in (header or [])][:ncols],
            "data": [list(r[:ncols]) + [None] * (ncols - len(r[:ncols])) for r in (data[:len(data) - totals] if totals else data)],
            "total_rows": totals, "ncols": ncols,
            "first_data_row": offset + skipped + (2 if has_header else 1)}


# ---------------------------------------------------------------------------
# Types -- proposed from the values, with evidence
# ---------------------------------------------------------------------------
_RE_INT = re.compile(r"^[+-]?\d+$")
_RE_DEC = re.compile(r"^[+-]?(\d+\.\d+|\.\d+|\d{1,3}(,\d{3})+(\.\d+)?)$")
_RE_ISO_D = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_RE_ISO_T = re.compile(r"^\d{4}-\d{2}-\d{2}[ T]\d{1,2}:\d{2}(:\d{2}(\.\d+)?)?$")
_RE_DMY = re.compile(r"^(\d{1,2})[/.-](\d{1,2})[/.-](\d{2}|\d{4})(?:[ T](\d{1,2}):(\d{2})(?::(\d{2}))?)?$")
_RE_CNIC = re.compile(r"^\d{5}-\d{7}-\d$")
_RE_PHONE = re.compile(r"^\+?\d[\d\s-]{7,}\d$")
_BOOL = {"true": True, "false": False, "yes": True, "no": False, "y": True, "n": False}


def _kind(v: Any) -> Tuple[str, Any]:
    """('none' | 'bool' | 'int' | 'dec' | 'date' | 'ts' | 'dmy' | 'text', detail)."""
    if _blank(v):
        return "none", None
    if isinstance(v, bool):
        return "bool", v
    if isinstance(v, int):
        return "int", v
    if isinstance(v, float):
        return ("int", int(v)) if v.is_integer() and abs(v) < 1e15 else ("dec", v)
    if isinstance(v, Decimal):
        return "dec", v
    if isinstance(v, datetime):
        return ("ts", v) if (v.hour, v.minute, v.second, v.microsecond) != (0, 0, 0, 0) else ("date", v)
    if isinstance(v, date):
        return "date", v
    s = str(v).strip()
    if s.lower() in _BOOL:
        return "bool", s
    if _RE_INT.match(s):
        return "int", s
    if _RE_DEC.match(s):
        return "dec", s
    if _RE_ISO_D.match(s):
        return "date", s
    if _RE_ISO_T.match(s):
        return "ts", s
    m = _RE_DMY.match(s)
    if m:
        return "dmy", (int(m.group(1)), int(m.group(2)), bool(m.group(4)))
    return "text", s


def infer_column(label: str, name: str, values: List[Any]) -> Dict[str, Any]:
    """A proposed column: type, nullable, evidence (plain words) and, only if the values cannot settle it, a
    question."""
    total = len(values)
    kinds = [_kind(v) for v in values]
    filled = [(k, d) for k, d in kinds if k != "none"]
    n = len(filled)
    empty = total - n
    col: Dict[str, Any] = {"name": name, "source": label, "nullable": empty > 0, "format": None}
    ev: List[str] = []
    q: Optional[Dict[str, Any]] = None
    if empty:
        ev.append(f"empty in {empty:,} of {total:,}")
    if n == 0:
        col.update(type="text")
        ev.insert(0, "always empty in the file -- kept as text")
        col["evidence"] = "; ".join(ev)
        return col
    counts: Dict[str, int] = {}
    for k, _ in filled:
        counts[k] = counts.get(k, 0) + 1
    strs = [str(d).strip() for k, d in filled if isinstance(d, str)]
    zeros = sum(1 for s in strs if _RE_INT.match(s) and len(s.lstrip("+-")) > 1 and s.lstrip("+-").startswith("0"))
    cnic = sum(1 for s in strs if _RE_CNIC.match(s))
    phone = sum(1 for s in strs if _RE_PHONE.match(s) and (" " in s or "-" in s or s.startswith("+")))
    if zeros:
        col["type"] = "text"
        ev.insert(0, f"text: {zeros:,} of {n:,} values start with 0 (an ID or code -- kept as text, so the zeros stay)")
    elif cnic and cnic == n:
        col["type"] = "text"
        ev.insert(0, f"text: every value looks like a CNIC ({filled[0][1]})")
    elif phone and phone == counts.get("text", 0) + counts.get("int", 0) and phone >= n * 0.9:
        col["type"] = "text"
        ev.insert(0, "text: the values look like phone numbers")
    elif set(counts) == {"bool"}:
        col["type"] = "boolean"
        ev.insert(0, "yes/no values")
    elif set(counts) == {"int"}:
        nums = [int(d) for _, d in filled]
        col["type"] = "integer"
        ev.insert(0, f"whole numbers from {min(nums):,} to {max(nums):,}")
        if _ID_NAME.search(name):
            q = {"kind": "id_or_number", "column": name,
                 "ask": f"Is '{label}' an identifier (kept as text; never added up) or a quantity (a number)?",
                 "options": ["identifier", "number"], "answer": None}
    elif set(counts) <= {"int", "dec"}:
        col["type"] = "decimal"
        scale = max((len(str(d).split(".")[1]) if "." in str(d) else 0) for _, d in filled)
        col["format"] = {"thousands": any("," in str(d) for _, d in filled)}
        ev.insert(0, f"numbers with up to {scale} decimal place(s)" + (" (with thousands separators)"
                                                                         if col["format"]["thousands"] else ""))
    elif set(counts) <= {"date"}:
        col["type"] = "date"
        ev.insert(0, "dates (year-month-day)" if any(isinstance(d, str) for _, d in filled) else "dates")
    elif set(counts) <= {"date", "ts"}:
        col["type"] = "timestamp"
        ev.insert(0, "dates with times")
    elif set(counts) == {"dmy"}:
        parts = [d for _, d in filled]
        first_big = any(a > 12 for a, b, _ in parts)
        second_big = any(b > 12 for a, b, _ in parts)
        col["type"] = "timestamp" if any(t for _, _, t in parts) else "date"
        if first_big and second_big:
            col["type"] = "text"
            ev.insert(0, "dates in both day/month and month/day order -- kept as text")
        elif first_big or second_big:
            order = "dmy" if first_big else "mdy"
            col["format"] = {"date_order": order}
            ev.insert(0, f"dates, {'day' if first_big else 'month'} first (a value above 12 settles it)")
        else:
            ev.insert(0, "dates, but every day and month is 12 or less -- the order cannot be told from the values")
            q = {"kind": "date_order", "column": name,
                 "ask": f"In '{label}', is 03/04/2026 the 3rd of April (day/month) or March 4th (month/day)?",
                 "options": ["day/month", "month/day"], "answer": None}
    else:
        col["type"] = "text"
        if len(counts) > 1:
            parts = sorted(counts.items(), key=lambda x: -x[1])
            share = "; ".join(f"{dict(int='whole number', dec='number', text='text', bool='yes/no', date='date', ts='date-time', dmy='date').get(k, k)} in {c * 100 // n}%"
                              for k, c in parts[:3])
            example = next((str(d) for k, d in filled if k == "text"), "")
            ev.insert(0, f"mixed: {share}" + (f" (e.g. '{example[:20]}')" if example else "") + " -- kept as text")
        else:
            longest = max(len(str(d)) for _, d in filled)
            ev.insert(0, f"text, up to {longest} characters")
    col["evidence"] = "; ".join(ev)
    if q:
        col["question"] = q
    return col


def _snake(label: str, i: int, taken: set) -> str:
    s = re.sub(r"[^a-z0-9]+", "_", (label or "").lower()).strip("_")[:60]
    if not s:
        s = f"column_{i}"
    if s[0].isdigit():
        s = "c_" + s
    base, k = s, 2
    while s in taken:
        s = f"{base}_{k}"
        k += 1
    taken.add(s)
    return s


# ---------------------------------------------------------------------------
# Explore -> a proposal (draft layouts)
# ---------------------------------------------------------------------------
def _stable_files(tenant_id: str, conn: Dict[str, Any]) -> Tuple[List[str], List[Dict[str, Any]]]:
    """(files old enough to read, files left alone with the reason)."""
    inbox = folders(tenant_id, conn["connection_id"])["inbox"]
    pattern = conn["opts"].get("pattern") or "*"
    wait = int(conn["opts"].get("stable_seconds", 60))
    marker = conn["opts"].get("done_marker")
    ready, waiting = [], []
    now = time.time()
    for name in sorted(os.listdir(inbox)):
        p = os.path.join(inbox, name)
        is_delta = os.path.isdir(p) and os.path.isdir(os.path.join(p, "_delta_log"))
        if (not os.path.isfile(p) and not is_delta) or name.startswith(".") or (marker and name.endswith(marker)):
            continue   # ".name.part" = an upload still arriving
        if not fnmatch.fnmatch(name, pattern):
            waiting.append({"file": name, "reason": f"does not match the connection's pattern '{pattern}'"})
            continue
        age = now - (_tree_mtime(p) if is_delta else os.path.getmtime(p))
        if age < wait:
            waiting.append({"file": name, "reason": f"changed {int(age)} s ago -- may still be being written"})
            continue
        if marker and not os.path.exists(p + marker):
            waiting.append({"file": name, "reason": f"no '{name}{marker}' marker yet"})
            continue
        ready.append(p)
    return ready, waiting


def _table_key(file_name: str) -> Tuple[str, str]:
    """('sales', 'sales_*.csv') from 'sales_2026_01.csv' -- files that differ only in their numbers are one table."""
    stem, ext = os.path.splitext(file_name)
    key = re.sub(r"[^a-z0-9]+", "_", re.sub(r"\d+", "", stem.lower())).strip("_") or "file"
    pattern = re.sub(r"\d+", "*", stem)
    pattern = re.sub(r"\*([^A-Za-z]*\*)+", "*", pattern) + ext
    return key, pattern


def _candidates(path: str) -> List[Dict[str, Any]]:
    """Every table one file holds: (part, structure, format, notes)."""
    name = os.path.basename(path)
    why = unreadable_reason(path)
    if why:
        raise FileError(why)
    fmt = registry.format_for(name, path)
    out = []
    if fmt.id == "csv":
        text_, enc, note = _read_text(path)
        delim = "\t" if name.lower().endswith(".tsv") else _sniff_delimiter(text_[:65536])
        rows = _csv_rows(text_, delim)
        blocks = _blocks(rows)
        if not blocks:
            raise FileError("the file is empty")
        first, last = blocks[0][0], blocks[-1][1]
        st = _structure(rows[first:last + 1], offset=first)
        notes = [f"encoding {enc}" + (f" ({note})" if note else ""),
                 "delimiter " + {",": "comma", ";": "semicolon", "\t": "tab", "|": "pipe"}.get(delim, repr(delim))]
        out.append({"part": None, "st": st, "format": {"type": "csv", "delimiter": delim, "encoding": enc}, "notes": notes})
    elif fmt.id in ("excel", "xls"):
        for sh in (_excel_sheets(path) if fmt.id == "excel" else _xls_sheets(path)):
            blocks = _blocks(sh["rows"])
            for bi, (a, b) in enumerate(blocks, 1):
                if b - a < 1:
                    continue
                st = _structure(sh["rows"][a:b + 1], offset=a)
                notes = []
                if sh["hidden"]:
                    notes.append(f"sheet '{sh['sheet']}' is HIDDEN")
                if len(blocks) > 1:
                    notes.append(f"sheet '{sh['sheet']}' holds {len(blocks)} tables; this one is rows {a + 1}-{b + 1}")
                if sh["formulas"]:
                    notes.append(f"{sh['formulas']} formula cell(s) read as their saved values"
                                 + (f"; {sh['unsaved']} have NO saved value (the workbook was never opened in Excel) "
                                    f"and read as empty" if sh["unsaved"] else ""))
                if sh["merged"]:
                    notes.append(f"merged cells: {', '.join(sh['merged'][:5])}")
                out.append({"part": {"sheet": sh["sheet"], "block": bi, "of_blocks": len(blocks)}, "st": st,
                            "format": {"type": fmt.id, "sheet": sh["sheet"], "block": bi}, "notes": notes})
    else:
        t = _arrow_table(path, fmt.id)
        out.append({"part": None, "st": None, "format": {"type": fmt.id}, "arrow": t,
                    "notes": [f"{t.num_rows:,} rows, typed by the file ({fmt.name})"]})
    return out


def formats_read_here() -> str:
    """(.9): the formats this installation reads, generated from the registry
    never a hand-written list that goes stale."""
    return ", ".join(f.name for f in registry.FORMATS.values() if f.status.state == registry.VERIFIED)


def unreadable_reason(path: str) -> Optional[str]:
    """Why a file in the inbox cannot be read HERE, in plain words -- or None. Cheap (no reading): the format is
    not one we read, or the library its reader needs is not installed (like the database test's "the driver for
    this server type is not installed")."""
    name = os.path.basename(path)
    fmt = registry.format_for(name, path)
    if fmt is None or fmt.status.state != registry.VERIFIED:
        return f"'{name}' is not a format read here ({formats_read_here()})"
    from engines import drivers
    for need in drivers.FORMAT_READERS.get(fmt.id, []):
        r = drivers.check(need)
        if not r["ok"]:
            return (f"reading {fmt.name} files needs the library {need[1] or need[0]}, which is not installed in "
                    f"this installation")
    return None


def _arrow_table(path: str, kind: str):
    """Parquet, Avro, ORC or a Delta table folder, as an Arrow table."""
    import pyarrow as pa
    if kind == "parquet":
        import pyarrow.parquet as pq
        return pq.read_table(path)
    if kind == "orc":
        import pyarrow.orc as po
        return po.read_table(path)
    if kind == "delta":
        from deltalake import DeltaTable
        return DeltaTable(path).to_pyarrow_table()
    if kind == "avro":
        import fastavro
        with open(path, "rb") as fh:
            rows = list(fastavro.reader(fh))
        return pa.Table.from_pylist(rows)
    raise FileError(f"not an Arrow-typed format: {kind}")


def _xls_sheets(path: str) -> List[Dict[str, Any]]:
    """An old .xls workbook in the shape _excel_sheets gives (dates converted; formulas are stored as values)."""
    import xlrd
    from datetime import datetime as _dt
    book = xlrd.open_workbook(path, formatting_info=False)
    out = []
    for sh in book.sheets():
        rows = []
        for r in range(sh.nrows):
            row = []
            for c in range(sh.ncols):
                cell = sh.cell(r, c)
                if cell.ctype == xlrd.XL_CELL_EMPTY or cell.ctype == xlrd.XL_CELL_BLANK:
                    row.append(None)
                elif cell.ctype == xlrd.XL_CELL_DATE:
                    row.append(_dt(*xlrd.xldate_as_tuple(cell.value, book.datemode)))
                elif cell.ctype == xlrd.XL_CELL_BOOLEAN:
                    row.append(bool(cell.value))
                elif cell.ctype == xlrd.XL_CELL_ERROR:
                    row.append(None)
                else:
                    row.append(cell.value)
            rows.append(row)
        out.append({"sheet": sh.name, "hidden": bool(sh.visibility), "rows": rows,
                    "merged": [f"rows {a + 1}-{b}, cols {c + 1}-{d}" for a, b, c, d in sh.merged_cells],
                    "formulas": 0, "unsaved": 0})
    return out


def _parquet_columns(t) -> List[Dict[str, Any]]:
    import pyarrow.types as pt
    cols, taken = [], set()
    for i, f in enumerate(t.schema, 1):
        ty = f.type
        kind = ("integer" if pt.is_integer(ty) else "decimal" if (pt.is_floating(ty) or pt.is_decimal(ty))
                else "boolean" if pt.is_boolean(ty) else "date" if pt.is_date(ty)
                else "timestamp" if pt.is_timestamp(ty) else "text")
        nulls = t.column(i - 1).null_count
        cols.append({"name": _snake(f.name, i, taken), "source": f.name, "type": kind, "nullable": nulls > 0,
                     "format": None, "evidence": f"the file says {ty}" + (f"; empty in {nulls:,}" if nulls else "")})
    return cols


def explore(tenant_id: str, connection_id: str) -> Dict[str, Any]:
    """READ-ONLY on the files. Proposes tables, columns and types with evidence, and the real questions; stores
    each proposal as a DRAFT layout (replacing an earlier draft). A table with a CONFIRMED layout is only checked
    against it. Returns {tables: [...], waiting: [...], unreadable: [...]}."""
    conn = _file_conn(connection_id, tenant_id)
    ready, waiting, zip_problems = _ready_files(tenant_id, conn)   # a .zip in the inbox is unpacked
    groups: Dict[str, Dict[str, Any]] = {}
    unreadable = list(zip_problems)
    json_groups: Dict[str, Dict[str, Any]] = {}
    for path in ready:
        name = os.path.basename(path)
        f_ = registry.format_for(name)
        if f_ is not None and f_.id == "json":
            key, pattern = _table_key(name)
            jg = json_groups.setdefault(key, {"files": [], "pattern": pattern, "patterns": []})
            if pattern not in jg["patterns"]:
                jg["patterns"].append(pattern)
            jg["files"].append(path)
            continue
        try:
            cands = _candidates(path)
        except Exception as exc:  # noqa: BLE001 -- reported, the others carry on
            unreadable.append({"file": name, "reason": str(exc) if isinstance(exc, FileError) else
                               "could not be read as its format says"})
            logger.warning("explore: %s unreadable", name, exc_info=True)
            continue
        key, pattern = _table_key(name)
        for c in cands:
            part = c["part"]
            tkey = key if not part or (part["of_blocks"] == 1 and len(cands) == 1) else \
                f"{key}_{re.sub(r'[^a-z0-9]+', '_', part['sheet'].lower()).strip('_')}" + \
                (f"_{part['block']}" if part["of_blocks"] > 1 else "")
            g = groups.setdefault(tkey, {"files": [], "cands": [], "pattern": pattern, "patterns": []})
            if pattern not in g["patterns"]:
                g["patterns"].append(pattern)
            g["files"].append(name)
            g["cands"].append(c)
    tables = []
    for gkey, jg in json_groups.items():
        try:
            tables += _explore_json(tenant_id, connection_id, gkey, jg)
        except Exception as exc:  # noqa: BLE001
            import files_json as FJ
            reason = str(exc) if isinstance(exc, (FileError, FJ.JsonFileError)) else "could not be read as JSON"
            logger.warning("explore json %s", gkey, exc_info=True)
            unreadable += [{"file": os.path.basename(p), "reason": reason} for p in jg["files"]]
    for tkey, g in groups.items():
        c = g["cands"][-1]                      # the newest file decides; differences are reported
        notes = list(dict.fromkeys(n for cc in g["cands"] for n in cc["notes"]))
        questions: List[Dict[str, Any]] = []
        if c["format"]["type"] in ARROW_FORMATS:
            cols = _parquet_columns(c["arrow"])
            fmt = {"type": c["format"]["type"]}
        else:
            st = c["st"]
            fmt = dict(c["format"], header_row=st["header_row"], first_data_row=st["first_data_row"],
                       drop_total_rows=bool(st["total_rows"]), drop_last_rows=0)
            if st["titles"]:
                notes.append(f"title row(s) {', '.join(map(str, st['titles']))} skipped")
            if st["header_row"]:
                notes.append(f"the column names are on row {st['header_row']}")
            else:
                notes.append("no row of column names found -- columns named column_1, column_2, ...")
            if st["total_rows"]:
                notes.append(f"the last {st['total_rows']} row(s) are labelled as totals -- left out")
            labels = st["header"] if st["header_row"] else [f"column_{i}" for i in range(1, st["ncols"] + 1)]
            labels = labels + [f"column_{i}" for i in range(len(labels) + 1, st["ncols"] + 1)]
            data = [r for cc in g["cands"] if cc["st"] for r in cc["st"]["data"]]
            taken: set = set()
            cols = []
            for i, lab in enumerate(labels):
                vals = [r[i] if i < len(r) else None for r in data[:SAMPLE]]
                col = infer_column(lab or f"column_{i + 1}", _snake(lab, i + 1, taken), vals)
                cols.append(col)
            # an unlabelled last row whose numbers are the sums of the rows above -> ask, never guess
            if not st["total_rows"] and len(st["data"]) > 2:
                last, above = st["data"][-1], st["data"][:-1]
                numeric = [i for i, cl in enumerate(cols) if cl["type"] in ("integer", "decimal")]
                sums_match = numeric and all(
                    _num(last[i]) is not None and abs(sum(_num(r[i]) or 0 for r in above) - _num(last[i])) < 1e-6
                    for i in numeric)
                if sums_match:
                    questions.append({"kind": "total_row", "column": None,
                                      "ask": "The last row's numbers are the sums of the rows above. Is it a total "
                                             "row (to be left out)?", "options": ["total", "data"], "answer": None})
            if len({tuple(cc["st"]["header"]) for cc in g["cands"] if cc["st"]}) > 1:
                notes.append("the files do not all have the same columns -- the newest file's are proposed")
        for cl in cols:
            if cl.get("question"):
                questions.append(cl.pop("question"))
        layout = {"table": tkey, "source": {"pattern": g["pattern"], "patterns": g["patterns"]}, "format": fmt,
                  "mode": "append", "key": [],
                  "on_resend": "hold", "columns": cols, "questions": questions, "notes": notes,
                  "explored_files": sorted(set(g["files"]))}
        confirmed = _latest(connection_id, tkey, "confirmed")
        if confirmed:
            diff = _shape_diff(confirmed["layout"], cols)
            tables.append({"table": tkey, "status": "confirmed", "version": confirmed["version"],
                           "files": sorted(set(g["files"])), "differences": diff})
            continue
        lid = _save(tenant_id, connection_id, tkey, layout, "draft")
        tables.append({"table": tkey, "status": "draft", "layout_id": lid, "files": sorted(set(g["files"])),
                       "columns": cols, "questions": questions, "notes": notes, "format": fmt})
    engagement.record(tenant_id, "outcome",
                      f"Files explored on '{conn['connection_name']}': {len(tables)} table(s) proposed from "
                      f"{len(ready)} file(s)" + (f"; {len(unreadable)} unreadable" if unreadable else "")
                      + (f"; {len(waiting)} left alone" if waiting else "") + ".",
                      source_key=f"files:explore:{connection_id}:{uuid.uuid4().hex[:10]}", connection_id=connection_id)
    return {"tables": tables, "waiting": waiting, "unreadable": unreadable}


def _stored_structure(connection_id: str, group: str) -> Dict[str, str]:
    for st in ("draft", "confirmed"):
        r = _latest(connection_id, group, st)
        if r:
            lay = r["layout"] if isinstance(r["layout"], dict) else json.loads(r["layout"])
            if (lay.get("format") or {}).get("type") == "json":
                return dict((lay["format"].get("structure") or {}))
    return {}


def _explore_json(tenant_id: str, connection_id: str, group: str, jg: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Profile EVERY record of every file of the group (streamed), apply the stored structure choices over the
    proposed defaults, build the tables, store each as a draft (unless confirmed: then check)."""
    import itertools
    import files_json as FJ
    infos, factories = [], []
    for p in sorted(jg["files"]):
        info, fac = FJ.open_records(p)
        infos.append(info)
        factories.append(fac)
    stats, n = FJ.profile(itertools.chain.from_iterable(f() for f in factories))
    if n == 0:
        raise FileError("no records in the file(s)")
    chosen = _stored_structure(connection_id, group)
    structure = FJ.default_structure(stats)
    structure.update({k: v for k, v in chosen.items() if k in structure})
    key_answer = chosen.get("$key")
    built = FJ.build_tables(group, stats, n, structure, infer_column, key_answer=key_answer)
    shapes = sorted({i["shape"] for i in infos})
    rpaths = sorted({i["records_path"] for i in infos if i["records_path"]})
    notes = list(dict.fromkeys(nn for i in infos for nn in i["notes"])) + [f"{n:,} record(s) read, every one walked"]
    if len(rpaths) > 1:
        notes.append(f"the files keep their records under different paths: {', '.join(rpaths)}")
    fmt = {"type": "json", "shape": shapes[0] if len(shapes) == 1 else "mixed", "records_path": rpaths[0] if rpaths else None,
           "structure": {**structure, **({"$key": key_answer} if key_answer else {})}, "group": group}
    choices = FJ.structure_choices(stats, structure, n)
    out = []
    for t in built:
        questions = []
        for c in t["columns"]:
            if c.get("question"):
                questions.append(c.pop("question"))
        layout = {"table": t["table"], "source": {"pattern": jg["pattern"], "patterns": jg["patterns"]}, "format": fmt,
                  "json": t["json"],
                  "mode": t["mode"], "key": t["key"], "on_resend": "hold", "columns": t["columns"],
                  "questions": questions, "notes": (notes if t["json"]["kind"] == "root" else []) + t.get("notes", []),
                  "explored_files": [os.path.basename(p) for p in sorted(jg["files"])]}
        if t["json"]["kind"] == "root":
            layout["structure_choices"] = choices
        confirmed = _latest(connection_id, t["table"], "confirmed")
        if confirmed:
            out.append({"table": t["table"], "status": "confirmed", "version": confirmed["version"],
                        "files": layout["explored_files"], "differences": _shape_diff(confirmed["layout"], t["columns"])})
            continue
        lid = _save(tenant_id, connection_id, t["table"], layout, "draft")
        out.append({"table": t["table"], "status": "draft", "layout_id": lid, "files": layout["explored_files"],
                    "columns": t["columns"], "questions": questions, "notes": layout["notes"], "format": fmt})
    # drafts of tables the new structure no longer makes are removed
    keep = {t["table"] for t in built}
    for r in database.fetch_all("SELECT layout_id, table_name, layout FROM file_layout WHERE connection_id = :c AND "
                                "status = 'draft'", {"c": connection_id}):
        lay = r["layout"] if isinstance(r["layout"], dict) else json.loads(r["layout"])
        if (lay.get("format") or {}).get("group") == group and r["table_name"] not in keep:
            database.execute("DELETE FROM file_layout WHERE layout_id = :id", {"id": r["layout_id"]})
    return out


def set_structure(tenant_id: str, connection_id: str, group: str, choices: Dict[str, str], key: Optional[str],
                  by: str) -> Dict[str, Any]:
    """A person chooses how each list / object of a JSON group becomes SQL (and which field identifies a record);
    the proposal is rebuilt from the files with those choices."""
    user = database.fetch_one("SELECT email, active_flag FROM app_user WHERE user_id = :a OR lower(email) = lower(:a)",
                              {"a": by or ""})
    if not user or not user["active_flag"]:
        raise FileError("The structure is chosen by a named, active user of this installation.")
    row = _latest(connection_id, group, "draft") or _latest(connection_id, group, "confirmed")
    if not row:
        raise FileError(f"No JSON proposal for '{group}' -- run explore first.")
    lay = row["layout"] if isinstance(row["layout"], dict) else json.loads(row["layout"])
    allowed = {c["path"]: c["options"] for c in lay.get("structure_choices") or []}
    for p, ch in choices.items():
        if p not in allowed or ch not in allowed[p]:
            raise FileError(f"'{ch}' is not a choice for '{p}'.")
    opts = (lay.get("json") or {}).get("key_options") or []
    if key and key not in opts:
        raise FileError(f"'{key}' cannot identify a record (choose one of: {', '.join(opts)}).")
    st = dict(lay["format"].get("structure") or {})
    st.update(choices)
    if key:
        st["$key"] = key
    if row["status"] == "draft":
        lay["format"]["structure"] = st
        database.execute("UPDATE file_layout SET layout = CAST(:l AS JSONB) WHERE layout_id = :id",
                         {"l": json.dumps(lay, default=str), "id": row["layout_id"]})
    else:  # only a confirmed layout so far: a new draft carries the choices
        lay["format"]["structure"] = st
        _save(tenant_id, connection_id, group, lay, "draft")
    engagement.record(tenant_id, "decision", f"JSON structure of '{group}' chosen by {user['email']}: "
                      + ", ".join(f"{k} -> {v}" for k, v in sorted(choices.items())) + (f"; key {key}" if key else ""),
                      source_key=f"files:structure:{connection_id}:{group}:{uuid.uuid4().hex[:8]}",
                      connection_id=connection_id, actor=user["email"])
    return explore(tenant_id, connection_id)


def _num(v: Any) -> Optional[float]:
    k, d = _kind(v)
    if k in ("int", "dec"):
        try:
            return float(str(d).replace(",", ""))
        except ValueError:
            return None
    return None


def _shape_diff(layout: Dict[str, Any], cols: List[Dict[str, Any]]) -> List[str]:
    want = {c["source"].strip().lower() for c in layout["columns"]}
    have = {c["source"].strip().lower() for c in cols}
    out = []
    if want - have:
        out.append("missing: " + ", ".join(sorted(want - have)))
    if have - want:
        out.append("new: " + ", ".join(sorted(have - want)))
    return out


# ---------------------------------------------------------------------------
# Layouts -- draft, confirmed (versioned), retired
# ---------------------------------------------------------------------------
def _latest(connection_id: str, table: str, status: str) -> Optional[Dict[str, Any]]:
    return database.fetch_one("SELECT * FROM file_layout WHERE connection_id = :c AND table_name = :t AND status = :s "
                              "ORDER BY version DESC LIMIT 1", {"c": connection_id, "t": table, "s": status})


def _save(tenant_id: str, connection_id: str, table: str, layout: Dict[str, Any], status: str,
          by: Optional[str] = None) -> str:
    v = database.fetch_one("SELECT COALESCE(MAX(version), 0) + 1 AS v FROM file_layout WHERE connection_id = :c "
                           "AND table_name = :t", {"c": connection_id, "t": table})["v"]
    if status == "draft":
        database.execute("DELETE FROM file_layout WHERE connection_id = :c AND table_name = :t AND status = 'draft'",
                         {"c": connection_id, "t": table})
    layout = dict(layout, version=v)
    lid = f"fl_{uuid.uuid4().hex[:12]}"
    database.execute("INSERT INTO file_layout (layout_id, tenant_id, connection_id, table_name, version, status, layout, "
                     "confirmed_by, confirmed_at) VALUES (:id, :t, :c, :tb, :v, :s, CAST(:l AS JSONB), :by, "
                     "CASE WHEN :s = 'confirmed' THEN now() END)",
                     {"id": lid, "t": tenant_id, "c": connection_id, "tb": table, "v": v, "s": status,
                      "l": json.dumps(layout, default=str), "by": by})
    return lid


def layouts(tenant_id: str, connection_id: str) -> List[Dict[str, Any]]:
    _file_conn(connection_id, tenant_id)
    return database.fetch_all("SELECT layout_id, table_name, version, status, confirmed_by, confirmed_at, created_at "
                              "FROM file_layout WHERE connection_id = :c ORDER BY table_name, version", {"c": connection_id})


def export_layout(tenant_id: str, connection_id: str, table: str) -> Dict[str, Any]:
    """The newest draft, else the confirmed layout, as JSON -- to edit, answer the questions, and confirm."""
    _file_conn(connection_id, tenant_id)
    row = _latest(connection_id, table, "draft") or _latest(connection_id, table, "confirmed")
    if not row:
        raise FileError(f"No layout for '{table}' -- run explore first.")
    lay = row["layout"] if isinstance(row["layout"], dict) else json.loads(row["layout"])
    return dict(lay, connection_id=connection_id)


def _apply_answers(lay: Dict[str, Any]) -> None:
    for q in lay.get("questions") or []:
        if q.get("answer") not in q.get("options", []):
            raise FileError(f"Not answered: {q['ask']} ({' / '.join(q['options'])})")
        col = next((c for c in lay["columns"] if c["name"] == q.get("column")), None)
        if q["kind"] == "date_order" and col:
            col["format"] = dict(col.get("format") or {}, date_order="dmy" if q["answer"] == "day/month" else "mdy")
        elif q["kind"] == "id_or_number" and col:
            col["type"] = "text" if q["answer"] == "identifier" else "integer"
        elif q["kind"] == "total_row":
            lay["format"]["drop_last_rows"] = 1 if q["answer"] == "total" else 0


def confirm_layout(tenant_id: str, connection_id: str, layout: Dict[str, Any], by: str) -> Dict[str, Any]:
    """A named active user confirms a layout (edited or not; every question answered) -> a new CONFIRMED version;
    earlier confirmed versions and drafts of that table are retired. A customer's layout sent up front is
    confirmed the same way."""
    user = database.fetch_one("SELECT email, active_flag FROM app_user WHERE user_id = :a OR lower(email) = lower(:a)",
                              {"a": by or ""})
    if not user or not user["active_flag"]:
        raise FileError("A layout is confirmed by a named, active user of this installation (--by <email>).")
    conn = _file_conn(connection_id, tenant_id)
    lay = json.loads(json.dumps(layout))
    table = lay.get("table") or ""
    if not _IDENT.match(table):
        raise FileError("The table name must be lower-case letters, digits and _ (starting with a letter).")
    cols = lay.get("columns") or []
    if not cols:
        raise FileError("A layout needs at least one column.")
    names = [c.get("name") for c in cols]
    bad = [n for n in names if not _IDENT.match(n or "") or n.startswith("_")]
    if bad:
        raise FileError(f"Column names must be lower-case letters, digits and _ : {', '.join(map(str, bad))}")
    if len(set(names)) != len(names):
        raise FileError("Two columns have the same name.")
    for c in cols:
        if c.get("type") not in TYPES:
            raise FileError(f"Column '{c['name']}': the type is one of {', '.join(TYPES)}.")
        if not (c.get("source") or "").strip() and (lay.get("format") or {}).get("type") not in ARROW_FORMATS:
            raise FileError(f"Column '{c['name']}' does not say which column of the file it is (source).")
    if lay.get("mode") not in MODES:
        raise FileError(f"The mode is one of {', '.join(MODES)}.")
    if lay.get("on_resend") not in ON_RESEND:
        raise FileError(f"on_resend is one of {', '.join(ON_RESEND)}.")
    key = lay.get("key") or []
    if lay["mode"] == "merge" and (not key or not set(key) <= set(names)):
        raise FileError("A merge needs a key: one or more of the layout's columns.")
    _apply_answers(lay)
    lay.pop("connection_id", None)
    lid = _save(tenant_id, connection_id, table, lay, "confirmed", by=user["email"])
    database.execute("UPDATE file_layout SET status = 'retired' WHERE connection_id = :c AND table_name = :t AND "
                     "layout_id <> :id AND status IN ('draft', 'confirmed')", {"c": connection_id, "t": table, "id": lid})
    v = database.fetch_one("SELECT version FROM file_layout WHERE layout_id = :id", {"id": lid})["version"]
    engagement.record(tenant_id, "decision", f"File layout '{table}' (version {v}) confirmed by {user['email']} on "
                      f"'{conn['connection_name']}': {len(cols)} column(s), mode {lay['mode']}.",
                      source_key=f"files:layout:{lid}", connection_id=connection_id, actor=user["email"])
    return {"layout_id": lid, "version": v, "table": table}


# ---------------------------------------------------------------------------
# Reading a file WITH its confirmed layout, and converting to the confirmed types
# ---------------------------------------------------------------------------
def _patterns(src: Dict[str, Any]) -> List[str]:
    return list(src.get("patterns") or []) or [src["pattern"]]


def _layout_for(file_name: str, confirmed: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Every confirmed layout one of whose patterns matches (a group may span extensions: .json + .jsonl, .csv + .tsv)."""
    return [r for r in confirmed if any(fnmatch.fnmatch(file_name, p) for p in _patterns(r["layout"]["source"]))]


def _rows_with_layout(path: str, lay: Dict[str, Any]) -> Tuple[List[str], List[List[Any]], int]:
    """(the file's column labels, data rows, first data row number) as the confirmed layout says to read it."""
    fmt = lay["format"]
    if fmt["type"] in ARROW_FORMATS:
        t = _arrow_table(path, fmt["type"])
        return list(t.column_names), [list(r.values()) for r in t.to_pylist()], 1
    if fmt["type"] == "csv":
        text_, _, _ = _read_text(path, fmt.get("encoding"))
        rows = _csv_rows(text_, fmt["delimiter"])
    else:
        sheets = {s["sheet"]: s for s in (_excel_sheets(path) if fmt["type"] == "excel" else _xls_sheets(path))}
        if fmt["sheet"] not in sheets:
            raise _Mismatch(f"the sheet '{fmt['sheet']}' is not in this workbook")
        rows = sheets[fmt["sheet"]]["rows"]
        blocks = _blocks(rows)
        if fmt.get("block", 1) > len(blocks):
            raise _Mismatch(f"the sheet '{fmt['sheet']}' has no table number {fmt.get('block', 1)}")
        a, b = blocks[fmt.get("block", 1) - 1]
        rows = [None] * a + rows[a:b + 1]   # keep the file's own row numbers
    hr = fmt.get("header_row")
    labels = [("" if _blank(v) else str(v).strip()) for v in rows[hr - 1]] if hr else []
    data = rows[fmt.get("first_data_row", (hr or 0) + 1) - 1:]
    data = [r for r in data if r is not None]
    while data and not _nonblank(data[-1]):
        data.pop()
    if fmt.get("drop_total_rows"):
        while data:
            first = next((v for v in data[-1] if not _blank(v)), None)
            if isinstance(first, str) and _TOTAL.match(first):
                data.pop()
            else:
                break
    if fmt.get("drop_last_rows"):
        data = data[:len(data) - int(fmt["drop_last_rows"])]
    if fmt["type"] == "excel":
        stop = next((i for i, r in enumerate(data) if not _nonblank(r)), None)
        data = data[:stop] if stop is not None else data
    return labels, data, fmt.get("first_data_row", 1)


class _Mismatch(FileError):
    """The file does not match its confirmed layout -> HELD for a person, never guessed."""


def _convert(v: Any, col: Dict[str, Any]) -> Any:
    t = col["type"]
    if t == "json":
        return None if v is None else json.dumps(v, ensure_ascii=False)
    if isinstance(v, (dict, list)):
        raise ValueError("an object or list, not a single value (keep it as JSON or make it a table)")
    if _blank(v):
        return None
    if t == "text":
        if isinstance(v, float) and v.is_integer():
            return str(int(v))
        if isinstance(v, (datetime, date)):
            return v.isoformat()
        return str(v).strip()
    if t == "integer":
        k, d = _kind(v)
        if k != "int":
            raise ValueError("not a whole number")
        return int(d)
    if t == "decimal":
        k, d = _kind(v)
        if k not in ("int", "dec"):
            raise ValueError("not a number")
        return Decimal(str(d).replace(",", ""))
    if t == "boolean":
        if isinstance(v, bool):
            return v
        s = str(v).strip().lower()
        if s in _BOOL:
            return _BOOL[s]
        raise ValueError("not yes/no")
    if isinstance(v, datetime):
        return v.date() if t == "date" else v
    if isinstance(v, date):
        return v if t == "date" else datetime(v.year, v.month, v.day)
    s = str(v).strip()
    try:
        if _RE_ISO_D.match(s) or _RE_ISO_T.match(s):
            dt = datetime.fromisoformat(s.replace(" ", "T"))
            return dt.date() if t == "date" else dt
    except ValueError:
        raise ValueError("not a valid date") from None
    m = _RE_DMY.match(s)
    order = ((col.get("format") or {}).get("date_order"))
    if m and order:
        a, b, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
        y = y + 2000 if y < 100 else y
        d_, mo = (a, b) if order == "dmy" else (b, a)
        dt = datetime(y, mo, d_, int(m.group(4) or 0), int(m.group(5) or 0), int(m.group(6) or 0))
        return dt.date() if t == "date" else dt
    raise ValueError("not a date in the confirmed form")


def _typed_rows_json(path: str, lay: Dict[str, Any]) -> Tuple[List[Dict[str, Any]], int]:
    import files_json as FJ
    try:
        recs = FJ.records_for_layout(path, lay["format"])
        out, n = [], 0
        for rn, raw in FJ.table_rows(recs, lay):
            n = rn
            row = {}
            for c in lay["columns"]:
                v = raw.get(c["name"])
                if (v is None or (isinstance(v, str) and not v.strip())) and not c.get("nullable", True):
                    raise _Mismatch(f"record {rn}: '{c['source']}' is missing, the layout says it never is")
                try:
                    row[c["name"]] = _convert(v, c)
                except ValueError as exc:
                    raise _Mismatch(f"record {rn}: '{c['source']}' = '{str(v)[:40]}' is {exc} "
                                    f"(the layout says {c['type']})") from None
            out.append(row)
    except FJ.JsonFileError as exc:
        raise FileError(str(exc)) from None
    return out, n


def _typed_rows(path: str, lay: Dict[str, Any]) -> Tuple[List[Dict[str, Any]], int]:
    if lay["format"]["type"] == "json":
        return _typed_rows_json(path, lay)
    labels, data, first = _rows_with_layout(path, lay)
    cols = lay["columns"]
    if lay["format"]["type"] not in ARROW_FORMATS and lay["format"].get("header_row"):
        have = {l.strip().lower(): i for i, l in enumerate(labels) if l}
        want = [c["source"].strip().lower() for c in cols]
        missing = [c["source"] for c in cols if c["source"].strip().lower() not in have]
        extra = [l for l in labels if l and l.strip().lower() not in set(want)]
        if missing or extra:
            raise _Mismatch("the columns differ from the confirmed layout"
                            + (f" -- missing: {', '.join(missing)}" if missing else "")
                            + (f" -- new: {', '.join(extra)}" if extra else ""))
        idx = [have[c["source"].strip().lower()] for c in cols]
    elif lay["format"]["type"] in ARROW_FORMATS:
        have = {l: i for i, l in enumerate(labels)}
        missing = [c["source"] for c in cols if c["source"] not in have]
        if missing:
            raise _Mismatch(f"the columns differ from the confirmed layout -- missing: {', '.join(missing)}")
        idx = [have[c["source"]] for c in cols]
    else:
        idx = list(range(len(cols)))
    out = []
    for n, r in enumerate(data):
        if not _nonblank(r):      # a blank line inside a CSV is not a row
            continue
        row = {}
        for c, i in zip(cols, idx):
            v = r[i] if i < len(r) else None
            if _blank(v) and not c.get("nullable", True):
                raise _Mismatch(f"row {first + n}: '{c['source']}' is empty, the layout says it never is")
            try:
                row[c["name"]] = _convert(v, c)
            except ValueError as exc:
                raise _Mismatch(f"row {first + n}: '{c['source']}' = '{str(v)[:40]}' is {exc} "
                                f"(the layout says {c['type']})") from None
        out.append(row)
    return out, len(data)


# ---------------------------------------------------------------------------
# Landing
# ---------------------------------------------------------------------------
def _landed_connection(conn: Dict[str, Any], admin: Dict[str, Any]) -> Dict[str, Any]:
    """The landing schema as an ordinary PostgreSQL SOURCE connection (created once): discovery, profiling, the
    consultant, facts and Ask then work on landed files unchanged."""
    lid = f"{conn['connection_id']}_landed"
    row = database.fetch_one("SELECT * FROM connection_metadata WHERE connection_id = :c", {"c": lid})
    if row:
        return row
    tgt = database.fetch_one("SELECT * FROM connection_metadata WHERE connection_id = :c",
                             {"c": conn["opts"]["landing_target"]})
    if not tgt:
        raise FileError(f"The landing target '{conn['opts']['landing_target']}' no longer exists.")
    opts = source.connection_options(tgt)
    opts["landed_from"] = conn["connection_id"]
    database.execute(
        "INSERT INTO connection_metadata (connection_id, tenant_id, connection_name, type, host, port, database, schema, "
        "username, password, authentication_type, credential_secret, options, connection_role, active_flag) "
        "SELECT :lid, tenant_id, :name, type, host, port, database, :schema, username, password, authentication_type, "
        "credential_secret, :opts, 'SOURCE', TRUE FROM connection_metadata WHERE connection_id = :tgt",
        {"lid": lid, "name": f"{conn['connection_name']} (landed)", "schema": conn["opts"]["landing_schema"],
         "opts": json.dumps(opts), "tgt": tgt["connection_id"]})
    connections._record(conn["tenant_id"], lid, "connection_created", admin,
                        f"Connection '{conn['connection_name']} (landed)' created by {admin['email']}: the landed files "
                        f"of '{conn['connection_name']}' as a SOURCE.", {"landed_from": conn["connection_id"]})
    return database.fetch_one("SELECT * FROM connection_metadata WHERE connection_id = :c", {"c": lid})


def _q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _ensure_table(c, schema: str, lay: Dict[str, Any]) -> None:
    c.execute(text(f"CREATE SCHEMA IF NOT EXISTS {_q(schema)}"))
    cols = ", ".join(f"{_q(col['name'])} {_SQL_TYPE[col['type']]}" for col in lay["columns"])
    c.execute(text(f"CREATE TABLE IF NOT EXISTS {_q(schema)}.{_q(lay['table'])} ({cols}, "
                   f"_source_file_id TEXT NOT NULL, _loaded_at TIMESTAMPTZ NOT NULL DEFAULT now())"))
    have = {r[0]: r[1] for r in c.execute(text(
        "SELECT column_name, data_type FROM information_schema.columns WHERE table_schema = :s AND table_name = :t"),
        {"s": schema, "t": lay["table"]})}
    pg = {"text": "text", "integer": "bigint", "decimal": "numeric", "boolean": "boolean", "date": "date",
          "timestamp": "timestamp without time zone", "json": "jsonb"}
    for col in lay["columns"]:
        if col["name"] not in have:
            c.execute(text(f"ALTER TABLE {_q(schema)}.{_q(lay['table'])} ADD COLUMN {_q(col['name'])} "
                           f"{_SQL_TYPE[col['type']]}"))
        elif have[col["name"]] != pg[col["type"]]:
            raise _Mismatch(f"the landed table already has '{col['name']}' as {have[col['name']]}, the confirmed layout "
                            f"says {col['type']} -- a changed type needs the table rebuilt first")


def _land(conn: Dict[str, Any], admin: Dict[str, Any], lay: Dict[str, Any], rows: List[Dict[str, Any]],
          file_id: str, undo_file_ids: List[str]) -> int:
    landed = _landed_connection(conn, admin)
    schema = conn["opts"]["landing_schema"]
    LE = None  # the default survives the open release
    pass  # (full-version code removed in the open edition)
    rows, erased_skipped = (LE.skip_erased(conn["tenant_id"], landed["connection_id"], schema, lay["table"], rows) if LE else (rows, 0))
    if erased_skipped:                     # people on the erasure list never land again
        import engagement
        engagement.record(conn["tenant_id"], "note", f"{schema}.{lay['table']}: {erased_skipped} row(s) of people whose "
                                                     f"data was erased were skipped (file {file_id}).",
                          source_key=f"erasure_skip:{file_id}:{lay['table']}", actor=admin["email"])
    enc = (LE.plan(conn["tenant_id"], landed["connection_id"], schema, lay, rows) if LE and LE.active(conn["tenant_id"]) else {})
    if enc:
        lay = LE.text_layout(lay, enc)
        rows = LE.encrypt_rows(conn["tenant_id"], rows, enc)
    backfilled: Dict[str, int] = {}
    eng = source.open_engine(source.build_source_connection(landed))
    tbl = f"{_q(schema)}.{_q(lay['table'])}"
    names = [c["name"] for c in lay["columns"]]
    try:
        with eng.begin() as c:   # ONE file = ONE transaction
            if enc:
                backfilled = LE.prepare_table(c, conn["tenant_id"], schema, lay["table"], enc)
            _ensure_table(c, schema, lay)
            for fid in undo_file_ids:
                c.execute(text(f"DELETE FROM {tbl} WHERE _source_file_id = :f"), {"f": fid})
            if lay["mode"] == "replace":
                c.execute(text(f"DELETE FROM {tbl}"))
            elif lay["mode"] == "merge" and rows:
                key = lay["key"]
                # a key repeated WITHIN the file (the same customer in many orders): one row per key, the last wins
                rows = list({tuple(r[k] for k in key): r for r in rows}.values())
                cond = " AND ".join(f"{_q(k)} IS NOT DISTINCT FROM :k{i}" for i, k in enumerate(key))
                c.execute(text(f"DELETE FROM {tbl} WHERE {cond}"),
                          [{f"k{i}": r[k] for i, k in enumerate(key)} for r in rows])
            if rows:
                cols = ", ".join(_q(n) for n in names) + ", _source_file_id"
                vals = ", ".join(f":p{i}" for i in range(len(names))) + ", :fid"
                c.execute(text(f"INSERT INTO {tbl} ({cols}) VALUES ({vals})"),
                          [{**{f"p{i}": r[n] for i, n in enumerate(names)}, "fid": file_id} for r in rows])
    finally:
        eng.dispose()
    if enc:
        LE.record(conn["tenant_id"], schema, lay["table"], enc, backfilled, file_id, admin["email"])
    return len(rows)


def _move(path: str, folder: str, file_id: str) -> str:
    dest = os.path.join(folder, f"{file_id}__{os.path.basename(path)}")
    shutil.move(path, dest)
    return dest


def _ledger(conn, file_id, name, st, h, status, *, table=None, layout_id=None, rows_read=None, rows_landed=None,
            reason=None, archive=None, by=None) -> None:
    """One row per (file, table) processed. Its file_id is what that table's rows carry as _source_file_id."""
    database.execute(
        "INSERT INTO file_ledger (file_id, tenant_id, connection_id, file_name, size_bytes, modified_at, content_hash, "
        "status, table_name, layout_id, rows_read, rows_landed, reason, archive_path, processed_by) VALUES (:id, :t, :c, "
        ":n, :sz, :m, :h, :s, :tb, :l, :rr, :rl, :r, :a, :by)",
        {"id": file_id, "t": conn["tenant_id"], "c": conn["connection_id"], "n": name, "sz": st.st_size,
         "m": datetime.fromtimestamp(st.st_mtime, timezone.utc), "h": h, "s": status, "tb": table, "l": layout_id,
         "rr": rows_read, "rl": rows_landed, "r": reason, "a": archive, "by": by})


def check(tenant_id: str, connection_id: str, actor: str) -> Dict[str, Any]:
    """ADMIN ONLY. Process every new file of the inbox through the ledger and its confirmed layout (see the module
    docstring). One check per connection at a time. Returns what happened to each file, in plain words."""
    admin = connections.require_admin(actor)
    conn = _file_conn(connection_id, tenant_id)
    f = folders(tenant_id, connection_id)
    lock = database.get_engine().connect()
    try:
        got = lock.execute(text("SELECT pg_try_advisory_lock(hashtext(:k))"), {"k": f"files:{connection_id}"}).scalar()
        if not got:
            raise FileError("A check of this connection is already running -- try again when it has finished.")
        remote = conn["opts"].get("location", "managed_folder") != "managed_folder"
        pulled, remote_problem = {"pulled": [], "skipped": []}, None
        FR = None  # the default survives the open release
        if remote:
            pass  # (full-version code removed in the open edition)
        # pulled files arrived whole just now -- their age is the remote side's; a .zip in the inbox
        # (dropped there or just pulled) is unpacked
        ready, waiting, zip_problems = _ready_files(tenant_id, conn, arrived=set(pulled["pulled"]))
        confirmed = [dict(r, layout=r["layout"] if isinstance(r["layout"], dict) else json.loads(r["layout"]))
                     for r in database.fetch_all("SELECT * FROM file_layout WHERE connection_id = :c AND "
                                                 "status = 'confirmed'", {"c": connection_id})]
        results = []
        for path in sorted(ready):
            results.extend(_process(conn, admin, f, path, confirmed))
        results += [{"file": w["file"], "status": "left alone", "reason": w["reason"]} for w in waiting]
        results += [{"file": z["file"], "status": "left alone", "reason": z["reason"]} for z in zip_problems]
        results += [{"file": x["file"], "status": "left alone", "reason": x["reason"]} for x in pulled["skipped"]]
        after_problems: List[str] = []
        if remote and not remote_problem and FR is not None:
            by_file: Dict[str, List[Dict[str, Any]]] = {}
            for r in results:
                if r.get("file_id"):
                    by_file.setdefault(r["file"], []).append(r)
            done = []
            for name, rs in by_file.items():
                if all(r["status"] in ("landed", "duplicate") for r in rs):
                    led = database.fetch_one("SELECT archive_path FROM file_ledger WHERE file_id = :f", {"f": rs[0]["file_id"]})
                    done.append((name, led["archive_path"]))
            method, login = _remote_login(conn)
            after_problems = FR.after_processing(connection_id, conn["opts"]["location"], conn["opts"], login, method, done)
    finally:
        try:
            lock.execute(text("SELECT pg_advisory_unlock(hashtext(:k))"), {"k": f"files:{connection_id}"})
        finally:
            lock.close()
    counts: Dict[str, int] = {}
    for r in results:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    rows = sum(r.get("rows_landed") or 0 for r in results)
    summary = ", ".join(f"{n} {s}" for s, n in sorted(counts.items())) or "no new files"
    bad = counts.get("held", 0) + counts.get("quarantined", 0)
    connections._record(tenant_id, connection_id, "files_checked", admin,
                        f"Files checked on '{conn['connection_name']}' by {admin['email']}: {summary}"
                        + (f"; {rows:,} row(s) landed" if rows else "")
                        + (f"; pulled {len(pulled['pulled'])} file(s) from the location" if pulled["pulled"] else "")
                        + (f". THE LOCATION: {remote_problem}" if remote_problem else "")
                        + (f". After processing: {'; '.join(after_problems)}" if after_problems else "") + ".",
                        {"counts": counts, "rows": rows, "pulled": pulled["pulled"]},
                        kind="problem" if (bad or remote_problem or after_problems) else "outcome")
    return {"results": results, "counts": counts, "rows_landed": rows, "pulled": pulled["pulled"],
            "remote_problem": remote_problem, "after_problems": after_problems}


def _process(conn, admin, f, path, confirmed) -> List[Dict[str, Any]]:
    """One file -> every table whose confirmed layout matches it (a workbook can hold several). The ledger has
    one row per (file, table): a duplicate, a re-send or a mismatch is judged per table. The original is moved
    once, after all its tables: to held/ if any table is held, to quarantine/ if it could not be read at all,
    else to archive/."""
    name = os.path.basename(path)
    matches = _layout_for(name, confirmed)
    if not matches:
        why = unreadable_reason(path)   # (.9): repeat explore's verdict -- never send in a circle
        if why:
            return [{"file": name, "status": "left alone", "reason": f"cannot be read here: {why}"}]
        return [{"file": name, "status": "left alone",
                 "reason": "no confirmed layout matches this file name -- run explore and confirm its layout"}]
    st = os.stat(path)
    h = _sha256(path)
    outs = [_process_table(conn, admin, path, name, st, h, lay_row) for lay_row in matches]
    statuses = {o["status"] for o in outs}
    folder = f["quarantine"] if statuses == {"quarantined"} else (
        f["held"] if statuses & {"held", "quarantined"} else f["archive"])
    dest = _move(path, folder, outs[0]["file_id"])
    for o in outs:
        database.execute("UPDATE file_ledger SET archive_path = :a WHERE file_id = :f", {"a": dest, "f": o["file_id"]})
    return outs


def _process_table(conn, admin, path, name, st, h, lay_row) -> Dict[str, Any]:
    lay = lay_row["layout"]
    table = lay["table"]
    fid = f"ff_{uuid.uuid4().hex[:12]}"
    base = {"file": name, "file_id": fid, "table": table}
    rec = dict(table=table, layout_id=lay_row["layout_id"], by=admin["email"])
    dup = database.fetch_one("SELECT file_name FROM file_ledger WHERE connection_id = :c AND content_hash = :h AND "
                             "table_name = :t AND status = 'landed' ORDER BY processed_at DESC LIMIT 1",
                             {"c": conn["connection_id"], "h": h, "t": table})
    if dup:
        reason = f"the same content as '{dup['file_name']}', already landed in {table} -- skipped"
        _ledger(conn, fid, name, st, h, "duplicate", reason=reason, **rec)
        return {**base, "status": "duplicate", "reason": reason}
    previous = database.fetch_all("SELECT file_id FROM file_ledger WHERE connection_id = :c AND file_name = :n AND "
                                  "table_name = :t AND status = 'landed'",
                                  {"c": conn["connection_id"], "n": name, "t": table})
    undo_ids: List[str] = []
    if previous:
        if lay.get("on_resend", "hold") == "hold":
            reason = (f"a corrected re-send of '{name}', already landed in {table} -- the table's rule is to hold it "
                      f"for a person (set on_resend to reprocess, or undo the earlier file and put this one back)")
            _ledger(conn, fid, name, st, h, "held", reason=reason, **rec)
            return {**base, "status": "held", "reason": reason}
        undo_ids = [p["file_id"] for p in previous]
    try:
        rows, read = _typed_rows(path, lay)
    except _Mismatch as exc:
        reason = f"does not match the confirmed layout of '{table}' (version {lay.get('version')}): {exc}"
        _ledger(conn, fid, name, st, h, "held", reason=reason, **rec)
        return {**base, "status": "held", "reason": reason}
    except Exception as exc:  # noqa: BLE001 -- quarantined, the others carry on
        logger.warning("file %s unreadable", name, exc_info=True)
        reason = str(exc) if isinstance(exc, FileError) else "the file could not be read as its format says"
        _ledger(conn, fid, name, st, h, "quarantined", reason=reason, **rec)
        return {**base, "status": "quarantined", "reason": reason}
    try:
        n = _land(conn, admin, lay, rows, fid, undo_ids)
    except _Mismatch as exc:
        _ledger(conn, fid, name, st, h, "held", reason=str(exc), **rec)
        return {**base, "status": "held", "reason": str(exc)}
    for u in undo_ids:
        database.execute("UPDATE file_ledger SET status = 'undone', reason = :r WHERE file_id = :f",
                         {"r": f"replaced by the re-sent '{name}' ({fid})", "f": u})
    _ledger(conn, fid, name, st, h, "landed", rows_read=read, rows_landed=n, **rec)
    return {**base, "status": "landed", "rows_landed": n}


def undo(tenant_id: str, file_id: str, actor: str) -> Dict[str, Any]:
    """ADMIN ONLY. Remove exactly the rows one file landed (its _source_file_id); the original stays archived."""
    admin = connections.require_admin(actor)
    led = database.fetch_one("SELECT * FROM file_ledger WHERE file_id = :f AND tenant_id = :t", {"f": file_id, "t": tenant_id})
    if not led or led["status"] != "landed":
        raise FileError(f"'{file_id}' is not a landed file of this workspace.")
    conn = _file_conn(led["connection_id"], tenant_id)
    landed = database.fetch_one("SELECT * FROM connection_metadata WHERE connection_id = :c",
                                {"c": f"{conn['connection_id']}_landed"})
    eng = source.open_engine(source.build_source_connection(landed))
    try:
        with eng.begin() as c:
            n = c.execute(text(f"DELETE FROM {_q(conn['opts']['landing_schema'])}.{_q(led['table_name'])} "
                               f"WHERE _source_file_id = :f"), {"f": file_id}).rowcount
    finally:
        eng.dispose()
    database.execute("UPDATE file_ledger SET status = 'undone', reason = :r WHERE file_id = :f",
                     {"r": f"undone by {admin['email']}: {n:,} row(s) removed", "f": file_id})
    connections._record(tenant_id, conn["connection_id"], "file_undone", admin,
                        f"File '{led['file_name']}' undone by {admin['email']}: {n:,} row(s) removed from "
                        f"{led['table_name']}.", {"file_id": file_id, "rows": n})
    return {"file_id": file_id, "rows_removed": n}


def ledger(tenant_id: str, connection_id: str, limit: int = 200) -> List[Dict[str, Any]]:
    _file_conn(connection_id, tenant_id)
    return database.fetch_all("SELECT file_id, file_name, status, table_name, rows_landed, reason, processed_at, "
                              "processed_by FROM file_ledger WHERE connection_id = :c ORDER BY processed_at DESC "
                              "LIMIT :n", {"c": connection_id, "n": limit})


# ---------------------------------------------------------------------------
# (files block 2): uploads, the inbox, putting a held file back
# ---------------------------------------------------------------------------
def max_upload_bytes() -> int:
    return int(float(os.environ.get("BYOD_FILES_MAX_UPLOAD_MB", "200")) * 1024 * 1024)


ZIP_MAX_RATIO = 100            # a member may not expand to more than 100x its compressed size
ZIP_MAX_TOTAL_FACTOR = 10      # all members together: at most 10x the upload limit


def _safe_name(name: str) -> str:
    base = os.path.basename((name or "").replace("\\", "/"))
    base = re.sub(r"[^A-Za-z0-9._ -]+", "_", base).strip(" .")
    if not base:
        raise FileError("The file has no usable name.")
    return base[:180]


def _arrive(inbox: str, name: str, chunks: Iterable[bytes], limit: int) -> int:
    """Write to inbox/.<name>.part, then rename: a file appears in the inbox only when it is complete."""
    part = os.path.join(inbox, f".{name}.{uuid.uuid4().hex[:6]}.part")
    size = 0
    try:
        with open(part, "wb") as out:
            for chunk in chunks:
                size += len(chunk)
                if size > limit:
                    raise FileError(f"'{name}' is larger than the upload limit of {limit // (1024 * 1024)} MB.")
                out.write(chunk)
        os.replace(part, os.path.join(inbox, name))
    finally:
        if os.path.exists(part):
            os.remove(part)
    return size


def _unpack_zip(zip_path: str, name: str, inbox: str, limit: int) -> Dict[str, List[str]]:
    """A .zip -> its members in the inbox, SAFELY: a member whose path leaves its folder, or that expands far beyond
    its size, refuses the whole zip. A Delta table inside keeps its structure and arrives whole -- with its
    `_delta_log` one folder down (named after that folder) OR, (.6), at the
    zip's ROOT (named after the zip). Every other member is flattened; formats not read here are skipped."""
    import zipfile
    saved: List[str] = []
    skipped: List[str] = []
    try:
        zf = zipfile.ZipFile(zip_path)
    except zipfile.BadZipFile:
        raise FileError(f"'{name}' is not a readable zip archive.") from None
    with zf:
        members = [m for m in zf.infolist() if not m.is_dir()]
        for m in members:
            parts = m.filename.replace("\\", "/").split("/")
            if m.filename.startswith(("/", "\\")) or ".." in parts or re.match(r"^[A-Za-z]:", m.filename):
                raise FileError(f"'{name}' contains a path that leaves its folder ({m.filename}) -- refused.")
            if m.file_size > max(m.compress_size, 1) * ZIP_MAX_RATIO:
                raise FileError(f"'{name}': '{m.filename}' expands far beyond its size -- refused.")
        if sum(m.file_size for m in members) > limit * ZIP_MAX_TOTAL_FACTOR:
            raise FileError(f"'{name}' expands to more than {ZIP_MAX_TOTAL_FACTOR}x the upload limit -- refused.")
        rels = [m.filename.replace("\\", "/") for m in members]
        # the Delta tables: {prefix inside the zip ('' = the root) -> the table folder's name}
        deltas: Dict[str, str] = {}
        if any(r.startswith("_delta_log/") for r in rels):
            deltas[""] = _safe_name(os.path.splitext(os.path.basename(name))[0]) or "delta_table"
        for r in rels:
            bits = r.split("/")
            if len(bits) > 2 and bits[1] == "_delta_log":
                deltas.setdefault(bits[0] + "/", _safe_name(bits[0]))
        for prefix, table in sorted(deltas.items()):
            part_dir = os.path.join(inbox, f".{table}.{uuid.uuid4().hex[:6]}.part")
            os.makedirs(part_dir)
            try:
                for m, rel in zip(members, rels):
                    if not rel.startswith(prefix):
                        continue
                    if prefix == "" and any(rel.startswith(o) for o in deltas if o):
                        continue      # a second table one folder down is its own
                    sub = [p_ for p_ in rel[len(prefix):].split("/") if p_]
                    if not sub or (prefix == "" and len(sub) == 1 and registry.format_for(sub[0]) is not None
                                   and not sub[0].endswith(".parquet")):
                        continue      # a loose CSV next to a root Delta table is flattened below
                    dest = os.path.join(part_dir, *[_safe_name(x) if not x.startswith("_delta_log") else x
                                                    for x in sub])
                    os.makedirs(os.path.dirname(dest), exist_ok=True)
                    with zf.open(m) as src, open(dest, "wb") as out_:
                        shutil.copyfileobj(src, out_)
                final = os.path.join(inbox, table)
                if os.path.exists(final):
                    shutil.rmtree(final)
                os.replace(part_dir, final)
            finally:
                if os.path.exists(part_dir):
                    shutil.rmtree(part_dir)
            saved.append(f"{table} (Delta table)")
        root_delta = "" in deltas
        for m, rel in zip(members, rels):
            if any(o and rel.startswith(o) for o in deltas):
                continue
            if root_delta and (rel.startswith("_delta_log/") or rel.lower().endswith(".parquet")):
                continue      # part of the root Delta table
            mname = _safe_name(m.filename)
            if mname.startswith(".") or "__MACOSX" in m.filename:
                continue
            if registry.format_for(mname) is None:
                skipped.append(f"{mname} (not a format read here)")
                continue
            with zf.open(m) as src:
                _arrive(inbox, mname, iter(lambda: src.read(1 << 20), b""), limit * ZIP_MAX_TOTAL_FACTOR)
            saved.append(mname)
    return {"saved": saved, "skipped": skipped}


def _ready_files(tenant_id: str, conn: Dict[str, Any], arrived: Iterable[str] = ()
                 ) -> Tuple[List[str], List[Dict[str, Any]], List[Dict[str, Any]]]:
    """_stable_files, plus (.6): a .zip that sits in the inbox (dropped there or
    pulled from a remote location -- an UPLOAD is unpacked on arrival) is unpacked the same safe way; its members
    count as ready at once (they arrived whole), and the zip goes to archive/. A zip that is refused stays in the
    inbox and is reported. Returns (ready, waiting, problems)."""
    ready, waiting = _stable_files(tenant_id, conn)
    f = folders(tenant_id, conn["connection_id"])
    names = set(arrived)
    if names:   # arrived whole just now (pulled from a remote location): ready, whatever their age
        ready += [os.path.join(f["inbox"], w["file"]) for w in waiting if w["file"] in names]
        waiting = [w for w in waiting if w["file"] not in names]
    out: List[str] = []
    problems: List[Dict[str, Any]] = []
    for path in ready:
        if not (path.lower().endswith(".zip") and os.path.isfile(path)):
            out.append(path)
            continue
        name = os.path.basename(path)
        try:
            got = _unpack_zip(path, name, f["inbox"], max_upload_bytes())
        except FileError as exc:
            problems.append({"file": name, "reason": str(exc)})
            continue
        os.replace(path, os.path.join(f["archive"], f"{datetime.now():%Y%m%d_%H%M%S}_{name}"))
        for entry in got["saved"]:
            item = entry[:-len(" (Delta table)")] if entry.endswith(" (Delta table)") else entry
            out.append(os.path.join(f["inbox"], item))
        problems += [{"file": x, "reason": f"inside {name}: not a format read here"} for x in got["skipped"]]
        logger.info("unpacked %s: %s", name, ", ".join(got["saved"]) or "nothing readable")
    return sorted(set(out)), waiting, problems


def receive_upload(tenant_id: str, connection_id: str, filename: str, stream, uploaded_by: str) -> Dict[str, Any]:
    """An uploaded file -> the connection's inbox (any logged-in user; nothing lands until a person confirms and an
    admin checks). Streamed in chunks; only formats the registry reads; a .zip is unpacked -- members whose path
    leaves the folder, or that expand far beyond their size, are refused. Returns {saved: [...], skipped: [...]}."""
    conn = _file_conn(connection_id, tenant_id)
    inbox = folders(tenant_id, connection_id)["inbox"]
    name = _safe_name(filename)
    limit = max_upload_bytes()
    saved, skipped = [], []
    chunks = iter(lambda: stream.read(1 << 20), b"")
    if name.lower().endswith(".zip"):
        import tempfile
        import zipfile
        tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".zip", dir=os.path.dirname(inbox))
        tmp.close()
        try:
            total = 0
            with open(tmp.name, "wb") as out:
                for c in chunks:
                    total += len(c)
                    if total > limit:
                        raise FileError(f"'{name}' is larger than the upload limit of {limit // (1024 * 1024)} MB.")
                    out.write(c)
            got = _unpack_zip(tmp.name, name, inbox, limit)
            saved += got["saved"]
            skipped += got["skipped"]
        finally:
            os.remove(tmp.name)
    else:
        if registry.format_for(name) is None:
            raise FileError(f"'{name}' is not a format read here ({formats_read_here()}, or a .zip of them).")
        _arrive(inbox, name, chunks, limit)
        saved.append(name)
    if saved:
        engagement.record(tenant_id, "note", f"{len(saved)} file(s) uploaded to '{conn['connection_name']}' by "
                          f"{uploaded_by}: {', '.join(saved[:10])}" + (" ..." if len(saved) > 10 else ""),
                          source_key=f"files:upload:{connection_id}:{uuid.uuid4().hex[:10]}",
                          connection_id=connection_id, actor=uploaded_by)
    return {"saved": saved, "skipped": skipped}


def inbox(tenant_id: str, connection_id: str) -> List[Dict[str, Any]]:
    """The files in the inbox now: name, size, when, and whether a check would take them (and if not, why)."""
    conn = _file_conn(connection_id, tenant_id)
    folder = folders(tenant_id, connection_id)["inbox"]
    ready, waiting = _stable_files(tenant_id, conn)
    why = {w["file"]: w["reason"] for w in waiting}
    confirmed = [dict(r, layout=r["layout"] if isinstance(r["layout"], dict) else json.loads(r["layout"]))
                 for r in database.fetch_all("SELECT * FROM file_layout WHERE connection_id = :c AND status = 'confirmed'",
                                             {"c": connection_id})]
    out = []
    for p in sorted(ready + [os.path.join(folder, w["file"]) for w in waiting]):
        name = os.path.basename(p)
        st = os.stat(p)
        tables = [r["layout"]["table"] for r in _layout_for(name, confirmed)]
        out.append({"file": name, "size": st.st_size, "modified": datetime.fromtimestamp(st.st_mtime, timezone.utc),
                    "tables": tables, "ready": name not in why,
                    "note": why.get(name) or ("ready for: " + ", ".join(tables) if tables else
                                              "no confirmed layout yet -- explore and confirm")})
    return out


def put_back(tenant_id: str, file_id: str, actor: str) -> Dict[str, Any]:
    """ADMIN ONLY. A HELD or QUARANTINED file goes back into the inbox (e.g. after its layout was fixed) so the next
    check processes it again; its ledger row(s) become 'returned'."""
    admin = connections.require_admin(actor)
    led = database.fetch_one("SELECT * FROM file_ledger WHERE file_id = :f AND tenant_id = :t", {"f": file_id, "t": tenant_id})
    if not led or led["status"] not in ("held", "quarantined"):
        raise FileError(f"'{file_id}' is not a held or quarantined file of this workspace.")
    if not led["archive_path"] or not os.path.exists(led["archive_path"]):
        raise FileError("The original is no longer where the ledger says -- it may have been put back already.")
    folder = folders(tenant_id, led["connection_id"])["inbox"]
    shutil.move(led["archive_path"], os.path.join(folder, led["file_name"]))
    database.execute("UPDATE file_ledger SET status = 'returned', reason = :r WHERE archive_path = :a AND status IN "
                     "('held', 'quarantined')", {"r": f"put back into the inbox by {admin['email']}", "a": led["archive_path"]})
    connections._record(tenant_id, led["connection_id"], "file_put_back", admin,
                        f"File '{led['file_name']}' put back into the inbox by {admin['email']}.", {"file_id": file_id})
    return {"file": led["file_name"]}


def connection_summary(tenant_id: str, connection_id: str) -> Dict[str, Any]:
    conn = _file_conn(connection_id, tenant_id)
    landed = database.fetch_one("SELECT connection_id FROM connection_metadata WHERE connection_id = :c",
                                {"c": f"{connection_id}_landed"})
    safe = {k: v for k, v in conn["opts"].items() if k != "login"}
    loc = conn["opts"].get("location", "managed_folder")
    safe["location_name"] = registry.LOCATIONS[loc].name
    return {"connection_id": connection_id, "connection_name": conn["connection_name"], "options": safe,
            "landed_connection_id": landed["connection_id"] if landed else None,
            "folder": folders(tenant_id, connection_id)["inbox"]}


def table_views(tenant_id: str, connection_id: str) -> List[Dict[str, Any]]:
    """For the page: per table, the newest draft (to review) and the confirmed layout (in use)."""
    _file_conn(connection_id, tenant_id)
    out: Dict[str, Dict[str, Any]] = {}
    for r in database.fetch_all("SELECT * FROM file_layout WHERE connection_id = :c AND status IN ('draft', 'confirmed') "
                                "ORDER BY table_name, version", {"c": connection_id}):
        lay = r["layout"] if isinstance(r["layout"], dict) else json.loads(r["layout"])
        v = out.setdefault(r["table_name"], {"table": r["table_name"], "draft": None, "confirmed": None})
        v[r["status"]] = {**lay, "layout_id": r["layout_id"], "version": r["version"],
                          "confirmed_by": r["confirmed_by"], "confirmed_at": r["confirmed_at"]}
    return list(out.values())


# ---------------------------------------------------------------------------
# remote locations -- test, accept the SFTP host key
# ---------------------------------------------------------------------------
def test_location(tenant_id: str, connection_id: str, actor: str) -> Dict[str, Any]:
    """ADMIN ONLY. Read-only: what the location shows (the files the pattern matches), in plain words; for SFTP
    the server's key fingerprint and whether it is the accepted one."""
    if not editions.enabled("remote_sources"):   # the check survives the open release
        raise FileError("Remote file locations are not available in this version.")
    FR = None  # the default survives the open release
    pass  # (full-version code removed in the open edition)
    admin = connections.require_admin(actor)
    conn = _file_conn(connection_id, tenant_id)
    loc = conn["opts"].get("location", "managed_folder")
    out: Dict[str, Any] = {"ok": False, "location": registry.LOCATIONS[loc].name, "files": [], "message": None,
                           "problem": None, "fingerprint": None, "pinned": conn["opts"].get("host_key_fingerprint")}
    if loc == "managed_folder":
        out.update(ok=True, files=[x["file"] for x in inbox(tenant_id, connection_id)], message="The managed folder.")
        return out
    try:
        method, login = _remote_login(conn)
        files_ = FR.listing(loc, conn["opts"], login, method, conn["opts"].get("pattern") or "*")
        out.update(ok=True, files=[f"{x.name} ({x.size:,} bytes)" for x in files_[:50]],
                   message=f"The location works: {len(files_)} file(s) match the pattern.")
    except FR.RemoteError as exc:
        out.update(problem=exc.code, message=str(exc), fingerprint=exc.fingerprint)
    except Exception:  # noqa: BLE001 -- e.g. a credential that cannot be decrypted
        logger.warning("test_location %s", connection_id, exc_info=True)
        out.update(problem="failed", message=FR.PLAIN["failed"])
    connections._record(tenant_id, connection_id, "connection_tested", admin,
                        f"File location of '{conn['connection_name']}' tested by {admin['email']}: {out['message']}",
                        {"ok": out["ok"], "problem": out["problem"]}, kind="outcome" if out["ok"] else "problem")
    return out


def pin_host_key(tenant_id: str, connection_id: str, actor: str, fingerprint: str) -> Dict[str, Any]:
    """ADMIN ONLY. Accept the SFTP server's key -- only the fingerprint the server presents NOW (the one the person
    was shown); from then on any other key is refused."""
    if not editions.enabled("remote_sources"):   # the check survives the open release
        raise FileError("Remote file locations are not available in this version.")
    FR = None  # the default survives the open release
    pass  # (full-version code removed in the open edition)
    admin = connections.require_admin(actor)
    conn = _file_conn(connection_id, tenant_id)
    if conn["opts"].get("location") != "sftp":
        raise FileError("Only an SFTP location has a host key.")
    try:
        now = FR.server_fingerprint(conn["opts"])
    except FR.RemoteError as exc:      # a refusal the page shows, not an error page
        raise FileError(str(exc)) from None
    if (fingerprint or "").strip() != now:
        raise FileError(f"The server now presents {now}, not {fingerprint} -- nothing accepted. Test again and check.")
    opts = dict(conn["opts"])
    old = opts.get("host_key_fingerprint")
    opts["host_key_fingerprint"] = now
    database.execute("UPDATE connection_metadata SET options = :o, updated_at = now() WHERE connection_id = :c",
                     {"o": json.dumps(opts), "c": connection_id})
    connections._record(tenant_id, connection_id, "sftp_host_key_accepted", admin,
                        f"SFTP host key {now} accepted for '{conn['connection_name']}' by {admin['email']}"
                        + (f" (replacing {old})" if old else "") + ".", {"fingerprint": now, "previous": old})
    return {"fingerprint": now, "previous": old}


# ---------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------
def _print_proposal(r: Dict[str, Any]) -> None:
    for t in r["tables"]:
        if t["status"] == "confirmed":
            print(f"\n{t['table']}: confirmed layout v{t['version']} -- files {', '.join(t['files'])}"
                  + (f"; DIFFERENCES: {'; '.join(t['differences'])}" if t["differences"] else "; they match"))
            continue
        print(f"\n{t['table']} (draft) -- from {', '.join(t['files'])}")
        for n in t["notes"]:
            print(f"  - {n}")
        for c in t["columns"]:
            print(f"  {c['name']:<28} {c['type']:<10} {'' if c['nullable'] else 'never empty; '}{c['evidence']}"
                  + ("" if c["name"] == re.sub(r'[^a-z0-9]+', '_', c['source'].lower()).strip('_') else f"  [{c['source']}]"))
        for q in t["questions"]:
            print(f"  QUESTION: {q['ask']} ({' / '.join(q['options'])})")
    for w in r["waiting"]:
        print(f"\nleft alone: {w['file']} -- {w['reason']}")
    for u in r["unreadable"]:
        print(f"\nUNREADABLE: {u['file']} -- {u['reason']}")


def main(argv: Optional[List[str]] = None) -> int:
    import argparse
    p = argparse.ArgumentParser(description="File connections: explore, confirm a layout, check, undo; test a location and accept an SFTP server's key.")
    # (.10): test-location and accept-key -- the page's two actions, here too
    p.add_argument("cmd", choices=["create", "explore", "layouts", "export", "confirm", "check", "undo", "ledger",
                                   "test-location", "accept-key"])
    for a in ("--tenant-id", "--connection-id", "--name", "--landing-target", "--landing-schema", "--pattern",
              "--table", "--out", "--file", "--by", "--admin", "--file-id", "--done-marker", "--fingerprint"):
        p.add_argument(a)
    p.add_argument("--stable-seconds", type=int, default=60)
    a = p.parse_args(argv)
    if not a.tenant_id:
        p.error("--tenant-id is required")
    try:
        if a.cmd == "create":
            cid = create_file_connection(a.tenant_id, a.admin, name=a.name, landing_target_id=a.landing_target,
                                         landing_schema=a.landing_schema, pattern=a.pattern or "*",
                                         stable_seconds=a.stable_seconds, done_marker=a.done_marker)
            print(f"Created {cid}. Put files into {folders(a.tenant_id, cid)['inbox']}")
        elif a.cmd == "explore":
            _print_proposal(explore(a.tenant_id, a.connection_id))
        elif a.cmd == "layouts":
            for r in layouts(a.tenant_id, a.connection_id):
                print(f"{r['table_name']} v{r['version']} {r['status']}"
                      + (f" -- confirmed by {r['confirmed_by']} {r['confirmed_at']:%Y-%m-%d %H:%M}" if r["confirmed_by"] else ""))
        elif a.cmd == "export":
            out = json.dumps(export_layout(a.tenant_id, a.connection_id, a.table), indent=2, default=str)
            if a.out:
                with open(a.out, "w", encoding="utf-8") as fh:
                    fh.write(out)
                print(f"Written to {a.out}: answer the questions (\"answer\"), edit names / types / mode, then confirm.")
            else:
                print(out)
        elif a.cmd == "confirm":
            with open(a.file, encoding="utf-8") as fh:
                r = confirm_layout(a.tenant_id, a.connection_id, json.load(fh), a.by)
            print(f"Confirmed: {r['table']} version {r['version']}.")
        elif a.cmd == "check":
            r = check(a.tenant_id, a.connection_id, a.admin)
            for x in r["results"]:
                print(f"{x['file']}: {x['status']}" + (f" -> {x.get('table')} ({x['rows_landed']:,} rows)"
                                                       if x["status"] == "landed" else f" -- {x.get('reason')}"))
            # (.5): a location that could not be reached is NEVER "No new files"
            if r.get("remote_problem"):
                print(f"The location was NOT checked: {r['remote_problem']}")
                return 1
            if not r["results"]:
                print("No new files.")
        elif a.cmd == "test-location":
            r = test_location(a.tenant_id, a.connection_id, a.admin)
            print(r["message"])
            for f_ in r["files"][:20]:
                print(f"  {f_}")
            if r.get("fingerprint"):
                print(f"The server presents the key {r['fingerprint']}. If that is the right server, accept it:")
                print(f"  python files.py accept-key --tenant-id {a.tenant_id} --connection-id {a.connection_id} "
                      f"--admin {a.admin} --fingerprint {r['fingerprint']}")
            return 0 if r["ok"] else 1
        elif a.cmd == "accept-key":
            if not a.fingerprint:
                p.error("--fingerprint is required (test-location shows it)")
            r = pin_host_key(a.tenant_id, a.connection_id, a.admin, a.fingerprint)
            print(f"Host key {r['fingerprint']} accepted -- any other key will be refused."
                  + (f" (It replaces {r['previous']}.)" if r["previous"] else ""))
        elif a.cmd == "undo":
            r = undo(a.tenant_id, a.file_id, a.admin)
            print(f"Undone: {r['rows_removed']:,} row(s) removed.")
        else:
            for r in ledger(a.tenant_id, a.connection_id):
                print(f"{r['processed_at']:%Y-%m-%d %H:%M} {r['file_id']} {r['file_name']}: {r['status']}"
                      + (f" -> {r['table_name']} ({r['rows_landed']:,})" if r["status"] == "landed" else "")
                      + (f" -- {r['reason']}" if r["reason"] else ""))
        return 0
    except connections.NotAdminError as exc:
        print(f"REFUSED: {exc}")
        return 3
    except (FileError, ValueError) as exc:
        print(f"NOT DONE: {exc}")
        return 2


if __name__ == "__main__":  # pragma: no cover
    import sys
    logging.basicConfig(level=logging.WARNING)
    sys.exit(main())
