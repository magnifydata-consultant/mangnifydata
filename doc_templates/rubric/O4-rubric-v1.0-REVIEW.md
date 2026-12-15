# O4 AI-readiness rubric v1.0 -- consistency and approval review

File: `doc_templates/rubric/O4-rubric-v1.0.json` -- status **approved**.
Content fingerprint (SHA-256 over the canonical payload: every top-level key except fingerprint, approval, change_log; keys sorted, compact separators, UTF-8): `cce26184ca39bc58573b11151cca80bb1e1a2fa171bdfca6aa094af00e832cdc` -- pinned in `tests/test_480_o4_rubric.py`.
It implements and the review findings. No code evaluates it yet: SAR-17 stays blocked.

## Checks

| # | Check | Result |
|---|---|---|
| 1 | 47 conditions: 12 trusted, 10 semantic, 12 governance, 13 security and privacy | Pass |
| 2 | Population types 33 A / 7 B / 7 not population-based, lists identical to | Pass |
| 3 | Every level of every assessed dimension introduces a Type A condition (safeguard 2) | Pass |
| 4 | All 47 condition texts identical to the approved wording | Pass |
| 5 | Thresholds stored as exact fractions matching the approved percentages | Pass |
| 6 | Every condition names its evidence, label, source and freshness class (S3.4: none by design) | Pass |
| 7 | Type A: empty-population action; Type B: incomplete-evidence or state action | Pass |
| 8 | Practice action wherever Not met is possible; S3.4 states the edition limitation | Pass |
| 9 | Substitutions limited to {count}, {items}, {window_days}, {qr}; actions keyed by the ten reason codes | Pass |
| 10 | Declarations resolve to register topics; P3.5 per source (F1); 4 target questions (F6) | Pass |
| 11 | G1-G3 never use metadata_not_exposed (F2); keys / comments distinguish unsupported vs unknown (F4) | Pass |
| 12 | Cut-off and generation time separate; immutable snapshot; history from audit records (F3) | Pass |
| 13 | Fingerprint recomputes from the canonical payload and equals the pinned test value | Pass |
| 14 | Approval names the Product Owner and covers exactly this fingerprint | Pass |

Regression tests: `tests/test_480_o4_rubric.py` (6) -- fingerprint recomputed and pinned (key order irrelevant; approval metadata outside it; a threshold change alters it), the approval for exactly this fingerprint, the decided shape, fixed recommendations, the encoded findings, SAR-17 still blocked.

## Review findings -- resolved

- **F1** P3.5 per source: every in-scope source for which SAR-13 asks Q-008 needs a valid, current declaration; missing or expired ones are named; sources are the source connections (one register entry each), never inferred from database connections.
- **F2** owners, stewards, domains are MagnifyData-managed: empty = not recorded, counts against G1-G3; never metadata_not_exposed; not reconstructable at the cut-off -> state_at_cutoff_unknown.
- **F3** an immutable snapshot of every mutable fact used, as at the evidence cut-off (a field separate from the generation time); historical states such as rule approvals reconstructed from audit records, never today's state.
- **F4** a capability map by engine and version with three states (supported / unsupported / unknown): metadata_not_exposed only for unsupported; unknown -> missing_measurement.
- **F5** acceptance requirement: a person's confirmation or rejection of a personal-data finding is stored with actor, time and finding; if not, it is built before P2.3 can be evaluated or SAR-17 enabled.
- **F6** four workspace-wide target questions join the existing register (no duplicates), keeping "No target set", "Don't know" and the 12-month validity.

## Approval -- by the designated MagnifyData Product Owner only

| Field | Value |
|---|---|
| Approved by (name, role) | Mustafa, MagnifyData Product Owner |
| Date | 2026-10-19 |
| Fingerprint approved | `cce26184ca39bc58573b11151cca80bb1e1a2fa171bdfca6aa094af00e832cdc` |

On approval the name and date go into the file's approval block (outside the fingerprint) and its status becomes "approved". SAR-17 is then built as its own step; its generation service refuses unless the file is approved, the fingerprint matches and the schema checks pass (C).
