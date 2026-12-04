from __future__ import annotations

import re
from collections.abc import Iterator
from typing import Any

from app.llm.tasks import run_rag_answer_agent, stream_rag_answer_agent


class AnswerService:
    def answer(
        self,
        messages: list[dict[str, Any]],
        session_summary: str | None,
        context: str,
        language: str | None,
        supplement: str | None,
        extras: dict[str, Any] | None = None,
    ) -> str:
        answer = run_rag_answer_agent(
            messages,
            session_summary,
            context,
            language,
            supplement_block=supplement,
            extras=extras,
        )
        return ensure_citation(answer, context)

    def stream(
        self,
        messages: list[dict[str, Any]],
        session_summary: str | None,
        context: str,
        language: str | None,
        supplement: str | None,
        extras: dict[str, Any] | None = None,
    ) -> Iterator[str]:
        """Text deltas; the caller applies `ensure_citation` to the joined text."""
        return stream_rag_answer_agent(
            messages, session_summary, context, language, supplement_block=supplement, extras=extras
        )


def ensure_citation(answer: str, context: str) -> str:
    if not context.strip() or "[" in answer:
        return answer
    return f"{answer.rstrip()}\n\nSource: [1]"


_FOLLOWUPS_RE = re.compile(r"(?:^|\n)\s*\**\s*Follow-?ups?\s*:\**\s*(.+?)\s*$", re.I | re.S)


def split_followups(answer: str) -> tuple[str, list[str]]:
    """Separate a trailing 'Follow-ups: a | b | c' line from the answer text."""
    m = _FOLLOWUPS_RE.search(answer or "")
    if not m or "\n\n" in m.group(1):
        return answer, []
    items = [
        re.sub(r"^[-•\d.\s]+", "", x).strip(" \"'*")
        for x in re.split(r"\s*\|\s*|\n", m.group(1))
    ]
    items = [x for x in items if 3 <= len(x) <= 140][:3]
    return answer[: m.start()].rstrip(), items
