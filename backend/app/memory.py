from __future__ import annotations

import re
from typing import Protocol

from app.config import settings
from app.models.chat import ChatSession
from app.services.chat_memory import _render, _split, update_summary


def _memory_lines(text: str) -> list[str]:
    return [
        re.sub(r"\s+", " ", line).strip(" -")
        for line in (text or "").splitlines()
        if re.sub(r"\s+", " ", line).strip(" -")
    ]


class MemoryStore(Protocol):
    def get_summary(self, session: ChatSession) -> str | None:
        ...

    def merge_summary_delta(self, session: ChatSession, delta: str) -> str | None:
        ...


class PostgresSummaryMemoryStore:
    def get_summary(self, session: ChatSession) -> str | None:
        return session.summary_text

    def merge_summary_delta(self, session: ChatSession, delta: str) -> str | None:
        """Add free-text memory lines; typed lines (Focus/Fact/Pref/Recent) are preserved."""
        parts = _split(session.summary_text)
        new_lines = _memory_lines(delta or "")
        if not new_lines:
            return session.summary_text
        known = {x.lower() for k in parts for x in parts[k]}
        for line in new_lines:
            if line.lower() in known:
                continue
            known.add(line.lower())
            parts["prefs" if "prefer" in line.lower() else "other"].append(line)
        session.summary_text = _render(parts, settings.session_summary_max_chars) or None
        return session.summary_text

    def remember_turn(
        self,
        session: ChatSession,
        user_content: str,
        assistant_answer: str,
    ) -> str | None:
        """Fold a finished turn into the bounded summary (focus entities, user facts, recent digest)."""
        session.summary_text = update_summary(
            session.summary_text, user_content, assistant_answer
        )
        return session.summary_text


def get_memory_store() -> MemoryStore:
    return PostgresSummaryMemoryStore()
