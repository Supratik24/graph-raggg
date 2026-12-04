from __future__ import annotations

import hmac
import logging
import threading
from typing import Any

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from app.config import settings
from app.graph.build import build_knowledge_base

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/ingest", tags=["ingest"])

# One build at a time: it is slow, paid (OpenAI) and rewrites the index.
_build_lock = threading.Lock()


class IngestRequest(BaseModel):
    clear: bool = False
    extract: bool = Field(
        default=True,
        description="Run LLM entity/relation extraction on prose sources (costs OpenAI tokens).",
    )
    max_units: int | None = Field(default=None, ge=1, description="Cap prose units (for trials).")


class IngestResponse(BaseModel):
    model_config = ConfigDict(extra="allow")

    message: str | None = None


@router.post("/", response_model=IngestResponse)
def ingest_endpoint(
    body: IngestRequest,
    x_ingest_token: str | None = Header(default=None, alias="X-Ingest-Token"),
):
    # Fail closed: with no INGEST_TOKEN configured the endpoint is disabled,
    # because it can wipe the vector store and trigger paid embedding calls.
    if not settings.ingest_token:
        raise HTTPException(status_code=503, detail="Ingest is disabled")
    if not x_ingest_token or not hmac.compare_digest(
        x_ingest_token.encode(), settings.ingest_token.encode()
    ):
        raise HTTPException(status_code=401, detail="Invalid or missing ingest token")

    if not _build_lock.acquire(blocking=False):
        raise HTTPException(status_code=409, detail="An ingest is already running")
    try:
        result: dict[str, Any] = build_knowledge_base(
            clear=body.clear, extract=body.extract, max_units=body.max_units
        )
    except FileNotFoundError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:
        logger.exception("ingest failed")
        raise HTTPException(status_code=500, detail="Ingest failed") from e
    finally:
        _build_lock.release()

    return IngestResponse(**result)
