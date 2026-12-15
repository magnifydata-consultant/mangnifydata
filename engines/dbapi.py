"""
engines/dbapi.py: query packs on a platform's OWN Python driver (DB-API 2.0).

The cloud data platforms (Snowflake, Databricks, Microsoft Fabric) are reached through their vendors' drivers.
Their SQLAlchemy dialects lag SQLAlchemy 2.1 (snowflake-sqlalchemy does not import under it), so these engines do
not go through SQLAlchemy at all: `DbapiEngine` looks like the small part of an Engine the catalog code uses --
`connect()` as a context manager, `dispose()` -- and its connection runs a pack's SQL with the driver's own
parameter style (lists expanded, `:name` rewritten). Discovery, evidence and the connection test work unchanged on
it; profiling and facts need a dialect and are not offered for these engines yet.
"""
from __future__ import annotations

import re
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any, Callable, Dict, Iterator, List, Sequence, Tuple

_PARAM = re.compile(r"(?<![:\w]):([A-Za-z_]\w*)")


def render(sql: str, params: Dict[str, Any], list_params: Sequence[str], style: str) -> Tuple[str, Any]:
    """`:name` / `IN :list` -> the driver's style: 'pyformat' (%(p)s), 'named' (:p), 'qmark' (?)."""
    out_named: Dict[str, Any] = {}
    out_seq: List[Any] = []

    def one(value: Any) -> str:
        key = f"p{len(out_named) + len(out_seq)}"
        if style == "qmark":
            out_seq.append(value)
            return "?"
        out_named[key] = value
        return f"%({key})s" if style == "pyformat" else f":{key}"

    def sub(m: re.Match) -> str:
        name = m.group(1)
        if name not in params:
            return m.group(0)
        v = params[name]
        if name in list_params:
            return "(" + ", ".join(one(x) for x in v) + ")"
        return one(v)

    if style == "pyformat":
        sql = sql.replace("%", "%%")
    sql = _PARAM.sub(sub, sql)
    return sql, (out_seq if style == "qmark" else out_named)


class DbapiConnection:
    """What packs.run needs from a connection: run one SQL statement, and the server version (unknown here)."""
    def __init__(self, raw, style: str):
        self.raw = raw
        self.style = style
        self.dialect = SimpleNamespace(server_version_info=None)

    def run_pack_sql(self, sql: str, params: Dict[str, Any], list_params: Sequence[str]) -> Tuple[List[str], List[tuple]]:
        q, p = render(sql, params, list_params, self.style)
        cur = self.raw.cursor()
        try:
            cur.execute(q, p) if p else cur.execute(q)
            keys = [d[0] for d in cur.description]
            return keys, [tuple(r) for r in cur.fetchall()]
        finally:
            cur.close()


class DbapiEngine:
    """Looks like the part of a SQLAlchemy Engine that discovery, evidence and the connection test use."""
    def __init__(self, factory: Callable[[], Any], style: str, name: str):
        self.factory = factory
        self.style = style
        self.name = name

    @contextmanager
    def connect(self) -> Iterator[DbapiConnection]:
        raw = self.factory()
        try:
            yield DbapiConnection(raw, self.style)
        finally:
            try:
                raw.close()
            except Exception:  # noqa: BLE001
                pass

    def dispose(self) -> None:
        pass
