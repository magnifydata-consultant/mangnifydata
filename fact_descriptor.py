"""
fact_descriptor.py -- what a fact is ABOUT, for embedding.

`fact_text` stays the ANSWER payload (complete; used by Layer 4/5). The
embedding instead gets a short descriptor phrased the way a person asks:
entity, measure, dimension, aggregates, business names, synonyms, a few
labels. A vector of 50 rows of numbers matches questions worse than this,
and a descriptor cannot overflow the embedding input limit.

The pending-detection hash must be taken over the DESCRIPTOR, not
fact_text: a value refresh changes fact_text but not what the fact is
about, and must not trigger a re-embed.

Pure module. The caller (run_embeddings.py's intelligence_fact branch)
maps an intelligence_fact row + its sources + glossary into FactDescriptorInput.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from typing import List, Optional

MAX_LABELS = 8
MAX_SYNONYMS = 8
DESCRIPTOR_VERSION = "v1"   # bump to force a one-time re-embed when wording changes

_AGG_WORDS = {
    "count": "count / how many / number of",
    "sum": "total / sum",
    "avg": "average / mean",
    "min": "minimum / lowest",
    "max": "maximum / highest",
}


@dataclass
class FactDescriptorInput:
    fact_type: str                          # profile | analytical | metric_value
    fact_subtype: str                       # row_count | min_max | distinct_values | group_count | group_aggregate
    table_name: str
    table_business_name: Optional[str] = None
    table_description: Optional[str] = None
    column_name: Optional[str] = None       # profile column / analytical measure
    column_business_name: Optional[str] = None
    dimension_name: Optional[str] = None    # analytical grouping key
    dimension_business_name: Optional[str] = None
    aggregates: List[str] = field(default_factory=list)
    labels: List[str] = field(default_factory=list)   # distinct values / group labels
    synonyms: List[str] = field(default_factory=list)  # confirmed glossary synonyms


def _name(physical: Optional[str], business: Optional[str]) -> str:
    if business and physical and business.lower() != physical.lower():
        return f"{business} ({physical})"
    return business or physical or ""


def _labels(xs: List[str]) -> str:
    xs = [str(x) for x in xs if x is not None and str(x).strip()]
    head = ", ".join(x[:40] for x in xs[:MAX_LABELS])
    return head + (f", and {len(xs) - MAX_LABELS} more" if len(xs) > MAX_LABELS else "")


def build_descriptor(f: FactDescriptorInput) -> str:
    table = _name(f.table_name, f.table_business_name)
    col = _name(f.column_name, f.column_business_name)
    dim = _name(f.dimension_name, f.dimension_business_name)
    st = f.fact_subtype
    if st == "row_count":
        lines = [f"How many {table} records are there; total number of rows in {table}."]
    elif st == "min_max":
        lines = [f"Range of {col} in {table}: minimum and maximum, earliest and latest, lowest and highest {col}."]
    elif st == "distinct_values":
        lines = [f"What are the possible values / categories / types of {col} in {table}; list of distinct {col}."]
    elif st == "group_count":
        lines = [f"Number of {table} records by {dim}; count of {table} per {dim}; breakdown of {table} by {dim}."]
    elif st == "group_aggregate":
        aggs = [_AGG_WORDS.get(a.lower(), a) for a in (f.aggregates or ["count", "sum", "avg", "min", "max"])]
        lines = [f"{col} of {table} by {dim}: " + "; ".join(aggs) + f" of {col} per {dim}."]
    else:
        lines = [f"{f.fact_type} fact about {col or table} in {table}."]
    if f.labels:
        lines.append(f"{dim or col} values include: {_labels(f.labels)}.")
    if f.synonyms:
        syn = [s for s in dict.fromkeys(x.strip() for x in f.synonyms if x and x.strip())][:MAX_SYNONYMS]
        if syn:
            lines.append("Also called: " + ", ".join(syn) + ".")
    if f.table_description:
        lines.append(f"{table}: {f.table_description.strip()[:300]}")
    return " ".join(lines)


def descriptor_hash(descriptor: str) -> str:
    return hashlib.sha256(f"{DESCRIPTOR_VERSION}\n{descriptor}".encode("utf-8")).hexdigest()
