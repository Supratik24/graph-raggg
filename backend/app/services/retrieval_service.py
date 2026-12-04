from __future__ import annotations

from typing import Any

from app.graph.retrieve import RetrievalResult, retrieve_detailed
from app.rag import retrieve_context_merged


class RetrievalService:
    def retrieve(
        self,
        primary_query: str,
        secondary_query: str | None,
        session_id: str | None = None,
    ) -> tuple[str, list[dict[str, Any]]]:
        return retrieve_context_merged(
            primary_query, secondary_query, session_id=session_id
        )

    def retrieve_detailed(
        self,
        primary_query: str,
        secondary_query: str | None,
        session_id: str | None = None,
        mode: str | None = None,
    ) -> RetrievalResult:
        """Like retrieve() but also reports which mode ('local'|'global') answered."""
        return retrieve_detailed(
            [primary_query, secondary_query or ""], session_id, mode=mode
        )
