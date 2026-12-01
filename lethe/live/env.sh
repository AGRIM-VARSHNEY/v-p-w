# Environment for tests/live against the services in live/docker-compose.yml.
export LETHE_LIVE_QDRANT_URL=http://localhost:6333
export LETHE_LIVE_POSTGRES_DSN=postgresql://postgres:lethe@localhost:5432/postgres
export LETHE_LIVE_LANGFUSE_URL=http://localhost:3000
export LETHE_LIVE_LANGFUSE_PUBLIC_KEY=pk-lf-lethe-live
export LETHE_LIVE_LANGFUSE_SECRET_KEY=sk-lf-lethe-live
# Cloud-only services need real accounts; set these yourself:
#   LETHE_LIVE_PINECONE_API_KEY, LETHE_LIVE_PINECONE_HOST, LETHE_LIVE_OPENAI_API_KEY, LETHE_LIVE_MEM0_API_KEY
