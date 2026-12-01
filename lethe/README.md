# Lethe (working name)

**Prove your AI app forgot a user.**

When a user of an AI product says "delete my data", the app usually deletes
their account record. Copies live on in the vector database (embeddings can be
turned back into much of the original text), AI memory, LLM traces, test
datasets, files uploaded to the model provider, and backups. Most startups have
no map of where one user's data went, so they can't delete all of it, and they
can't prove it when a customer or regulator asks.

Lethe does three things:

1. **Tracks** where each user's data is written across the AI stack, which
   gives a live map of "user 42's data is in these 7 places".
2. **Deletes** it everywhere with one call, then **re-checks every store** to
   confirm it's actually gone, without trusting the delete call. It also searches
   each store for copies the app forgot to track.
3. **Proves** it with a **signed receipt** that anyone can verify offline with a
   public key. Receipts are chained so none can be dropped or edited unnoticed.
   They list honestly what can't be deleted on request (backups, a model
   fine-tuned on the data) and when those copies expire.

```
your app ── track(user, store, ids) ──►  Lethe ledger (who's data is where; ids only, never data)
                                            │
user: "delete me" ── delete(user) ──►  for each store:  find untracked copies → delete → re-check → sweep again
                                            │
                                            └──►  signed, chained receipt  ──►  user / customer / regulator
```

## Try it (no external services needed)

```bash
cd lethe
python3 -m venv .venv && .venv/bin/pip install -e ".[dev]"
.venv/bin/lethe demo
```

The demo sets up an AI app with a vector store, AI memory, traces, a SQL table,
backups and a fine-tuned model, then deletes one user. It shows the untracked
copy that discovery found, the per-store proof, the signed receipt, a forged
receipt being rejected, the other user's data untouched, and the coverage report.

## Supported stores

| Type | What it covers | Delete | Re-check by id | Find untracked copies |
|---|---|---|---|---|
| `qdrant` | Qdrant collections | yes | yes | yes (payload field) |
| `pinecone` | Pinecone indexes | yes | yes | yes, if ids start with the user id |
| `postgres` | any Postgres table, incl. pgvector / Supabase | yes | yes | yes (subject column) |
| `sqlite` | SQLite tables | yes | yes | yes (subject column) |
| `mem0` | Mem0 user memory | yes | yes | yes (user_id) |
| `langfuse` | Langfuse LLM traces | yes | yes | yes (trace userId) |
| `openai_files` | files uploaded to OpenAI, and vector-store attachments | yes | yes | no |
| `webhook` | anything else: you implement 2 to 4 small endpoints, requests are HMAC-signed | yes | optional | optional |
| `manual` | backups, provider log retention, fine-tuned models | no: listed as exceptions with expiry dates | | |
| `memory` | in-process store for tests and the demo | yes | yes | yes |

Each store gets a **proof level** shown on receipts and in the coverage report:
`proven` (re-checked by id and swept for untracked copies), `verified` (re-checked
by id), `unverified` (delete call only), or `manual`.

> The Qdrant, Pinecone, Mem0, Langfuse and OpenAI connectors follow each
> service's public REST API and are tested against fake servers in `tests/fakes.py`.
> They have **not yet been run against the live services**; do that before relying on them.

## Run the server

```bash
.venv/bin/lethe serve --config config/lethe.local.yaml       # runs locally, no external services
cp config/lethe.example.yaml config/lethe.yaml                 # reference config with every connector
```

Or with Docker: `docker build -t lethe . && docker run -p 8090:8090 -v $PWD/config:/config lethe`

### In the app

```python
from lethe.client import LetheClient

lethe = LetheClient("http://localhost:8090", api_key="...")

# Wherever user data is written. tag() adds {"subject_id": ...} so copies can be found
# even if a track() call is ever missed.
qdrant.upsert("documents", points=[PointStruct(id=pid, vector=vec, payload={**meta, **lethe.tag(user_id)})])
lethe.track(user_id, store="doc-embeddings", record_ids=[pid], kind="embedding")

# When the user asks to be forgotten:
result = lethe.delete(user_id, reason="user request")
result["job"]["status"]   # completed | completed_with_exceptions | partial | failed
result["receipt"]         # signed proof; hand it to the user or customer
```

Partial deletions (a store was down, or kept data after claiming to delete it)
are reported as such and stay owed in the ledger. Running the deletion again
picks up where it left off.

### Verify a receipt (anyone, offline)

```bash
curl localhost:8090/v1/public-key        # publish this key, e.g. on your trust page
lethe verify-receipt receipt.json --public-key issuer.pem
```

Receipts contain counts and outcomes only, never record ids or data, and a
hash of the user id instead of the id itself. Lethe's own database never
stores raw user ids either.

## API

All `/v1` routes except `public-key` and `receipts/verify` need the `X-Lethe-Key` header.
User ids go in request bodies, never in URLs, so they don't land in access logs.

| Method | Path | Purpose |
|---|---|---|
| POST | `/v1/track` | record that a user's data was written to a store |
| POST | `/v1/subjects/map` | where a user's data is (`discover: true` also searches each store live) |
| POST | `/v1/deletions` | delete a user everywhere (`dry_run: true` to preview) → job + receipt |
| GET | `/v1/deletions`, `/v1/deletions/{id}`, `/v1/deletions/{id}/receipt` | job history and receipts |
| GET | `/v1/receipts` | all receipts, with a chain-integrity check |
| POST | `/v1/receipts/verify` | check a receipt (public); pass `subject_id` to confirm it's about that user |
| GET | `/v1/public-key` | the receipt-signing public key (public) |
| POST | `/v1/retention/run` | delete tracked records past their store's retention period |
| GET | `/v1/coverage` | per-store proof level and plain-language warnings |

## Code layout

```
src/lethe/
  engine.py        deletion → verification → sweep, retention, coverage, data map
  connectors/      one connector per kind of store (base.py defines the contract)
  ledger.py        SQLite: where data was written, jobs, receipts
  receipts.py      Ed25519 signing, verification, hash chain
  app.py           HTTP API          client.py   Python client for apps
  config.py        tenants and stores from YAML
  demo.py          the `lethe demo` walkthrough
tests/             pytest suite; fakes.py holds the fake services
```

To add a store: subclass `Connector` (or `HTTPConnector`), implement `delete`
and ideally `verify` / `discover`, and register it in `connectors/__init__.py`.

## Tests

```bash
.venv/bin/pytest
```

## Roadmap

1. Run every connector against the live services; add Weaviate, Chroma,
   Elasticsearch/OpenSearch, S3/GCS, Redis, Zep, LangSmith, Helicone, Anthropic Files.
2. Background job queue with retries and webhooks/email when a deletion completes or stalls.
3. Auto-tracking wrappers for popular SDKs (Qdrant, Pinecone, LangChain, LlamaIndex),
   so writes are tracked without explicit `track()` calls.
4. Dashboard: data map per user, coverage, receipts, overdue retention.
5. Shared records (one document owned by a whole workspace), and deleting a
   whole B2B customer (all of their users) in one job.
6. Postgres ledger and hashed API keys for the hosted multi-tenant version;
   key rotation for receipt signing.
7. Connect to the AI firewall in `../ai-firewall`, which sees every prompt and
   could track what reaches the model provider automatically.
