# Lethe (working name)

**Prove your AI app forgot a user.**

When a user of an AI product says "delete my data", the app usually deletes
their account record. Copies live on in the vector database (embeddings can be
turned back into much of the original text), AI memory, LLM traces, test
datasets, files uploaded to the model provider, and backups. Most startups have
no map of where one user's data went, so they can't delete all of it, and they
can't prove it when a customer or regulator asks.

Lethe:

1. **Tracks** where each user's data is written across the AI stack, automatically
   for popular tools (LangChain, qdrant-client, Pinecone, OpenAI files, Mem0).
2. **Deletes** it everywhere with one call, then **re-checks every store** without
   trusting the delete call, and searches each store for copies nobody tracked.
   Slow stores are re-checked in the background; failed stores are retried.
3. **Proves** it with a **signed, chained receipt** anyone can verify offline. Receipts
   say honestly what can't be deleted on request (backups, a fine-tuned model) and
   when those copies expire.

It runs as a single server for one company, or **hosted for many companies**
(each with their own API keys, encrypted credentials and stores), with a
**dashboard**, a **background job queue** and **alerts**.

```
your app ── writes (auto-tracked) ──►  Lethe ledger: whose data is where (ids only, never data)
                                          │
"delete me" ──► deletion job ──►  per store: find untracked copies → delete → re-check → sweep
                  │  slow store?  re-checked in the background      failed store?  retried with backoff
                  ▼
           signed, chained receipt ──► user / customer / regulator     + webhook / email alert
```

## Try it (no external services needed)

```bash
cd lethe
python3 -m venv .venv && .venv/bin/pip install -e ".[dev]"
.venv/bin/lethe demo            # a full deletion walkthrough in the terminal
.venv/bin/lethe demo --serve    # the dashboard with sample data: http://127.0.0.1:8090/  (key: demo-key)
```

## What's been tested, and how

| What | How it was tested |
|---|---|
| Qdrant connector | **Live**, against a real Qdrant 1.15 server |
| Postgres / pgvector connector | **Live**, against real Postgres 16 + pgvector |
| Langfuse connector | **Live**, against a real self-hosted Langfuse v3 (deletes took 45-105 s to apply, hence background verification) |
| LangChain + qdrant-client auto-tracking | **Live**: real LangChain `QdrantVectorStore` and `qdrant-client` writing to real Qdrant, then deleted by Lethe |
| The whole ledger and job queue | Full test suite runs on **SQLite and on real Postgres** |
| Hosted mode with separate API and worker processes | **Live** smoke test on Postgres + Qdrant |
| Email alerts | Against a real local SMTP server |
| Dashboard | Real Chromium (Playwright): sign-in, every page, deletion flow, receipt check, phone width, no console/CSP errors |
| Pinecone, OpenAI Files, Mem0 connectors | Fake servers only. Live tests are written and run when keys are set (see below) |

Live testing found and fixed three real bugs that the fakes could not show: Langfuse's
asynchronous deletes, the standalone worker not seeing hosted tenants, and LangChain
writing UUIDs without dashes while Qdrant reports them with dashes.

## Connect an app

```python
from lethe.client import LetheClient
from lethe.autotrack import Tracker, track_langchain, track_qdrant, track_openai_files, SubjectMiddleware

tracker = Tracker.for_client(LetheClient("https://lethe.your-company.com", api_key="lk_..."))

vectorstore = track_langchain(QdrantVectorStore(...), tracker, store="doc-embeddings", subject_field="user_id")
qdrant = track_qdrant(QdrantClient(url=...), tracker, store="doc-embeddings", subject_field="user_id")
openai_client = track_openai_files(OpenAI(), tracker, store="openai-uploads")

# The user id comes from each record's metadata, or from the request:
app.add_middleware(SubjectMiddleware, get_subject=lambda scope: scope["state"].get("user_id"))
# or:  with tracker.subject(user_id): openai_client.files.create(...)

# When a user asks to be forgotten:
result = LetheClient(...).delete(user_id, reason="user request")
result["job"]["status"]   # completed | completed_with_exceptions | verifying | retrying | partial | failed
result["receipt"]         # signed proof, once the job is final
```

Tracking never blocks or breaks the app: writes are queued and sent in batches in
the background, retried if Lethe is unreachable. For an app's own stores, use the
`@tracker.tracks(...)` decorator or call `LetheClient.track(...)`.

## Supported stores

| Type | What it covers | Re-check by id | Find untracked copies |
|---|---|---|---|
| `qdrant` | Qdrant collections | yes | yes (payload field; nested like `metadata.user_id` for LangChain) |
| `pinecone` | Pinecone indexes | yes | yes, if ids start with the user id |
| `postgres` | any Postgres table, incl. pgvector / Supabase | yes | yes (subject column) |
| `sqlite` | SQLite tables (single-server only) | yes | yes |
| `mem0` | Mem0 user memory | yes | yes (user_id) |
| `langfuse` | Langfuse LLM traces | yes | yes (trace userId) |
| `openai_files` | files uploaded to OpenAI, and vector-store attachments | yes | no |
| `webhook` | anything else: you implement 2 to 4 small endpoints; requests are HMAC-signed | optional | optional |
| `manual` | backups, provider log retention, fine-tuned models: listed as exceptions with expiry dates | | |

Each store gets a **proof level**: `proven` (re-checked by id and swept for untracked
copies), `verified` (re-checked by id), `unverified` (delete call only) or `manual`.

## Deletion jobs, retries and alerts

* A deletion runs its first pass immediately (or is queued with `wait: false`).
* Stores that delete eventually (Langfuse, Pinecone serverless) get
  `verify_window_seconds`: they are re-checked in the background instead of
  holding the request open.
* Stores that fail or keep data are retried with backoff (`jobs.max_attempts`,
  `jobs.retry_backoff_seconds`). Counts stay cumulative across passes.
* The receipt is issued once the outcome is final, and says `partial` or
  `failed` honestly if something could not be deleted.
* The user id is needed while a job runs; it is stored encrypted on the job and
  erased when the job finishes.
* Alerts (`notify` per tenant): an HMAC-signed webhook and/or email via SMTP,
  filtered by outcome (e.g. only `partial` and `failed`).
* Retention runs daily: tracked records older than their store's `retention_days` are deleted.

## Running it

**Single server** (one company, config file):

```bash
.venv/bin/lethe serve --config config/lethe.local.yaml     # works with no external services
cp config/lethe.example.yaml config/lethe.yaml              # reference config with every option
```

**Hosted** (many companies, Postgres, separate workers): see `config/lethe.hosted.yaml`
and `deploy/docker-compose.hosted.yml`.

```bash
export LETHE_DATABASE_URL=postgresql://...   LETHE_MASTER_KEY=...   LETHE_ADMIN_KEY=...
lethe serve --config config/lethe.hosted.yaml     # API (+ dashboard)
lethe worker --config config/lethe.hosted.yaml    # one or more background workers
```

Then, as the operator:

```bash
curl -X POST $LETHE/admin/tenants -H "X-Lethe-Admin-Key: $LETHE_ADMIN_KEY" -d '{"id":"acme-ai","name":"Acme AI"}'
# -> {"api_key": "lk_..."}   (shown once; only a hash is stored)
```

and each company configures itself (or uses the dashboard's Settings page):

```bash
curl -X PUT $LETHE/v1/config/secrets/qdrant-key -H "X-Lethe-Key: lk_..." -d '{"value":"..."}'
curl -X PUT $LETHE/v1/config/stores/doc-embeddings -H "X-Lethe-Key: lk_..." \
     -d '{"type":"qdrant","url":"https://xyz.qdrant.io:6333","collection":"docs","api_key_secret":"qdrant-key","subject_field":"user_id"}'
```

### Hosted-mode security

* API keys are random 256-bit values stored only as SHA-256 hashes; revocable per key.
* Store credentials are encrypted with the master key, never returned by any API,
  and referenced by name (`api_key_secret: qdrant-key`).
* Hosted stores can't touch the server: no `*_env` or file-path options, no
  sqlite/memory stores.
* **SSRF protection**: every URL and Postgres host must be https and resolve only to
  public addresses, checked when the store is saved *and* when a connection is made
  (so a DNS name can't be repointed at internal machines later).
* Tenants are isolated in every query; receipts chain per tenant.
* The dashboard runs under a strict Content-Security-Policy and renders all data as text.

## Verify a receipt (anyone, offline)

```bash
curl $LETHE/v1/public-key        # publish this key, e.g. on your trust page
lethe verify-receipt receipt.json --public-key issuer.pem
```

Receipts contain counts and outcomes only, never record ids or data, and a hash
of the user id instead of the id. Lethe's own database never stores raw user ids.

## API

Tenant routes need `X-Lethe-Key`; admin routes need `X-Lethe-Admin-Key`. User ids go
in request bodies, never in URLs, so they don't land in access logs.

| Method | Path | Purpose |
|---|---|---|
| POST | `/v1/track`, `/v1/track/batch` | record writes |
| POST | `/v1/subjects/map` | where a user's data is (`discover: true` also searches each store live) |
| POST | `/v1/deletions` | delete a user everywhere (`dry_run`, `wait`) → job + receipt; 202 while still running |
| GET | `/v1/deletions`, `/v1/deletions/{id}`, `/v1/deletions/{id}/receipt` | jobs and receipts |
| GET | `/v1/receipts` | all receipts, with a chain-integrity check |
| POST | `/v1/receipts/verify` | check a receipt (public) |
| GET | `/v1/public-key` | receipt-signing public key (public) |
| GET | `/v1/coverage` | per-store proof level and warnings |
| POST/GET | `/v1/retention/run`, `/v1/retention/runs` | retention |
| GET/PUT/DELETE | `/v1/config`, `/v1/config/stores/{name}`, `/v1/config/secrets/{name}`, `/v1/config/notify` | self-service settings (hosted tenants) |
| POST/GET/PATCH/DELETE | `/admin/tenants`, `/admin/tenants/{id}`, `/admin/tenants/{id}/keys[/{prefix}]` | operator: tenants and keys |
| GET | `/dashboard/` | the web dashboard |

## Tests

```bash
.venv/bin/pytest                                                   # unit tests (SQLite)
LETHE_TEST_DATABASE_URL=postgresql://... .venv/bin/pytest          # same suite on Postgres

docker compose -f live/docker-compose.yml up -d && live/bootstrap.sh   # real Qdrant, Postgres, Langfuse
source live/env.sh && .venv/bin/pytest tests/live                      # live tests

lethe demo --serve --port 8095 &                                       # browser test of the dashboard
BASE_URL=http://127.0.0.1:8095 node tests/e2e/dashboard.e2e.mjs        # needs Node + Playwright
```

Live tests for Pinecone, OpenAI and Mem0 run when `LETHE_LIVE_PINECONE_API_KEY` +
`LETHE_LIVE_PINECONE_HOST`, `LETHE_LIVE_OPENAI_API_KEY` or `LETHE_LIVE_MEM0_API_KEY`
are set; they create uniquely named data and clean up after themselves.

## Code layout

```
src/lethe/
  engine.py        deletion jobs: passes, background verification, retries, receipts; retention; coverage
  worker.py        background worker (in the server or `lethe worker`)
  autotrack.py     wrappers for LangChain, qdrant-client, Pinecone, OpenAI, Mem0; batching tracker; middleware
  connectors/      one connector per kind of store (base.py defines the contract)
  registry.py      tenants: config file + hosted (DB), keys, encrypted secrets, hosted rules
  netguard.py      SSRF protection for hosted tenants
  ledger.py, db.py the ledger on SQLite or Postgres
  receipts.py      Ed25519 signing, verification, hash chain
  notify.py        webhook and email alerts
  crypto.py        master-key encryption (subject ids in flight, tenant secrets)
  app.py           HTTP API + dashboard          runtime.py   wires everything the same way everywhere
  dashboard/       the web dashboard (plain HTML/CSS/JS)
tests/             unit tests (fakes.py: fake services), live/ (real services), e2e/ (browser)
live/              docker-compose for the live-test services
deploy/            docker-compose for hosted deployment
```

## Known limits and next steps

1. Live-test Pinecone, OpenAI Files and Mem0 with real accounts.
2. Build and run the Docker images in CI (this sandbox could not pull base images).
3. SSRF: pin the resolved IP for the connection itself to fully close DNS rebinding.
4. Scale: a Postgres connection pool; per-tenant rate limits.
5. More stores: Weaviate, Chroma, Elasticsearch, S3/GCS, Redis, Zep, LangSmith, Anthropic Files.
6. Shared records (one document owned by a whole workspace) and deleting a whole
   B2B customer in one job.
7. Receipt-signing key rotation; dashboard sign-in for operators (admin view across tenants).
8. Connect to `../ai-firewall`, which sees every prompt and could track what reaches
   the model provider automatically.
