# Backend

FastAPI RAG backend for Vaidya AI.

It handles Amazon Cognito auth (JWT verification), user-owned chat sessions, Chroma retrieval, OpenAI chat and vision agents, plant image detection, prescription or document uploads, Tavily verification, Postgres history, and optional Redis query caching.

## Setup

```powershell
cd backend
python -m venv .venv
.\.venv\Scripts\pip install -r requirements.txt
copy .env.example .env
```

Set these in `backend/.env`:

```env
DATABASE_URL=postgresql+psycopg://rag:rag@127.0.0.1:5432/ragchat
REDIS_URL=redis://127.0.0.1:6379/0
CHROMA_PATH=../vector_store
OPENAI_API_KEY=
COGNITO_USER_POOL_ID=
COGNITO_APP_CLIENT_ID=
# COGNITO_REGION=ap-southeast-2   (default)
# AWS_SECRET_NAME=vaidya/prod      (production: load secrets from AWS Secrets Manager)
```

## Run

```powershell
.\.venv\Scripts\uvicorn.exe app.main:app --host 127.0.0.1 --port 5500 --reload
```

If you use another port, update `NEXT_PUBLIC_API_BASE_URL` in `fronteend-1/.env.local`.

## Ingest

Ingest builds the knowledge graph and vector index from `data/` using the OpenAI
API (`OPENAI_API_KEY` required; it costs a small amount). Stop the API first
when re-ingesting: Chroma must not be written by two processes.

```powershell
.\.venv\Scripts\python -m app.ingest_cli --clear
```

In production this runs as a one-shot container, see `deploy/README.md`.

Flags: `--no-extract` builds only the deterministic herb graph (no LLM calls),
`--max-units N` limits LLM extraction to N text units (useful for a cheap trial run).

**Cost.** The herb graph and embeddings are cheap (well under $1). Extraction over the
full book and the community reports are the paid LLM steps: roughly one `EXTRACT_MODEL`
call per ~2,400-character unit plus up to `COMMUNITY_MAX_SUMMARIES` (default 120) report
calls. With `gpt-4o-mini` this is typically a few dollars at most; results are cached in
`extract_cache.jsonl`, so re-runs only pay for new or changed text. Check current OpenAI
pricing before a full run.

## Docker

From the repo root:

```powershell
docker compose up -d
```

Docker starts only Postgres and Redis (bound to localhost). Run ingest and the API from this folder.

Production (AWS, one EC2 box) uses `docker-compose.prod.yml`; see `deploy/README.md`.

## Routes

```text
GET  /health
POST /ingest/
GET  /sessions/
POST /sessions/
GET  /sessions/{id}/messages
GET  /sessions/{id}/uploads
POST /sessions/{id}/uploads
POST /sessions/{id}/chat/
```
