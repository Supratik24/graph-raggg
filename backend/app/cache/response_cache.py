"""Redis-backed answer and retrieval caches for the chat flow (fail-open).

Two caches, both optional and both safe to lose:

* **response cache** - the final answer for a context-free question (no uploads, no
  personal facts / Prakriti, no web verification, no safety caution). Shared across
  users because nothing user specific can have influenced it.
* **retrieval cache** - ``(context, sources, quality, suggestions)`` for a search with no
  upload context. Never stores a result that contains a private upload passage.

Keys carry everything that changes the output: normalised query, language, chat model,
answer-prompt hash, search mode and a *knowledge-base version* (graph file mtime/size),
so rebuilding the index invalidates old entries by itself; ``clear_caches()`` also
deletes them eagerly. Any Redis error is a miss; the chat flow never depends on it.
Logs carry a short key hash only, never question text.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from typing import Any

from app.config import settings

logger = logging.getLogger(__name__)

RESPONSE_PREFIX = "rc:v1:"
RETRIEVAL_PREFIX = "rt:v1:"
_RETRY_AFTER_SECONDS = 60.0

_client: Any | None = None
_failed_at: float | None = None


def _get_client():
    global _client, _failed_at
    if not settings.redis_url:
        return None
    if _client is not None:
        return _client
    if _failed_at is not None and time.monotonic() - _failed_at < _RETRY_AFTER_SECONDS:
        return None
    try:
        import redis

        c = redis.from_url(
            settings.redis_url,
            decode_responses=True,
            socket_connect_timeout=2,
            socket_timeout=2,
            health_check_interval=30,
        )
        c.ping()
        _client, _failed_at = c, None
        return c
    except Exception as exc:
        logger.warning("Redis unavailable (%s); response cache disabled", exc.__class__.__name__)
        _failed_at = time.monotonic()
        return None


def reset_client() -> None:
    """Forget the connection (tests, config reload)."""
    global _client, _failed_at
    _client, _failed_at = None, None


# --------------------------------------------------------------------------
# keys
# --------------------------------------------------------------------------
def normalize_query(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s]", " ", (text or "").lower())).strip()


def kb_version() -> str:
    """Changes whenever the knowledge graph / community reports are rebuilt."""
    parts: list[str] = []
    for path in (settings.graph_path, settings.graph_path.with_name("community_reports.json")):
        try:
            st = path.stat()
            parts.append(f"{st.st_mtime_ns}:{st.st_size}")
        except OSError:
            parts.append("none")
    return "|".join(parts)


def prompt_version() -> str:
    try:
        from app.llm.agents.rag_answer import PROMPT

        return hashlib.sha256(PROMPT.encode("utf-8")).hexdigest()[:10]
    except Exception:
        return "0"


def _digest(prefix: str, *parts: Any) -> str:
    raw = json.dumps(parts, ensure_ascii=False, separators=(",", ":"))
    return prefix + hashlib.sha256(raw.encode("utf-8")).hexdigest()


def response_key(query: str, lang: str) -> str:
    return _digest(
        RESPONSE_PREFIX,
        normalize_query(query),
        lang or "en",
        settings.openai_chat_model,
        prompt_version(),
        settings.search_mode,
        kb_version(),
    )


def retrieval_key(primary: str, extra: list[str] | None) -> str:
    return _digest(
        RETRIEVAL_PREFIX,
        normalize_query(primary),
        [normalize_query(x) for x in (extra or []) if x],
        settings.search_mode,
        settings.embedding_model,
        kb_version(),
    )


# --------------------------------------------------------------------------
# eligibility
# --------------------------------------------------------------------------
def has_private_sources(sources: list[dict[str, Any]] | None) -> bool:
    return any((s or {}).get("source_type") == "upload" for s in sources or [])


def context_free(state: dict[str, Any]) -> bool:
    """True when nothing about *this user or request* can have shaped the answer."""
    extras = state.get("extras") or {}
    return not (
        state.get("uploads")
        or state.get("supplement_parts")
        or state.get("needs_verification")
        or state.get("preamble")
        or extras.get("user_facts")
        or extras.get("prakriti")
        or extras.get("caution")
    )


def can_store_answer(state: dict[str, Any]) -> bool:
    return (
        context_free(state)
        and state.get("reply_kind") in ("", None, "answer")
        and state.get("retrieval_quality") in ("strong", "weak")
        and bool((state.get("answer") or "").strip())
        and not has_private_sources(state.get("sources"))
    )


# --------------------------------------------------------------------------
# storage
# --------------------------------------------------------------------------
def _get(key: str) -> dict[str, Any] | None:
    r = _get_client()
    if r is None:
        return None
    try:
        raw = r.get(key)
        return json.loads(raw) if raw else None
    except Exception as exc:
        logger.debug("cache get failed: %s", exc.__class__.__name__)
        return None


def _set(key: str, value: dict[str, Any], ttl: int) -> bool:
    r = _get_client()
    if r is None or ttl <= 0:
        return False
    try:
        raw = json.dumps(value, ensure_ascii=False)
        if len(raw.encode("utf-8")) > settings.cache_max_value_bytes:
            return False
        r.setex(key, ttl, raw)
        return True
    except Exception as exc:
        logger.debug("cache set failed: %s", exc.__class__.__name__)
        return False


def get_response(query: str, lang: str) -> dict[str, Any] | None:
    if not settings.response_cache_enabled:
        return None
    key = response_key(query, lang)
    hit = _get(key)
    logger.info("response cache %s %s", "hit" if hit else "miss", key[-8:])
    return hit


def put_response(query: str, lang: str, state: dict[str, Any]) -> bool:
    if not settings.response_cache_enabled or not can_store_answer(state):
        return False
    value = {
        "answer": state["answer"],
        "sources": state.get("sources") or [],
        "followups": state.get("followups") or [],
        "quality": state.get("retrieval_quality"),
        "suggestions": state.get("suggestions") or [],
    }
    ok = _set(response_key(query, lang), value, settings.response_cache_ttl_seconds)
    if ok:
        logger.info("response cache store %s", response_key(query, lang)[-8:])
    return ok


def get_retrieval(primary: str, extra: list[str] | None) -> tuple[str, list[dict[str, Any]], str, list[str]] | None:
    if not settings.response_cache_enabled:
        return None
    hit = _get(retrieval_key(primary, extra))
    if not hit:
        return None
    return hit["context"], hit["sources"], hit["quality"], hit["suggestions"]


def put_retrieval(
    primary: str,
    extra: list[str] | None,
    context: str,
    sources: list[dict[str, Any]],
    quality: str,
    suggestions: list[str],
) -> bool:
    if not settings.response_cache_enabled or has_private_sources(sources) or not context.strip():
        return False
    return _set(
        retrieval_key(primary, extra),
        {"context": context, "sources": sources, "quality": quality, "suggestions": suggestions},
        settings.retrieval_cache_ttl_seconds,
    )


def clear_caches() -> int:
    """Delete every response/retrieval entry (called after the knowledge base is rebuilt)."""
    r = _get_client()
    if r is None:
        return 0
    removed = 0
    try:
        for prefix in (RESPONSE_PREFIX, RETRIEVAL_PREFIX):
            keys = list(r.scan_iter(match=f"{prefix}*", count=500))
            if keys:
                removed += int(r.delete(*keys) or 0)
        logger.info("cleared %d cached chat entries", removed)
    except Exception as exc:
        logger.warning("cache clear failed: %s", exc.__class__.__name__)
    return removed


def chunk_text(text: str, size: int | None = None) -> list[str]:
    """Split an answer into small pieces (on whitespace) for a ChatGPT-style replay."""
    size = size or settings.cache_stream_chunk_chars
    pieces = re.findall(r"\S+\s*|\s+", text)
    out: list[str] = []
    cur = ""
    for p in pieces:
        if cur and len(cur) + len(p) > size:
            out.append(cur)
            cur = ""
        cur += p
    if cur:
        out.append(cur)
    return out
