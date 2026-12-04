from typing import Any, Literal

import logging

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from app import rag
from app.services.auth import AuthUser, require_user

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/chat", tags=["chat"])


class ChatMessage(BaseModel):
    # No "system" role: clients must not be able to inject system prompts.
    role: Literal["user", "assistant"]
    content: str = Field(max_length=8000)


class ChatRequest(BaseModel):
    messages: list[ChatMessage] = Field(min_length=1, max_length=30)
    language: str | None = None


class SourceItem(BaseModel):
    rank: int
    source: str
    source_type: str | None = None
    snippet: str


class ChatResponse(BaseModel):
    answer: str
    sources: list[SourceItem]


@router.post("/", response_model=ChatResponse)
def chat_endpoint(
    body: ChatRequest,
    _user: AuthUser = Depends(require_user),
):
    msgs: list[dict[str, Any]] = [m.model_dump() for m in body.messages]
    try:
        answer, sources = rag.chat_with_rag(msgs, language=body.language)
    except ValueError as e:
        raise HTTPException(status_code=503, detail=str(e)) from e
    except Exception as e:
        logger.exception("chat failed")
        raise HTTPException(status_code=500, detail="Chat failed") from e

    return ChatResponse(
        answer=answer,
        sources=[SourceItem(**s) for s in sources],
    )
