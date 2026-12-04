from __future__ import annotations

from openai import OpenAI, OpenAIError

from app.cache.embed_cache import get_cached_embedding, set_cached_embedding
from app.config import settings

_client: OpenAI | None = None
# OpenAI allows up to 2048 inputs per request; stay well under the token limit too.
_MAX_BATCH = 96


def _get_client() -> OpenAI:
    global _client
    if not settings.openai_api_key:
        raise ValueError("OPENAI_API_KEY is not set")
    if _client is None:
        _client = OpenAI(api_key=settings.openai_api_key, max_retries=3, timeout=60.0)
    return _client


def embed_texts(texts: list[str], batch_size: int = _MAX_BATCH) -> list[list[float]]:
    if not texts:
        return []
    client = _get_client()
    size = max(1, min(batch_size, _MAX_BATCH))
    out: list[list[float]] = []
    for start in range(0, len(texts), size):
        # The API rejects empty strings.
        batch = [t if t.strip() else " " for t in texts[start : start + size]]
        try:
            resp = client.embeddings.create(model=settings.embedding_model, input=batch)
        except OpenAIError as e:
            raise ValueError(f"Embedding request failed: {e.__class__.__name__}") from e
        out.extend(d.embedding for d in sorted(resp.data, key=lambda d: d.index))
    return out


def embed_query(text: str) -> list[float]:
    cached = get_cached_embedding(text)
    if cached is not None:
        return cached
    vec = embed_texts([text])[0]
    set_cached_embedding(text, vec)
    return vec
