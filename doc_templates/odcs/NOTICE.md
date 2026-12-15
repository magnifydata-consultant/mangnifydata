# Open Data Contract Standard (ODCS) -- JSON schema, kept unchanged

(SAR-12). The user chose ODCS **v3.2.0** on 2026-10-18 (point (f): the version to pin).

- `odcs-json-schema-v3.2.0.json` -- the standard's JSON schema, copied byte for byte from
  `https://raw.githubusercontent.com/bitol-io/open-data-contract-standard/main/schema/odcs-json-schema-v3.2.0.json`
  on 2026-10-18 (the repository's README named v3.2.0 its current version; its changelog marks v3.2.0 APPROVED).
  SHA-256 `edb41f33ec46e84780e99872ab2bd67f074959d2bf3e9c9fc54e61f8982b0d93` -- a test pins it.
- `LICENSE-odcs` -- its licence, Apache License 2.0, from the same repository.

Copyright: The Bitol Project / Linux Foundation AI & Data contributors. Used to CHECK the contract files MagnifyData
generates (`doc_odcs.validate`); nothing in it was changed. To move to a newer ODCS version: add its schema beside this
one, change `doc_odcs.ODCS_VERSION`, and record the decision.
