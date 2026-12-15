"""
engines/type_labels.py: the TYPE LABEL stored in
`column_metadata.data_type`, made from a query pack's `columns` row.

Why this exists: until discovery stored `str()` of the type object
SQLAlchemy's inspector reflected -- "VARCHAR(50)", "NUMERIC(5, 2)", and for
anything it did not model, "DOMAIN", "ARRAY" or "NULL". `metadata.compare_
schema` flags ANY change of that string as schema drift, and `map_data_type`
reads it. So the query packs must store EXACTLY the same labels, or every
column of an existing workspace would show as drifted on the next discovery.

This module rebuilds the same type objects SQLAlchemy built (the same
ischema_names, the same arguments, the same domain / enum / array rules) from
the pack's columns and lets SQLAlchemy render them -- proven identical by
tests against the inspector on rich fixtures and against the 708 labels stored
in the user's real workspace. From now on the label no longer
depends on how the inspector of a given SQLAlchemy version reflects a type:
only these rules and the type compiler decide. `source.py check-labels`
compares them with what a workspace has stored, read-only, before discovery
runs on it.

The engine's own declared type (`data_type` in the pack, e.g. app."Name" for
a domain) is richer than the label; storing it beside the label is a later
decision.
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

from sqlalchemy import types as sqltypes

# ---------------------------------------------------------------------------
# PostgreSQL
# ---------------------------------------------------------------------------
_PG_ARGS = re.compile(r"\((.*)\)")
_PG_DELIM = re.compile(r"\s*,\s*")
_PG_ARRAY = re.compile(r"((?:\[\])*)$")


def _pg_type(format_type: Optional[str], kind: Optional[str], enum_labels: Optional[List[str]],
             collation: Optional[str]) -> sqltypes.TypeEngine:
    from sqlalchemy.dialects.postgresql import base as pg
    if format_type is None:
        return sqltypes.NULLTYPE
    m = _PG_ARGS.search(format_type)
    args_txt = _PG_DELIM.split(m.group(1)) if m and m.group(1) else ()
    dims = len(_PG_ARRAY.search(format_type).group(1) or "") // 2
    attype = _PG_ARRAY.sub("", _PG_ARGS.sub("", format_type))
    schema_type = pg.ischema_names.get(attype.lower())
    args: tuple = ()
    kwargs: Dict[str, Any] = {}
    if attype == "numeric":
        if len(args_txt) == 2:
            args = tuple(map(int, args_txt))
    elif attype == "double precision":
        args = (53,)
    elif attype == "integer":
        args = ()
    elif attype in ("timestamp with time zone", "time with time zone"):
        kwargs["timezone"] = True
        if len(args_txt) == 1:
            kwargs["precision"] = int(args_txt[0])
    elif attype in ("timestamp without time zone", "time without time zone", "time"):
        kwargs["timezone"] = False
        if len(args_txt) == 1:
            kwargs["precision"] = int(args_txt[0])
    elif attype == "bit varying":
        kwargs["varying"] = True
        if len(args_txt) == 1:
            args = (int(args_txt[0]),)
    elif attype == "interval" or attype.startswith("interval "):
        schema_type = pg.INTERVAL
        fm = re.match(r"interval (.+)", attype)
        if fm:
            kwargs["fields"] = fm.group(1)
        if len(args_txt) == 1:
            kwargs["precision"] = int(args_txt[0])
    elif schema_type is None and kind == "enum":
        schema_type = pg.ENUM
        kwargs["name"] = attype
        args = tuple(enum_labels or ())
    elif schema_type is None and kind == "domain":
        schema_type = pg.DOMAIN
        args = (attype, sqltypes.NULLTYPE)
        kwargs["create_type"] = False
    else:
        try:
            args = (int(args_txt[0]), *args_txt[1:])
        except (ValueError, IndexError):
            args = tuple(args_txt)
    if not schema_type:
        return sqltypes.NULLTYPE
    if collation is not None:
        from sqlalchemy import util
        parts = list(util.quoted_token_parser(collation))
        kwargs["collation"] = parts[-1]
        if len(parts) == 2:
            kwargs["collation_schema"] = parts[0]
    try:
        t = schema_type(*args, **kwargs)
    except TypeError:  # a SQLAlchemy without collation_schema
        kwargs.pop("collation_schema", None)
        t = schema_type(*args, **kwargs)
    if dims >= 1:
        from sqlalchemy.dialects.postgresql import ARRAY
        t = ARRAY(t)
    return t


def postgresql_label(row: Dict[str, Any], enum_labels: Optional[List[str]] = None) -> str:
    """The stored label for one PostgreSQL pack `columns` row. `enum_labels`: the enum's labels in order, for an
    enum column (the `enums` query)."""
    kind = row.get("element_kind") if (row.get("data_type") or "").endswith("[]") else row.get("type_kind")
    return str(_pg_type(row.get("data_type"), kind, enum_labels, row.get("collation_name")))


_NEXTVAL = re.compile(r"""(nextval\(')([^']+)('.*$)""")


def postgresql_default(default: Optional[str], schema: Optional[str]) -> Optional[str]:
    """A sequence default without a schema gets the scope's schema, quoted -- as the stored defaults always had."""
    if default is None:
        return None
    m = _NEXTVAL.search(default)
    if m and "." not in m.group(2) and schema is not None:
        return m.group(1) + f'"{schema}"' + "." + m.group(2) + m.group(3)
    return default


# ---------------------------------------------------------------------------
# MySQL
# ---------------------------------------------------------------------------
_MY_TYPE = re.compile(r"^\s*(\w+)\s*(?:\((.*)\))?\s*(.*)$", re.IGNORECASE | re.DOTALL)
_MY_CSV_STR = re.compile(r"\x27(?:\x27\x27|[^\x27])*\x27")
_MY_CSV_INT = re.compile(r"\d+")


def _strip_values(values: List[str]) -> List[str]:
    out = []
    for a in values:
        if a[0:1] in ('"', "'"):
            a = a[1:-1].replace(a[0] * 2, a[0])
        out.append(a)
    return out


def mysql_label(row: Dict[str, Any], is_view: bool = False) -> str:
    """The stored label for one MySQL pack `columns` row (data_type = COLUMN_TYPE, e.g. "decimal(5,4) unsigned")."""
    from sqlalchemy.dialects.mysql import base as my
    from sqlalchemy.dialects.mysql import types as mt
    m = _MY_TYPE.match(row.get("data_type") or "")
    if not m:
        return str(sqltypes.NULLTYPE)
    coltype, args, rest = m.group(1).lower(), m.group(2), (m.group(3) or "").lower()
    col_type = my.ischema_names.get(coltype, sqltypes.NullType)
    if not args:
        type_args: list = []
    elif args[0] == "'" and args[-1] == "'":
        type_args = _MY_CSV_STR.findall(args)
    else:
        type_args = [int(v) for v in _MY_CSV_INT.findall(args)]
    kw: Dict[str, Any] = {}
    if isinstance(col_type, type) and issubclass(col_type, (mt.DATETIME, mt.TIME, mt.TIMESTAMP)) and type_args:
        kw["fsp"] = type_args.pop(0)
    for flag in ("unsigned", "zerofill"):
        if re.search(rf"\b{flag}\b", rest):
            kw[flag] = True
    if not is_view:
        if row.get("character_set"):
            kw["charset"] = row["character_set"]
        if row.get("collation_name"):
            kw["collate"] = row["collation_name"]
    if isinstance(col_type, type) and issubclass(col_type, (my.ENUM, my.SET)):
        type_args = _strip_values(type_args)
        if issubclass(col_type, my.SET) and "" in type_args:
            kw["retrieve_as_bitwise"] = True
    return str(col_type(*type_args, **kw))


def mysql_default(default: Optional[str], data_type: Optional[str], is_view: bool) -> Optional[str]:
    """The stored default for one MySQL column, from the pack's DDL-style default.
    Tables: as the DDL writes it -- except a BIT literal (b'101'), which never came out (None).
    Views: as it always came out for a view (read through DESCRIBE): the raw value without its ON UPDATE part,
    quoted -- except a timestamp's CURRENT_... ; an empty default came out as none."""
    if default is None or default == "NULL":
        return None
    dt = (data_type or "").lower()
    if not is_view:
        if dt.startswith("bit") and default.startswith("b'"):
            return None
        return default
    raw = re.sub(r" ON UPDATE .*$", "", default)
    if raw.startswith("'") and raw.endswith("'") and len(raw) >= 2:
        raw = raw[1:-1].replace("''", "'").replace("\\\\", "\\")
    elif raw.startswith("(") and raw.endswith(")"):
        raw = raw[1:-1]
    if not raw:
        return None
    if dt.startswith("timestamp") and raw.startswith("C"):
        return raw
    return "'%s'" % raw.replace("'", "''")


def mysql_nullable(is_nullable: Any, is_view: bool) -> bool:
    # a view's columns have always come out nullable (the inspector reads a view through DESCRIBE)
    return True if is_view else bool(is_nullable)
