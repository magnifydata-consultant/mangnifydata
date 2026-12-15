#!/usr/bin/env python3
"""prove the Knowledge Base's type rules between PostgreSQL and MySQL by ROUND TRIPS -- run on the
user's machine, against two EMPTY TEST databases the user chooses (never a production database).

For each global type and each direction (PostgreSQL -> MySQL, MySQL -> PostgreSQL):
  1. a scratch table is created on the source with the type the Knowledge Base gives that platform, and hard test
     values are written into it (largest / smallest, many decimals, NULL, edge dates, fractions, time zones, multibyte
     text);
  2. a scratch table is created on the target with the type the Knowledge Base gives the target;
  3. the values are read from the source and written to the target, then read back;
  4. each value is compared with what was written, under the comparison rules (CHAR padding, MySQL storing an instant
     as UTC, JSON compared as data).
The result of every check is printed and -- unless --no-record -- stored in platform_type_verification, which marks
the rule VERIFIED (or FAILED) for that pair of platforms in the app. Scratch tables are dropped at the end.

Usage (from the app folder; in Docker: docker compose exec app python tools/verify_type_rules.py ...):
  python tools/verify_type_rules.py \\
      --postgres "postgresql+psycopg2://user:password@host:5432/test_db" \\
      --mysql    "mysql+pymysql://user:password@host:3306/test_db" [--only decimal,timestamptz] [--no-record]
Exit code: 0 every check passed, 1 a check failed, 2 could not run.
"""
import argparse
import datetime as dt
import json
import os
import sys
import uuid
from decimal import Decimal

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
import platform_types as PT  # noqa: E402

UTC = dt.timezone.utc
PK5 = dt.timezone(dt.timedelta(hours=5))
# global type -> (params, [values]) -- values both platforms can hold under the rule being proven
CASES = {
    "boolean": ({}, [True, False, None]),
    "int8": ({}, [-128, 0, 127, None]),
    "int16": ({}, [-32768, 32767, None]),
    "int32": ({}, [-2147483648, 2147483647, None]),
    "int64": ({}, [-9223372036854775808, 9223372036854775807, None]),
    "uint64": ({}, [0, Decimal("18446744073709551615"), None]),
    "decimal": ({"p": 19, "s": 4}, [Decimal("999999999999999.9999"), Decimal("-999999999999999.9999"),
                                   Decimal("0.0001"), Decimal("0"), None]),
    "float32": ({}, [1.5, -3.25, 0.0, None]),
    "float64": ({}, [1.7976931348623157e308, -2.2250738585072014e-308, 0.1, None]),
    "char": ({"n": 10}, ["abc", "ابجد", "", None]),
    "varchar": ({"n": 200}, ["plain", "اردو متن 😀 ünïcødé", "x" * 200, "", None]),
    "text": ({}, ["لمبا متن " * 20000, "😀" * 1000, None]),
    "binary": ({"n": 16}, [bytes(range(16)), b"\x00\xff", None]),
    "blob": ({}, [os.urandom(200000), b"", None]),
    "date": ({}, [dt.date(1000, 1, 1), dt.date(2026, 11, 3), dt.date(9999, 12, 31), None]),
    "time": ({"f": 6}, [dt.time(0, 0, 0), dt.time(23, 59, 59, 999999), dt.time(12, 30, 0, 1), None]),
    "timestamp": ({"f": 6}, [dt.datetime(1000, 1, 1, 0, 0, 0), dt.datetime(2026, 3, 29, 1, 30, 0, 123456),
                             dt.datetime(9999, 12, 31, 23, 59, 59, 999999), None]),
    "timestamptz": ({"f": 6}, [dt.datetime(2026, 3, 29, 1, 30, 0, 123456, tzinfo=PK5),
                               dt.datetime(2000, 1, 1, 0, 0, 0, tzinfo=UTC), None]),
    "uuid": ({}, [uuid.UUID("12345678-1234-5678-1234-567812345678"), None]),
    "json": ({}, [{"a": 1, "b": [1, 2, {"c": "اردو"}], "d": None}, [1, "two", 3.5], None]),
}


def _engine(url):
    from sqlalchemy import create_engine
    return create_engine(url, future=True)


def _to_target(value, canonical, target):
    """What the copy step writes (the same conversions the app's loading will make)."""
    if value is None:
        return None
    if canonical == "boolean" and target == "mysql":
        return int(bool(value))
    if canonical == "boolean" and target == "postgresql":
        return bool(value)
    if canonical == "timestamptz" and target == "mysql":           # MySQL keeps the instant as UTC (the rule's note)
        return value.astimezone(UTC).replace(tzinfo=None) if value.tzinfo else value
    if canonical == "timestamptz" and target == "postgresql" and value.tzinfo is None:
        return value.replace(tzinfo=UTC)                              # read from MySQL as UTC, given back as an instant
    if canonical == "uuid":
        return str(value)
    if canonical == "json":
        return json.dumps(value if not isinstance(value, str) else json.loads(value))
    if canonical == "time" and isinstance(value, dt.timedelta):      # PyMySQL reads TIME as a timedelta
        return (dt.datetime.min + value).time()
    return value


def _norm(value, canonical, platform):
    """A value as read back, in a form that compares fairly (the comparison rules)."""
    if value is None:
        return None
    if canonical == "boolean":
        return bool(value)
    if canonical in ("char",):
        return str(value).rstrip(" ")                                  # CHAR padding (PostgreSQL pads, MySQL strips)
    if canonical in ("int8", "int16", "int32", "int64", "uint64"):
        return int(value)
    if canonical == "decimal":
        return Decimal(value).normalize()
    if canonical == "float32":
        return round(float(value), 5)
    if canonical == "float64":
        return float(value)
    if canonical in ("binary", "blob"):
        return bytes(value)
    if canonical == "time" and isinstance(value, dt.timedelta):
        return (dt.datetime.min + value).time()
    if canonical == "timestamptz":
        return (value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC))
    if canonical == "uuid":
        return str(value).lower()
    if canonical == "json":
        return json.loads(value) if isinstance(value, (str, bytes)) else value
    return value


def _create(conn, table, column_type):
    from sqlalchemy import text
    conn.execute(text(f"CREATE TABLE {table} (k INTEGER PRIMARY KEY, v {column_type})"))


def _write(conn, table, values):
    from sqlalchemy import text
    for i, v in enumerate(values):
        conn.execute(text(f"INSERT INTO {table} (k, v) VALUES (:k, :v)"), {"k": i, "v": v})


def _read(conn, table):
    from sqlalchemy import text
    return [r[0] for r in conn.execute(text(f"SELECT v FROM {table} ORDER BY k"))]


def run(pg_url, my_url, only=None, record=True):
    from sqlalchemy import text
    eng = {"postgresql": _engine(pg_url), "mysql": _engine(my_url)}
    results, created = [], []
    try:
        for canonical, (params, values) in CASES.items():
            if only and canonical not in only:
                continue
            for src, tgt in (("postgresql", "mysql"), ("mysql", "postgresql")):
                s_rule = PT.native_type(canonical, params, src)
                t_rule = PT.native_type(canonical, params, tgt)
                tag = uuid.uuid4().hex[:8]
                s_table, t_table = f"kb_verify_s_{tag}", f"kb_verify_t_{tag}"
                detail, passed = "", False
                try:
                    with eng[src].begin() as c:
                        _create(c, s_table, s_rule["type"]); created.append((src, s_table))
                        _write(c, s_table, [_to_target(v, canonical, src) for v in values])
                    with eng[src].connect() as c:
                        from_source = _read(c, s_table)
                    with eng[tgt].begin() as c:
                        _create(c, t_table, t_rule["type"]); created.append((tgt, t_table))
                        _write(c, t_table, [_to_target(v, canonical, tgt) for v in from_source])
                    with eng[tgt].connect() as c:
                        back = _read(c, t_table)
                    want = [_norm(_to_target(v, canonical, src) if canonical == "json" else v, canonical, src)
                            for v in values]
                    got = [_norm(v, canonical, tgt) for v in back]
                    bad = [(i, w, g) for i, (w, g) in enumerate(zip(want, got)) if w != g]
                    passed = not bad and len(got) == len(want)
                    detail = "all values identical" if passed else "; ".join(
                        f"value {i}: wrote {str(w)[:60]!r}, got {str(g)[:60]!r}" for i, w, g in bad[:3])
                except Exception as exc:  # noqa: BLE001 -- a refusal by either database IS a result
                    detail = f"{type(exc).__name__}: {str(exc).splitlines()[0][:200]}"
                results.append({"canonical": canonical, "params": params, "source": src, "target": tgt,
                                "source_type": s_rule["type"], "target_type": t_rule["type"], "passed": passed,
                                "detail": detail})
                print(f"{'PASS' if passed else 'FAIL'}  {canonical:12} {src:10} {s_rule['type']:22} -> {tgt:10} "
                      f"{t_rule['type']:22} {detail if not passed else ''}")
    finally:
        for platform, table in created:
            try:
                with eng[platform].begin() as c:
                    c.execute(text(f"DROP TABLE IF EXISTS {table}"))
            except Exception:  # noqa: BLE001
                print(f"note: could not drop the scratch table {table} on {platform}")
    if record:
        import database
        for r in results:
            database.execute(
                "INSERT INTO platform_type_verification (canonical_type, params, source_platform, target_platform, "
                "source_type, target_type, passed, detail, kb_version, ran_by) VALUES (:c, :p, :s, :g, :st, :tt, "
                ":ok, :d, :v, :by)",
                {"c": r["canonical"], "p": json.dumps(r["params"]), "s": r["source"], "g": r["target"],
                 "st": r["source_type"], "tt": r["target_type"], "ok": r["passed"], "d": r["detail"],
                 "v": PT.kb_version(), "by": os.environ.get("USERNAME") or os.environ.get("USER") or "verify_type_rules"})
        print("Recorded in platform_type_verification -- the app now shows these rules as verified / failed.")
    return results


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--postgres", required=True, help="SQLAlchemy URL of an EMPTY PostgreSQL test database")
    ap.add_argument("--mysql", required=True, help="SQLAlchemy URL of an EMPTY MySQL test database")
    ap.add_argument("--only", help="comma-separated global types (default: all)")
    ap.add_argument("--no-record", action="store_true", help="print only; do not store the results")
    a = ap.parse_args(argv)
    try:
        results = run(a.postgres, a.mysql, set(a.only.split(",")) if a.only else None, record=not a.no_record)
    except Exception as exc:  # noqa: BLE001
        print(f"Could not run: {exc}")
        return 2
    failed = [r for r in results if not r["passed"]]
    print(f"\n{len(results) - len(failed)} of {len(results)} checks passed.")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
