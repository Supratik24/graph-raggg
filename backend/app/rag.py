from __future__ import annotations

from typing import Any

from app.config import settings
from app.graph.retrieve import graph_retrieve
from app.llm.tasks import run_rag_answer_agent
from app.services.answer_service import ensure_citation
from app.services.topic_guard import is_ayurveda_related, off_topic_response


def _last_user_message(messages: list[dict[str, Any]]) -> str:
    for m in reversed(messages):
        if m.get("role") == "user":
            c = m.get("content")
            return c if isinstance(c, str) else ""
    return ""


def retrieve_context(
    query: str, top_k: int | None = None, session_id: str | None = None
) -> tuple[str, list[dict[str, Any]]]:
    return graph_retrieve([query], session_id, top_k)


def retrieve_context_merged(
    primary_query: str,
    secondary_query: str | None,
    top_k: int | None = None,
    session_id: str | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    """Session question + (optional) upload-derived query, one hybrid retrieval."""
    return graph_retrieve([primary_query, secondary_query or ""], session_id, top_k)


def chat_with_rag(
    messages: list[dict[str, Any]],
    language: str | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    if not settings.openai_api_key:
        raise ValueError("OPENAI_API_KEY is not set")

    user_q = _last_user_message(messages)
    if not is_ayurveda_related(user_q):
        return off_topic_response(), []
    context, sources = retrieve_context(user_q)
    answer = run_rag_answer_agent(messages, None, context, language)
    return ensure_citation(answer, context), sources
