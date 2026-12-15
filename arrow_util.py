"""(origin) -- shared Arrow-safety helper for landed data.

`arrow_safe(df)` returns the frame with every value Arrow cannot infer made plain, called at every point landed data
becomes Arrow: local Parquet (overwrite, append, merge), Iceberg landing, and transformation results written to
Parquet. It lives here, not in ingestion.py, because it is shared by both the OPEN edition (iceberg_target -- Iceberg
is the open local-landing format) and full-version modules (ingestion, transformation); keeping it in the
full-version `ingestion` module would force the open Iceberg writer to import an excluded module.

Pure data helper: depends only on pandas, decimal and datetime.
"""
from __future__ import annotations

import decimal
from datetime import date, datetime, time, timedelta
from typing import Any

import pandas as pd

_ARROW_NATIVE = (str, bytes, bool, int, float, decimal.Decimal, datetime, date, time, timedelta, dict)


def _arrow_value(v: Any) -> Any:
    if v is None or v is pd.NaT or v is pd.NA or isinstance(v, _ARROW_NATIVE):
        return v
    if isinstance(v, (list, tuple)):
        return [_arrow_value(x) for x in v]
    if isinstance(v, memoryview):
        return v.tobytes()
    return str(v)


def _needs_conversion(v: Any) -> bool:
    if v is None or v is pd.NaT or v is pd.NA or isinstance(v, _ARROW_NATIVE):
        return False
    if isinstance(v, (list, tuple)):
        return any(_needs_conversion(x) for x in v)
    return True


def arrow_safe(chunk: pd.DataFrame) -> pd.DataFrame:
    """`chunk` with every value Arrow cannot infer made plain (see _arrow_value). Only object
    columns are looked at, and only a column that holds such a value is rewritten; a chunk with nothing to convert is
    returned as it is (the same object)."""
    changed = None
    for col in chunk.columns:
        series = chunk[col]
        if series.dtype != object or not series.map(_needs_conversion).any():
            continue
        if changed is None:
            changed = chunk.copy()
        changed[col] = series.map(_arrow_value)
    return chunk if changed is None else changed
