"""
doc_templates.py -- (phase 4a.2): the versioned document TEMPLATES.

A template is a JSON file holding a lifecycle document's fixed structure and WORDING -- section ids and headings (from
the Solution Architect Workbench), block types, and each claim's sentence with {placeholders}, its label, the
evidence facts it needs, and its fallbacks ("when_missing", "when_zero", "only_if"). No number lives in a template:
numbers come from the evidence (doc_evidence.py), checked by doc_validate.py.

Open templates (Apache 2.0) live in doc_templates/open/; the closed ones will live in doc_templates/enterprise,
so the open-source split (phase 5) is a folder move.
"""
from __future__ import annotations

import json
import os
from typing import Any, Dict

HERE = os.path.dirname(os.path.abspath(__file__))
FOLDERS = (os.path.join(HERE, "doc_templates", "open"), os.path.join(HERE, "doc_templates", "enterprise"))


def load(document_id: str) -> Dict[str, Any]:
    for folder in FOLDERS:
        path = os.path.join(folder, f"{document_id}.json")
        if os.path.isfile(path):
            with open(path, encoding="utf-8") as f:
                return json.load(f)
    raise ValueError(f"No template for {document_id} yet.")
