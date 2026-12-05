from __future__ import annotations

import json
import logging
import time
import uuid
from collections.abc import Iterator
from datetime import datetime
from typing import Any

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.cache.response_cache import chunk_text
from app.config import settings
from app.services.answer_service import ensure_citation, split_followups
from app.services.auth import AuthUser
from app.services.chat_agent_graph import ChatAgentGraph
from app.services.chat_models import message_to_response
from app.services.chat_repository import ChatRepository
from app.services.observability import new_trace_id


logger = logging.getLogger(__name__)

STOPPED_NOTE = "\n\n_(Response was stopped before it finished.)_"
GENERIC_ERROR = "The assistant is temporarily unavailable. Please try again."


def json_default(value: Any) -> str:
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def to_sse(event: str, data: dict[str, Any]) -> str:
    return f"event: {event}\ndata: {json.dumps(data, default=json_default, ensure_ascii=False)}\n\n"


def _turn_meta(state: dict[str, Any]) -> dict[str, Any]:
    """Additive client hints: how the turn was handled and how well the index covered it."""
    return {
        "kind": state.get("reply_kind") or "answer",  # answer | smalltalk | emergency | offtopic | no_info | ...
        "quality": state.get("retrieval_quality"),  # strong | weak | none | null
        "suggestions": state.get("suggestions") or [],  # nearest known topics when coverage is weak/none
        "language": state.get("lang"),
        "cached": bool(state.get("cached")),
    }


class ChatOrchestrator:
    def __init__(self) -> None:
        self.repo = ChatRepository()
        self.graph = ChatAgentGraph()

    def run_turn(
        self,
        db: Session,
        session_id: uuid.UUID,
        user_content: str,
        language: str | None,
        upload_ids: list[uuid.UUID] | None = None,
        auth_user: AuthUser | None = None,
    ) -> dict[str, Any]:
        trace_id = new_trace_id()
        user_content = user_content.strip()
        if not user_content:
            raise HTTPException(status_code=400, detail="Message content is empty")

        state = self.graph.invoke(
            {
                "db": db,
                "session_id": session_id,
                "user_content": user_content,
                "language": language,
                "upload_ids": upload_ids,
                "auth_user": auth_user,
                "trace_id": trace_id,
                "steps": [],
            }
        )

        return {
            "answer": state["answer"],
            "followups": state.get("followups", []),
            **_turn_meta(state),
            "sources": state["sources"],
            "retrieval_query": state["plan"].query,
            "trace_id": trace_id,
            "steps": state.get("steps", []),
            "user_message_id": str(state["user_row"].id),
            "assistant_message_id": str(state["assistant_row"].id),
            "session_title": state["session"].title,
            "user_message": message_to_response(state["user_row"]),
            "assistant_message": message_to_response(state["assistant_row"]),
        }

    def stream_turn(
        self,
        db: Session,
        session_id: uuid.UUID,
        user_content: str,
        language: str | None,
        upload_ids: list[uuid.UUID] | None = None,
        auth_user: AuthUser | None = None,
    ) -> Iterator[tuple[str, dict[str, Any]]]:
        """Run a turn, yielding (event, data) pairs: step*, sources, token*, [replace], done.

        On provider failure an `error` event is yielded instead of `done`. If the
        generator is closed early (client disconnect) or fails mid-answer, the text
        produced so far is saved with a note that it was cut short.
        """
        trace_id = new_trace_id()
        user_content = user_content.strip()
        if not user_content:
            raise HTTPException(status_code=400, detail="Message content is empty")

        pending: list[tuple[str, dict[str, Any]]] = []
        state: dict[str, Any] = {
            "db": db,
            "session_id": session_id,
            "user_content": user_content,
            "language": language,
            "upload_ids": upload_ids,
            "auth_user": auth_user,
            "trace_id": trace_id,
            "steps": [],
            "emit": lambda event, data: pending.append((event, data)),
        }

        def drain() -> Iterator[tuple[str, dict[str, Any]]]:
            while pending:
                yield pending.pop(0)

        parts: list[str] = []
        finished = False
        try:
            for _stage in self.graph.iter_prepare(state):  # type: ignore[arg-type]
                yield from drain()
            yield from drain()
            yield ("sources", {"sources": state.get("sources", [])})

            canned = state.get("answer")  # refusal / language preference
            if canned is not None:
                if state.get("cached"):  # replay like a live answer, in small paced pieces
                    delay = max(0, settings.cache_stream_delay_ms) / 1000
                    for piece in chunk_text(canned):
                        parts.append(piece)
                        yield ("token", {"text": piece})
                        if delay:
                            time.sleep(delay)
                else:
                    parts.append(canned)
                    yield ("token", {"text": canned})
                final = canned
            else:
                deltas = self.graph.begin_stream_answer(state)  # type: ignore[arg-type]
                yield from drain()
                try:
                    for delta in deltas:
                        parts.append(delta)
                        yield ("token", {"text": delta})
                finally:
                    close = getattr(deltas, "close", None)
                    if close:
                        close()
                streamed = "".join(parts)
                body, followups = split_followups(streamed)
                state["followups"] = followups
                final = ensure_citation(body, state.get("context", ""))
                if final != streamed:
                    yield ("replace", {"text": final})

            state["answer"] = final
            self.graph.finish_stream(state)  # type: ignore[arg-type]
            finished = True
            yield (
                "done",
                {
                    "answer": final,
                    "followups": state.get("followups", []),
                    **_turn_meta(state),
                    "retrieval_query": state["plan"].query,
                    "trace_id": trace_id,
                    "steps": state.get("steps", []),
                    "user_message_id": str(state["user_row"].id),
                    "assistant_message_id": str(state["assistant_row"].id),
                    "session_title": state["session"].title,
                    "user_message": message_to_response(state["user_row"]),
                    "assistant_message": message_to_response(state["assistant_row"]),
                },
            )
        except HTTPException as exc:
            # Stream already started, so a status code is no longer possible.
            yield ("error", {"message": str(exc.detail), "status": exc.status_code})
        except Exception as exc:  # noqa: BLE001 - never leak internals to the client
            logger.warning("chat stream failed: %s", exc.__class__.__name__, exc_info=True)
            yield ("error", {"message": GENERIC_ERROR})
        finally:
            if not finished and parts:
                note = "" if state.get("answer") is not None else STOPPED_NOTE
                self.graph.persist_partial(state, "".join(parts) + note)  # type: ignore[arg-type]
