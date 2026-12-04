import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.config import settings
from app.routers import chat, health, ingest, sessions, unsplash_intent, prakriti, voice

logging.basicConfig(level=logging.INFO)


@asynccontextmanager
async def lifespan(_: FastAPI):
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    settings.upload_dir.mkdir(parents=True, exist_ok=True)
    try:
        from app.db.session import init_db

        init_db()
    except Exception as e:
        logging.warning("Database init skipped or failed: %s", e)
    yield


app = FastAPI(title="Multilingual RAG API", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=[o.strip() for o in settings.cors_origins.split(",") if o.strip()],
    allow_credentials=True,
    allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "X-Ingest-Token"],
)

app.include_router(health.router)
app.include_router(chat.router)
app.include_router(ingest.router)
app.include_router(sessions.router)
app.include_router(unsplash_intent.router)
app.include_router(prakriti.router)
app.include_router(voice.router)


@app.get("/")
def root():
    return {"service": "multilingual-rag", "docs": "/docs"}
