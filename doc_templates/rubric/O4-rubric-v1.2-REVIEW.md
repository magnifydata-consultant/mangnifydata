# O4 AI-readiness rubric v1.2 -- change review and approval

File: `doc_templates/rubric/O4-rubric-v1.2.json` -- status **approved**. Replaces v1.1 (approved, fingerprint `f2c33c591d7399bdfe477f771d5d0ced2e73288fc7184a9700f1f396e8cbd52f`) once approved.
Content fingerprint (same canonical method): `cb90a96279f3d76414e93c5f629b3437f26e0c59ac764db78062d56328897ac6` -- checked in `tests/test_508_rubric_v1_2_draft.py`.

## The one change

Since every document says "Not available in this version" and never "this edition". Three sentences of the approved rubric -- the ones SAR-17 shows for condition S3.4 -- still said "in this edition". v1.2 says "in this version" there. Nothing else changes; the reason-code identifier `not_assessable_in_edition` and the `edition` field are internal names, not shown to readers, and stay.

| Where | v1.1 | v1.2 |
|---|---|---|
| `.assessment.statuses.unsupported_dimension` | Not assessed -- no evidence source in this edition | Not assessed -- no evidence source in this version |
| `.reason_codes.no_evidence_source` | No supporting evidence source exists in this edition. | No supporting evidence source exists in this version. |
| `.conditions[21].recommendation.limitation` | Business terms and metrics cannot be assessed in this edition because S3.4 has no evidence source. | Business terms and metrics cannot be assessed in this version because S3.4 has no evidence source. |

## Checks

| # | Check | Result |
|---|---|---|
| 1 | Only these sentences differ: with "in this version" put back, the content equals v1.1 exactly | Pass |
| 2 | Condition texts, thresholds, evidence sources, population types, reason codes unchanged | Pass (follows from 1) |
| 3 | Schema checks pass (`readiness._schema_problems`) | Pass |
| 4 | Fingerprint recomputes from the canonical payload | Pass |
| 5 | Before approval: status draft, no approver, refused by the loader, SAR-17 on v1.1 | Pass |

## Approval -- by the designated MagnifyData Product Owner only

| Field | Value |
|---|---|
| Approved by (name, role) | Mustafa, MagnifyData Product Owner |
| Date | 2026-10-19 |
| Fingerprint approved | `cb90a96279f3d76414e93c5f629b3437f26e0c59ac764db78062d56328897ac6` |

Done, in one build: the name and date are in the file's approval block and the loader reads v1.2. v1.0 and v1.1 stay as the approved history.
