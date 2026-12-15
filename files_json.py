"""
files_json.py -- item 10 / (files, block 3): JSON and JSON Lines.

READING -- three shapes, the first two streamed record by record (a large file is never held whole):
  lines    JSON Lines / NDJSON: one record per line
  array    one big array of records:  [ {...}, {...} ]
  wrapped  records inside an object:  {"data": [ {...} ]}  (the record path is found and reported; read whole,
           within the upload limit)
A lone object is one record. JSON is UTF-8 (anything else is refused in plain words).

PATHS -- `customer.name` is a field inside an object; `items[]` is the list `items`; `items[].sku` a field of its
elements. EXPLORATION walks EVERY record and keeps, per path: how often it is present, its kinds, list lengths,
the keys of objects, sampled values.

STRUCTURE -- per object and list path, how it becomes SQL (proposed, then chosen by a person on the page):
  object:          flatten (columns customer_name, ...) | table (its own table, one row per id -- merged) | json
  list of objects: table (a child table, linked by the parent's key and a position) | json
  list of values:  json (a JSONB column) | table (a child table with one `value` column)
The proposal: lists of objects -> table; lists of values -> json; an object whose keys vary widely -> json; an
object with an id that repeats across records (the same customer in many orders) -> table; otherwise flatten.

KEYS -- the root table's key is an id field present in every record and unique (id, <table>_id, *_id); if there
is none, a person is asked which field identifies a record -- or the record's number in its file. A child table
carries its parent's key and its own position (`items_no`), so grandchildren link to children.
"""
from __future__ import annotations

import json
import os
import re
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

CHUNK = 1 << 20
SAMPLE_VALUES = 2000
_ID_LIKE = re.compile(r"(^id$|_id$|^code$|_code$|^key$)")


class JsonFileError(ValueError):
    pass


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------
def _peek(path: str) -> str:
    with open(path, "rb") as f:
        raw = f.read(CHUNK)
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        if exc.start > len(raw) - 4:          # a multi-byte character cut by the chunk
            return raw[:exc.start].decode("utf-8-sig")
        raise JsonFileError(f"JSON must be UTF-8 -- byte {exc.start} is not") from None


def _iter_lines(path: str) -> Iterator[Dict[str, Any]]:
    with open(path, encoding="utf-8-sig") as f:
        for n, line in enumerate(f, 1):
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError as exc:
                raise JsonFileError(f"line {n} is not valid JSON ({exc.msg})") from None
            if not isinstance(rec, dict):
                raise JsonFileError(f"line {n} is not a JSON object")
            yield rec


def _iter_array(path: str) -> Iterator[Dict[str, Any]]:
    """Stream the elements of a top-level array, CHUNK by CHUNK."""
    dec = json.JSONDecoder()
    with open(path, encoding="utf-8-sig") as f:
        buf = f.read(CHUNK)
        pos = buf.index("[") + 1
        eof, n = False, 0
        while True:
            while True:
                while pos < len(buf) and buf[pos] in " \t\r\n,":
                    pos += 1
                if pos < len(buf) or eof:
                    break
                more = f.read(CHUNK)
                eof = not more
                buf, pos = buf[pos:] + more, 0
            if pos >= len(buf):
                raise JsonFileError("the array is never closed (the file may be cut short)")
            if buf[pos] == "]":
                return
            try:
                obj, end = dec.raw_decode(buf, pos)
            except json.JSONDecodeError as exc:
                if eof:
                    raise JsonFileError(f"record {n + 1} is not valid JSON ({exc.msg})") from None
                more = f.read(CHUNK)
                eof = not more
                buf, pos = buf[pos:] + more, 0
                continue
            n += 1
            if not isinstance(obj, dict):
                raise JsonFileError(f"record {n} is not a JSON object")
            yield obj
            pos = end
            if pos > CHUNK:
                buf, pos = buf[pos:], 0


def _find_records(doc: Dict[str, Any]) -> Optional[str]:
    """In {"meta": ..., "data": [ {...} ]}: the dotted path of the longest list of objects (3 levels deep at most)."""
    best: Tuple[int, Optional[str]] = (0, None)
    stack = [("", doc, 0)]
    while stack:
        path, v, depth = stack.pop()
        if isinstance(v, dict) and depth < 3:
            for k, x in v.items():
                stack.append((f"{path}.{k}" if path else k, x, depth + 1))
        elif isinstance(v, list) and v and all(isinstance(x, dict) for x in v) and len(v) > best[0]:
            best = (len(v), path)
    return best[1]


def _get(obj: Any, dotted: str) -> Any:
    for seg in [s for s in dotted.split(".") if s]:
        if not isinstance(obj, dict):
            return None
        obj = obj.get(seg)
    return obj


def open_records(path: str) -> Tuple[Dict[str, Any], Callable[[], Iterator[Dict[str, Any]]]]:
    """(info: shape, records_path, notes) and a factory that iterates the records again each time it is called."""
    head = _peek(path)
    first = next((c for c in head if not c.isspace()), "")
    low = path.lower()
    if low.endswith((".jsonl", ".ndjson")):
        return {"shape": "lines", "records_path": None, "notes": ["JSON Lines: one record per line (streamed)"]}, \
            lambda: _iter_lines(path)
    if first == "[":
        return {"shape": "array", "records_path": None, "notes": ["one array of records (streamed)"]}, \
            lambda: _iter_array(path)
    if first != "{":
        raise JsonFileError("not a JSON object or array")
    lines = [l for l in head.splitlines() if l.strip()][:3]
    if len(lines) >= 2 and all(l.lstrip().startswith("{") and l.rstrip().endswith("}") for l in lines[:2]):
        try:
            [json.loads(l) for l in lines[:2]]
            return {"shape": "lines", "records_path": None,
                    "notes": ["JSON Lines (one record per line, though named .json; streamed)"]}, lambda: _iter_lines(path)
        except json.JSONDecodeError:
            pass
    with open(path, encoding="utf-8-sig") as f:
        try:
            doc = json.load(f)
        except json.JSONDecodeError as exc:
            raise JsonFileError(f"not valid JSON (line {exc.lineno}: {exc.msg})") from None
    rp = _find_records(doc)
    if rp:
        recs = _get(doc, rp)
        return {"shape": "wrapped", "records_path": rp,
                "notes": [f"the records are under '{rp}' ({len(recs):,} of them); the rest of the file is not data"]}, \
            lambda: iter(recs)
    return {"shape": "object", "records_path": None, "notes": ["a single object: one record"]}, lambda: iter([doc])


def records_for_layout(path: str, fmt: Dict[str, Any]) -> Iterator[Dict[str, Any]]:
    info, factory = open_records(path)
    want = fmt.get("records_path")
    if info["shape"] == "wrapped" and want and info["records_path"] != want:
        raise JsonFileError(f"the records are under '{info['records_path']}', the layout says '{want}'")
    return factory()


# ---------------------------------------------------------------------------
# Profiling every path
# ---------------------------------------------------------------------------
class _Stat:
    __slots__ = ("present", "kinds", "lengths", "keysets", "values", "list_of")

    def __init__(self):
        self.present = 0
        self.kinds: Dict[str, int] = {}
        self.lengths: List[int] = []
        self.keysets: List[int] = []
        self.values: List[Any] = []
        self.list_of: Dict[str, int] = {}


def _walk(v: Any, path: str, stats: Dict[str, _Stat]) -> None:
    st = stats.get(path)
    if st is None:
        st = stats[path] = _Stat()
    st.present += 1
    if isinstance(v, dict):
        st.kinds["object"] = st.kinds.get("object", 0) + 1
        if len(st.keysets) < SAMPLE_VALUES:
            st.keysets.append(len(v))
        for k, x in v.items():
            _walk(x, f"{path}.{k}" if path else k, stats)
    elif isinstance(v, list):
        st.kinds["list"] = st.kinds.get("list", 0) + 1
        st.lengths.append(len(v))
        if v and all(isinstance(x, dict) for x in v):
            st.list_of["object"] = st.list_of.get("object", 0) + 1
            for x in v:
                _walk(x, path + "[]", stats)
        elif v:
            st.list_of["value"] = st.list_of.get("value", 0) + 1
            if len(st.values) < SAMPLE_VALUES:
                st.values.extend(v[:5])
    else:
        st.kinds["value"] = st.kinds.get("value", 0) + 1
        if len(st.values) < SAMPLE_VALUES:
            st.values.append(v)


def profile(records: Iterator[Dict[str, Any]]) -> Tuple[Dict[str, _Stat], int]:
    stats: Dict[str, _Stat] = {}
    n = 0
    for rec in records:
        n += 1
        _walk(rec, "", stats)
    return stats, n


def _children(stats: Dict[str, _Stat], base: str) -> List[str]:
    """Direct child paths of `base` ('' = the record, 'items[]' = an element of items)."""
    prefix = f"{base}." if base else ""
    out = []
    for p in stats:
        if p and p != base and p.startswith(prefix) and "." not in p[len(prefix):] and not p.endswith("[]"):
            out.append(p)
    return sorted(out, key=lambda p: list(stats).index(p))


def _kind(st: _Stat) -> str:
    if st.kinds.get("list", 0) >= max(st.kinds.get("object", 0), st.kinds.get("value", 0)) and st.kinds.get("list"):
        return "list_of_objects" if st.list_of.get("object", 0) >= st.list_of.get("value", 0) and st.list_of else "list_of_values"
    if st.kinds.get("object", 0) >= st.kinds.get("value", 0) and st.kinds.get("object"):
        return "object"
    return "value"


def default_structure(stats: Dict[str, _Stat]) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for p, st in stats.items():
        if not p or p.endswith("[]"):
            continue
        k = _kind(st)
        if k == "list_of_objects":
            out[p] = "table"
        elif k == "list_of_values":
            out[p] = "json"
        elif k == "object":
            keys = {c.rsplit(".", 1)[-1] for c in _children(stats, p)}
            avg = (sum(st.keysets) / len(st.keysets)) if st.keysets else 0
            idk = next((c for c in sorted(keys) if _ID_LIKE.search(c)), None)
            vals = stats.get(f"{p}.{idk}").values if idk and stats.get(f"{p}.{idk}") else []
            if len(keys) > 30 or (len(keys) > 6 and len(keys) > 2 * avg):
                out[p] = "json"
            elif idk and vals and len(set(map(str, vals))) < len(vals):
                out[p] = "table"
            else:
                out[p] = "flatten"
    return out


def structure_choices(stats: Dict[str, _Stat], structure: Dict[str, str], n: int) -> List[Dict[str, Any]]:
    """For the page: every object / list path with its evidence, the choices it allows and the current choice."""
    out = []
    for p, st in stats.items():
        if p not in structure:
            continue
        k = _kind(st)
        parent = stats.get(_parent_of(p))
        share = st.present * 100 // max(parent.present if parent else n, 1)
        if k in ("list_of_objects", "list_of_values"):
            ev = f"a list in {share}% of its records, {min(st.lengths)}-{max(st.lengths)} per record"
            opts = ["table", "json"]
        else:
            keys = sorted({c.rsplit(".", 1)[-1] for c in _children(stats, p)})
            ev = f"an object in {share}% of its records with {len(keys)} field(s): {', '.join(keys[:8])}" + \
                 (" ..." if len(keys) > 8 else "")
            opts = ["flatten", "table", "json"]
        out.append({"path": p, "kind": k, "evidence": ev, "options": opts, "choice": structure[p]})
    return out


def _parent_of(p: str) -> str:
    """The path whose present count is the denominator for `p`: the containing record / element."""
    head = p.rsplit(".", 1)[0] if "." in p else ""
    return head


# ---------------------------------------------------------------------------
# Tables from a structure
# ---------------------------------------------------------------------------
def _snake(s: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "_", s.replace("[]", "").lower()).strip("_")
    return ("c_" + s) if s and s[0].isdigit() else (s or "value")


def build_tables(group: str, stats: Dict[str, _Stat], n: int, structure: Dict[str, str],
                 infer: Callable[[str, str, List[Any]], Dict[str, Any]],
                 key_answer: Optional[str] = None) -> List[Dict[str, Any]]:
    """The proposed tables (layout pieces: table, json, columns, questions) for one group of JSON files."""
    tables: List[Dict[str, Any]] = []

    def field_cols(base: str, st_base_present: int) -> Tuple[List[Dict[str, Any]], List[Tuple[str, str]]]:
        """Columns of the table whose rows are `base`; plus (path, treatment) of the tables to make below it."""
        cols, below = [], []

        def visit(p: str, prefix: str):
            st = stats[p]
            k = _kind(st)
            rel = p[len(base) + 1:] if base else p
            share = st.present * 100 // max(st_base_present, 1)
            if k == "value":
                c = infer(rel, _snake(prefix + p.rsplit(".", 1)[-1]), list(st.values) +
                          [None] * min(max(st_base_present - st.present, 0), SAMPLE_VALUES))
                c["path"] = rel
                if share < 100:
                    c["nullable"] = True
                    c["evidence"] = f"present in {share}% of records; " + c["evidence"]
                cols.append(c)
                return
            t = structure.get(p, "json")
            if t == "json":
                what = (f"a list ({min(st.lengths)}-{max(st.lengths)} per record)" if st.lengths else "an object")
                cols.append({"name": _snake(prefix + p.rsplit(".", 1)[-1]), "source": rel, "path": rel, "type": "json",
                             "nullable": True, "format": None,
                             "evidence": f"kept as JSON: {what}, present in {share}% of records"})
            elif t == "flatten" and k == "object":
                for c in _children(stats, p):
                    visit(c, prefix + p.rsplit(".", 1)[-1] + "_")
            elif t == "table" and k == "object":
                below.append((p, "object"))
                idk = next((c for c in sorted(_children(stats, p)) if _ID_LIKE.search(c.rsplit(".", 1)[-1])), None)
                if idk:
                    c = infer(f"{rel}.{idk.rsplit('.', 1)[-1]}", _snake(prefix + p.rsplit(".", 1)[-1] + "_" +
                                                                         idk.rsplit(".", 1)[-1]),
                              list(stats[idk].values))
                    c["path"] = f"{rel}.{idk.rsplit('.', 1)[-1]}"
                    c["nullable"] = True
                    c["evidence"] = f"links to the table of '{rel}'; " + c["evidence"]
                    cols.append(c)
            elif t == "table":
                below.append((p, "list"))

        for ch in _children(stats, base):
            visit(ch, "")
        return cols, below

    # the root table and its key
    root_cols, below = field_cols("", n)
    cands = [c for c in root_cols if c["type"] in ("integer", "text") and not c.get("nullable")
             and c["path"].count(".") == 0 and stats[c["path"]].present == n
             and len(set(map(str, stats[c["path"]].values))) == len(stats[c["path"]].values)]
    key = next((c for c in cands if _ID_LIKE.search(c["name"])), None)
    questions: List[Dict[str, Any]] = []
    if key_answer and key_answer != "record number":
        key = next((c for c in root_cols if c["name"] == key_answer), key)
    if key and key_answer != "record number":
        # the key's type is settled here, for the root AND every child that carries it -- never re-asked per table
        key.pop("question", None)
        key["evidence"] = "identifies a record (unique, in every record); " + key["evidence"]
        root_key = [{"name": key["name"], "path": key["path"], "type": key["type"]}]
    else:
        root_key = [{"name": "record_no", "record_no": True, "type": "integer"}]
        root_cols.insert(0, {"name": "record_no", "source": "(the record's number in its file)", "path": None,
                             "type": "integer", "nullable": False, "format": None, "kind": "record_no",
                             "evidence": "no field identifies a record -- numbered 1, 2, ... in each file"})
    # the key is chosen in the STRUCTURE step (child tables depend on it), never as a confirm-time question
    key_options = [c["name"] for c in root_cols if c.get("kind") != "record_no" and not c.get("nullable")
                   and c["type"] in ("integer", "text")][:8] + ["record number"]
    tables.append({"table": group, "json": {"kind": "root", "base": "", "lists": [], "root_key": root_key,
                                            "key_options": key_options,
                                            "key_found": bool(key) and key_answer != "record number"},
                   "columns": root_cols, "questions": questions, "mode": "append", "key": []})

    # tables below, breadth first
    queue = [(p, kind, [], group) for p, kind in below]
    while queue:
        p, kind, lists, parent = queue.pop(0)
        seg = _snake(p.rsplit(".", 1)[-1])
        if kind == "list":
            elem = p + "[]"
            chain = lists + [p]
            st_e = stats.get(elem)
            if st_e is None:                                    # a list of values made a table: one `value` column
                vals = stats[p].values
                c = infer(f"{p}[]", "value", list(vals))
                c["path"] = ""
                cols, deeper = [c], []
                elem_base = None
            else:
                cols, deeper = field_cols(elem, st_e.present)
                elem_base = elem
            lens = stats[p].lengths
            keycols = [dict(name=k["name"], source=f"(the parent's {k['name']})", path=None, type=k["type"],
                            nullable=False, format=None, kind="parent_key", evidence=f"links to {group}")
                       for k in root_key]
            poscols = [dict(name=f"{_snake(l.rsplit('.', 1)[-1])}_no", source=f"(position in {l})", path=None,
                            type="integer", nullable=False, format=None, kind="position", level=i,
                            evidence=(f"1-{max(stats[l].lengths)} per record" if stats[l].lengths else "position"))
                       for i, l in enumerate(chain)]
            name = f"{parent}_{seg}" if not parent.endswith("_" + seg) else parent
            tables.append({"table": name, "json": {"kind": "list", "base": elem_base or f"{p}[]", "lists": chain,
                                                    "root_key": root_key, "values": elem_base is None},
                           "columns": keycols + poscols + cols, "questions": [], "mode": "append", "key": [],
                           "notes": [f"from the list '{p}': {min(lens)}-{max(lens)} per record, linked to {parent} "
                                     f"by {', '.join(k['name'] for k in root_key)}"
                                     + (f" and the position in {', '.join(lists)}" if lists else "")]})
            queue += [(q, k2, chain, name) for q, k2 in deeper]
        else:
            cols, deeper = field_cols(p, stats[p].present)
            idc = next((c for c in cols if _ID_LIKE.search(c["name"])), None)
            tables.append({"table": seg, "json": {"kind": "object", "base": p, "lists": lists, "root_key": root_key},
                           "columns": cols, "questions": [], "mode": "merge" if idc else "append",
                           "key": [idc["name"]] if idc else [],
                           "notes": [f"from the object '{p}'" + (f": one row per {idc['name']} (merged -- it repeats "
                                                                 f"across records)" if idc else "")]})
            queue += [(q, k2, lists, seg) for q, k2 in deeper]
    return tables


# ---------------------------------------------------------------------------
# Rows of one table, from the records
# ---------------------------------------------------------------------------
def _elements(rec: Dict[str, Any], lists: List[str]) -> Iterator[Tuple[Any, List[int]]]:
    """Every element at the end of a chain of lists, with its positions (1-based) in each."""
    def go(obj, i, positions):
        if i == len(lists):
            yield obj, positions
            return
        rel = lists[i] if i == 0 else lists[i][len(lists[i - 1]) + 3:]   # strip "<previous>[]."
        lst = _get(obj, rel)
        if isinstance(lst, list):
            for n, e in enumerate(lst, 1):
                yield from go(e, i + 1, positions + [n])
    yield from go(rec, 0, [])


def table_rows(records: Iterator[Dict[str, Any]], lay: Dict[str, Any]) -> Iterator[Tuple[int, Dict[str, Any]]]:
    """(record number, {column: raw value}) for every row of this table."""
    j = lay["json"]
    cols = lay["columns"]
    for rn, rec in enumerate(records, 1):
        keyvals = {k["name"]: (rn if k.get("record_no") else _get(rec, k["path"])) for k in j["root_key"]}
        if j["kind"] == "root":
            yield rn, {c["name"]: (rn if c.get("kind") == "record_no" else _get(rec, c["path"])) for c in cols}
        elif j["kind"] == "object":
            obj = _get(rec, j["base"]) if not j["lists"] else None
            if j["lists"]:
                objs = [(_get(e, j["base"][len(j["lists"][-1]) + 3:]), pos) for e, pos in _elements(rec, j["lists"])]
            else:
                objs = [(obj, [])]
            for o, _ in objs:
                if isinstance(o, dict):
                    yield rn, {c["name"]: _get(o, c["path"]) for c in cols}
        else:
            for e, pos in _elements(rec, j["lists"]):
                row = {}
                for c in cols:
                    if c.get("kind") == "parent_key":
                        row[c["name"]] = keyvals.get(c["name"])
                    elif c.get("kind") == "position":
                        row[c["name"]] = pos[c["level"]]
                    elif j.get("values"):
                        row[c["name"]] = e
                    else:
                        row[c["name"]] = _get(e, c["path"])
                yield rn, row
