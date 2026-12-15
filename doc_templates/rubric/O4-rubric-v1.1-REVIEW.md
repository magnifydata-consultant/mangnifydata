# O4 AI-readiness rubric v1.1 -- change review and approval

File: `doc_templates/rubric/O4-rubric-v1.1.json` -- status **approved**. Replaces v1.0 (approved, fingerprint `cce26184ca39bc58573b11151cca80bb1e1a2fa171bdfca6aa094af00e832cdc`) once approved.
Content fingerprint (same canonical method as v1.0): `f2c33c591d7399bdfe477f771d5d0ced2e73288fc7184a9700f1f396e8cbd52f` -- checked in `tests/test_496_classification_basis.py`.

## The one change

Conditions P1.3, P2.2, P2.4 and P3.2 ("... tables have a sensitivity classification recorded") take their evidence from **`table_metadata.classification`** instead of `table_metadata.sensitivity_classification`.

Why: `security.py` masks data column by column from each column's `classification` (Public / Internal / Confidential / Restricted; a column without one is enforced as Internal), and MagnifyData sets a table's `classification` to the highest of its columns. `sensitivity_classification` is legacy: no enforcement reads it (schema notes, `semantic.py`). Measuring readiness on it measured a field that protects nothing.

## Checks

| # | Check | Result |
|---|---|---|
| 1 | Only the four evidence sources changed; with them put back and the version removed, the content equals v1.0 exactly | Pass |
| 2 | Condition texts, thresholds, population types, recommendations, reason codes, freshness classes unchanged | Pass (follows from 1) |
| 3 | Schema checks pass (`readiness._schema_problems`) | Pass |
| 4 | Fingerprint recomputes from the canonical payload | Pass |
| 5 | Before approval: status draft, no approver, refused by the loader, SAR-17 on v1.0 | Pass |

## What changes for a result

A table now counts as classified when its columns carry a classification (so the table has one) -- not when the legacy field happens to be filled. Where semantic defaults have run, the legacy field and the new one can differ; tables never processed have neither.

## Approval -- by the designated MagnifyData Product Owner only

| Field | Value |
|---|---|
| Approved by (name, role) | Mustafa, MagnifyData Product Owner |
| Date | 2026-10-19 |
| Fingerprint approved | `f2c33c591d7399bdfe477f771d5d0ced2e73288fc7184a9700f1f396e8cbd52f` |

Done, in one build: the name and date are in the file's approval block, the loader reads v1.1 and `readiness_evidence.py` reads `table_metadata.classification`, so the evaluator never reads a field its approved rubric does not name. v1.0 stays in the repository as the approved history.
