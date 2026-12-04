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

    def retrieve_with_quality(
        self,
        primary_query: str,
        secondary_query: str | None,
        session_id: str | None = None,
        extra_queries: list[str] | None = None,
    ) -> tuple[str, list[dict[str, Any]], str, list[str]]:
        """(context, sources, quality, suggestions); quality is 'strong' | 'weak' | 'none'.

        ``primary_query`` should be the English form; ``extra_queries`` (e.g. the user's
        original native-language text) are searched too, but never lower the quality.
        """
        r = retrieve_detailed(
            [primary_query, *(extra_queries or []), secondary_query or ""], session_id
        )
        return r.context, r.sources, r.quality, r.suggestions
