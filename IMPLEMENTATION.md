# IMPLEMENTATION.md — Rebuild Runbook (post-discovery reset → live Ask MagnifyData)

> **Updated 2026-09-25 (DECISIONS.md #193).** Steps 4–12 now run from the UI
> (`/implementation`, #192) as well as the PowerShell script. Ask MagnifyData
> is **facts-only by default** (#190) — see Step 12 for what that changes. New
> Step 10b (threshold calibration). If you downloaded `run_implementation.ps1`
> or `implementation_runner.py` before #193, re-download both: the old smoke
> test failed on correct declines.

*Written for the AdventureWorks re-implementation starting DECISIONS.md
#177. Every command below is copied from the actual script's own
`argparse` definitions in this zip — nothing here is guessed. Where a
step needs something that genuinely isn't in this project (e.g. the full
`reset_pipeline_state.sql` named in #169), that's called out explicitly
rather than invented.*

*Run everything from inside the `app` container unless noted:*
```
docker compose exec app python <script>.py ...
```

---

## Step 0 — Prerequisites (one time, before anything below)

**What's required:**
- **`SECRET_KEY` in the `.env` next to `docker-compose.yml` (DECISIONS.md #562, REQUIRED).** It signs who is logged in.
  *Plain words:* without it -- or with a short or published value -- the app stops at start and says how to make one;
  Docker itself refuses `docker compose up` with "set SECRET_KEY in .env". At least 32 characters of random text; keep
  it the same between restarts (changing it logs everyone out). Make one with
  `python -c "import secrets; print(secrets.token_urlsafe(48))"`. Check the container has it WITHOUT printing it:
  `docker compose exec app sh -c 'echo ${#SECRET_KEY}'` -- 32 or more.
- The 5 AdventureWorks connections (`conn_aw_humanresources`, `_person`,
  `_production`, `_purchasing`, `_sales`) already exist in
  `connection_metadata`, `active_flag = TRUE`.
- An OpenAI API key, for now the only fully-implemented embedding
  provider (DECISIONS.md #76/#90 — Gemini is designed but not coded).
- `tenant_metadata.llm_mode` set to `METADATA_ONLY` or
  `METADATA_AND_SAMPLES` (not `DISABLED`) — every suggestion/description/
  embedding step below is gated on this (#85/#87). Set via the Workspace
  UI page, or directly: `metadata.update_tenant(tenant_id, llm_mode="METADATA_AND_SAMPLES")`
  (DECISIONS.md #393: until then `update_tenant` silently ignored this field -- it now sets it, checks the value,
  and refuses a setting it does not know).
- If you want real sample values in generated descriptions/definitions/
  synonyms (recommended — several steps below are much better with real
  values, e.g. Job 3a's group labels, glossary definitions): set
  `tenant_metadata.sample_data_consent = TRUE` the same way. Everything
  below still works with it off, just with less grounding.

**Embedding provider (required):**
```
$env:OPENAI_API_KEY | docker compose exec -T app python setup_embedding_provider.py --tenant-id tenant_demo --provider openai --api-key-stdin
```
(#536: the key travels on standard input -- never on the command line or in the shell's history; it is cleaned, tested
with one free call and stored only if the provider accepts it. `$env:OPENAI_API_KEY` is set in THIS PowerShell window
only: `$env:OPENAI_API_KEY = Read-Host "Key"`.)
Verify: a row appears in `embedding_provider_config`, `active_flag = TRUE`.

**Chat provider (optional):** every suggestion/description script calls
`chat_llm.get_active_chat_config()`, which **falls back automatically**
to OpenAI `gpt-4o-mini` reusing the embedding credential above if no
`chat_provider_config` row exists (`chat_llm.py`'s own documented
contract). Skip `setup_chat_provider.py` unless you specifically want a
different model for suggestions/descriptions.

**SQL Agent provider (required, but only before Step 12 — Ask
MagnifyData execution):** this is a genuinely separate, customer-paid
credential (DECISIONS.md #98/#123) — do not assume the embedding key
covers it.
```
$env:OPENAI_API_KEY | docker compose exec -T app python setup_sql_agent_provider.py --tenant-id tenant_demo --provider openai --model gpt-4o --endpoint https://api.openai.com/v1/chat/completions --api-key-stdin
```

---

## Step 1 — Reset (wipe everything downstream of discovery)

**What's actually available in this zip:** `reset_metadata.py`, scoped
to **one connection at a time**, keeps `tenant_metadata`/
`connection_metadata`/`data_layer`/`business_glossary` term
*definitions*, wipes `table_metadata` and its full cascade (semantic,
profiling, DQ, governed context, facts, relationships, ingestion runs).

**Not in this zip, named honestly (CONTEXT.md's own housekeeping note):**
the full `reset_pipeline_state.sql` + 8-step PowerShell toolkit described
in DECISIONS.md #169 ("resets everything downstream of discovery,
*preserves* discovery itself") was never delivered into this project
folder. If you want "keep discovery, wipe everything after it" rather
than "wipe discovery too," that script needs to be written first — ask
for it if you want that instead of the full wipe below.

**Run once per connection** (repeat 5×):
```
docker compose exec app python reset_metadata.py \
    --tenant-id tenant_demo --connection-id conn_aw_humanresources --dry-run
```
Check the dry-run counts look right, then drop `--dry-run` (add `--yes`
to skip the interactive prompt if scripting this). Repeat for
`conn_aw_person`, `conn_aw_production`, `conn_aw_purchasing`,
`conn_aw_sales`.

**Note:** this wipes `business_glossary`'s *mappings* (cascades off
`table_metadata`) but not the term rows themselves (per DECISIONS.md
#176's own finding — this is exactly the asymmetry that caused the
orphaning bug). Since discovery will re-run and re-assign fresh
`table_id`s, any term whose name survives from before will need a fresh
suggestion run to re-map it — **this is now safe** because of the fix in
Step 4 below (a name collision now adds a new mapping instead of
silently doing nothing). If you want a truly clean slate instead, also
manually clear `business_glossary`/`glossary_term_mapping` for this
tenant before Step 3.

---

## Step 2 — Apply schema

```
docker compose exec app python apply_schema.py
```
No schema changes were made alongside today's fixes (the glossary/
Layer 3-4/embeddings fixes are all code-only) — this step is only
needed if you cleared the glossary tables by hand in Step 1, or if
this is a genuinely fresh database. Safe to run regardless (idempotent).

---

## Step 3 — Discovery → Ingestion → Profiling → DQ → Context Compile (Layer 1/6)

One command per tenant, sweeps every active SOURCE connection:
```
docker compose exec app python flow_controller.py \
    --tenant-id tenant_demo --scope sources
```
This wraps, per connection: `metadata_populate.py` (discovery + semantic
enrichment + relationship discovery), `ingestion.py`, `profiling.py`,
standard DQ rule suggestion/activation, and Governed Context Layer 1
compile (`governed_context.compile_table_context()`) — all skip-aware
phase toggles default ON. Add `--skip-ingestion` if you only want schema
discovered, not data landed, for a first pass.

**Verify:** `SELECT connection_id, count(*) FROM table_metadata WHERE tenant_id='tenant_demo' AND active_flag=TRUE GROUP BY connection_id;`
— 5 rows, one per connection, non-zero counts. Then:
`SELECT count(*) FROM governed_context_table WHERE tenant_id='tenant_demo';` — should roughly match total table count.

---

## Steps 4–13 — now automatable: the `/implementation` page, or `run_implementation.ps1`

**Preferred: the UI (DECISIONS.md #192).** Settings → **Run Implementation**.
Pick human or LLM review, press start, and watch the step checklist and live
log. In human mode the run pauses at each review checkpoint: download the
workbook, edit it (`decision` = approve/reject; `use_ai_description` on
Tables/Columns), upload it, and resume. Progress is stored in the database
(`implementation_run_state`), so closing the browser loses nothing and a
metadata reset can't leave a stale "done" behind (#191). A failed script step
retries itself up to 3 times (5/20/60 s), then stops with a **Retry** button.
One run per workspace at a time.

The browser-side part of this page has not been tested in a real browser
yet (#192) — watch the first run.

**Alternative: PowerShell.** Everything from here through the smoke test
(the old Steps 4–12) is also one resumable, logged script (DECISIONS.md #178):

```powershell
# from the backend folder
.\scripts\run_implementation.ps1 -TenantId tenant_demo
```

**First run** asks one question — *"Run this fully LLM-driven, with NO
human review at any checkpoint? (y/n)"* — and records the answer; it is
never asked again for this tenant (`-ForceMode` to change it).

- **Human mode:** at each review checkpoint the script generates the
  workbook under `review_workbooks/`, prints exactly what to do, and
  exits. Review it in Excel using the **existing** review_template.py
  mechanism — `decision` = approve/reject, or `use_ai_description` on
  Tables/Columns — save it, then re-run the same command. It resumes
  automatically.
- **LLM mode:** the same checkpoints run unattended — `auto_review_
  template.py` judges each pending row against its real content
  (`apply_governance_policy.py` for the Round 1 AI-approval checkpoint,
  a stated classification-based policy, not an LLM guess) — no prompts,
  straight through to the smoke test.
- **The smoke test (#260)** asks, for each active source connection, the first
  two "questions people will likely ask" from the consultant's understanding of
  THAT connection (Business Understanding page) -- nothing fixed in the code.
  A governed decline is fine; only a real error fails the step. With no stored
  understanding it has nothing to ask and is recorded `success_empty`. By hand:
  `smoke_test.py --tenant-id <t> [--per-connection N] [--question "..."]`.
- **No built-in tenant, connection or password (#260).** Every script takes
  `--tenant-id` (and, where it works on one connection, the connection)
  explicitly -- `.\scripts\run_implementation.ps1 -TenantId`, `reset_metadata.ps1` and
  `run_pipeline.ps1 -ConnectionId -TenantId` are mandatory and PowerShell asks
  for them if omitted. `BYOD_DB_PASSWORD` has no default in the code: set it in
  the environment (the compose files set it for the containers).

**Glossary clarification (#234).** After Round 1 the run describes your
schema (`describe_schema`), then links tables and columns to the pre-built
glossary of their assigned packs (`link_glossary`). Anything it can't decide
confidently becomes a question, and the `glossary_clarifications` step
PAUSES -- in human and LLM mode alike -- with `glossary_clarifications.xlsx`:
put ONE option letter, `none` or `skip` in each `answer`, then upload it on
the page (and press Start / Resume) or save it and re-run the script. Blank
answers keep it waiting. From the command line:
`python glossary_clarification.py list --tenant-id <t>` /
`answer --tenant-id <t> --id <q> --answer B`. No pack assigned → nothing is
linked or asked for that connection.

Right after Round 1, a `compile_governed_context` step builds the governed
context every fact job reads (#231) -- free, no LLM, no embeddings. Before it
existed, a new or reset workspace (including `reset_after_discovery.sql`,
#201) got zero facts with every step reporting success (#230).

Progress lives in the database -- the same record the Run Implementation
page shows (#232) -- so a PowerShell run appears on that page with its live
log, and the page and the script can't run the same workspace at once (the
script says who holds the run if it can't start). The full local history is
still `scripts\implementation_log.<tenant>.txt`, and the LLM/human choice is
`scripts\implementation_mode.<tenant>.txt`. To start over from Round 1:
`.\scripts\run_implementation.ps1 -TenantId <t> -ResetAll`; one step:
`-ResetStep <step>` (or Re-run/Retry on the page). An old
`implementation_state.<tenant>.json` is imported once and renamed
`.imported-<time>`. Finish a paused human review in the same place it paused.

Tested under real PowerShell 7 (Linux, with stand-in scripts, #232) but **not
yet under Windows PowerShell 5.1 with real Docker** -- watch the first
checkpoint before trusting it unattended. Use single dashes for every parameter (`-Retry`,
`-Actor 'name'`); a double dash is silently mis-bound (#189).

**Smoke test (last step, both versions):** passes when each question either
answers or **correctly declines** (`status: blocked`); it fails only on a real
error (#193, `--allow-blocked`). Read its output — every decline prints its
reason. It uses AdventureWorks connection ids (`conn_aw_humanresources`,
`conn_aw_sales`); on another tenant, edit them or drop `--connection-id`.

The manual, step-by-step version of the same work is kept below —
useful for understanding what each checkpoint actually does, or for
troubleshooting a step the script reports as failed.

---

## Step 4 (manual reference) — Bulk AI-usage approval + sample consent (governance)

Nothing downstream (glossary/rules/metrics/descriptions/facts/Layer 3-5)
can use a table or column until it's explicitly approved — this project
is secure-by-default (DECISIONS.md #4). With ~5 connections and many
tables, do this in bulk via the review template rather than per-column
in the UI:

```
docker compose exec app python review_template.py generate \
    --tenant-id tenant_demo --output /tmp/review.xlsx
```
Download it, open the **Columns** sheet, set `ai_approved_analytics` /
`ai_approved_nl2sql` / `ai_approved_rag` / `ai_approved_description_generation`
to `TRUE` for the columns you want the AI layer to ever touch (a
reasonable starting posture: approve broadly for `analytics`/
`nl2sql`/`description_generation`, leave `rag` off until that feature
actually exists). Then:
```
docker compose exec app python review_template.py apply \
    --tenant-id tenant_demo --file /tmp/review_edited.xlsx --actor "<your name>"
```

**Verify:** `SELECT count(*) FROM semantic_column_metadata WHERE ai_approved_nl2sql = TRUE;` is non-zero.

---

## Step 5 — Glossary (suggest → review → confirm)

```
docker compose exec app python suggest_glossary_terms.py \
    --tenant-id tenant_demo --dry-run
```
Check the proposals look reasonable, then drop `--dry-run` (sweeps every
active SOURCE connection when `--connection-id` is omitted). **This run
uses today's strengthened prompt (DECISIONS.md #177)** — it now
explicitly asks for everyday synonyms ("salary"/"pay" alongside "Employee
Pay Rate"), not just formal restatements, so expect noticeably fewer
`null` synonyms than the pre-reset data had.

Review and confirm each proposed term — no dedicated review UI/CLI loop
exists for glossary terms yet (same gap noted in DECISIONS.md #117/#118
for business rules); use `semantic.confirm_glossary_term(glossary_id,
actor=...)` directly, or the **Glossary Terms** sheet in the review
template (generate → set `decision = approve` → apply), which does exist
(#173).

---

## Step 5b — NEW: backfill any remaining missing synonyms

Even with the strengthened prompt, some terms may still come back with
`null` synonyms (the LLM genuinely finding none, or an edge case). Catch
those up:
```
docker compose exec app python backfill_glossary_synonyms.py \
    --tenant-id tenant_demo --dry-run
```
Review the list, then drop `--dry-run`. Only touches **approved** terms
with **no existing synonyms** — never overwrites a human's or a prior
LLM's synonyms, safe to re-run anytime.

**Verify:** `SELECT term, synonyms FROM business_glossary WHERE tenant_id='tenant_demo' AND is_reviewed=TRUE AND (synonyms IS NULL OR synonyms='');` — should shrink to near-zero.

---

## Step 6 — Business Rules (suggest → review → confirm)

Requires a confirmed glossary term to attach to (Step 5 must be done
first for any table you want rules on):
```
docker compose exec app python suggest_business_rules.py --tenant-id tenant_demo --dry-run
```
Drop `--dry-run` once satisfied. Confirm via
`business_rules.confirm_business_rule(rule_id, actor=...)` or the
review template's **Business Rules** sheet.

---

## Step 7 — Metrics (suggest → review → confirm)

```
docker compose exec app python suggest_metrics.py --tenant-id tenant_demo --dry-run
```
Drop `--dry-run`. Confirm via `metrics.confirm_metric(metric_id, actor=...)`,
the `/metrics` UI page, or the review template's **Metrics** sheet.

---

## Step 8 — Descriptions + recompile + embeddings, unified

```
docker compose exec app python update_ai_layer.py --tenant-id tenant_demo
```
Runs, per connection, in order: Phase 1 (LLM descriptions for
tables/columns/metrics — reads the confirmed glossary/rules/metrics from
Steps 5–7 as context, per #167), Phase 2 (Governed Context recompile —
picks up Steps 4–7's changes), Phase 3 (embeddings — today's fix,
DECISIONS.md #176, means a single bad row no longer aborts the whole
run; you'll see any real per-row rejection reason printed directly).

Skip descriptions and just refresh compile+embeddings with
`--skip-descriptions` (useful after Step 9 below, since facts change
what needs re-embedding but not what needs a new description).

---

## Step 9 — Facts Layer (profile → analytical → metric)

```
docker compose exec app python facts_layer.py --tenant-id tenant_demo --job profile
docker compose exec app python facts_layer.py --tenant-id tenant_demo --job analytical
docker compose exec app python facts_layer.py --tenant-id tenant_demo --list-pending
docker compose exec app python facts_layer.py --tenant-id tenant_demo --confirm-all-pending --reviewed-by pipeline
docker compose exec app python facts_layer.py --tenant-id tenant_demo --job metric
```
Profile Facts (Job 1) and Metric-Value Facts (Job 2) need no review —
deterministic. Analytical Facts (Job 3a) are created `is_reviewed=FALSE`
and need the confirm step above (or real per-fact review via `--confirm
FACT_ID ...` / `--reject FACT_ID ...`, or the `/facts` UI page) before
they're ever embedded or retrievable.

---

## Step 10 — Re-run embeddings (picks up Step 9's facts)

```
docker compose exec app python update_ai_layer.py --tenant-id tenant_demo --skip-descriptions
```
This is the exact command from your original bug report — should now
either succeed cleanly, or (with today's fix) tell you precisely which
row and why if something's still rejected, instead of a bare "HTTP Error
400."

**Verify:** `SELECT fact_type, count(*) FROM intelligence_fact WHERE tenant_id='tenant_demo' AND embedding_vector IS NOT NULL GROUP BY fact_type;`

---

## Step 3b — Reference glossary: load packs and assign domains (#197)

Once per deployment (packs are platform-wide), after `apply_schema.py`:
```
docker compose exec app python reference_glossary.py load --file reference_packs/hr.json --file reference_packs/sales.json
```
Then bring the terms to the platform standard (#203) -- **required**: only
standardized terms are ever offered for linking.
```
docker compose exec app python standardize_reference_glossary.py --dry-run
docker compose exec app python standardize_reference_glossary.py --credential-tenant <internal tenant> --yes
docker compose exec app python standardize_reference_glossary.py --report
```
Loading straight into the tables instead of from JSON: use
`sql/reference_glossary_ingest_template.sql` (safe to re-run). Any later edit
to a term sends it back to pending; run the standardizer again.

Once per pack (not per tenant), after standardizing its terms, generate its
reference metrics and analyses (#207). Either use an internal tenant's
configured chat provider, or (#208) skip that setup entirely and pass a key
and model directly -- useful for pointing this specifically at a large,
strong model, since this content is written once and reused by every
tenant forever:
```
docker compose exec app python suggest_reference_metrics.py --api-key sk-... --model gpt-4o --pack hr --yes
docker compose exec app python suggest_reference_analyses.py --api-key sk-... --model gpt-4o --pack hr --yes
# or, with a pre-configured tenant:
docker compose exec app python suggest_reference_metrics.py --credential-tenant <internal tenant> --pack hr --yes
```
The same `--api-key`/`--model` flags work on `standardize_reference_glossary.py` too.

`--pack` is optional on all three tools; omitting it processes every active
pack with instructions loaded. `--log-tenant-id <an existing tenant>` keeps a
copy of each `--api-key` call in `ai_prompt_log` under that tenant -- an FK
anchor only, not billing or scope. There is no default (#260): without it the
call is not written to `ai_prompt_log` (a one-line note says so); the tool's own
`reference_standardization_log` still records everything.

`--api-key` also falls back to the `OPENAI_API_KEY` environment variable
when omitted (#212) -- avoids the key ever appearing as a literal CLI
argument, which shell history files persist to disk in plaintext:
```
$env:OPENAI_API_KEY = "sk-..."        # PowerShell
python standardize_reference_glossary.py --model gpt-6-luna --yes
```
`--reasoning-effort` (none|low|medium|high|xhigh|max, model-defined) is
sent only when given, for a reasoning model where quality scales with
effort -- worth using on a higher setting here specifically, since these
tools make few calls total and the content gets reused by every tenant
forever, so quality per call matters far more than cost per call.

`--max-tokens` (default 6000, DECISIONS.md #217) covers a reasoning
model's INVISIBLE reasoning tokens too, not just the visible answer -- a
complex pack at high effort can otherwise burn the whole budget thinking
and return nothing, silently indistinguishable from a genuine "no
candidates" decision. If a run's output shows `TRUNCATED: <pack names>`,
that's exactly this happening; re-run those packs with a higher
`--max-tokens`, don't read the 0 as a real answer about the pack.

`--max-tokens` now defaults to 16000, not 6000 (#218) -- the system prompt
no longer caps candidates at "0 to 8 items" either, so a genuinely rich
pack can produce far more than 8 metrics/analyses in one call, and needs
the room to write that many. After a run, check readiness directly rather
than guessing whether the glossary's richness actually got used:
```
python reference_metric_pack.py readiness --pack hr
```
Shows, per pack, how many standardized numeric terms have a metric built
from them yet, and lists any that don't by name.

The HTTP timeout now scales with `--reasoning-effort` automatically (#219)
-- 300 seconds when it's given, 60 otherwise, since a genuinely uncapped
high-effort call over a large pack can legitimately take that long.
`--timeout` overrides either default if a run still times out (e.g.
`--timeout 600` for an especially large pack).

### Backfilling profiling for a tenant that already passed that step (#220)

If your tenant already went through `facts_deterministic` before this fix
(or you're not sure), run it manually once -- future pipeline runs do this
automatically:
```
docker compose exec app python profiling.py --tenant-id <tenant_id>
docker compose exec app python facts_layer.py --tenant-id <tenant_id> --job profile
docker compose exec app python facts_layer.py --tenant-id <tenant_id> --job metric
```
`profiling.py` sweeps every active SOURCE connection when `--connection-id`
is omitted, same convention as `update_ai_layer.py`. One connection
failing (unreachable host, bad credentials) is reported by name and
doesn't block the others.

### Facts empty after a reset or wipe (#230/#231)

Cause: fact jobs only process tables whose governed context marks them
AI-eligible, and the pipeline used to compile that context only after all of
them. With the current code the `compile_governed_context` step fixes this.
Also check the pre-built packs are assigned -- the linker reports
`tables_without_domain` when they are not:
```
docker compose exec app python reference_glossary.py show --tenant-id <tenant_id>
docker compose exec app python reference_glossary.py assign-connection --tenant-id <tenant_id> --connection-id <conn> --pack <pack_id>
```
Then re-run with `-ResetAll` (or `-ResetStep <step>` / the page's Retry for
one step). Confirm with
`docker compose exec app python check_facts_produced.py --tenant-id <tenant_id>`.
To rebuild only the context by hand:
`docker compose exec app python update_ai_layer.py --tenant-id <tenant_id> --compile-only`.

Suggested metrics saved before #231 have no formula and were rejected for
it; the next `suggest_metrics.py` run re-proposes them in place with a checked
one (they come back as pending review).

### Discovery reads through query packs -- check the labels first (#345)

Since #345, discovery and the consultant's evidence read Postgres and MySQL
sources through pre-written SQL (`query_packs/<engine>/*.sql`, reviewable by a
DBA) and the engine registry (`engines/registry.py`). What discovery stores is
meant to be exactly what it stored before -- the type label of every column is
what schema-drift detection compares. **Before the first discovery after
deploying #345**, run the read-only check from the backend folder:

    docker compose exec app python source.py check-labels --tenant-id tenant_demo

It reads every active source connection the new way and compares each
column's label with what is stored. It writes nothing. `RESULT: no
differences` (exit code 0) -> safe to run discovery as usual. Any difference
(exit code 1, each one listed) -> do not run discovery; send the output.
A connection that cannot be reached is reported and the others are still
checked.

To see what discovery reads for one connection (also read-only):

    docker compose exec app python source.py catalog --tenant-id tenant_demo --connection-id conn_aw_sales

### Connections: encrypt the passwords, test a connection (#346)

Since #346 every connection opens one way (`source.open_engine`), with its own
TLS setting, and creating or changing a connection is for administrators only.
After deploying #346 (and `apply_schema.py` -- it adds one column):

1. Make sure the container has `BYOD_CREDENTIAL_KEY`. Check with
   `docker compose exec app printenv BYOD_CREDENTIAL_KEY` -- empty means not
   set. If not: generate one once with
   `docker compose exec app python credential_security.py generate-key`, add
   the line `BYOD_CREDENTIAL_KEY=<the key>` to the `.env` next to
   `docker-compose.yml`, then `docker compose up -d` (a plain restart does NOT
   read `.env` again). **Keep that key: a lost key means re-entering every
   password.** Then encrypt the stored passwords (they are plaintext today):

       docker compose exec app python credential_security.py migrate tenant_demo

2. Test a connection -- read-only, in plain words:

       docker compose exec app python source.py test --tenant-id tenant_demo --connection-id conn_aw_sales

   It says whether the connection works, whether the session is encrypted,
   whether the login can write (for a source a read-only login is
   recommended), and which schemas it can use. If it fails, it says why in one
   sentence (wrong password, unknown host, no answer, certificate problem, a
   key that cannot read the stored password ...); the technical detail is in
   the app's log.

A connection's TLS mode lives in `options` (`{"tls": "require"}`); a connection
without one behaves as before. Changing a connection from code:
`connections.update_connection(...)` (admin only -- the screen comes next).

### Both containers need the credential key (#347)

The UI container runs discovery, profiling, Implementation runs and the data
preview itself, so it needs the SAME `BYOD_CREDENTIAL_KEY` as the backend.
Since #347 the UI's `docker-compose.yml` passes it. Put the same line that is
in the backend folder's `.env` into the UI folder's `.env`:

    BYOD_CREDENTIAL_KEY=<exactly the backend's key>

then `docker compose up -d`. Check it arrived (since #421 one container, `app`):

    docker compose exec app printenv BYOD_CREDENTIAL_KEY

### Connections page: who can change a connection (#347)

Everyone sees the Connections page; only an ADMINISTRATOR can create, edit,
replace a password, test, deactivate, or set retention / threshold -- the
server refuses everyone else. With `BYOD_AUTH_DISABLED=true` nobody is logged
in, so nobody is an administrator: go to `/login` and log in with an admin
account (create one once, from the UI folder -- `auth.py` lives in the UI:
`docker compose exec -e PYTHONPATH=/app ui python auth.py create-admin you@example.com` -- the `-e PYTHONPATH=/app` part is needed until #417.3 is built (#416 [F10])), or use
the command line from the backend folder:

    docker compose exec app python connections.py list --tenant-id tenant_demo
    docker compose exec app python connections.py test --tenant-id tenant_demo --connection-id conn_aw_sales --admin you@example.com

### Changing the credential key (#347)

Connections keep working at every step:

1. Generate a new key: `docker compose exec app python credential_security.py generate-key`.
2. In BOTH `.env` files: `BYOD_CREDENTIAL_KEY=<the new key>` and
   `BYOD_CREDENTIAL_KEY_PREVIOUS=<the old key>`; `docker compose up -d` in both folders.
3. `docker compose exec app python credential_security.py rotate-key`
4. `docker compose exec app python credential_security.py key-status` -- it must say
   "Everything is on the current key".
5. Remove the `BYOD_CREDENTIAL_KEY_PREVIOUS` lines; `docker compose up -d` in both folders.

### Snowflake, Databricks, Microsoft Fabric (#352)

The drivers come with the rebuild below. New connection -> pick the platform card -> fill in its fields (Snowflake:
account identifier, warehouse, role, database, schema, and a key pair or password; Databricks: server hostname, the SQL
warehouse's HTTP path, catalog, schema, and a personal access token; Fabric: the SQL connection string, the warehouse
or lakehouse, and a service principal) -> Test -> Save -> discovery as for any database. Profiling and facts on these
platforms are not offered yet.

**Microsoft ODBC Driver 18 is in both Dockerfiles since #353** -- SQL Server, Azure SQL and Fabric need it; it is installed by `docker compose build` (in each folder). Without a rebuild the connection test says "driver not installed".

(the Debian version must match the image's base). Without it, a Fabric connection test says "driver not installed".

### Files from SFTP / S3 / Azure / GCS (#351) -- rebuild the images once

#351 adds libraries (paramiko, boto3, azure-storage-blob, azure-identity, google-cloud-storage) to BOTH
requirements.txt files. After extracting, in EACH folder (backend, then UI):

    docker compose build
    docker compose up -d

Then: New connection -> Files -> "Where the files are" (SFTP, S3, Azure Blob / Data Lake, GCS) with its fields and
login (secrets are stored encrypted). On the file connection's page an administrator presses "Test location"; for
SFTP the server's key fingerprint is shown -- compare it with what the server's owner says, then "Accept this
server key". "Check for new files" fetches new files first, then lands as usual; afterwards the remote original is
left, moved to a "processed" folder, or deleted, as chosen at creation.

### Files on screen (#349)

After deploying #349, in the UI folder run `docker compose up -d` once more (a new line in its docker-compose.yml
gives the UI write access to exactly the backend's `files\` folder -- uploads land there). Then: Connections ->
"+ New connection" -> "Files (CSV, Excel, Parquet)" (administrator) -> on the file connection's page: Upload ->
Explore -> review each table and Confirm -> "Check for new files" (administrator). Upload limit: 200 MB per file
(`BYOD_FILES_MAX_UPLOAD_MB` in the UI's environment to change it). The command line below does the same.

### Files: land CSV / Excel / Parquet files (#348)

Needs an ADMINISTRATOR account (`docker compose exec -e PYTHONPATH=/app ui python auth.py create-admin you@example.com` -- the `-e PYTHONPATH=/app` part is needed until #417.3 is built (#416 [F10]), from the UI
folder) and a TARGET connection on PostgreSQL to land into (e.g. "My Target DB", `conn_my_target`). From the
backend folder:

1. Create the file connection (once):

       docker compose exec app python files.py create --tenant-id tenant_demo --name "Branch sales" --landing-target conn_my_target --landing-schema files_branch --admin you@example.com

   It prints the inbox: `E:\BYOD_project\BYOD\files\tenant_demo\conn_branch_sales\inbox`.
2. Copy files into that inbox. Wait a minute (a file changed in the last 60 seconds is left alone).
3. See what MagnifyData proposes, with its reasons and any questions:

       docker compose exec app python files.py explore --tenant-id tenant_demo --connection-id conn_branch_sales

4. For each table: export the proposal, answer the questions ("answer") or edit it, confirm:

       docker compose exec app python files.py export --tenant-id tenant_demo --connection-id conn_branch_sales --table sales --out sales.json
       docker compose exec app python files.py confirm --tenant-id tenant_demo --connection-id conn_branch_sales --file sales.json --by you@example.com

5. Land the files:

       docker compose exec app python files.py check --tenant-id tenant_demo --connection-id conn_branch_sales --admin you@example.com

   Each file: landed (rows), duplicate, held (and why) or quarantined (and why). `files.py ledger` lists them all;
   `files.py undo --file-id ff_... --admin ...` removes one file's rows.
6. The landed tables are in the connection `conn_branch_sales_landed` -- run discovery and the rest on it as on any
   database connection.

The `files\` folder holds customer data: it is not part of the delivery zips; keep it out of anything you share.

### SaaS apps on screen -- Salesforce, HubSpot, Dynamics 365, SAP (#354)

Connections -> "+ New connection" -> "SaaS apps" (administrator): choose the app, its service URL and login --
Salesforce: your My Domain URL and a connected app's client id + secret (OAuth client credentials, token URL
`https://<my-domain>.my.salesforce.com/services/oauth2/token`); HubSpot: `https://api.hubapi.com` and a private-app
token with read scopes. On the connection's page: "Load the catalog" -> tick what to sync, in full or only changes
-> "Save the selection" -> "Sync now". The command line below does the same.

**#360 -- deleted records, custom objects, links.** Salesforce: an "only changes" sync now also brings back records
deleted in Salesforce -- they stay in the table, marked `_deleted = true` with `_deleted_at` (a restored record is
unmarked); a full sync simply has no deleted records. Salesforce empties its recycle bin after 15 days: if a sync of
an object comes more than 15 days after the previous one, the run says so -- run a full sync then. HubSpot: custom
objects appear in the catalog (marked "custom object") when the private app has the `crm.schemas.custom.read` scope
(without it the catalog says so and shows the standard objects); "Links between records" on the connection's page
chooses pairs (e.g. contacts -> companies) -- each lands as the table `<from>__<to>` (from_id, to_id,
association_type_id, association_category, association_label), rebuilt in full on every sync for the records that
have landed (the private app needs the associations' read scopes, e.g. `crm.objects.contacts.read` and
`crm.objects.companies.read`). Command line:

    docker compose exec app python saas_odata.py associations --tenant-id tenant_demo --connection-id <id> --admin you@example.com --pair contacts:companies --pair deals:companies
    docker compose exec app python saas_odata.py associations --tenant-id tenant_demo --connection-id <id> --admin you@example.com --none

### Data layers and PII encryption (#364, step 2)

Set up the five default data layers (Raw, Clean, Transform, Merge, Reporting) -- only for a workspace without layers;
one that has its own is reported, never changed:

    docker compose exec app python data_layers.py seed --tenant-id tenant_demo --admin you@example.com
    docker compose exec app python data_layers.py list --tenant-id tenant_demo

Raw is protected (rename it freely; it cannot be switched off, moved or re-typed). Personal data will be encrypted
when landed (next build) with keys per workspace, wrapped under your BYOD_CREDENTIAL_KEY -- rotating that key
(`credential_security.py rotate`) now re-wraps them too.

### History of a layer table (#375, step 2)

On Your Data Layers, a query with a key can keep HISTORY: tick "keep history", optionally name columns not to track,
"Set history" -- a new version to sign off. After that every run also keeps `<table>__history` beside the table: one
row per version of each row (`_valid_from` / `_valid_to` / `_is_current`; `_change` = new / changed / returned,
`_ended` = changed / removed). The table itself is unchanged. Encrypted columns with randomized tokens are never
tracked. From the command line:

    docker compose exec app python history.py show --tenant-id tenant_demo --query-id <id>
    docker compose exec app python history.py set --tenant-id tenant_demo --query-id <id> --on --ignore last_login --admin you@example.com --reason "the business needs past states"

### Deletion requests -- right to be forgotten (#376, step 2)

For a table landed into Raw: preview what erasing one person would delete (nothing changes), then erase with the
request id and the SAME value typed again. A column encrypted randomized cannot be searched -- use the key or a column
encrypted deterministically. After erasing, landing skips the person; delete them at the source too.

    docker compose exec app python erasure.py preview --tenant-id tenant_demo --table-id <table id> --column emp_id --value 42 --admin you@example.com --reason "request ref 17"
    docker compose exec app python erasure.py erase --tenant-id tenant_demo --request-id <id from the preview> --value 42 --admin you@example.com
    docker compose exec app python erasure.py list --tenant-id tenant_demo

Tables landed from files and SaaS apps (#385) can be chosen too: the landing table, then Raw and the layers when it
is landed into Raw. The preview names the original files still in the archive that held the person -- delete or
replace them yourself (MagnifyData does not edit files); later files skip the person.

Admin -> Deletion requests (#377) does the same on screen -- the value typed into a hidden field, never shown back
(and, unlike the command line, never in your shell's history).

### Entities and matching (#378, step 2 -- merge, build M1)

An ENTITY is the same real thing held in several tables (a person in HR and in the CRM). Define it with its member
tables (from layers before Merge) and their id columns, and KEY RULES that match exactly; approve it; run it. The run
writes `merge.<entity>__crosswalk` -- each source row and its master id (M-000001 ...), stable from run to run.

    docker compose exec app python entity_matching.py define --tenant-id tenant_demo --name Person --member clean.employee:emp_id --member clean.contact:id --rule "national_id: clean.employee.cnic = clean.contact.nid" --admin you@example.com --reason "the same people in HR and the CRM"
    docker compose exec app python entity_matching.py approve --tenant-id tenant_demo --entity-id <id> --admin you@example.com
    docker compose exec app python entity_matching.py run --tenant-id tenant_demo --entity-id <id> --admin you@example.com
    docker compose exec app python entity_matching.py show --tenant-id tenant_demo --entity-id <id>

An encrypted (deterministic) column matches another encrypted one; a randomized column cannot be used in a key rule.

SCORED rules (#379) compare fields that are similar rather than equal -- names, phones, dates -- within a BLOCKING
column, into a score 0-100: at or above HIGH matched, between LOW and HIGH sent to a person, below LOW not matched.
A column encrypted randomized is compared only if you list it under "decrypt" (signed off with the entity; decrypted
in memory during the run, audited, never written). Give them as JSON with `define`:

    docker compose exec app python entity_matching.py define --tenant-id tenant_demo --name Person --member clean.employee:emp_id --member clean.contact:id --rule "national_id: clean.employee.cnic = clean.contact.nid" --scored "{\"fields\": [{\"name\": \"name\", \"compare\": \"text\", \"weight\": 60, \"columns\": [\"clean.employee.full_name\", \"clean.contact.name\"]}, {\"name\": \"phone\", \"compare\": \"digits\", \"weight\": 40, \"columns\": [\"clean.employee.phone\", \"clean.contact.mobile\"]}], \"block\": [\"clean.employee.dept\", \"clean.contact.dept\"], \"high\": 90, \"low\": 50, \"decrypt\": [\"clean.employee.full_name\"]}" --admin you@example.com

The review queue, decisions, and a person's merge / split:

    docker compose exec app python entity_matching.py reviews --tenant-id tenant_demo --entity-id <id>
    docker compose exec app python entity_matching.py decide --tenant-id tenant_demo --review-id <id> --decision same --admin you@example.com --reason "a typo in the CRM"
    docker compose exec app python entity_matching.py merge --tenant-id tenant_demo --entity-id <id> --master M-000003 --master M-000007 --admin you@example.com --reason "..."
    docker compose exec app python entity_matching.py split --tenant-id tenant_demo --entity-id <id> --row clean.contact:10 --admin you@example.com --reason "..."

The MASTER RECORD (#380): add survivorship rules to the entity -- the trust ranking (most trusted member first), a
recency column per member, and per field which value wins (trusted / recent / complete) -- approve, then let code
write the master record as a Merge-layer query; sign it off on Your Data Layers like any query. Scheduled layer runs
match each approved entity first, then build what reads its crosswalk.

    docker compose exec app python entity_matching.py define ... --survivorship "{\"ranking\": [\"clean.employee\", \"clean.contact\"], \"recent_by\": {\"clean.employee\": \"updated_at\", \"clean.contact\": \"modified\"}, \"fields\": [{\"name\": \"name\", \"rule\": \"trusted\", \"columns\": [\"clean.employee.full_name\", \"clean.contact.name\"]}]}" --admin you@example.com
    docker compose exec app python entity_matching.py master --tenant-id tenant_demo --entity-id <id> --admin you@example.com

Let the consultant PROPOSE the entities (#381) -- members, rules, thresholds, ranking, survivorship -- from the tables
before Merge; every proposal is checked like yours and waits for your approval (it never replaces your own version):

    docker compose exec app python entity_matching.py propose --tenant-id tenant_demo --admin you@example.com

All of it is also on screen (#382): Admin -> Entities (approve, run matching, write the master record, Ask the
consultant) and each entity's Review queue (masked values, Show one pair, decide, merge, split).

### Personal data in files and SaaS apps (#383, step 2)

In a workspace with data layers, files and SaaS apps now land with personal data ENCRYPTED, like databases. Before a
landed table has been classified, code guesses from column names and values (e-mails, phones, ID numbers, card
numbers) and encrypts what it suspects -- it may encrypt more than needed; you can relax it once the table is
classified (F2). See what was encrypted and why in the journal, or:

    docker compose exec db psql -U byod -d byod_metadata -c "SELECT created_at, details FROM governance_audit_log WHERE action = 'landing_encrypted' ORDER BY created_at DESC LIMIT 5"

Admin -> Personal data (#384) shows, for every landed file / SaaS table that has been discovered, how each column is
stored now and what the policy wants; set a column (deterministic / randomized / none) and press "Apply to landed
rows" to bring what is already landed in line (a changed mode re-encrypted, "none" decrypted back to its type).

### Lineage of layer columns (#386, step 2)

On Your Data Layers every output column links to its lineage page: where it comes from (down to the source column)
and where it goes (every layer table and entity built from it). A column built from personal data is marked
"(personal)" -- it stays personal through every layer unless only counted. A source table's Lineage tab lists the
tables and entities built from it.

When discovery finds a source column REMOVED or its TYPE CHANGED (#387), every layer table and entity that uses it is
put ON HOLD before anything runs on it -- the journal and an alert say what and why. A held table: look at it, then
re-prove and approve it on Your Data Layers. A held entity: look at its rules, then Release it on Admin -> Entities.

### Cost of running pipelines (#388, step 2)

Every layer run and entity match is recorded (time, rows, size). The Cost page (menu) shows this month per layer and
per schedule, the slowest and largest tables, and the model spend by purpose; Your Data Layers shows how long a full
rebuild should take, from the table's own history. On PostgreSQL targets this is time on your own server -- priced
estimates for Snowflake / Databricks / Fabric come when layers run there.

    docker compose exec app python cost.py summary --tenant-id tenant_demo
    docker compose exec app python cost.py estimate --tenant-id tenant_demo --query-id <id>

The MODEL per purpose (#389) is on the same page (Models): for "Understanding sources", "Writing layer SQL" and
"Proposing entities", an admin can choose the model, reasoning effort and max tokens (with a reason), press Test to
check the provider accepts it, or go back to the default. Nothing changes until someone chooses.

    docker compose exec app python models.py show --tenant-id tenant_demo
    docker compose exec app python models.py test --tenant-id tenant_demo --purpose layer_sql --model gpt-4o-mini --effort low
    docker compose exec app python models.py set --tenant-id tenant_demo --purpose layer_sql --model gpt-4o-mini --effort low --max-tokens 8000 --admin you@example.com --reason "cheaper for routine SQL"

### The scheduler (#371, step 2)

Set your workspace's time zone once (schedules use it):

    docker compose exec app python -c "import database; database.execute(\"UPDATE tenant_metadata SET time_zone = 'Asia/Karachi' WHERE tenant_id = 'tenant_demo'\")"

Create a schedule (landing a connection then the layers, or the layers alone), list, run now, pause, resume:

    docker compose exec app python scheduler.py create --tenant-id tenant_demo --kind landing --connection-id conn_aw_sales --spec "daily 02:00" --admin you@example.com
    docker compose exec app python scheduler.py list --tenant-id tenant_demo
    docker compose exec app python scheduler.py run-now --tenant-id tenant_demo --schedule-id <id> --admin you@example.com

Start the clock (it checks every minute; stops with the container):

    docker compose exec -d app python scheduler.py loop

A failure is retried three times, then the schedule stops and waits for you (`resume`); only what depends on the
failure is skipped.

Admin -> Schedules (#372) does all of this on screen, plus freshness targets per table and the open alerts. For alerts
by e-mail, add to the backend's `.env` and restart:

    BYOD_SMTP_HOST=smtp.yourcompany.com
    BYOD_SMTP_PORT=587
    BYOD_SMTP_USER=alerts@yourcompany.com
    BYOD_SMTP_PASSWORD=...
    BYOD_SMTP_FROM=alerts@yourcompany.com

Without them, alerts appear in the app only ("e-mail: not configured").

### The consultant writes your layers (#368, step 2)

With data layers set up and the vocabulary signed off, the pipeline's `generate_layers` stage has the consultant write
the next layer's tables (Clean first) -- then you sign them off on Your Data Layers, run them, and the next run of the
pipeline writes the following layer. By hand:

    docker compose exec app python layer_generation.py next --tenant-id tenant_demo
    docker compose exec app python layer_generation.py brief --tenant-id tenant_demo --layer-id <layer_id>

### Layer queries (#366, step 2)

The core of building your data layers: each table in Clean, Transform, Merge or Reporting is made by one query that
is checked by code, traced column by column, proved on your data and approved by a person before it runs -- on
Admin -> Your Data Layers (#367): what needs attention first, the rest approved in bulk, and the measured joins
confirmed together. From the command line:

    docker compose exec app python layer_queries.py list --tenant-id tenant_demo

### MagnifyData Scan: one-command setup and scan (#535)

A new installation (see `README_SCAN.md`): `.\scan_setup.ps1` (Windows) or `./scan_setup.sh` (macOS / Linux) -- its own
database, random secrets in `.env.scan`, the first administrator; `-LocalAI` / `--local-ai` adds the open-source
model service. Then:

    docker compose -p magnifydata-scan -f docker-compose.scan.yml --env-file .env.scan exec app python scan.py --admin you@example.com --workspace "My scan" --engine postgresql --host host.docker.internal --database mydb --schema public --user reader

In the existing installation `scan.py` works too (`docker compose exec app python scan.py ...`), e.g. to scan an
existing connection again: `--tenant-id tenant_synthea --connection-id conn_synthea`.
**After deploying #535, rebuild the image once** (`docker compose build`, then `docker compose up -d`): images built
before it contained `.env` (F-535.1).

### The Scan report (#534)

    docker compose exec app python scan_report.py --tenant-id tenant_demo --out exports/scan_demo --by mustafa

writes `exports/scan_demo/index.html` (open it in a browser) and every document under `exports/scan_demo/documents/`
(HTML, PDF, Word, Markdown; `--formats html` for a quick run; `--no-generate` to use the stored versions). Exit 2 means
the workspace has no source connection with tables yet. In the app: Documents -> Scan report.

### Creating a workspace (#532)

Administrators: Workspace -> New workspace, or

    docker compose exec app python workspaces.py create --name "Scan trial" --admin you@example.com --time-zone Asia/Karachi
    docker compose exec app python workspaces.py list

A new workspace starts with AI off and no data values sent to any model. A fresh installation with no workspace opens this page after login.

### Table-aware classification and its preview (#527)

New tables are classified in the light of their table: a table of people (names, birth date, gender, home address,
coordinates -> Confidential; national ids, race, ethnicity -> Restricted; own income -> Financial), a directory of
professionals and a table of organizations (addresses and phones are business contacts -> Internal), a patient's
clinical record (codes, descriptions, results -> Health / Restricted). Each suggestion stores its reason
(`semantic_column_metadata.classification_reason` -- run `apply_schema.py` after deploying). Classifications already
stored are kept: an existing workspace does not change. To see what the new rules would suggest for one (read-only):

    docker compose exec app python tools/preview_classification.py --tenant-id tenant_demo
    docker compose exec app python tools/preview_classification.py --tenant-id tenant_demo --all

### Joining questions in Ask MagnifyData (#524)

Ask now answers questions that need several tables -- "encounters per patient", "claim cost by payer" -- when the tables are connected by a relationship MagnifyData knows. By default (#525) that is a **confirmed** relationship (declared foreign keys; value-matched links confirmed on the Relationships page) or a **suggested** one (found by matching values, not yet confirmed or rejected) -- an answer that used a suggested one says so above the table ("joined on a suggested relationship"). AI Configuration -> "Relationships Ask may join on" switches a workspace to confirmed relationships only; each change is recorded in the governance audit log. A rejected relationship is never used. The query written for the question may only join along those relationships, as `JOIN ... ON a.x = b.y`; every column must name its table; no `*`, subqueries or WITH; every column is checked against its own table's AI approval and your role; all tables must be in one database. Plain declines instead of an answer: no confirmed relationship between the tables; a many-to-many relationship (totals would count rows twice); tables in different databases. Joins go directly between the question's tables (not through a third table) in this version.

### Landing results are reported as they are (#519)

Landing (`flow_controller.py`, and the Run button on Asset Building) now says plainly when it did not land everything:

- Each table in the printed result carries `"ingestion"` (`successful` / `failed`, or empty when landing did not run) and `"ingestion_error"`.
- A source connection is `"status": "success"` only when every table landed; otherwise `"partial"` (some failed) or `"failed"` (all did).
- The command then ends with "The run did not fully succeed:" and the tables, and exits with code **2** (0 = everything worked, 1 = the run itself crashed). On Asset Building the connection is named under "Not fully succeeded" with how many tables failed to land.
- A landing that fails partway leaves the last good file exactly as it was (it writes to a temporary file and swaps it in at the end), so profiling and quality rules never read a half-written file.
- Tables with PostgreSQL `uuid`, `uuid[]`, range or `bytea` columns now land into Parquet (as text / bytes), and tables larger than one chunk (50,000 rows) land whatever each chunk holds; time-zone-aware timestamps are stored in UTC.

### Landing into Raw (#365, step 2)

With data layers set up (#364), ingestion lands each source table into Raw with only the columns you chose, lineage
columns on every row and personal data encrypted. Choose what lands (per table):

    docker compose exec app python raw_landing.py show --tenant-id tenant_demo --table-id <table_id>
    docker compose exec app python raw_landing.py exclude --tenant-id tenant_demo --table-id <table_id> --columns notes,comments --admin you@example.com --reason "free text"

A workspace without data layers lands exactly as before.

### Join measurement (#363, step 2)

The pipeline measures every join candidate right after profiling (stage `measure_joins`). By hand:

    docker compose exec app python join_measurement.py --tenant-id tenant_demo --connection-id <id> --admin you@example.com

Each join: the share of rows that find a match, the cardinality seen in the data, and who must look -- "Confirmed by
the database", "Proposed with evidence" or "A question" with the reason. Shown on a table's Relationships tab.

### Facts on a paid platform (#362)

On Snowflake, Databricks and Fabric profiling reads a sample (the table's Profile tab says so); the facts are computed
exactly. A table the platform estimates above 10,000,000 rows (`BYOD_COST_LARGE_ROWS`) is not read unless you confirm:

    docker compose exec app python facts_layer.py --tenant-id tenant_demo --connection-id <id> --job profile --confirm-large

(`--job analytical` and `--job metric` take it too.) Without it the result lists each refused table and why.

### Installing libraries (#361) -- apart from code

Each folder has `requirements.txt` (the base, installed once and cached) and `requirements-added.txt` (only libraries
added later, installed in their own small step). Every delivery says what it needs:
- **"Install: nothing"** -- backend: extract only (it is mounted); UI: extract, then `docker compose restart ui` in
  the UI folder.
- **"Install: <library>"** -- `docker compose build` then `docker compose up -d` in the folder(s) named; only the
  small step runs, the base stays cached.
The first deployment of #361 needs one `docker compose build` + `docker compose up -d` in BOTH folders (the Dockerfiles
changed and the UI gets PyMySQL); it reuses the cached ODBC and base steps.

### SSH jump host on screen (#360)

Connections -> click the connection -> "SSH jump host" (administrator): address, port, user name, and a password or a
private key (+ passphrase) -> "Set the jump host" -> "Show its key" -> compare the fingerprint with what the server's
owner gives you -> "Accept this key" -> "Test connection". "Remove the jump host" connects directly again. The secret
is stored encrypted and never shown; a changed key is refused until accepted again. Same as `connections.py ssh-set /
ssh-accept / ssh-remove` (#357).

### SaaS apps over OData -- Dynamics 365, SAP S/4HANA (#353)

Needs an ADMINISTRATOR account and a PostgreSQL TARGET to land into. From the backend folder (the secret is asked,
never typed on the command line):

    docker compose exec app python saas_odata.py create --tenant-id tenant_demo --name "CRM" --app dataverse --service-url https://<org>.crm.dynamics.com/api/data/v9.2 --landing-target conn_my_target --landing-schema crm --login-method service_principal --admin you@example.com
    docker compose exec app python saas_odata.py catalog --tenant-id tenant_demo --connection-id conn_crm --admin you@example.com
    docker compose exec app python saas_odata.py select --tenant-id tenant_demo --connection-id conn_crm --admin you@example.com --entity accounts:incremental --entity contacts
    docker compose exec app python saas_odata.py sync --tenant-id tenant_demo --connection-id conn_crm --admin you@example.com

Apps: `dataverse` (Dynamics 365 Sales / Customer Service / Power Apps), `dynamics_fo`, `business_central`
(an Entra app registration = service principal, given access to the environment), `sap_s4hana` (basic login, or an
OAuth client), `odata` (any other service). `catalog` lists the entity sets from the service's own metadata;
`select` chooses which to sync -- in full (replaced each time) or incremental (only changes since the last sync,
merged by key); `sync` lands them into `<landing schema>`, and the landed tables are in `<connection>_landed` for
discovery and the rest. `log` shows each run. Dataverse has hundreds of entity sets: select only what is needed.

### Lifecycle documents from the command line (#455)

Run from the backend folder (`E:\BYOD_project\BYOD`). Everything the Documents page does is also a command; files written with `--out exports` appear in `E:\BYOD_project\BYOD\exports` (the code folder is mounted). The `exports` folder is yours: it is never part of a project zip.

```
docker compose exec app python doc_generate.py --tenant-id tenant_demo --list-connections
docker compose exec app python doc_generate.py --tenant-id tenant_demo --connection-id conn_postgres_netflix all --by mustafa --out exports
docker compose exec app python doc_generate.py --tenant-id tenant_demo --connection-id conn_postgres_netflix SAR-12 --by mustafa --out exports --formats pdf,docx,odcs
docker compose exec app python doc_generate.py --tenant-id tenant_demo --connection-id conn_postgres_netflix SAR-01 --export-only --version 0.1 --out exports
```

Whole tenant (#456) -- every source connection that has tables, each into its own folder `exports\<connection id>\`:

```
docker compose exec app python doc_generate.py --tenant-id tenant_demo --all-connections all --by mustafa --out exports
```

The question list (#475) -- every open question of every document, once:

```
docker compose exec app python question_register.py --tenant-id tenant_demo --backfill
docker compose exec app python question_register.py --tenant-id tenant_demo
```

Answering (#484): on the site, each question has an answer box ("Save answer" / "Don't know"); or from the backend:

```
docker compose exec app python question_register.py --tenant-id tenant_demo --answer QR-0004 --text "Pakistan only" --by mustafa
docker compose exec app python question_register.py --tenant-id tenant_demo --answer QR-0005 --dont-know --by mustafa
```

After answering, documents made before the answers are listed on the question page ("Documents to generate again"); generate exactly those (#486):

```
docker compose exec app python question_register.py --tenant-id tenant_demo --affected
docker compose exec app python question_register.py --tenant-id tenant_demo --regenerate-affected --by mustafa
```

The RAID log (#487) -- risks, assumptions, issues and dependencies for the whole workspace, and SAR-08:

```
docker compose exec app python raid.py --tenant-id tenant_demo
docker compose exec app python raid.py --tenant-id tenant_demo --record I-001 --owner "Sales Ops" --due 2026-12-31 --by mustafa
docker compose exec app python raid.py --tenant-id tenant_demo --close I-001 --reason "Owners named" --by mustafa
docker compose exec app python doc_generate.py --tenant-id tenant_demo SAR-08 --by mustafa --out exports
```

AI readiness -- SAR-17 (#489), for the whole workspace, on the approved rubric (pilot):

```
docker compose exec app python doc_generate.py --tenant-id tenant_demo SAR-17 --by mustafa --out exports
```

The first gathers the questions of documents generated before the upgrade (once); after that every generation adds its questions by itself. On the site: Documents -> "Open the question list". SAR-17 is refused ("Blocked -- O4 readiness rubric required") until the readiness rubric is approved.

- `--list-connections` prints each source connection's id, name, type and table count; use the id in the next commands (the examples use `conn_postgres_netflix`; take yours from the list).
- `all` = SAR-01, SAR-11, SAR-12, SAR-13, SAR-14 (#457, #458); or name one or more. Each prints its version (`new` or `unchanged evidence`), readiness and "What to confirm"; a document the checks refuse is not stored and lists why.
- `--out <folder>` writes the stored version: `.md`, a standalone `.html`, `.pdf`, `.docx`, and for SAR-12 `SAR-12_v<version>_ODCS.zip`. `--formats` picks some of `md,html,pdf,docx,odcs`.
- `--export-only` writes a version already stored (the latest, or `--version`) without generating a new one.
- Exit code 0 = all done; 1 = a document failed its checks; 2 = something missing (no template, no stored version, a library not installed -- then `docker compose build`).

### Test checklist (#348-#426) -- one item at a time, whenever convenient

First, once: extract the project zip, then in `E:\BYOD_project\BYOD` `docker compose build` and `docker compose up -d`,
then `docker compose exec app python apply_schema.py`. Since #421 there is ONE container (`app`, the UI included). Several
items need the ADMINISTRATOR account: `docker compose exec app python ui/auth.py create-admin you@example.com` (#421:
no `PYTHONPATH` needed any more).

**Create the administrator account FIRST** -- every admin command depends on it, and nothing on the machine records
whether one exists. (Before #421 the plain form failed with "No module named 'database'", #416 [F10].)

**After every build: check the image was REALLY rebuilt** -- `docker images` shows it created minutes ago, or
`docker compose ps` shows the container CREATED just now (`docker history <image>` lists the layers). A failed build
leaves the old image, and `up -d` starts it again without a word (#416 [F3]: every build from #353 to #402 failed this
way on the user's machine). After #402's change of base image, build once with `docker compose build --no-cache`.

| # | What to do | What you should see |
|---|---|---|
| 1 | The two builds above | Both finish AND the images are new (see above); `docker compose exec -T app python -c "import pyodbc; print(pyodbc.drivers())"` prints `['ODBC Driver 18 for SQL Server']` (`odbcinst` is not in the image -- its absence proves nothing) |
| 2 | Connections page | Your connections as before; "+ New connection" shows the database engines, Files and SaaS apps cards |
| 3 | Files: New connection -> Files -> land into "My Target DB", schema `files_test` | A file connection page opens |
| 4 | Upload a CSV and an Excel file -> Explore | Proposed tables, each column with its reason; questions only where the data cannot tell |
| 5 | Confirm a table -> Check for new files | "landed -> <table> (N rows)"; the rows in `files_test` on your target |
| 6 | Upload the same file again -> Check | "duplicate" -- nothing landed twice |
| 7 | Upload a JSON file with a nested list (e.g. orders with items) -> Explore | A Structure box; the list proposed as a child table |
| 8 | Upload an .xls, .avro, .orc file, or a Delta table -> Explore -> Confirm -> Check | Landed like the CSV. A Delta table works as a FOLDER with `_delta_log` in the inbox; a ZIPPED one does not yet (#417.6) |
| 9 | Files from SFTP / S3 / Azure / GCS (if you have one): create with that location -> Test location. Command line (until `files.py test-location` exists, #417.10): `docker compose exec app python files.py check --tenant-id tenant_demo --connection-id <id> --admin <email>`, then the same with `explore` | Its files listed (SFTP: accept the server key on the page FIRST). From the command line: "left alone -- no confirmed layout" (fetched, held) and a proposed table. Until #417.5, SFTP's `check` prints "No new files" when the key is NOT accepted -- that means nothing was checked |
| 10 | SaaS (if you have an app): New connection -> SaaS apps -> Load the catalog -> select -> Sync now | Runs listed with rows; tables in the landing schema |
| 11 | A business rule or data-quality check on a MySQL source (if any) | It runs (before #355 it failed on MySQL) |
| 12 | `docker compose exec app python source.py test --tenant-id tenant_demo --connection-id conn_aw_sales` | "The connection works." -- as before |
| 13 | `docker compose exec app python source.py check-labels --tenant-id tenant_demo` | "RESULT: no differences" -- as before |

| 15 | SSH jump host (if a database sits behind one): `docker compose exec app python connections.py ssh-set --tenant-id tenant_demo --connection-id <id> --admin you@example.com --ssh-host <jump host> --ssh-user <user>` (password asked), then `connections.py test ...` shows the key fingerprint, then `connections.py ssh-accept ... --fingerprint SHA256:...` | "The connection works." through the jump host; a changed jump-host key is refused |
| 16 | SQLite: New connection -> SQLite -> the file's path on the server | Its tables discovered; it is never written to  Command line: the stand-ins package's `test_sqlite.ps1` registers `conn_test_sqlite`, tests it, reads the catalog and checks the file's SHA-256 before and after (#416: passed) |
| 17 | A Snowflake / Databricks / Fabric account (if any): profile one table | It finishes from a sample (no full scan); a business rule on a very large table is refused until run with `--confirm-large` |
| 18 | Iceberg (if you have a catalog): New connection -> SaaS apps -> Apache Iceberg -> the catalog's URI, warehouse and catalog name -> Load the catalog -> select -> Sync | Its tables listed with their types; synced in full into the landing schema |
| 19 | Salesforce (if you have an org): an object synced "only changes" -> delete a record in Salesforce -> Sync now | The record stays in the table with `_deleted` = true and `_deleted_at` set; restore it from the recycle bin -> Sync now -> unmarked |
| 20 | HubSpot (if you have a portal): Load the catalog | Your custom objects listed, marked "custom object" (or a note naming the missing scope); choose "contacts -> companies" under Links between records -> Sync now -> the table `contacts__companies` in the landing schema |
| 21 | SSH jump host on screen (if a database sits behind one): the connection's drawer -> SSH jump host -> set -> Show its key -> Accept this key -> Test connection | "The connection works." through the jump host; the password / key never shown on the page |
| 22 | Snowflake (if you have an account): profile a table, then Facts | The table's Profile tab says "From a sample of ... rows"; its facts give the real row count, not the sample's |
| 23 | Join measurement on your data: `join_measurement.py` (above) on conn_aw_sales | A line per join; the Relationships tab of e.g. salesorderheader shows "% matched" and a tier; real foreign keys "Confirmed by the database" |
| 24 | Data layers: `data_layers.py seed` then `list` (above); on Data Layers try to switch Raw off | Five layers in order (or a message that your workspace has its own); switching Raw off says "cannot be deactivated" |
| 25 | Landing into Raw (after item 24): `raw_landing.py show` for one table, then run ingestion for its connection | The landed table has `_source_connection_id`, `_loaded_at` ...; columns marked PII hold `rnd1:` / `det1:` values, never plaintext |
| 26 | Admin -> Your Data Layers (after item 24) | Your layers in order with their definitions; "Joins proposed with evidence" lists measured joins to confirm together; as an analyst there are no buttons |
| 27 | The consultant writes Clean (after items 24-25 and the vocabulary sign-off): `layer_generation.py next` | Clean's tables appear on Your Data Layers with their SQL, lineage and proof; approve and run them, run `next` again -> Transform |
| 28 | Hard rules + Quarantine (after item 27): on Your Data Layers give a Clean query a rule (e.g. `amount_ok: amount >= 0 -- Negative amounts`), approve, run; open Admin -> Quarantine | The rows breaking it are listed with the reason (values masked), the report lists their keys; accept or discard one, Reprocess |
| 29 | Scheduler (after items 27-28): set the time zone, create a `layers` schedule, `run-now` | Each approved query in order, a line per table; `list` shows the next run in your time zone's terms |
| 30 | Admin -> Schedules (after item 29): set the time zone, create a schedule, Run now; give a table a 1-hour freshness target and wait | The run's steps under Recent runs; after an hour an open alert "... is not fresh" (and an e-mail if BYOD_SMTP_* is set) |
| 31 | Incremental (after item 27): on Your Data Layers, Set mode -> incremental on a simple Clean query, approve, run twice with a new row landed in between | The second run says "incremental, 1 changed"; Full rebuild says "full rebuild" |
| 32 | Raw snapshots (after item 25): give a landed table a primary key and write mode overwrite, land it twice, delete one source row, land again | `<table>__snapshots` holds each load; the deleted row is still in Raw with `_deleted` = true |
| 33 | History (after item 27): on Your Data Layers, tick "keep history" on a keyed query, Set history, approve, run; change one source row, land, run again | The run says "history: 1 changed"; `<table>__history` holds the old row closed and the new one current; the History line shows the tracked columns |
| 34 | Deletion request (after item 25, a keyed Raw table with a Clean query built from it): `erasure.py preview` for one row's key, then `erase` with the request id and the same value; land again | The preview lists each table with 1; erase says the same counts; the row is gone from Raw, snapshots and Clean; the next landing does not bring it back (its log says erased_skipped) |
| 35 | Admin -> Deletion requests (as an admin; then once as an analyst): choose the table and column, type a value, Preview; then type it again, tick, Erase | The analyst cannot open the page; the preview lists each table with its rows and the not-traceable ones; the value is never shown back; after Erase the request shows "erased" |
| 36 | Entity matching (after item 27, two Clean tables holding the same people with a shared column): `entity_matching.py define`, `approve`, `run` twice | The run says how many rows became how many master ids; `merge.<entity>__crosswalk` lists every row; the second run gives the same master ids |
| 37 | Scored matching (after item 36): add scored rules to the entity (a name field, a phone field, a blocking column), approve, run; `reviews`; `decide` one pair same and one different; run again | Clear matches share a master id ("score: ..."); unsure pairs are listed with a score and per-field similarity, never the values; after deciding, `reviews` is empty and stays empty |
| 38 | Master record (after item 36): add survivorship rules, approve, `run`, `master`; approve merge.<entity> on Your Data Layers and run it; then a "layers" schedule, Run now | One row per master id with the winning values and source_rows; the schedule's steps show the match before merge.<entity> |
| 39 | Entity proposals (with the real model, after item 27 and a second source's Clean tables): `entity_matching.py propose`, then `show` each | Entities that make sense for your data, each "proposed" with the consultant's why; anything it got wrong listed as skipped with the reason; nothing approved until you approve it |
| 40 | Admin -> Entities (as an admin; once as an analyst): Ask the consultant, approve an entity, Run matching, open its Review queue, Show one pair, decide it | The analyst cannot open the page; values are masked until you press Show for one pair; after deciding, the pair leaves the queue |
| 41 | Files with personal data (a workspace with data layers): drop a CSV with names, e-mails, phones and ID numbers into a file connection's inbox, explore, confirm, check | In the landing table the e-mail, phone and ID columns hold tokens (rnd1: / det1:), the other columns plain; the journal says which columns were encrypted and why |
| 42 | Admin -> Personal data (after item 41 and discovery of the landed connection): set the ID column to "none" and the name column to "randomized", Apply to landed rows | The page then shows nothing left to change; the ID column holds plain values again (with its type), the names hold tokens; the journal records the change |
| 43 | Deletion request on a landed file table (after item 41, its landed connection discovered): Deletion requests -> the file table and its ID column -> Preview, Erase; then drop a file with that person again | The preview lists the landing table (and Raw when landed there) and names the archived file; after Erase the row is gone; the next file lands without the person and the journal says one row was skipped |
| 44 | Lineage (after item 27): on Your Data Layers click a column of a Clean table; then open the source table's Lineage tab in the catalog | The lineage page shows the source column, the Raw column and each layer step, and what is built from it; a column from a national ID or e-mail is marked personal; the source table lists the tables built from it |
| 45 | Impact before change (after item 44): in the SOURCE database change the type of a column a Clean table uses (e.g. e-mail to varchar(200)); run discovery for that connection | That Clean table and every table built from that column show "held" with the source column and the path; tables not using it stay approved; an alert in the app |
| 46 | Cost (after a few runs of item 27 and a schedule): open Cost; look at a Clean table on Your Data Layers | Cost shows the month's runs per layer and schedule, the slowest / largest tables and the model spend; Your Data Layers says "Full rebuild: about N s ..." for a table that has run |
| 47 | Model per purpose (with your real API key): Cost -> Models -> "Writing layer SQL": Test a model you have access to, then a made-up name; Set one with a reason; generate a layer | The real model is "accepted", the made-up one "NOT accepted" with the provider's words; after Set, the layer's version shows that model and Cost shows its spend under layer_generation / that model |
| 48 | Resumable LLM review (#393; any LLM-mode run that reaches "round2_glossary_metrics_facts"): while its log shows "Reviewing ...", restart the backend (`docker compose restart app`), then press Start again | The run continues at round 2 without generating a new workbook; the review's summary in the log shows "skipped_already_decided" above 0 for the sheets it had reached, and the rows it decided before the restart are not judged again |
| 49 | Answers know what a fact is about (#394): on the Vocabulary page, find a term whose synonyms include a common one-word synonym (a bare "date", "type" or "price") | The item shows a grey note "broad synonym(s) ... answers treat them only as possible meanings" and can still be confirmed; asking a question that uses that word for a DIFFERENT subject is declined (or answered from the right fact) instead of being answered with this term's number |
| 50 | Rules in fields (#395; a NEW LLM-mode run, or Consultant > Understand again on one connection): open the vocabulary sign-off afterwards | Code columns have their meanings in the definition ("Codes: 1 = ...; 2 = ..."); a history table with an end date has a "Current ..." condition; a measure the consultant said uses only the latest row shows a latest-row rule; the consultant asked at most ONE question about whether the data is live or a copy across all connections |
| 51 | Plain error messages (#398; after `apply_schema.py`): on Ask MagnifyData, ask something the data cannot answer with one table (e.g. a question combining two different subjects), and on Profiling run a connection whose source is stopped | Ask: a plain sentence ("...needs data from more than one table..." or "...could not be run...") ending "(reference xxxxxxxx)" -- no SQL, no driver text, no table / column names, no "Layer 4 / 5"; Profiling: "Profiling did not complete. ... (reference xxxxxxxx)"; `docker compose logs app` contains that reference with the technical detail |
| 52 | Facts follow your rules (#400; after deploying, run the analytical facts step again: `docker compose exec app python facts_layer.py --tenant-id tenant_demo --job analytical`, then the fact review and re-embed, or a pipeline run from `analytical_facts`) | The output's total shows `dimensions_failed: 0` (or `WARNING:` lines naming the tables, never a silent success); on Facts, a table with a signed-off "current" or "latest" rule has facts ending "-- current rows only (...)" / "-- latest row per ..." beside ones saying "-- all N rows, including past rows"; coded columns read "1 (meaning)"; asking for an average by a coded column answers with the meanings |
| 53 | **PASSED 2026-10-13 (#421).** Images build on a pinned Debian (#402): in the folder you build from (`E:\BYOD_project\BYOD` since #421) run `docker compose build --no-cache`, then `docker compose up -d` | Both builds pass the `msodbcsql18` step (no "not signed" / "Missing key" error); the app and UI start; `docker compose exec app cat /etc/os-release` shows Debian 12 (bookworm) |
| 54 | The consultant's answer form is enforced (#403): on Run Implementation, run the consultant step for one connection (or `docker compose exec app python consultant.py understand --tenant-id tenant_demo --connection-id <id> --force --yes`) | It finishes "ok"; the run log has no "does not take a response schema" warning for an OpenAI key (that warning, with another provider, means it fell back to the old way and still works); the business understanding page shows entities, measures and coded dimensions with their meanings as before |
| 55 | The right table for a question (#404; facts_first only -- on a facts_only workspace nothing changes): on Ask MagnifyData ask a question that no ready-made fact answers and whose subject is a different table from one that merely shares a word with it (e.g. "What is the earliest start date of work orders?") | The answer's "answered from" table is the question's subject (work orders), not a table that only shares a word (sales orders); questions answered from facts behave as before |
| 56 | A rule is a definition, not a filter (#405; facts_first only): on Ask MagnifyData ask a total that does not name any signed-off rule's term (e.g. "What is the total sub total across all purchase orders?" when a rule defines "Completed Purchase Order"), then ask with the term ("... of completed purchase orders?") | The first answer covers ALL rows (no condition added); the second applies the rule's condition |
| 57 | A sentence for a computed answer (#406; facts_first, llm_mode METADATA_AND_SAMPLES): on Ask MagnifyData ask a count or total that no ready-made fact answers (e.g. "How many job candidates were hired?") | A sentence ("2 job candidates were hired.") with a "checked against the result" badge, then "Found 1 row." and the table; with llm_mode METADATA_ONLY, or for more than 20 rows, no sentence -- the table alone, as before |
| 58 | No unasked filter from a column's business term (#407; facts_first only): on Ask MagnifyData ask a total over a column that also carries a narrower business term (e.g. "How much have we spent on purchasing?" when "Completed Purchase Order Subtotal" is mapped to the subtotal column) | The answer covers ALL rows (no status condition); asking with the narrower term ("... on completed purchase orders?") applies it. A date answer gets a sentence ("The latest order date is June 29, 2025.") |
| 59 | Oracle (after #417.1): `source.py test` on conn_test_oracle with the Oracle stand-in alone (a FRESH Oracle after the package's seed fix: `docker compose rm -s -f -v oracle`, then start it) | The login works; the headline in words (#417.8); `source.py catalog` lists customers, orders, big_orders |
| 60 | SFTP refusal (after #417.5): `files.py check` on conn_test_sftp BEFORE the key is accepted | "Not checked: the server's key has not been accepted ..."; exit code not 0 |
| 61 | Zipped Delta (after #417.6): `returns_delta.zip` (both layouts: `_delta_log` at the root, and one folder down) into the inbox -> explore | Proposed as a Delta table |
| 62 | TiDB (after #417.7): `source.py test` on conn_test_tidb | Works; scopes listed; encryption yes / no |
| 63 | Composite key (after #417.13): `join_measurement.py` on conn_aw_sales | salesorderdetail -> specialofferproduct measured on BOTH columns, N:1, confirmed by the database |
| 64 | **PASSED 2026-10-13 (#421, both containers of #419).** The rebuilt image has every driver (#419, rule 59) -- after EVERY deploy that builds: `docker compose exec app python tools/check_drivers.py` (one container since #421) | Every row "ok" (33 rows), incl. Oracle `oracledb 26.0.x` and SQL Server / Fabric (the ODBC Driver 18 is in the image); the last line "All 33 ... can load here". A MISSING row means the old image is still running or a library is missing -- send the output |
| 65 | One container (#421), after the switch-over: http://localhost:5000 opens; `docker ps` shows `byod_app` and no `byod_ui`; `docker compose exec app grep host.docker.internal /etc/hosts` | The pages load as before (sign-in as before); one line `... host.docker.internal` in /etc/hosts with nothing added by hand |
| 66 | Plain test report (#421): `docker compose exec app python source.py test --tenant-id tenant_demo --connection-id conn_test_sql_server` (SQL Server stand-in running) | "The connection works (login only: deeper checks are not available for SQL Server yet)." and "not checked" -- no `None`; the stand-ins script says PASS for SQL Server and Oracle |
| 67 | Plain errors (#421): stop the metadata PostgreSQL for a moment (or stop Oracle and run `source.py catalog --connection-id conn_test_oracle` while it starts) | One sentence: "Cannot reach the metadata database at host.docker.internal:5432/byod_manager: nothing answered ..." / "The server answered, but its database service is not ready ..." -- no traceback |
| 68 | **PASSED 2026-10-15 (#426 records it).** SFTP honesty (#424): with the SFTP stand-in's key NOT accepted, `docker compose exec app python files.py check --tenant-id tenant_demo --connection-id conn_test_sftp --admin you@example.com` | "The location was NOT checked: This SFTP server's key has not been accepted yet ..." -- never "No new files" |
| 69 | **PASSED 2026-10-15 (#426 records it).** Key from the command line (#424): `docker compose exec app python files.py test-location --tenant-id tenant_demo --connection-id conn_test_sftp --admin you@example.com`, then the `accept-key` line it prints, then `check` again | test-location shows the fingerprint and the command; after accept-key, check pulls `sales_2026_04.csv` |
| 70 | **PASSED 2026-10-15 (#426 records it).** Scopes (#424): the stand-ins script -- TimescaleDB and Citus | "usable scopes" lists `public, sales` only (no `_timescaledb_*`, `citus*`, `columnar*`) |
| 71 | **PASSED 2026-10-15 (#426 records it).** MySQL family (#424): the stand-ins script -- TiDB | PASS (no PARTIAL); "encrypted: yes" or "no" -- not "could not be checked" |
| 72 | Delta as a zip (#424): put `returns_delta.zip` (the test package's sample) in the managed folder's inbox, then `files.py explore` | `returns_delta (draft) ... Delta table`; the zip moved to `archive/` |
| 73 | Create from the command line (#424): `docker compose exec app python connections.py create --tenant-id tenant_demo --admin you@example.com --engine sqlite --name "Lite test" --file /app/<a .sqlite file> --schema main --tls none` | "Created conn_..." and "Test: The connection works." |
| 74 | The new look (#433): sign in, then open a few pages from each menu group (Connections, Data Catalog, Business Glossary, Ask MagnifyData, Governance, Workspace); open and close the groups; Ctrl K; the account menu (Auth settings, Log out); switch workspace; make the window narrow | Light theme with teal accents; six groups that open and close, the current page's group open and the page marked; every page you used before still in the menu with the same name; Ctrl K puts the cursor in the search; nothing looks broken (send a screenshot of any page that does) |
| 75 | Home (#434): open Home (the MagnifyData mark or the menu's Home) | Four counts (connections active of all, tables, tables with a confirmed description, tables profiled); "Needs attention" lists only areas with something to do, each row's "next step" opens its page; metadata gaps with bars; your last runs. No "byod_manager" or "profiling.py" anywhere; if a line says "Could not be checked just now", send it |
| 76 | Data Catalog (#435): open Discover -> Data Catalog; type in the search; try the connection filter and the three chips; click a row; on the table page try the tabs and the panel's links | Each table with its connection's NAME, schema, description (Confirmed / Suggested / No description), quality, sensitivity, columns, last profiled; the count says "N of M tables"; a row opens the table; the table page shows connection, schema and columns at the top, all nine tabs, and a panel with status, links and a next step |
| 77 | Status words and banners (#436): open Runs, Schedules, Data Quality, Unanswered Questions, Business Vocabulary; save something on any page (e.g. a glossary term) | Statuses read Finished / Failed / Held / Waiting for you / Suggested ... with a small dot (no raw words like "successful" or "awaiting_human"); a save shows a green banner, a refusal a red one |
| 78 | Plain words on every page (#437): open each menu group's pages, including Ask, Workspace, Connections (logged out of admin), Business Understanding, Data Layers, Metrics, Runs, Schema Changes, Profiling & DQ Reference | Every page opens; no script or file names (".py", ".ps1"), no database table names, no "tenant" (it says "workspace"), no "Layer 3/4/5" or "llm_mode"; where a page sends you to the command line it says "see the command-line guide" (this file, section "Command-line guide (#437)") |
| 79 | Column roles from evidence (#438): after the deploy block, run `docker compose exec app python evidence_roles.py apply --tenant-id tenant_demo`, then `docker compose exec app python evidence_roles.py show --tenant-id tenant_demo --table-id` followed by any table id from the Data Catalog | The first prints tables, columns, how many suggestions changed (0 is right where every column is already reviewed) and what decided them (declared / measured / name / type); the second lists each column with its kind (key, reference, code, rate ...), role and aggregation and the evidence behind it, labelled [declared] / [measured] / [name]. Ids are never summed; prices and rates are averaged |
| 80 | Duplicates, change and one snapshot (#439): run `docker compose exec app python profiling.py --tenant-id tenant_demo` twice; then open any profiled table in the Data Catalog | Each connection prints "Row checks: N table(s); ... read in one snapshot."; the second run says how many changed (0 if nothing changed in between). The table page's panel shows a "Rows" line (duplicates, identical except their key, changed or unchanged since the last profile) |
| 81 | Relationships from matching values (#440): run `docker compose exec app python find_value_links.py find --tenant-id tenant_demo`, then `docker compose exec app python find_value_links.py list --tenant-id tenant_demo`; open a listed table in the Data Catalog, Relationships tab | The first prints, per connection, how many column pairs were compared and how many proposals wait (views left out are named); the list shows each proposal with its evidence. On the tab, "Proposed from matching values" shows them; Confirm moves one into the relationships table above (used from then on), Reject removes it for good |
| 82 | What the database says (#441): open a table whose source has comments (for AdventureWorks, `employee`) in the Data Catalog, Columns tab | Under a description: "From the database: ..." with the database's comment (for example the marital-status codes), and "Check: ..." where the comment and the data disagree; hovering says it is not used to answer questions. Columns without a comment show nothing extra |
| 83 | Facts from evidence (#443): run `docker compose exec app python facts_layer.py --tenant-id tenant_demo --job analytical`, then in Ask (facts only) ask "Break down employees by marital status" and "What is the average tax rate by tax type?" | The first prints the facts created / updated / retired. The answers show codes with their meanings (for AdventureWorks "M (Married)", "S (Single)") and a rate with average / min / max -- never a "total" of a rate or a price |
| 84 | First document from evidence (#447): run `docker compose exec app python doc_generate.py --tenant-id tenant_demo --connection-id <a profiled connection id> SAR-01 --by <your name>`, then run it again | The first prints `SAR-01 version 0.1 (new) -- ...draft` and, when the evidence raises them, "What to confirm" lines (Q-001 owners, Q-002 joins found by matching values, Q-003 suggested personal data). The second prints `version 0.1 (unchanged evidence)`. After profiling the connection again, it prints `version 0.2 (new)`. A refused run lists the checks that failed and stores nothing |
| 85 | The Documents page (#448): menu Understand > Documents; on a profiled connection press "Generate SAR-01", then Read; open one statement's Evidence; press "Download as Markdown" | The list shows SAR-01 with its version, readiness and who generated it. Read shows the document with a coloured label on every statement (Observed, Measured, Not assessed ...), Evidence opens the source and time behind a number, "What to confirm" is a table of questions, and the footer says "Draft, not approved". The download is a .md file with the same content. Pressing Generate again on unchanged evidence says it is still the latest version |
| 86 | SAR-11 (#449): on the Documents page press "Generate SAR-11" for a profiled connection, then Read | SAR-11 shows the subject areas proposed from how tables join (Derived), the dictionary (every column: type, key, what it holds, comment, personal data), the joins with how each is known and its match rate, the codes the database comments state, and the proposed landing names and types (Recommendation). "What to confirm" asks only what the evidence raises (subject areas, landing names, joins found by matching values) |
| 87 | PDF and Word (#452, after `docker compose build`): open a generated SAR-01 or SAR-11 on the Documents page, press "Download as PDF", then "Download as Word"; open both | Each is a real document: a cover with the document id, title, the details table and "Draft, not approved: ..." and what the labels mean; a contents page; the numbered sections with a coloured label after every statement and references like [E-1]; tables whose header repeats on the next page; an "Evidence appendix" with the source and time of every number; every page shows the id, version, "Page X of Y" and the evidence hash. In Word the text can be edited; right-click the contents and "Update field" to add page numbers. The files are named `SAR-01_v0.1.pdf` / `.docx`. Before the build, "Download as Word" returns to Documents saying the app needs updating |
| 88 | SAR-12 data contracts (#453, after `docker compose build`): on the Documents page press "Generate SAR-12" for a profiled connection, Read it, then press "Download contract files (ODCS)" and open the zip | SAR-12 shows one contract per table: the source-level terms once (server type, database, schema), the contract index (owners only where recorded), every column with type, required, key and references, the allowed values the database's comments state with "seen in the data", and section 12 listing every file with "passed". Sections 8-10 say "Not assessed in this edition". "What to confirm" asks for owners, commitments, change policy and sign-offs. The zip holds one `.odcs.yaml` per table, one `.source.odcs.yaml`, and `VALIDATION.txt` saying each file passed the ODCS v3.2.0 check; no file contains a user name or password |
| 89 | Documents from the backend (#455): run the four commands in "Lifecycle documents from the command line" with your connection id | The first lists your source connections. The second prints SAR-01, SAR-11, SAR-12, SAR-13 and SAR-14 (and, since #493-#512, DOC-022, DOC-023, DOC-027, DOC-032, DOC-035, DOC-036, DOC-038, DOC-043, DOC-053, DOC-077, DOC-078 and DOC-085) with their versions and writes 21 files to `E:\BYOD_project\BYOD\exports` (4 per document + the SAR-12 ODCS zip); the HTML opens in a browser on its own. The third writes only SAR-12's PDF, Word and zip. The fourth writes SAR-01 version 0.1 again without storing a new version; a version that does not exist says "no stored version ... generate it first" |
| 90 | Whole tenant (#456): run `docker compose exec app python doc_generate.py --tenant-id tenant_demo --all-connections all --by <your name> --out exports` | One block per source connection ("== <id> (<name>, N tables)") with SAR-01, SAR-11, SAR-12, SAR-13 and SAR-14; a connection without tables says "skipped -- no tables discovered yet"; target connections are not listed; the last line says "Done: X of Y connections". `E:\BYOD_project\BYOD\exports` has one folder per documented connection with its files |
| 91 | SAR-13 security and privacy (#457): `docker compose exec app python doc_generate.py --tenant-id tenant_demo --connection-id <id> SAR-13 --by <your name> --out exports`, open `exports\SAR-13_v0.1.pdf` | The executive answer states how many columns are confirmed or suggested as personal data and the connection's encryption setting in words. Section 2 lists every table with its sensitivity class and the personal-data columns (confirmed / suggested); section 3 shows the connection: engine, encryption, login method, "stored encrypted", SSH. Sections 4, 5, 7-11 and 13 say "Not assessed in this edition". "What to confirm" asks for the security policy and risk owner, jurisdictions, classes for unclassified tables, the suggested personal data, read-only access, encryption at rest and the DPIA (and certificate checking when encryption is not "verify"). No host, user name or password anywhere |
| 92 | SAR-14 data governance (#458): `docker compose exec app python doc_generate.py --tenant-id tenant_demo --connection-id <id> SAR-14 --by <your name> --out exports`, open `exports\SAR-14_v0.1.pdf` | The executive answer gives the tables without an owner and without a steward, and how many quality rules exist, ran and failed. Section 3 lists every table with domain, owner, steward; 4 the catalog completeness (descriptions, owners, stewards, domains, classes, column comments); 7 every quality rule in use with status, owner, latest result and open issue (rejected rules left out); 10 the latest recorded schema changes; 12 the KPIs with current values and "to be set (Q-007)" as target. Sections 2, 5, 6, 9, 11 say "Not assessed in this edition". "What to confirm" asks for decision rights and RACI, owners, stewards, the metadata standard, which suggested rules to agree, thresholds and fix times, KPI targets, onboarding and schema-change approval |
| 93 | The question list (#475): after `apply_schema.py`, run `docker compose exec app python question_register.py --tenant-id tenant_demo --backfill`, then open Documents -> "Open the question list" | Each question appears once with an id QR-0001...; "Who owns the tables that have no recorded owner?" lists SAR-01, SAR-12 and SAR-14 (whichever were generated) as where it came from, with versions and sections; security policy, jurisdictions, DPIA and governance questions show "The whole workspace"; every row says "Best guess: No best guess is justified by the evidence. Priority: not set." The Documents page shows a SAR-17 box "Blocked -- O4 readiness rubric required." with no button; `doc_generate.py ... SAR-17` prints the same and generates nothing |
| 94 | Answering (#484): on Documents -> "Open the question list", write an answer under one question and press "Save answer"; under another press "Don't know"; then answer the first one again differently | The first shows "Answer: <your words> -- <your e-mail>, <time>" and status "Answered"; the second shows "Don't know -- still open" and stays in the list; after the second answer the first shows the new answer and "Earlier answers (1)" with the old one. An empty answer says "Not done: Write the answer, or choose \"don't know\"." The same works with `question_register.py --answer ... --by <name>` |
| 95 | Answers in documents (#486): answer "In which countries may this data be stored ...?" (a workspace-wide question) on the question list | The page shows "Documents to generate again" with SAR-13 of every connection that asked it. Press "Generate these documents again": each SAR-13 gets a new version; reading it, section 1 and section 12 say "The customer answered: <your answer>" (Customer-confirmed) instead of "not in the evidence", and the What to confirm table has an Answer column. A "Don't know" answer only shows in that column -- the "to be decided" sentences stay |
| 96 | The RAID log (#487): on Documents press "Generate SAR-08" in the "RAID log -- the whole workspace" box, then "Open the RAID log" | The RAID page lists entries such as "I-001 Issue: Tables without a recorded owner" and "R-001 Risk: Unconfirmed personal data", each with "Owner: not recorded ... Due: not recorded" and the QR questions it comes from. Record an owner and a date: they show, with the history. Close one without a reason: "Not done: Say why ...". The question list shows "RAID: I-001" under its question, and the consultant's questions (if any) with a link to the Consultant page. SAR-08 reads: open entries by type, the four registers, every question with its answer, and "No heatmap is drawn" |
| 97 | SAR-17 pilot (#489, #482): profile the Netflix connection, generate SAR-01..SAR-14 for it, then on Documents press "Generate SAR-17" in the "AI-readiness design -- the whole workspace" box and read it; answer the four target questions on the question list; generate SAR-17 again | SAR-17 shows nine dimensions: five "Not assessed -- no evidence source in this edition", four with a level (or "Not assessed: the evidence cannot establish Level 1") -- never one overall score. Section 2 shows current, target ("not set" until answered) and gap; section 3 all 47 conditions with numbers like "31 of 40 (77.5%); needs at least 4/5"; section 4 what to fix next. Note for the pilot: do the levels feel FAIR for this data? Which thresholds look too strict or too loose? (Changes go into a new rubric version, not the code.) |
| 98 | Data dictionary (#493): on Documents press "Generate DOC-022" for the Netflix connection (or run `docker compose exec app python doc_generate.py --tenant-id tenant_demo --connection-id conn_postgres_netflix DOC-022 --by mustafa --out exports`) and read it | Section 2 lists every table with its comment (or "no database comment"), rows, primary key, sensitivity, owner; section 3 every column with type, Required yes/no, "primary key" / "references <table>.<column>", Meaning, Holds, Personal data and Quality rules with their approval state ("none held" when none). No sentence written by MagnifyData's description drafts appears. Section 9 asks Q-001 (meanings) when columns lack comments; the question list shows the personal-data question once, with SAR-13 and DOC-022 as its origins. Note: is the meaning column useful as it is, and which tables would you document first? |
| 99 | Data asset inventory (#494): on Documents press "Generate DOC-023" for the Netflix connection (or `docker compose exec app python doc_generate.py --tenant-id tenant_demo --connection-id conn_postgres_netflix DOC-023 --by mustafa --out exports`) and read it | Section 2 lists every table and view with "<connection name> (PostgreSQL)", schema, domain, owner, steward and "to be set (Q-004)" for criticality; section 3 sensitivity and "n (c confirmed, s suggested)" personal-data columns; section 4 rows, last measured, last landed and the freshness check ("no freshness rule" when none). Section 4 says the age of the data itself is not measured. Q-004 (criticality) is always asked. On the question list, the owner question shows DOC-023 among its origins with SAR-01, SAR-12, SAR-14 |
| 100 | Metadata coverage report (#495): on Documents press "Generate DOC-027" for the Netflix connection (or `docker compose exec app python doc_generate.py --tenant-id tenant_demo --connection-id conn_postgres_netflix DOC-027 --by mustafa --out exports`) and read it | Section 2 shows one row per element with "x of y (z%)", where it comes from, whether it counts toward complete and "to be set (Q-002)"; "Business term linked" says "not assessed in this edition". Section 3 lists every table with what it lacks, most missing first, and "Columns commented x of y". On the question list, "Which metadata must every table and column carry ..." and the targets question each show SAR-14 and DOC-027 as origins. Note: is the definition of "complete" in section 1 the right standard for you? |
| 101 | Classification as enforced (#496): on Catalog open one table, set a column's classification (for example Confidential), mark it reviewed; then generate DOC-022 and SAR-13 for that connection | DOC-022 section 3 shows that column as "Confidential (confirmed)", other columns "... (suggested)" or "not set (enforced as Internal)"; the table shows "Confidential (highest of its columns)" or higher. SAR-13 section 2 counts confirmed / suggested classes and, where suggested ones exist, asks "Are the classifications MagnifyData suggested for the columns right?" -- once on the question list, with SAR-13 and DOC-022 as origins. No document says "sensitivity class". Note: the Catalog page badge still shows the old field (known, #496) |
| 102 | Readiness on the approved rubric v1.1 (#497): on Documents generate SAR-17 (or `docker compose exec app python doc_generate.py --tenant-id tenant_demo SAR-17 --by mustafa --out exports`) | The assessment states rubric version 1.1. The security-and-privacy conditions about classified tables (P1.3, P2.2, P3.2, P2.4) count the same tables as SAR-13's "x of y tables have a classification" for the same evidence. `docker compose exec app python -c "import readiness; print(readiness.load_rubric()['approval'])"` prints Mustafa, 2026-10-19, fingerprint f2c33c59... (since #509: version 1.2, decision #509, fingerprint cb90a962...) |
| 103 | Catalog classification badge (#498): open Data Catalog; then turn on the editable Catalog (if you use it) and look again | The column is headed "Classification"; each badge is the table's enforced class (Public / Internal / Confidential / Restricted) or "Unclassified"; hovering says "The highest of its columns ...". For a table you set in #101, the badge matches what DOC-022 and SAR-13 show for that table |
| 104 | Data classification register (#499): on Documents press "Generate DOC-053" for the Netflix connection (or `docker compose exec app python doc_generate.py --tenant-id tenant_demo --connection-id conn_postgres_netflix DOC-053 --by mustafa --out exports`) and read it | Section 2 lists the levels in use, highest first, with "Enforced as", tables and columns (confirmed / suggested), then any unknown value ("Public -- not a level masking knows") and "not set" (Internal). Sections 3 and 4 list every table (derived class, columns by class) and every column (class, enforced as, kind of sensitive data, personal data). If a personal-data column is Public, the summary says so and Q-004 asks. Q-001 (the classification policy) is always asked. Note: does any column carry a class value other than the four? |
| 105 | Unknown classification fails closed (#500): (a) on a table page, set a column's classification to a made-up value by editing the form (or paste "Secret" into the review spreadsheet's classification cell and upload); (b) run the landing and masking tests that need a real source: `docker compose exec app python -m pytest -q tests/test_365_raw_landing.py tests/test_374_raw_snapshots.py tests/test_376_erasure.py tests/test_500_unknown_class_fails_closed.py` | (a) The form answers "Not done: '...' is not a classification -- choose Public, Internal, Confidential or Restricted." and keeps the old value; the upload applies the rest of the row and lists "classification 'Secret' not applied" under "Needs your attention". (b) All pass. If a column already holds an unknown value, a role without a Restricted grant sees it masked |
| 106 | Personal data inventory (#501): on Documents press "Generate DOC-043" for the Netflix connection (or `docker compose exec app python doc_generate.py --tenant-id tenant_demo --connection-id conn_postgres_netflix DOC-043 --by mustafa --out exports`) and read it | Section 2 lists each kind of personal data once (whatever its spelling) with tables, columns, confirmed / suggested, rows and levels. Section 3 lists every personal-data column with "confirmed by <you> on <date>" for the ones you reviewed, its level, "every role" for Public / Internal columns or the named roles with a grant, and its landing encryption. No customer value appears anywhere in the document. Note: is "Visible unmasked to" what you expected for your roles? |
| 107 | Data quality rules catalogue (#502): on Documents press "Generate DOC-035" for the Netflix connection (or `docker compose exec app python doc_generate.py --tenant-id tenant_demo --connection-id conn_postgres_netflix DOC-035 --by mustafa --out exports`) and read it | Section 2 counts the rules by state (approved by a person, approved automatically, reviewed, suggested) with how many ran and failed. Section 3 lists every rule with what it checks ("... must not be null", "... between 0 and 10000"), origin, status, owner, steward and latest run ("passed on <date>" / "n of m failed on <date>" / "not run"); a rule on a personal-data column shows "(parameters not shown: personal-data column)". The rules match SAR-14's list exactly. Note: are the auto-approved rules ones you accept? |
| 108 | Data profiling and quality assessment (#503): on Documents press "Generate DOC-036" for the Netflix connection (or `docker compose exec app python doc_generate.py --tenant-id tenant_demo --connection-id conn_postgres_netflix DOC-036 --by mustafa --out exports`) and read it | Section 2 lists every table with rows, duplicate rows ("not checked" where profiling did not check), columns profiled and fully filled and the least-filled column; section 3 every profiled column with share filled, empty values and distinct values; section 4 the six dimensions with their rules (zero where nothing checks); section 5 the unresolved issues. No minimum, maximum, average or any value from the data appears. Note: which least-filled columns surprise you? |
| 109 | Reference data register (#505): on Documents press "Generate DOC-078" for the Netflix connection (or `docker compose exec app python doc_generate.py --tenant-id tenant_demo --connection-id conn_postgres_netflix DOC-078 --by mustafa --out exports`) and read it | Section 2 lists every code-list column with how it was found (database comment / quality rule (state) / measured as codes) and the counts listed, seen, seen but not listed, listed but not seen. Section 3 lists each value with its meaning ("no meaning recorded" where none) and yes / no for comment, rule and data. A personal-data column shows "not shown: personal-data column" and none of its values. Note: which code lists do you recognise as shared with other systems? |
| 110 | Readable documents (#506): open any generated document on Documents, then download it as PDF and as Word | Each starts with "How to read this document". Sentences end with [E-1]-style references and a label -- no "Evidence:" lines, no database names, no "2026-10-20T..." times, no "1 tables". The appendix "Where each statement comes from" lists each figure with its source in plain words and a date like "20 October 2026, 01:14"; the technical reference is its last column. In DOC-035 rules read as sentences ("status must be one of: ..."). Note: hand one document to a non-technical colleague -- what did they not understand? |
| 111 | "Not available in this version" (#507): open DOC-022 (and SAR-01) on Documents and as PDF | Sections that are not built read "<what it is for> Not available in this version."; a locked preview's badge says "Not available in this version"; the word "Enterprise" appears nowhere in the document. SAR-17 alone still says "in this edition" in three sentences taken from the approved rubric (known, #507) |
| 112 | AI exposure report (#510): on Documents press "Generate DOC-085" for the Netflix connection (or `docker compose exec app python doc_generate.py --tenant-id tenant_demo --connection-id conn_postgres_netflix DOC-085 --by mustafa --out exports`) and read it | The summary states your workspace AI setting in words ("No cloud AI model may be called ..." / "... descriptions and structure only ..." / "... may also see sample values"). Section 3 lists every table with its AI switch and approvals per use; section 4 every approved column with "approved by <you> on <date>" per use, "(not used by any feature yet)" for analytics and searching documents, "(no effect: ...)" where the table's switch is off, its personal data and classification. Note: should any approved column not be approved? |
| 113 | Business glossary (#511): on Documents, under "The whole workspace", press "Generate" for DOC-021 Business glossary (or `docker compose exec app python doc_generate.py --tenant-id tenant_demo DOC-021 --by mustafa --out exports`) and read it | It is generated once for the workspace (not per connection). Section 2 lists every active term with its definition ("no definition yet" where none), source ("written by a person" / "suggested by an AI model" / "from a reference glossary"), status ("reviewed by <you> on <date>" / "draft, not reviewed") and its confirmed linked data. Section 3 lists every link that is confirmed or waiting for review with its connection, table, column, who linked it and who reviewed it; rejected links are absent. Note: which draft terms would you agree first? |
| 114 | Data lineage inside the database (#512): on Documents press "Generate DOC-032" for the Netflix connection (or `docker compose exec app python doc_generate.py --tenant-id tenant_demo --connection-id conn_postgres_netflix DOC-032 --by mustafa --out exports`) and read it | Section 1 says when view definitions were read ("read on <date>", or "not read yet" -- then run the evidence reader on that connection first). Section 2 lists every catalogued view with the tables it reads ("cut short ..." or "no catalogued table" where that applies); section 3 lists every table with the views that read it. Note: is a view you know missing, and does any view read a table you did not expect? |
| 115 | Master data candidates (#513): on Documents press "Generate DOC-077" for the Netflix connection (or `docker compose exec app python doc_generate.py --tenant-id tenant_demo --connection-id conn_postgres_netflix DOC-077 --by mustafa --out exports`) and read it | Section 1 states the rule (referred to by at least one other table, with a primary key). Section 2 lists the candidates, most referenced first, each with "n tables: ...", recorded role, rows, whether it refers to other tables, whether it holds codes and "candidate, to be confirmed"; section 3 any table referred to without a primary key. Note: which candidates are really master data, and which are transactions? |
| 116 | Systems inventory and interface register (#514): on Documents, under "The whole workspace", generate DOC-028 and DOC-074 (or `docker compose exec app python doc_generate.py --tenant-id tenant_demo DOC-028 DOC-074 --by mustafa --out exports`) | DOC-028 lists every connection with its kind (PostgreSQL, MySQL ...), "data source" / "landing target", tables catalogued, landing schedule ("daily 02:00", "(paused)", "none") and "in use" / "switched off". DOC-074 lists each source in use with where it lands (the target's name, or "MagnifyData's own storage (local landing)"), "how often" with your time zone, state, last run ("succeeded on <date>"), any table landing elsewhere, and the layer build. Note: are owners known for each system and flow? |
| 117 | Data quality issue log (#515): on Documents press "Generate DOC-038" for the Netflix connection (or `docker compose exec app python doc_generate.py --tenant-id tenant_demo --connection-id conn_postgres_netflix DOC-038 --by mustafa --out exports`) and read it | The summary counts open issues, failing rules with no issue and findings. Section 2 lists them as L-1, L-2 ... with where (table or table.column), what ("<rule as a sentence>: n of m rows failed", "n of m rows are duplicates", "the column holds no value ...", "... not among the codes its comment lists"), severity ("not set" for findings), status, opened and owner. Note: which findings should become issues? |
| 118 | Data architecture, current state (#516): on Documents, under "The whole workspace", generate DOC-029 (or `docker compose exec app python doc_generate.py --tenant-id tenant_demo DOC-029 --by mustafa --out exports`) | Section 2 lists the stages in order: "Data sources" (your systems), "Landing" (where they land), then "Layer 1: <name>" ... with what each is for ("not described" where empty), where it is stored, format and how long data is kept. Section 3 lists every layer output with its state ("approved", "held: <reason>", "waiting for approval" ...), last run and rows. Note: does the picture match how you think of your architecture? |
| 119 | Landing results (#519): Asset Building -> Run, Sources, with Ingestion ticked (or `docker compose exec app python flow_controller.py --tenant-id tenant_synthea --scope sources` after the Synthea test, `RUN_SYNTHEA_TEST.md`) | Every Synthea table lands: the result shows `"status": "success"` and each table `"ingestion": "successful"`; the command exits 0. Then on the Data Quality page the 241 rules have run with no failures. On a workspace whose landing does fail, the page shows "Not fully succeeded" with the connection and how many tables failed, and the command exits 2. Note: does any of your own connections now show "Not fully succeeded"? It was failing before without saying so. |
| 120 | Joining questions (#524): Synthea workspace with AI on (after the AI run, or AI mode set on AI Configuration), Ask MagnifyData: "How many encounters per patient?", "Total claim cost by payer", "Procedures per organization" | Each is answered with rows; the query shown joins with `JOIN ... ON` (e.g. `encounters.patient = patients.id`). On AdventureWorks, a question across two related tables answers too. A question across two tables with no confirmed relationship says "no relationship a person has confirmed connects them". Note: are the numbers what you expect, and does the query join the way you would? |
| 121 | Suggested relationships in Ask (#525): AI Configuration -> "Relationships Ask may join on". On a workspace with a link MagnifyData suggested but no one confirmed (e.g. Synthea before step 7, or un-confirm one on the Relationships page), ask a question across those two tables | With "Confirmed and suggested" (default) it is answered, with "Joined ... on a relationship MagnifyData suggested; no one has confirmed it yet." above the table. Switch to "Confirmed relationships only": the same question says no confirmed relationship connects them. A rejected link is never used. Note: is the default right for your customers? |
| 122 | Table-aware classification (#527): after `apply_schema.py`, run `docker compose exec app python tools/preview_classification.py --tenant-id tenant_demo`, then the same for the Netflix workspace | It lists each column whose stored class differs from what #527 would suggest, with the reason, and ends "Nothing was changed." Read the list: is each new suggestion right for AdventureWorks / Netflix? Expected kinds: a national id number Restricted instead of Confidential; an organization's / store's address or phone Internal; name parts in a table of people Confidential. Report any that look wrong -- the second database is the real test of the rules |
| 123 | Ask answers like an analyst (#528): on Ask, Synthea workspace (AI on), ask "How many encounters does each patient have?" again | Above the table: "Showing the first 100 of 121 rows, largest first." and "121 rows, one per patient. Encounter count: 9,078 in total; median 38; average 75.02; lowest 2, highest 723." (the model may name the column differently); the first rows 723, 582, 547; the table badge names only encounters; "nothing hidden". Try one AdventureWorks / Netflix question that groups (e.g. revenue by territory): largest first and a summary. Note anything that reads wrong |
| 124 | Rich Ask answers (#530), in a real browser: ask "What is the total claim cost of encounters by payer?" and "Which organizations have the most encounters?" | Payers: three cards (Rows 10 one per name; Total ... 22,723,783.91; Highest 7,628,770.31 Medicare), numbers right-aligned with separators. Organizations: 20 rows, then "Showing 20 of 100 rows here. Show 20 more / Show all". Click a column header: it sorts (numbers by size), again: reverses; Tab reaches the headers and the buttons. The gender question shows no cards and no summary line. Narrow the window to phone width: cards stack, the table scrolls sideways. Note anything that looks wrong |
| 125 | New workspace (#532): as an administrator, Workspace -> New workspace; name "Scan trial", time zone Asia/Karachi -> Create. Then `docker compose exec app python workspaces.py list` | The page switches to "Scan trial" and says "Next: add a connection"; the dropdown lists it; `list` shows `tenant_scan_trial  Scan trial  time zone: Asia/Karachi  AI: DISABLED`. As an analyst the page is refused. A name of only spaces says "A workspace needs a name." |
| 126 | The Scan report (#534): `docker compose exec app python scan_report.py --tenant-id tenant_synthea --out exports/scan_synthea --by mustafa`, then open `E:\BYOD_project\BYOD\exports\scan_synthea\index.html` in a browser; also Documents -> Scan report in the app | "Wrote exports/scan_synthea/index.html"; the page: What this scan found (18 tables, 258 columns, personal data, AI, documentation, relationships 41 confirmed / found, quality), AI readiness (nine dimensions), both catalogs -- every SAR / DOC that is built opens its document; the others say "Not available in this version". Check the numbers against what you know of Synthea; note any sentence that reads wrong. The app page: same content, links open the document pages |
| 127 | The one-command setup (#535), in a SEPARATE copy: extract `BYOD_project.zip` to `E:\MagnifyData_Scan`; stop the existing app (`docker compose stop` in `E:\BYOD_project\BYOD` -- port 5000); in `E:\MagnifyData_Scan`: `.\scan_setup.ps1` | "Wrote .env.scan"; the image builds; "Preparing the database"; it asks for the first administrator's e-mail and a password; "MagnifyData is running: open http://localhost:5000". Sign-in works; a fresh install shows New workspace. Running `.\scan_setup.ps1` again changes nothing and asks nothing. If an image tag is refused (pgvector 0.8.6-pg16 or ollama 0.40.1), say which |
| 128 | One-command scan (#535), in the new setup: `docker compose -p magnifydata-scan -f docker-compose.scan.yml --env-file .env.scan exec app python scan.py --admin you@example.com --workspace "Synthea scan" --engine postgresql --host host.docker.internal --database synthea --schema public --user postgres` (type the password when asked) | One line per step, each "done" (value matching about 3 minutes on your machine); "Report: exports/scan_tenant_synthea_scan/index.html"; open `E:\MagnifyData_Scan\exports\scan_tenant_synthea_scan\index.html`: 18 tables, 258 columns, 45 relationships found by matching values. Then `.\scan_setup.ps1 -LocalAI` once: the ollama service starts (`docker compose -p magnifydata-scan -f docker-compose.scan.yml --env-file .env.scan ps`) |
| 129 | Key hardening (#536), on `tenant_synthea`: (a) `"true" | docker compose exec -T app python setup_chat_provider.py --tenant-id tenant_synthea --provider openai --model gpt-6-luna --endpoint https://api.openai.com/v1/chat/completions --api-key-stdin` ; (b) the same with your real key: `$env:OPENAI_API_KEY | docker compose exec -T app python setup_chat_provider.py --tenant-id tenant_synthea --provider openai --model gpt-6-luna --endpoint https://api.openai.com/v1/chat/completions --api-key-stdin --reasoning-effort low` ; (c) then the consultant once (`docker compose exec app python consultant.py understand --tenant-id tenant_synthea --yes`) | (a) "Not stored: 'true' is not a key" and nothing changes. (b) "The provider accepted the key (...XXXX)" with your key's last four -- this replaces the key stored with "\r" (F-526.2). (c) it runs with the workspace's key even though `.env` has `OPENAI_API_KEY`; if it fails with 401, the message names "the key stored for this workspace" and its last four |
| 130 | Which models fit (#537): `docker compose exec app python local_models.py scan` (in the existing installation), and in the new Scan setup after `.\scan_setup.ps1 -LocalAI` the same with `docker compose -p magnifydata-scan -f docker-compose.scan.yml --env-file .env.scan exec app python local_models.py scan` | First line: the memory, processors, free disk and graphics card as MagnifyData sees them (the memory is Docker Desktop's share, about 3.7 GB today). Existing installation: "The model service is not running". New setup with -LocalAI: "The model service is running (Ollama 0.40.1)". Per job a list with "fits / tight / too large" and the numbers; every status "not yet measured" or "won't fit". Then raise Docker Desktop's memory (Settings -> Resources) and run it again: more models fit. Tell me the memory figure it shows |
| 131 | Local models end to end (#538), in the NEW Scan setup (`.\scan_setup.ps1 -LocalAI`, after raising Docker Desktop's memory if you can): AI Configuration -> "Open-source models on this machine" -> under Search: Nomic Embed Text -> Download; when installed, Use for this job; then `docker compose -p magnifydata-scan -f docker-compose.scan.yml --env-file .env.scan exec app python run_embeddings.py --tenant-id tenant_synthea_scan`; under Ask: the largest model that "fits" -> Download -> Use for this job; ask "What is the total claim cost of encounters by payer?" | The download shows a percentage and then "installed" with the real size; "Use for this job" says the search vectors were cleared and how to rebuild them; the embedding run completes with no key; Ask answers from the local model (slower than the cloud; the answer's cost is 0). On a 3.7 GB Docker Desktop only the search models fit -- then report that, and the memory figure |
| 132 | Measuring models (#539), on the workspace that holds Synthea with the AI set up (`tenant_synthea`): first the cloud model to compare -- `docker compose exec app python local_models.py measure --tenant-id tenant_synthea --role answers --by mustafa`; then, in the Scan setup with `-LocalAI`, each answers model that fits and is installed -- `... exec app python local_models.py measure --tenant-id tenant_synthea_scan --role answers --tag qwen3:4b --by mustafa` (and `--role search --tag nomic-embed-text`) | Eight lines "right / wrong" with the reason for each wrong one, then "... 7 of 8 right (88 %)". The cloud model should get most right; a small local model fewer. AI Configuration then shows the score next to the model, "recommended" for the best one at 60 % or more, and "Compared with this workspace's own model openai/... ". Send the lines -- they become Scan 1.0's published results |
| 133 | The test round on your engines (#540): `docker compose exec app python connections.py list --tenant-id tenant_demo`, then for EACH stand-in connection it lists (SQL Server, MySQL, Oracle, Snowflake ... whichever you have) run `docker compose exec app python scan.py --admin you@example.com --tenant-id tenant_demo --connection-id` followed by that connection's id and `--out exports/scan_check --formats html` | Per engine: every step "done" (or the step that is not, with its line in exports/scan_check/scan_log.txt), "Report: ...", and in the report the tables and columns read and the relationships found. Send, per engine: the step lines and the "What this scan found" lines -- they are the release's per-engine results |
| 134 | Classified data in Ask (#546), on `tenant_synthea`, signed in as administrator: (a) Ask "How many patients are there per social security number?" ; (b) AI Configuration -> Classified data in Ask -> "Names and types only, never values" -> Save; ask (a) again ; (c) approve an analyst user for Confidential; sign in as that user and ask (a) ; (d) set it back to "Nothing classified" | (a) refused, as before (the model is told nothing classified -- the default). (b) answered with real numbers, and under the answer "This answer contains classified data: patients.ssn (Restricted, ...). Only approved users can see this." (c) refused for the analyst (ssn is Restricted; their approval is Confidential). (d) back to (a). `docker compose exec app python classified_access.py list --tenant-id tenant_synthea` shows the setting and the approval |
| 135 | Ask reliability (#548), on `tenant_synthea`: ask "How many encounters does each patient have?", "How many encounters per provider speciality?" and two or three of your own questions that were refused before | The per-patient question answers (no "safety checks" refusal). The speciality question: answered, or -- if not -- a plain reason (e.g. "it joined tables in a way no known relationship allows") instead of only a reference. An answer saying "The first query was not used (...); a corrected query answered." shows both queries under Show query. Send any refusal's wording |
| 136 | Honesty fixes (#549), on `tenant_synthea`: `docker compose exec app python data_quality.py dismiss-unrun --tenant-id tenant_synthea`, then `docker compose exec app python doc_generate.py --tenant-id tenant_synthea --all-connections all --out exports/docs_549 --by mustafa`; as an ANALYST user open AI Configuration and try to change the AI mode | "N issue(s) dismissed ..." (the 241 from #518 if they are still open); in the new DOC-036 / DOC-038 no "open issue" whose text is an error message; SAR-08 (workspace) counts every open question (46 or more, not 36); the analyst's change is refused; as administrator the change works and Activity / the governance log shows it with from / to |
| 137 | Q1 (#552): (a) with your DeepSeek key, if you have one: `$env:DEEPSEEK_KEY | docker compose exec -T app python setup_chat_provider.py --tenant-id tenant_synthea --provider deepseek --api-key-stdin` -- then the same with `--model` and one of the names it listed; (b) regenerate DOC-035 / SAR-14 on `tenant_synthea` | (a) first "Not stored: choose the model with --model. This key may use: ..." with DeepSeek's real model names; then "The provider accepted the key (...XXXX)". (Without a DeepSeek key: skip (a).) (b) a quality rule you created and approved yourself shows "approved by the author only"; the counts of approved rules are the same as before |
| 138 | The new SAR-01 (#553): `docker compose exec app python doc_generate.py --tenant-id tenant_synthea --all-connections SAR-01 --out exports/sar01_v2 --by mustafa`, then open `E:\BYOD_project\BYOD\exports\sar01_v2` (the HTML in a browser, the PDF and Word file); also Documents -> SAR-01 in the app | A new version (template 2.0). At a glance: four figures; Executive summary; "Findings, most important first" -- numbered, each with What we found / Why it matters / What to do; "The data in numbers" with a bar chart of the largest tables and the inventory; one "Not covered by this assessment" paragraph; "Questions for you"; the evidence appendix with the reading guide. No "Observed" / "Measured" word inside sentences. Your numbers will differ from the sandbox's (your Synthea has the confirmed relationships and real classifications). Tell me what reads wrong |
| 139 | Five documents in the new style (#554): `docker compose exec app python doc_generate.py --tenant-id tenant_synthea --all-connections SAR-01 SAR-11 SAR-12 SAR-13 SAR-14 --out exports/docs_554 --by mustafa`, then read them in `E:\BYOD_project\BYOD\exports\docs_554` | SAR-01 regenerates (template 2.1) even if you made one with #553. Each opens with four figures -- check them against the findings below (e.g. "8 of 18 tables declare a primary key" in SAR-11, not 18), then the summary, the ranked findings, the document's own sections, one "Not covered by this document" paragraph, the questions. Tell me what reads wrong |
| 140 | The workspace documents in the new style (#555): `docker compose exec app python doc_generate.py --tenant-id tenant_synthea SAR-08 SAR-17 DOC-021 DOC-028 DOC-029 DOC-074 --out exports/docs_555 --by mustafa` | Each opens with four figures and a summary; SAR-08's findings name entries without an owner or date and the open questions; SAR-17 shows the four assessed dimensions' levels as figures, keeps "What to fix next" and the pilot note; DOC-021 with no glossary findings says "The evidence raises no finding for this document."; one "Not covered by this document" paragraph where a document has Enterprise sections. Tell me what reads wrong |
| 141 | The register documents (#556): `docker compose exec app python doc_generate.py --tenant-id tenant_synthea --all-connections DOC-022 DOC-023 DOC-027 DOC-032 DOC-035 DOC-036 --out exports/docs_556 --by mustafa` | Each opens with four figures (in the PDF and Word file each figure's number sits with its own caption), a summary and ranked findings, then its register(s) in full; no finding title says "most". Tell me what reads wrong |
| 142 | Every document in the new style (#557): `docker compose exec app python doc_generate.py --tenant-id tenant_synthea --all-connections all --out exports/docs_557 --by mustafa` | All 23 documents (17 per connection in `exports/docs_557/<connection>`, 6 for the workspace in `exports/docs_557/workspace`) open with figures, a summary and ranked findings; DOC-043 and DOC-085 lead with personal-data and AI findings when they apply; no document prints a section per gap. Read two or three and tell me what reads wrong |
| 143 | The AI paragraph (#558), on `tenant_synthea` with AI mode METADATA_ONLY and the consultant's understanding of the Synthea connection (`consultant.py understand` done): generate a NEW version, e.g. `docker compose exec app python doc_generate.py --tenant-id tenant_synthea --all-connections SAR-01 --out exports/docs_558 --by mustafa` (if SAR-01 is unchanged since #557 no new version is made -- regenerate after the next scan, or try another document you have not generated since) | The Executive summary opens with a yellow box: "Written by the AI from the consultant's understanding ..." and 2-4 sentences on what the data is about, no numbers, real table names. If the box is missing: the log line `doc_ai: paragraph ... not used -- <reason>` says why. Send me the paragraph |
| 144 | SAR-17 on your own sources (#559, the pilot): `docker compose exec app python doc_generate.py --tenant-id tenant_demo SAR-17 --out exports/sar17_pilot --by mustafa` (the workspace with Netflix / AdventureWorks; repeat with its tenant id if it is another), then read it beside `SAR-17_pilot_readings_Synthea_TPC-H.pdf` | The levels and the condition table for your sources. Answer the five questions in the readings PDF; if all four sources read fair, SAR-17 leaves its pilot |
| 145 | The session key is required (#562): (a) `docker compose exec app sh -c 'echo ${#SECRET_KEY}'`; (b) after extracting the build: `docker compose up -d`, sign in; (c) only if you want to see the refusal, in a COPY of the folder: rename `.env`, run `docker compose up -d` there | (a) a number of 32 or more (if 0 or less than 32: make a key as in Step 0 and put it in `.env` BEFORE extracting); (b) the app starts and you sign in as before; (c) Docker stops with "set SECRET_KEY in .env -- see .env.example ..." and nothing starts |
| 146 | Analyst limits (#563): sign in as an ANALYST (an `app_user` with role `analyst`) and open Implementation, Workspace and AI Configuration; then as the administrator | Analyst: no Start / Retry / workbook buttons on Implementation, the Workspace settings shown greyed with "Only administrators change these settings", on AI Configuration the join policy shown as text and no "Run AI Layer"; the menu has no Entities, Personal data or Deletion requests. Administrator: everything as before -- Start / Resume runs, Workspace and join policy save. Note: did any analyst need one of these? |
| 147 | Sessions (#564) -- AFTER `docker compose exec app python apply_schema.py` (it adds `app_user.session_version`): (a) sign in; (b) sign in as the same user in a SECOND browser, log out in the first, click in the second; (c) demote a test administrator in the database (`UPDATE app_user SET role='analyst' ...`) while they are signed in, and have them open Auth settings; (d) leave a browser signed in overnight | Everyone is signed out ONCE after the deploy (old cookies carry no session number) -- sign in again; (b) the second browser is signed out too (logout ends every session of that user); (c) "Only an administrator can do this." at the next click, and the menu loses Auth settings; (d) after 12 hours: the login page |
| 148 | The form token everywhere (#565): use the app normally for a few minutes -- sign in, save a Workspace setting, ask a question, start or follow an Implementation run, sign out | Everything works as before. If any page says "This form has expired or did not come from this site -- reload the page and try again": reload once (a page left open from BEFORE the deploy has no token); if it says it AGAIN after a reload, tell Claude which page and which button -- that form or script was missed |
| 149 | Login protection (#566), AFTER `apply_schema.py` (it adds `login_failure`): (a) as administrator, Auth settings -> untick everything -> Save; (b) on the login page, type a WRONG password 5 times for a test account, then the RIGHT one; (c) wait 15 minutes, try the right one again | (a) "Not saved: keep at least one way to sign in switched on ..." and the settings unchanged; (b) all six say "Invalid email or password." -- the 6th too (blocked; it deliberately looks the same), and the server log shows "Sign-in blocked for x***@..."; (c) you are in. If someone is blocked and cannot wait 15 minutes: `docker compose exec app python ui/auth.py unblock you@example.com` (the record of the block is kept) |
| 150 | The production web server (#567) -- needs `docker compose build` (adds gunicorn), then `docker compose up -d`: (a) `docker compose logs app --tail 20`; (b) use the app as usual; open Implementation and watch a run's live progress; (c) only if you want the old development server on your own machine: `BYOD_UI_DEBUG=true` in `.env`, then `docker compose up -d` | (a) "[web] gunicorn on port 5000: 1 process, 8 threads" and "Booting worker" -- not "WARNING: This is a development server"; (b) everything works as before, the live progress keeps updating; (c) "[web] BYOD_UI_DEBUG=true -- Flask's DEVELOPMENT server" (set it back to false afterwards). If the log shows `$'\r': command not found`, a script got Windows line endings -- re-extract the zip, do not edit `docker/*.sh` in a Windows editor |
| 151 | Accessibility (#568): (a) look around the app -- the grey text is a little darker, the teal very slightly; (b) on a phone (or a narrow browser window) open Data quality, Governance, Data layers, Metrics; (c) sign in: the page now shows "Email" and "Password" labels; (d) optional: with a screen reader (Windows Narrator: Ctrl+Win+Enter) tab through Workspace settings | (a) nothing else moved; (b) nothing scrolls sideways -- the cards wrap two per row; (c) your browser's password manager offers to fill both; (d) each dropdown and field is announced by its caption (e.g. "Default target connection"), the last table column as "Actions" |
| 152 | Single sign-on and small fixes (#569). ONLY if you use (or will use) Google / Microsoft sign-in: (a) invite each person: `docker compose exec app python ui/auth.py invite name@yourcompany.com analyst` (or `admin`); (b) optional, to let a whole company in: `BYOD_SSO_ALLOWED_DOMAINS=yourcompany.com` in `.env`; (c) Microsoft: `BYOD_MICROSOFT_TENANT_ID=<your tenant GUID>` in `.env` (Entra ID -> Overview), never `common`; then `docker compose up -d`. Everyone: (d) after `docker compose build`, `docker compose exec app python -c "import pyarrow; print(pyarrow.__version__)"` | (a) "Invited 'name@...' as analyst"; an invited person signs in with Google / Microsoft; anyone else sees "... has not been invited -- ask an administrator to invite you."; (c) without a tenant id the Microsoft button says it needs one; (d) 23.0.1. Note: this `docker compose build` reinstalls the BASE libraries once (pyarrow is in requirements.txt) -- it takes longer than usual |
| 153 | UI review fixes (#572): (a) on your phone (or a browser window made narrow) open any page; (b) on a computer, open any page and press Tab once, then Enter; (c) click Profiling's "Run" (or Generate facts) and click it again quickly | (a) nothing scrolls sideways -- on a small phone the logo shows its icon only; (b) "Skip to main content" appears top-left, Enter jumps past the menu; (c) the button reads "Working..." and the second click does nothing -- ONE run starts. If a button ever stays on "Working..." for good on a page that did not change, tell Claude which (it comes back by itself after 15 seconds) |
| 154 | Smaller UI items (#573): (a) the sign-in page: type the password, click "Show"; (b) Glossary editor -> Add a term; any form with required fields; (c) a table's Relationships tab -> "Reject" on a proposal, then Cancel | (a) the password becomes readable, "Hide" turns it back -- signing in works either way; the Sign in button looks as before (white on teal); (b) each field has a visible caption above it, required ones end in a red *; (c) "Reject this suggestion? It will not be proposed again." -- Cancel changes nothing |
| 155 | Dark mode and the analyst's menu (#574): (a) switch Windows to dark (Settings -> Personalisation -> Colours -> Dark) and open MagnifyData; (b) Account menu (the circle top right) -> Theme: Light, then Dark, then System, reloading after each; (c) sign in as an ANALYST and open the menu groups | (a) the app is dark, text easy to read, no white flash when a page opens; (b) Light / Dark stick after a reload whatever Windows says; System follows Windows again; (c) Entities, Personal data, Deletion requests and Auth settings are shown greyed with "Admin only" and do nothing when clicked (administrators still get the links) |
| 156 | Search escaping (#576, security fix P1-28): type part of a table or column name into the search box (top of any page) | Results appear as before; a name that happens to contain code shows as plain text, not as a working link or image. Nothing to set up |
| 157 | Live-SQL limits (#577, security fixes P1-25, P1-32): (a) ask a normal question -- it works as before; (b) if you use SQL transformations, try to save one whose SQL is not a plain SELECT (e.g. starts with DELETE or has two statements) | (a) answers come back; a question that would run a huge/slow query is now stopped by the database in ~30s with a plain error instead of hanging; (b) it is refused with "Only a SELECT is allowed here ..." -- existing SELECT transformations run as before. Nothing to set up |
| 158 | HTTPS behind a proxy (#578, security fix P1-30). ONLY if a reverse proxy / load balancer terminates HTTPS in front of MagnifyData: set `BYOD_BEHIND_HTTPS_PROXY=true` in `.env`, then `docker compose up -d` | With it true and the proxy forwarding X-Forwarded-Proto/Host: single sign-on redirects go to your real https:// address (not http://app:5000), the session cookie is marked Secure, and responses carry HSTS. With it false (the default, a plain-HTTP local install): nothing changes. Leave it false unless you actually run HTTPS in front |
| 159 | Security headers (#579, fix P1-29): open any page, then in the browser's dev tools (F12) -> Network -> click the page -> Response Headers | Every response shows Content-Security-Policy, X-Content-Type-Options: nosniff, X-Frame-Options: DENY, Referrer-Policy, Permissions-Policy. The app looks and works exactly as before. Nothing to set up |
| 160 | Block internal addresses (#580, fix P1-33): if you use an OData/SaaS, S3/Azure or SFTP connection to a LEGITIMATE internal host, add its host name or IP to `BYOD_ALLOW_INTERNAL_HOSTS` in `.env` | Normal connections to public services work unchanged. A connection aimed at an internal address (127.0.0.1, 10.x, 169.254.169.254, ...) is refused with a plain message naming the address. Database hosts are not checked unless you set `BYOD_BLOCK_INTERNAL_DB_HOSTS=true` |
| 161 | Small hardening (#581, fixes P1-31/34/36): nothing to configure. (Optional, P1-34: for a reproducible image, follow the comment at the top of the Dockerfile to pin the base image by digest on your build machine) | Signed-in pages are no longer kept by the browser (Back after logout cannot show your data); a bad URL character or a malformed request body gives a plain "400" instead of a server error |
| 162 | SQL function allowlist (#582, fix P1-26): nothing to configure. Ask a few normal analytical questions | Answers come back as before (counts, sums, dates, text functions all work). A question whose SQL would call a server-information or system function (version, current_user, pg_sleep, file-reading) is refused by the validator. If a LEGITIMATE analytics function is ever rejected, tell Claude its name to add it to the allowlist |

### Round 1 click list (#426) -- what only a person can judge

Run the round-1 command block first (it prints PASS / FAIL per item and ends with this reminder). Then, in the browser
(http://localhost:5000):

| # | Where | Do | Expect |
|---|---|---|---|
| 1 | Connections (item 2) | Open the page; "+ New connection" | Your connections as before; database engines, Files and SaaS apps cards |
| 2 | Files (item 3) | New connection -> Files -> land into "My Target DB", schema `files_test` | A file connection page opens |
| 3 | Files (items 4-6) | Upload a CSV and an Excel file -> Explore; confirm a table -> Check for new files; upload the same file again -> Check | Proposed tables with a reason per column; "landed -> <table> (N rows)"; then "duplicate" |
| 4 | Files (item 7) | Upload `web_orders.json` (from `E:\BYOD_test_standins\seed\managed_files`) -> Explore | A Structure box; the item list proposed as a child table |
| 5 | Files (item 8) | Upload `branches.xls`, `payments.avro`, `sensor_readings.orc` (same folder) -> Explore -> Confirm -> Check | Each landed like the CSV |
| 6 | Connections (item 16) | New connection -> SQLite -> `/app/files/round1/sqlite_shop.db` | Its tables discovered; the file never written |
| 7 | Vocabulary (item 49) | Find a term with a broad one-word synonym ("date", "type", "price") | A grey note "broad synonym(s) ... answers treat them only as possible meanings"; it can still be confirmed |
| 8 | Ask MagnifyData (item 51) | Ask something needing two subjects at once (e.g. "sales per employee per product") | One plain sentence ending "(reference xxxxxxxx)" -- no SQL, no table names |
| 9 | Profiling (item 51) | Profile `conn_test_mariadb` while the stand-ins are stopped | "Profiling did not complete. ... (reference xxxxxxxx)" |
| 10 | Facts (item 52, after the command block) | Review the recomputed analytical facts; re-embed | Facts ending "-- current rows only (...)" / "-- latest row per ..." where you signed off such a rule; coded columns read "1 (meaning)" |

Items 10 and 17-22 above stay "if you have that account" (SaaS, Snowflake, Databricks, Fabric, Iceberg, Salesforce, HubSpot).
| 14 | Test stand-ins (optional): the SEPARATE package `BYOD_test_standins.zip` -- extract to `E:\` (it holds the folder): `Expand-Archive -Path <zip> -DestinationPath E:\ -Force`. Then `powershell -ExecutionPolicy Bypass -File E:\BYOD_test_standins\test_connections.ps1 -RegisterS3` (first run; later without `-RegisterS3`; `-Heavy sqlserver,oracle,yugabytedb` for the big ones). Docker memory: the light stand-ins together, ONE of SQL Server / Oracle / YugabyteDB at a time (~2 GB each; the machine has 3.67 GB, #416 [F12]). Files: `test_files.ps1`; SQLite: `test_sqlite.ps1`. A database is tested with `source.py test`, a file location with `files.py check` | The script's verdict table: "The connection works." for each database stand-in; file locations fetched and held |

Send what differs from "What you should see" -- one line per item is enough.

**Step 1 test round, backend command line (#416, 9-12 Oct 2026, code at #361):** items 3-7, 12, 13, 16, 23 PASS; 8 PASS
for ORC and a Delta folder (.xls / .avro once the image has its libraries; zipped Delta not yet); 9 PASS for Azure,
GCS, S3 (SFTP: #417.5); 14 done (MariaDB, TimescaleDB, Citus, YugabyteDB pass; TiDB partial; SQL Server and Oracle
need their drivers -- #402's rebuild and #417.1). Open: items 2 and 21 and the SFTP key on the page (UI round); 11, 15;
10, 17-20, 22 need real accounts.

**Round 1 also covers (#418):** items 49, 51 and 52 (the semantic builds that change `facts_only` answers) and the 19
golden questions re-asked after the deploy (last 15 of 19, 0 wrong, #321). Items 48, 50, 54 wait for the first
consultant / LLM-mode run; 55-58 only matter on `facts_first`.

### Troubleshooting the test round (#416)

- *"could not translate host name host.docker.internal" / `docker compose exec` hangs:* Docker is out of memory
  (Docker Desktop -> Containers -> memory; #416 [F12]). Stop the heavy stand-ins. Until #417.4, pin the name once per
  container start:
  `docker compose exec -u root app sh -c "grep -q host.docker.internal /etc/hosts || echo 192.168.65.254 host.docker.internal >> /etc/hosts"`
  (the address is the IPv4 one Docker Desktop gave on the user's machine; lost when the container is recreated).
- *A zip extracted into its own folder name twice* (`E:\BYOD_test_standins\BYOD_test_standins\`): extract to `E:\`.
- *A stand-in seed shows "Exited (1)" or "(3)"* on a second start: the old seeds were not re-runnable (#416 [F17]);
  the updated package's seeds are. Harmless for the tests either way.
- *A library missing in the running image* (e.g. "could not be read as its format says" for .xls / .avro): the image
  predates the requirement -- rebuild and check the image is new (above). A hand install in the running container
  (`pip install ...`) is lost when it is recreated -- for a test session only.

### Always run apply_schema.py after deploying new code (#240)
The implementation run now checks the schema first and stops with a plain
message if a table is missing -- but only apply_schema.py fixes it.

### Baseline after #549

The user's machine runs #549 (deployed 2026-10-22). Changed-files zips from here on contain only what changed after #549.

### Your own key: OpenAI or DeepSeek by name (#552)

    $env:DEEPSEEK_KEY | docker compose exec -T app python setup_chat_provider.py --tenant-id tenant_synthea --provider deepseek --api-key-stdin

lists the models the key may use (from DeepSeek itself); repeat with `--model` and one of them. The same for
`setup_sql_agent_provider.py` (Ask). `--provider openai` works the same way. DeepSeek has no embeddings: search stays
with OpenAI or a local model.

### Quality rules that could not run (#549)

A rule that could not run is not a data problem. Issues opened that way before #549 are dismissed once with:

    docker compose exec app python data_quality.py dismiss-unrun --tenant-id tenant_synthea

### Classified data in Ask (#546)

AI Configuration -> "Classified data in Ask": what the model is told about classified columns (default: nothing),
and which users are approved (Confidential / Restricted). Or:

    docker compose exec app python classified_access.py list --tenant-id tenant_synthea
    docker compose exec app python classified_access.py setting --tenant-id tenant_synthea --model-view names_and_types --admin you@example.com
    docker compose exec app python classified_access.py grant --tenant-id tenant_synthea --user analyst@example.com --level Confidential --admin you@example.com

After deploying #546, run once per workspace: `docker compose exec app python update_ai_layer.py --tenant-id tenant_synthea`
(table descriptions no longer name columns the AI may not use -- they are rebuilt and re-embedded).

### Measuring a model (#539)

    docker compose exec app python local_models.py measure --tenant-id tenant_synthea --role answers --by mustafa
    docker compose exec app python local_models.py measure --tenant-id tenant_synthea --role answers --tag qwen3:8b --by mustafa
    docker compose exec app python local_models.py measure --tenant-id tenant_synthea --role search --tag nomic-embed-text --by mustafa

The first measures the workspace's own (cloud) model, to compare. Eight Synthea questions; each answer is checked
against a reference query on the same data. "Recommended" = the best measured model that fits, at 60 % or more.
Measuring never changes what the workspace uses.

### Using an open-source model (#538)

AI Configuration -> "Open-source models on this machine": Download, then "Use for this job" (administrators). Or:

    docker compose -p magnifydata-scan -f docker-compose.scan.yml --env-file .env.scan exec app python local_models.py install --tag nomic-embed-text
    docker compose -p magnifydata-scan -f docker-compose.scan.yml --env-file .env.scan exec app python local_models.py use --tenant-id tenant_synthea_scan --role search --tag nomic-embed-text --admin you@example.com
    docker compose -p magnifydata-scan -f docker-compose.scan.yml --env-file .env.scan exec app python run_embeddings.py --tenant-id tenant_synthea_scan

Choosing a search model clears the workspace's search vectors -- the last command rebuilds them with the new model.

### Which open-source models fit (#537)

    docker compose exec app python local_models.py scan

lists, for the consultant, answering and search, which of the catalogue's openly licensed models fit this machine
(memory Docker gives MagnifyData, processors, free disk, a declared graphics card), with the numbers. Raise Docker
Desktop's memory (Settings -> Resources) to fit larger models. Nothing is downloaded or recommended yet.

### Storing an AI key (#536)

Every setup command (`setup_chat_provider.py`, `setup_sql_agent_provider.py`, `setup_embedding_provider.py`) now:
cleans the key (spaces, line endings -- PowerShell adds one when piping -- quotes), refuses what cannot be a key
("true", a placeholder, something too short), tests it with ONE free call (the provider's model list; nothing of
yours is sent) and stores it only if the provider accepts it. It says the key only by its last four characters.
Use standard input:

    $env:OPENAI_API_KEY = Read-Host "Key"
    $env:OPENAI_API_KEY | docker compose exec -T app python setup_chat_provider.py --tenant-id tenant_synthea --provider openai --model gpt-6-luna --endpoint https://api.openai.com/v1/chat/completions --api-key-stdin --reasoning-effort low

`--no-check` stores without the test (an endpoint that is not reachable yet). **Which key is used:** the key stored
for the workspace; `OPENAI_API_KEY` from the app's `.env` only when the workspace has none (#536 -- before, `.env`
won). An error names the key that was used ("the key stored for this workspace (AI Configuration), ...WXYZ" or
"OPENAI_API_KEY from the app's environment (.env), ...ABCD").

### Using gpt-6-luna (or another reasoning model) for the setup work (#241)
This is the CHAT model (descriptions, suggestions, reviews, linking). The
embedding model (`text-embedding-3-small`) is a different kind of model and
stays as it is. After deploying and running apply_schema.py:
```
$env:OPENAI_API_KEY | docker compose exec -T app python setup_chat_provider.py --tenant-id tenant_synthea --provider openai --model gpt-6-luna --endpoint https://api.openai.com/v1/chat/completions --api-key-stdin --reasoning-effort low
```
(`--endpoint` is required.) Every call then gets thinking room on top of the
answer it asks for: low 2,000 tokens, medium 4,000, high 16,000 -- override
with `BYOD_REASONING_HEADROOM_LOW|MEDIUM|HIGH`. A cut-off answer is retried
once with double the room, then reported in the log as cut off. For the SQL
agent: `setup_sql_agent_provider.py` with the same model and `--endpoint`
(it has no effort setting; it is detected as a reasoning model on its first
call and gets medium headroom).

### The engagement journal (#257)
Permanent record of the implementation (Implementation Journey page ->
"Engagement journal"). It fills itself, including from work done before it
existed, at the start of every run. By hand:
`docker compose exec app python engagement.py show --tenant-id <t>` (or `backfill`).
Entries can't be edited or deleted -- by design.

### The consultant's questions (#245)
The run pauses at `consultant_questions` when the consultant has questions the
data can't answer (in LLM mode too). Answer them on **Business Understanding**
(option, own words, or "don't know" -- which keeps its best guess, marked as
not confirmed), or in `review_workbooks\consultant_questions.xlsx` (the yellow
`answer` column). Then run again: it takes your answers into account and
continues. By hand: `consultant.py questions-open|questions-template|questions-apply|refine`.
**Evidence from the source (#274).** The consultant step first runs
`source_evidence.py collect` (view definitions, comments, constraints, allowed
values). By hand, no LLM, no cost:
```
docker compose exec app python source_evidence.py collect --tenant-id <t>
docker compose exec app python source_evidence.py show --tenant-id <t> --connection-id <c>
```
**The vocabulary draft (#278, Phase 2 Block 2).** From the consultant's own
measures and dimensions: terms, definitions, synonyms, filters, business
conditions; every formula test-run on the source (read-only). A draft until the
sign-off. One model call per connection:
```
docker compose exec app python vocabulary.py draft --tenant-id <t> --yes
docker compose exec app python vocabulary.py show --tenant-id <t> --connection-id <c>
```

**The question rules (#282, Phase 2 Block 3).** Only real questions from the
vocabulary draft: failed formulas, missing definitions, definition/formula
mismatches and conflicts between your confirmed answers and the source's own
evidence pause; minor ones proceed on the best guess as assumed. Most important
first; never the same question twice:
```
docker compose exec app python question_rules.py raise --tenant-id <t> --yes
docker compose exec app python question_rules.py progress --tenant-id <t>
docker compose exec app python question_rules.py list --tenant-id <t>   # the questions, readable (#284)
```

**The pipeline since #293:** ... describe_schema -> draft_vocabulary -> **vocabulary_signoff** (the run PAUSES
until every connection is signed off and published on "Your Business Vocabulary"; `signoff.py gate --tenant-id <t>`
shows what is left) -> analytical_facts -> round 2 review -> synonym_backfill -> facts_deterministic -> ai_layer_full ->
round 4 -> re_embed -> smoke_test. The old link/clarification/suggest/bind/rule steps are gone.

**Sign-off (#287, Phase 2 Block 4).** Page "Your Business Vocabulary" in the UI, or:
```
docker compose exec app python signoff.py status --tenant-id <t>
docker compose exec app python signoff.py template --tenant-id <t> --output /app/review_workbooks/vocabulary.xlsx
docker compose exec app python signoff.py apply --tenant-id <t> --file /app/review_workbooks/vocabulary.xlsx --actor <you>
docker compose exec app python signoff.py confirm-all --tenant-id <t> --connection-id <c> --actor <you>
docker compose exec app python signoff.py publish --tenant-id <t> --connection-id <c> --actor <you>
```

**Editing the glossary while the system runs (#320).** The Business Glossary page, or:
```
docker compose exec app python glossary_edit.py list --tenant-id <t> --search pay
docker compose exec app python glossary_edit.py edit --tenant-id <t> --term "<term>" --add-synonyms "salary, income" --actor <you>
docker compose exec app python glossary_edit.py add --tenant-id <t> --term Gender --definition "..." --synonyms "male, female" --connection-id <c> --table employee --column gender --actor <you>
docker compose exec app python signoff.py row-counts --tenant-id <t>      # record counts as COUNT(*), then:
docker compose exec app python facts_layer.py --tenant-id <t> --job metric
```

**All pre-built work in one command (#327).** After inserting packs (yours), from the backend folder:
```
docker compose exec app python prebuilt.py --credential-tenant <t> --dry-run
docker compose exec app python prebuilt.py --credential-tenant <t> --yes
docker compose exec app python prebuilt.py --report
```
It runs, for every active pack: concepts -> a default brief where a pack has none -> metrics and analyses only for packs
without any -> templates -> export -> report. Finished work is never redone; re-run any time (only unfinished work costs).
It works PACK BY PACK (#328): each pack is saved as soon as it is done, a failing pack is reported while the others carry
on, and the same command run again continues it. `--skip-pack <id>` (repeatable) leaves a pack out, e.g. `--skip-pack crm`.
The separate commands below remain for working on one step.

**Pre-built concepts to the v2 standard (#322).** Platform content, not part of an implementation run. In order:
```
docker compose exec app python standardize_reference_glossary.py --credential-tenant <t> --dry-run
docker compose exec app python standardize_reference_glossary.py --credential-tenant <t> --pack procurement_purchasing --yes
docker compose exec app python standardize_reference_glossary.py --report --pack procurement_purchasing
docker compose exec app python export_reference_packs.py --pack procurement_purchasing
```
Then the metric and analysis templates (#324; the concepts must be v2-complete first):
```
docker compose exec app python reference_templates.py --credential-tenant <t> --dry-run
docker compose exec app python reference_templates.py --credential-tenant <t> --pack procurement_purchasing --yes
docker compose exec app python reference_templates.py --report
```
The export then writes `<pack>_templates_v<version>.json` beside each pack file.
The dry run makes no calls and prices both steps. Review the report and the file in `reference_packs/v2/`, then run the
other packs (no `--pack`). A term the vocabulary uses keeps its standardized status whatever happens; its content is only
ever improved (#323: applied when strictly better, never worse). `--no-v2` = v1 only; `--no-improve` = in-use terms untouched.
Output is a summary plus the terms with open issues; add `--verbose` for one line per term (#325).

**Unanswered questions (#326).** The admin's list of questions the workspace could not answer -- UI: Admin ->
Unanswered Questions (a red badge shows how many need attention). Docker:
```
docker compose exec app python unanswered.py list --tenant-id <t> [--all]
docker compose exec app python unanswered.py handle --tenant-id <t> --question "Salary" --actor <you> --note "synonym added"
docker compose exec app python unanswered.py dismiss --tenant-id <t> --question "average age?" --actor <you>
```

**Why did a question decline? (#321)** One command shows the whole routing -- the glossary words found, every
candidate with its similarity, which business words the checked answer was given, and its reason:
```
docker compose exec app python layer3_retrieval.py --tenant-id <t> --question "Salary"
```
In `routing`: `query_expansion` (terms added to the search), `candidates`, `business_vocabulary_in_question`,
`business_vocabulary` (what the checked answer saw) and `check_reason`. One small embedding call.

**Technical reference PDF (#305).** Regenerate it from the current code at any time:
```
docker compose exec app python tools/generate_tech_reference.py
```
It writes `review_workbooks\MagnifyData_BYOD_Technical_Reference.pdf` (flows, modules in sequence, schema table by
table and column by column, concepts). Needs `reportlab` (in requirements.txt -- rebuild once).

**Query history comes from the business (#275):** in `consultant_questions.xlsx`,
sheet "Query History" -- one query per row, with why it is used (and optionally
how often and which connection). It is applied with the answers; values in the
queries are removed. The database's own history is not read for now.

`refine --force` (optionally `--connection-id <c>`) re-reads a connection with
its answers even when nothing new was answered -- e.g. after an upgrade that
changes how the understanding is checked (#259). About $0.005 per connection.

### Descriptions: one call per table (#244)
`describe_schema` asks the model once per table (description and tags for the
table and every column). On AdventureWorks: 87 calls instead of 1,590. The log
shows per table how many items came from the one call and how many needed the
single-item fallback -- a high fallback count is worth reporting.

### Running the implementation stage by stage (#243)
Add `-StopAfter <step>` to `run_implementation.ps1` (or pick "Stop after" on the
Run Implementation page): the run ends cleanly once that step is done; run
again to continue. A mistyped step is refused with the list of valid ones.

| Stage | What you run | Stops after | Send me |
|---|---|---|---|
| 1. Setup + discovery | deploy both zips, rebuild, `apply_schema.py`; chat model (`setup_chat_provider.py … --model gpt-6-luna … --reasoning-effort low`); `reset_metadata.py` ×5 (first with `--wipe-glossary-terms`); `flow_controller.py --tenant-id tenant_demo --scope sources` | (not the pipeline) | dump + the command outputs |
| 2. Consultant | `.\scripts\run_implementation.ps1 -TenantId tenant_demo -Actor 'mustafa' -ResetAll -StopAfter consultant_questions` -- it pauses with the consultant's questions; answer them on Business Understanding (or the workbook), then run the same command WITHOUT `-ResetAll` | `consultant_questions` (after your answers are taken into account) | dump + log (+ what you think of its understanding and questions) |
| 3. Descriptions | `… -StopAfter describe_schema` | `describe_schema` | dump + log |
| 4. Glossary | `… -StopAfter glossary_clarifications` (answer questions if it pauses) | `glossary_clarifications` | dump + log |
| 5. Suggestions + reviews | `… -StopAfter round3_business_rules` | `round3_business_rules` | dump + log |
| 6. Facts | `… -StopAfter facts_deterministic` | `facts_deterministic` | dump + log |
| 7. AI layer + answering | `…` (no -StopAfter) | end | dump + log + golden answers |

Each stage is reviewed on its dump before the next one is run -- and the next stage may be changed first if the review shows it should be. `-ResetAll` is used ONLY in stage 2. On the Run Implementation page the same is the "Stop after" selector.

### Fresh implementation from the connections (#242)
Keeps connections, credentials, workspace/model settings, data layers and pack
assignments; clears everything else. Run each command the way you normally do.
1. Deploy both zips, rebuild, `apply_schema.py`.
2. Chat model (once): `setup_chat_provider.py --tenant-id <t> --provider openai --model gpt-6-luna --endpoint https://api.openai.com/v1/chat/completions --api-key-env OPENAI_API_KEY --reasoning-effort low`. Keep `llm_mode = METADATA_AND_SAMPLES` and sample consent on.
3. Wipe, once per active connection: `reset_metadata.py --tenant-id <t> --connection-id <c> --yes` (add `--wipe-glossary-terms` on the first; `--dry-run` to preview).
4. Discovery: `flow_controller.py --tenant-id <t> --scope sources`.
5. Check packs: `reference_glossary.py show --tenant-id <t>`.
6. `.\scripts\run_implementation.ps1 -TenantId <t> -Actor '<you>' -ResetAll` -- the consultant runs right after profiling (it stops the run with what to fix if its model/key isn't usable), then descriptions grounded in it, then linking (may pause with questions), suggestions, reviews, facts, embeddings.
7. `check_facts_produced.py --tenant-id <t>`; read Business Understanding; ask the golden questions.
Reviews from earlier runs are discarded by step 3.

### Business understanding -- the consultant (#240, leads the run since #242)
Runs automatically as the 4th step of the implementation (#242); these commands
run it by hand. Key: `OPENAI_API_KEY` in the app container, or -- if unset --
the key stored for the workspace's OpenAI chat model. Optionally
`BYOD_CONSULTANT_MODEL` (default gpt-6-luna), `BYOD_CONSULTANT_REASONING_EFFORT`
(default high), `BYOD_CONSULTANT_MAX_TOKENS` (32000), `BYOD_CONSULTANT_TIMEOUT` (900 s).
```
docker compose exec app python consultant.py dossier --tenant-id <t>      # size only, no LLM
docker compose exec app python consultant.py understand --tenant-id <t> --yes
docker compose exec app python consultant.py report --tenant-id <t>
```
Then open **Business Understanding** in the UI. A failed connection says what
to fix. A second run with nothing changed reuses the stored answer (`--force`
to ask again). Real column values reach the model only for columns approved
for description generation.

### Golden questions (#239)
`golden_questions.json` lists the questions that define "working", with the
expected answers and the 2026-09-29 baseline. Ask them after every change.

### UI switches (#234)
`BYOD_UI_CATALOG_EDITABLE=true` re-enables Data Catalog editing (read-only by
default; edits are also refused server-side while off). `BYOD_UI_EXPLORER=true`
re-enables the Explorer (hidden by default). Set them in the UI container's
environment.

### One-time: record who approved existing glossary links (#233)

Since #233, approving a suggested glossary term also records the reviewer on
its link. Links approved before that show an empty reviewer. To fill them in
from the term's own approval (approved, active terms only; safe to re-run):
```sql
UPDATE glossary_term_mapping m
   SET reviewed_by = g.reviewed_by, reviewed_at = g.reviewed_at
  FROM business_glossary g
 WHERE g.glossary_id = m.glossary_id
   AND m.status = 'confirmed' AND m.source = 'llm' AND m.reviewed_by IS NULL
   AND g.is_reviewed = TRUE AND g.active_flag = TRUE AND g.reviewed_by IS NOT NULL;
```

### Answer policy: pre-built first, then dynamic (#227)

A question is answered from the trusted layer first -- a pre-built metric, a
direct fact, then a checked fact (also tried once more with the glossary's
canonical terms if the person's own words missed). Only if none covers it does
the workspace policy decide:

| policy | when no pre-built fact covers the question |
|---|---|
| `facts_only` (default) | declines, and says how to change it |
| `facts_first` | falls back to searching the tables and building the answer, with the matched glossary definitions in the prompt |
| `sql_first` | legacy |

```
python set_answer_policy.py --tenant-id <tenant> --policy facts_first
python set_answer_policy.py --tenant-id <tenant> --show
```

The Workspace page's answer-policy dropdown does the same thing from the UI (it
already existed; the script is for headless/PowerShell use). `narration_mode` has
no UI control -- `layer3_retrieval.set_narration_mode()` only.

The dynamic path executes against the table's recorded `source_schema`, and
refuses SQL that names a same-named table in a different schema.

### How reference-content generation works

None of the three tools below ever sees a tenant's own data or a real
column name -- only platform-authored pack text (terms, instructions). That
is why none of them need a tenant to run in the first place.

**`standardize_reference_glossary.py`** -- the platform standard, as a fixed
set of rules (`STANDARD` in the module): a definition of 1-2 plain-English
sentences, 30-400 characters, that doesn't just restate the term's own
name; at least 2 everyday synonyms for a column-level term (1 for a
table-level term), never another term's own name in the pack; a real data
kind; clean, unambiguous physical-name aliases. Deterministic fixes
(capitalization, de-duplication, moving a physical-looking synonym to
aliases) happen first, with no LLM involved. What's left is sent to the
LLM in a batch, one call per pack: it's shown the pack's domain, every
OTHER term's name in the pack (so it won't propose a synonym or alias that
collides), and then, per term, that term's own current content plus the
SPECIFIC issue codes it needs to fix -- never the whole standard's prose
aimed at it, never other terms' full definitions. It's told plainly it may
rewrite ONLY the fields an issue names, and never the term's own name.
Its answer is re-normalized and re-checked exactly like the deterministic
pass; a term that still fails becomes `needs_attention`, never rejected.

**`suggest_reference_metrics.py`** -- reads the pack's own written metric
instructions (the "intent" file, #206) verbatim, every STANDARDIZED term in
the pack (`term_id (name, data_kind): definition`), and the names of
metrics that already exist in the pack so it won't repeat one. It's told
the exact shape a metric must take: one SQL aggregate expression, using
ONLY the term placeholders it was shown (e.g. `AVG({hr:employee_pay_rate})`),
every column reference inside an aggregate, with a worked ratio example
(`SUM(...) / NULLIF(SUM(...), 0)`) since more than one aggregate combined
is allowed. Whatever placeholder list it claims is IGNORED -- the real list
is always re-derived from the expression text itself by regex, then
checked that every one of them is actually a standardized term in this
pack; an unknown or missing placeholder, or an expression that fails
structural validation (`facts_layer.build_metric_sql()`, with placeholders
swapped for synthetic column names), makes the candidate `needs_attention`.

**`suggest_reference_analyses.py`** -- same shape: the pack's own analysis
instructions, every standardized term, existing analysis names to avoid
repeating. It additionally sees the explicit reminder that Job 3a already
computes count/sum/avg/min/max together for any dimension+measure pair it
finds eligible -- so the LLM's job is recommending WHICH pairs are worth
surfacing, plus 2-3 short everyday question phrasings for each, not
computing anything itself. Its measure choice is checked against the
term's real data kind (must be numeric); `aggregation` is forced to
`'count'` whenever there's no measure.

All three re-check every existing `pending`/`needs_attention` row in scope,
deterministically, before generating anything new -- so a row an
editor manually changed (which the schema's own trigger resets to
`pending`) gets fixed without necessarily needing a fresh LLM call.
Only STANDARDIZED metrics/analyses are ever bound to a tenant. Binding
itself happens automatically as part of a normal implementation run (a new
`bind_reference_content` step, right after Round 2) -- nothing to run by
hand per tenant.

Then assign domains: **Connections → Glossary domains** (tick HR on the
HumanResources connection, Sales on the Sales connection), optionally
overriding per table on its page. `python reference_glossary.py show
--tenant-id tenant_demo` prints every table's effective domains.

The linking itself runs automatically at the start of the suggestion batch
(Steps 4–13 below), or on demand from **Semantics → Find links**. Every
proposed link lands pending: review it on the Semantics page, or on the
**Glossary Mappings** sheet of the Round 2 workbook. A table with no domain is
simply skipped.

---

## Step 3c — Your own glossary as linker candidates (#199)

A term you add yourself (via the UI, `semantic.add_glossary_term()`, or a
direct SQL insert into `business_glossary`) is linked exactly like a pack
term once it is **confirmed** (`is_reviewed = TRUE`, `active_flag = TRUE`)
and its `business_domain` **case-insensitively matches** the display name of
a domain assigned to the table (e.g. `'Human Resources'`, not `'hr'`). A term
with no `business_domain` set is never proposed for any table.

Optional columns that make it work like a pack term:
```sql
UPDATE business_glossary SET
    name_aliases = 'crackspread, crack_spread',  -- physical names, for the exact-match pass
    data_kind    = 'numeric',                    -- numeric | text | date | identifier | boolean | any
    applies_to   = 'column'                      -- column | table
WHERE glossary_id = '...';
```
Left unset, a term still works, just found only by wording or meaning, never
by an exact name match.

---

## Step 10b — Calibrate fact-routing thresholds (optional, recommended)

The bypass/floor similarity thresholds start as placeholders (0.85/0.45).
Calibration measures them on your own facts and embedding model:

```
docker compose exec app python calibrate_facts.py --tenant-id tenant_demo           # report only
docker compose exec app python calibrate_facts.py --tenant-id tenant_demo --apply   # store thresholds
```
Needs `llm_mode` enabled and sample-data consent (it sends fact content to
the chat model to write paraphrased questions). `--apply` writes thresholds
only; it never changes the answer policy (#193 — before that fix it switched
a default tenant to `facts_first`).

**Check once, first:**
`SELECT tenant_id, answer_policy, updated_by, calibrated_at FROM fact_routing_config;`
A `facts_first` row you didn't choose (e.g. set by an earlier calibrate run)
turns live SQL fallback on. Reset it on Workspace → Answer policy.

---

## Step 11 — Job 3b, MDM, and anything past this point

Everything past Step 10 (Job 3b cross-table materializations, MDM,
Layer 5 `multi_table` execution) is still **design-only or unbuilt**, per
DECISIONS.md #147/#74's locked order — not part of this rebuild. Don't
block on it.

---

## Step 12 — Smoke-test Ask MagnifyData (Layer 3 → 4 → 5), including today's fix

```
docker compose exec app python layer5_execution.py \
    --tenant-id tenant_demo --connection-id conn_aw_humanresources \
    --question "Tell me about our employees and their salary" --role analyst
```
**Under the default policy (`facts_only`, #190):** a question no verified
fact answers is declined at routing — `status: blocked`, `mode: declined`,
with the closest facts listed — and **no SQL is generated at all**. That is
the expected result for the salary question today. To exercise the SQL path
below, set Workspace → Answer policy → *Facts first* first (and note the
still-open schema-qualification bug, #176/#184, for non-default schemas such
as AdventureWorks' `humanresources`).

**With SQL fallback enabled (DECISIONS.md #176/#177):** if no column
in `employee` genuinely represents pay, the response should come back
`status: blocked`, `reason` naming that no confident column match was
found — **not** a wrong answer built from `sickleavehours`. Compare
against a question that SHOULD resolve cleanly, e.g. `"How many
departments do we have?"` or `"What is our total revenue?"` (should hit
`metric_bypass`/`fact_bypass` if Steps 5–9 produced a matching
metric/fact).

Also worth testing the other example questions from the original
report — `"Show sales by territory"`, `"Which products are running
low?"`, `"How are our vendors performing?"` — to see which still fall
into `multi_table` (correctly declined, V1 scope) vs. now correctly
declining `single_table` guesses vs. genuinely answering.

**Still open, not fixed by today's work, named honestly:** cause #4 from
DECISIONS.md #176 (widening to a confirmed-relationship-joined table when
the primary table's best column is below the floor — e.g. `employee` →
`employeepayhistory`) is real new scope, not built. A `salary` question
will now correctly *decline* instead of guessing wrong — it still won't
correctly *answer* by finding `EmployeePayHistory` on its own. That's the
next real piece of work once you're ready to scope it.

---

## Quick reference — what changed today (DECISIONS.md #176/#177) and why it matters here

| File | Change | Matters for |
|---|---|---|
| `run_embeddings.py` | Surfaces OpenAI's real error text; isolates and skips one bad row instead of aborting the batch/sweep | Step 8/10 |
| `layer4_assembly.py` | Carries Layer 3's per-column similarity scores through; sorts scored columns first; flags when nothing scored confidently | Step 12 |
| `layer5_execution.py` | SQL-generation prompt can now decline (`NO_CONFIDENT_COLUMN`) instead of guessing; `run()` turns that into a clean `blocked` response | Step 12 |
| `semantic.py` (`suggest_glossary_term`) | A term-name collision now adds a mapping to the existing term instead of silently doing nothing — closes the orphaning bug | Step 1 (reset safety), Step 5 |
| `suggest_glossary_terms.py` | Prompt now explicitly asks for everyday synonyms, not just formal restatements | Step 5 |
| `backfill_glossary_synonyms.py` | **New script** — fills synonyms for already-approved terms that have none | Step 5b |

**Still not done, by design** — needs its own scoping conversation before
any code: one-hop relationship widening when the primary table's best
column is below the floor (cause #4). Everything else from the original
diagnosis is closed.

### Command-line guide (#437)

*Plain words:* some pages say "see the command-line guide" instead of printing a script name (#294). These are the commands they mean, run from `E:\BYOD_project\BYOD` (`tenant_demo` is your workspace's id):

| A page says | Command |
|---|---|
| Connections: change a connection without an admin login | `docker compose exec app python connections.py --help` (then the sub-command it lists) |
| Connections: "an administrator can encrypt it from the command line" | `docker compose exec app python credential_security.py migrate` |
| Business Understanding: start the consultant's understanding | `docker compose exec app python consultant.py understand --tenant-id tenant_demo` (or the step on Run Implementation) |
| Workspace: calibrate the fact thresholds | `docker compose exec app python calibrate_facts.py --tenant-id tenant_demo --apply` |
| Relationships from matching values (#440): find, list, confirm or reject | `docker compose exec app python find_value_links.py find --tenant-id tenant_demo` / `... list ...` / `... confirm --tenant-id tenant_demo --relationship-id` + the id from the list + `--actor` + your email (`reject` the same way) |
| Consistent reads (#439): switch off (or on) for a busy production database | `docker compose exec app python connections.py consistent-reads-off --tenant-id tenant_demo --connection-id` + the connection id, `--admin` + your admin email (`consistent-reads-on` to switch back) |
| Column roles from evidence (#438): recompute, or see why a column got its role | `docker compose exec app python evidence_roles.py apply --tenant-id tenant_demo` / `... evidence_roles.py show --tenant-id tenant_demo --table-id` + a table id |
| Pre-built Glossary Packs: load a pack | `docker compose exec app python reference_glossary.py load --file /app/<the pack file>` -- replace with the pack's path inside the container |
| Run Implementation: the same steps from the command line | `.\scripts\run_implementation.ps1 -TenantId tenant_demo -Actor 'mustafa'` |
| Data Catalog: discover tables on a connection | Manual Run (discovery always runs), or Run Implementation |

## Backup and restore (DECISIONS.md #583, Phase 3 P1-21)

*Plain words:* MagnifyData's data lives in ONE PostgreSQL database (connections, the catalog, the semantic layer,
facts, documents, users). Back that database up, and keep the encryption key with it. **A backup without the key cannot
decrypt the saved connection passwords** — proven: restoring the database and trying to read a connection password with
a different `BYOD_CREDENTIAL_KEY` fails. So a backup is two things: the database dump **and** a safe copy of the key.

### What to back up
1. **The database** — one `pg_dump` file (below).
2. **The key and settings** — a copy of your `.env` (it holds `BYOD_CREDENTIAL_KEY` and `SECRET_KEY`), kept somewhere
   safe and separate, e.g. a password manager. Without `BYOD_CREDENTIAL_KEY` the restored connections are unusable;
   without `SECRET_KEY` everyone is just logged out once (not fatal).

Uploaded files (the `files/` area for file connections) are re-fetchable from their source, so they are not part of
this database backup; copy that folder too if you want the already-landed copies.

### Daily backup

**If PostgreSQL runs in MagnifyData's own container (the `embedded-db` setup — `docker compose … ps` shows a
`postgres` service):**
```
cd E:\BYOD_project\BYOD
docker compose exec -T postgres pg_dump -U byod -Fc byod_metadata > byod_backup_2026-10-23.dump
```

**If PostgreSQL is your own/host database (the default and `local-db` setups — no `postgres` service):** run `pg_dump`
against that database directly (adjust host/user/name to your `.env`):
```
pg_dump -h localhost -U postgres -Fc byod_manager > byod_backup_2026-10-23.dump
```

Either way you get one `.dump` file. Keep several days. **The first time, also copy `.env` to your safe store** (again
whenever you change the key).

### Restore (onto a clean install or a new machine)
1. Put the SAME `.env` in place first (so `BYOD_CREDENTIAL_KEY` matches the backup).
2. Create an empty database and load the dump:

   **embedded-db:**
   ```
   docker compose up -d postgres
   docker compose exec -T postgres psql -U byod -c "DROP DATABASE IF EXISTS byod_metadata" -c "CREATE DATABASE byod_metadata"
   docker compose exec -T postgres pg_restore -U byod -d byod_metadata < byod_backup_2026-10-23.dump
   docker compose up -d
   ```
   **host database:**
   ```
   psql -h localhost -U postgres -c "DROP DATABASE IF EXISTS byod_manager" -c "CREATE DATABASE byod_manager"
   pg_restore -h localhost -U postgres -d byod_manager < byod_backup_2026-10-23.dump
   docker compose up -d
   ```
3. Sign in. **Check a connection still works** (open a connection and test it) — that proves the key restored
   correctly. If a connection's password is now unreadable, the `.env` key does not match the backup: put the right
   `BYOD_CREDENTIAL_KEY` back.

### Checklist
| # | Do | Expect |
|---|---|---|
| 163 | Run the `pg_dump` line for your setup; also copy `.env` to a safe place | one `.dump` file; the key stored separately |
| 164 | On a scratch copy: create an empty DB, `pg_restore` the dump, `docker compose up -d`, sign in, open a connection and press Test | the data is all there and the connection test passes (the key decrypted the password) |
| 165 | Restore test with the WRONG `.env` key (optional, to see the failure) | the connection test fails with a credential error — this is why the key must be kept with the backup |
| 166 | Automatic testing (#584, P1-37): once this code is on GitHub, the workflow in `.github/workflows/ci.yml` runs on every push/PR | Both test suites, a secret scan, a dependency audit, Bandit and a Trivy image scan run automatically; a failed test, a found secret or a HIGH/CRITICAL vulnerability fails the build. Nothing to do until the repo is on GitHub |
| 167 | Reading guide at the top (#586): open any generated document on Documents (and its PDF/Word) | "How to read this document" now appears at the TOP of the document, before the sections, in every format (it had moved to the end for the new-style documents). Nothing else changed |
| 168 | Open-source A+B foundation (#590): no user action -- this is build tooling for producing the open edition. (editions.py + guard tests + file markers) | Nothing changes in your app. The guard test `test_editions_guards.py` runs with every build; its one red check (ungated imports) tracks the remaining open-source cut work |
| 169 | Explorer SQL editor, step 1 (#592): no user action yet (Monaco vendored for the Data Explorer, which is off by default). If you enable the Explorer (BYOD_UI_EXPLORER=true), the SQL box will become a real code editor in later steps | Nothing changes yet in normal use. Monaco is served from /static (offline, no CDN); the editor upgrade lands over the next steps |
| 170 | Explorer SQL editor, step 2 (#592): if the Explorer is on (BYOD_UI_EXPLORER=true), open it and look at the SQL box | It is now a real code editor (Monaco) with SQL syntax highlighting, matching your light/dark theme; Ctrl+Enter (Cmd+Enter on Mac) runs the query. If Monaco cannot load, the plain text box still works |
| 171 | Explorer SQL editor, step 3 (#592): in the Explorer, pick an asset, then in the SQL editor type SELECT and press Ctrl+Space | Autocomplete suggests that table's real columns first (with their type), then the table name, then SQL keywords. Typing a few letters narrows the list |
| 172 | Explorer SQL editor, step 4 (#592): in the Explorer, pick an asset and look under SCHEMA | The columns now appear as clickable chips (name + type). Click one to drop its name into the editor at the cursor |
| 173 | Explorer SQL editor, step 5 (#592): in the Explorer, click the + above the SQL editor | A new query tab opens. Each tab keeps its own SQL; click a tab to switch, x to close (one always stays). Useful for keeping a few queries side by side |
| 174 | Explorer SQL editor, step 6 (#592) -- rebuild complete: in the Explorer, run a query | Click a column header to sort; use Copy or Export CSV to take the results out; the Format button (or Shift+Alt+F) tidies your SQL. The Explorer is now a full SQL reader: code editor, autocomplete, schema browser, tabs, format, sortable/exportable results |
| 175 | Shared Arrow helper (#593): no user action -- internal refactor for the open-source edition (Iceberg landing). The app behaves identically | Nothing changes. `arrow_safe` moved to `arrow_util.py` so Iceberg (open) does not depend on the ingestion module |
| 176 | Open-source cut, slice 1 (#594): no user action -- build tooling for the open edition. layer_generation/layer_queries marked full-version; 6 mixed files gated | Nothing changes in your app (every gate is on in the full version). The open-source guard test tracks the last two files to gate (app.py, files.py) |
| 177 | Open-source cut, slice 2 (#595): no user action -- build tooling. files.py remote/encryption paths gated | Nothing changes in your app (gates on in the full version). Last file to gate for the open edition is app.py |
| 178 | Open-source cut COMPLETE (#596): no user action -- app.py full-version routes marked; the open edition strips them | Nothing changes in your app (all 214 routes work; markers are comments). The open-source module cut is finished -- the guard test is green |
| 179 | Explorer enable + query fixes (#599/#600): set BYOD_UI_EXPLORER=true in .env, then `docker compose up -d` | The compose files now forward BYOD_UI_EXPLORER (before, .env alone did nothing -> /explorer gave Not Found). And the Explorer's Run query now works (it was being rejected by CSRF and showing a JSON error). No hand-editing of compose needed |
| 180 | Explorer empty-cell fix (#601): extract the zip, `docker compose restart app`; open the Explorer, pick the table that failed (the one with `diagnosisref2`), click Run on the query it fills in (`SELECT * ... LIMIT 100`) | Rows appear; empty number cells show as null/empty, no "Unexpected token 'N'" error. Also pick a table with an empty DATE cell -- it shows rows too (before, the server crashed). If anything else goes wrong the page shows a plain sentence, never a SyntaxError |
| 181 | Explorer workbench, build 1 (#602): extract the zip, `docker compose restart app`; open Discover > Explorer | A tree on the left (connection > schema > table, rows at the last profile); click a table -> the editor gets `SELECT * ... LIMIT 100` and Run shows rows with NULL in grey; double-click another table -> a new tab "Query 2 · that table"; open a table and DOUBLE-click a column (or press Enter on it) -> its name goes in at the cursor (#603 changed single click to 'select'); drag the bar between the tree and the editor, and the one above the results -- the sizes stay after a reload. Toolbar: Read-only, landed copy, real values (not masked) |
| 182 | Explorer details pane (#603): same deploy; in the Explorer click a table, then a column | A panel on the right: business name, description ("Suggested:" when not confirmed), classification, glossary terms, latest profile (distinct, % empty, min/max). A Confidential/Restricted or personal-data column says "Values hidden for this classification" instead of min/max. A column never profiled says "Not profiled yet". The Details button hides/shows the panel and is remembered |
| 183 | Explorer history + saved queries (#604): after extracting, run `docker compose exec app python apply_schema.py` (two new tables), then `docker compose restart app` | Run a query, then a wrong one (e.g. a column that does not exist). Click History under the results: both are listed, newest first, "Done" with rows and "Did not run". Click a query there -> it opens in a new tab. Press Save, name it -> the tab takes the name; the left pane's "Saved queries" lists it; click it -> it opens. Sign in as another person: they see neither. "Clear my history" empties only yours |
| 184 | Explorer plain-word messages (#605): same deploy | In the Explorer, run `SELECT jobtitel FROM employee` (a typo) -> "“jobtitel” is not a column of employee. Did you mean “jobtitle”?"; run a query on another table -> "This tab queries ..., but the SQL reads ...". No "Binder Error", no "LINE 1", no file path anywhere. The Messages tab lists every run (and counts new errors). Maximise hides the editor; Collapse folds the results; Run opens them again |
| 185 | Explorer polish (#606): same deploy | Write two queries on two lines, highlight the second, press Ctrl+Shift+Enter (or Run selection) -> only that one runs. Try `SELECT CASE WHEN vacationhours >= 50 THEN 'high' ELSE 'low' END AS band, COUNT(*) FROM employee GROUP BY band` -> it runs (before: "not allowed: case"). Set Row limit to 100 -> at most 100 rows; reload -> still 100. Ctrl+S in the editor -> the Save dialog. The ? button lists the shortcuts |
| 186 | Editor colours (#607): same deploy | In the Explorer editor type `SELECT 'text', a <> b -- note` -- the string, the operator and the comment are clearly readable in light and in dark mode (before: a bright red string and pale grey operators) |
| 187 | OPTIONAL -- the Explorer on your source databases (#610): add `BYOD_EXPLORER_MODE=source` to `.env`, then `docker compose up -d` | The Explorer's toolbar says "Live source · 1 table · 30 s"; the navigator lists your discovered PostgreSQL / MySQL tables; a query returns live rows; `DELETE FROM <a table>` is refused ("Only SELECT queries can run here"); remove the line (or leave it empty) to go back to the landed copy. The open edition reads the source by default |
