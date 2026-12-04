from __future__ import annotations

from typing import Any

from app.llm.tasks import run_session_query_agent
from app.services import chat_memory
from app.services.chat_models import RetrievalPlan

QUERY_PRONOUNS = {
    "it",
    "this",
    "that",
    "they",
    "them",
    "these",
    "those",
    "he",
    "she",
    "its",
    "unka",
    "iske",
    "iska",
    "yeh",
    "ye",
    "woh",
    "uska",
}


def should_plan_retrieval_query(
    messages: list[dict[str, Any]],
    session_summary: str | None,
    latest_user_content: str,
) -> bool:
    prior_turns = [
        m
        for m in messages[:-1]
        if m.get("role") in ("user", "assistant") and str(m.get("content") or "").strip()
    ]
    if not prior_turns and not (session_summary or "").strip():
        return False
    words = {
        token.strip(".,!?;:()[]{}\"'").lower()
        for token in latest_user_content.split()
    }
    if words & QUERY_PRONOUNS:
        return True
    return bool((session_summary or "").strip() and len(latest_user_content) < 40)


class ChatPlanner:
    def build_plan(
        self,
        trimmed_messages: list[dict[str, Any]],
        session_summary: str | None,
        user_content: str,
    ) -> RetrievalPlan:
        """Self-contained retrieval query: rules + focus entities first, LLM only if needed."""
        prior = [
            m
            for m in trimmed_messages[:-1]
            if m.get("role") in ("user", "assistant") and str(m.get("content") or "").strip()
        ]
        has_prior = bool(prior) or bool((session_summary or "").strip())
        focus = chat_memory.focus_from_summary(session_summary)
        if not focus:  # older sessions: derive from the last few turns
            for m in reversed(prior[-4:]):
                focus = chat_memory.find_focus_entities(str(m.get("content") or ""))
                if focus:
                    break
        query, needs_llm = chat_memory.resolve_followup(user_content, focus, has_prior)
        if needs_llm and should_plan_retrieval_query(trimmed_messages, session_summary, user_content):
            llm_query, _delta = run_session_query_agent(
                trimmed_messages,
                session_summary,
                user_content,
            )
            query = llm_query or query
        # Durable memory is maintained by rules (chat_memory), so no summary_delta here.
        return RetrievalPlan(query=query, summary_delta="")
