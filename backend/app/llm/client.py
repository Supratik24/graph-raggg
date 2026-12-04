from __future__ import annotations

import logging
import re
import threading
from collections.abc import Iterator
from typing import Any

from openai import OpenAI, OpenAIError

from app.config import settings

logger = logging.getLogger(__name__)

_client: OpenAI | None = None
_client_key: tuple[str, object] | None = None
_lock = threading.Lock()


def _require_api_key() -> None:
    if not settings.openai_api_key:
        raise ValueError("OPENAI_API_KEY is not set")


def get_openai_client() -> OpenAI:
    """One shared client (connection pool) with retries and a hard timeout."""
    global _client, _client_key
    _require_api_key()
    with _lock:
        key = (settings.openai_api_key, OpenAI)
        if _client is None or _client_key != key:
            _client = OpenAI(
                api_key=settings.openai_api_key,
                max_retries=3,
                timeout=90.0,
            )
            _client_key = key
        return _client


# Reasoning-model families (gpt-5*, gpt-6*, o1/o3/o4...) only accept the default
# temperature and take `max_completion_tokens` (their hidden reasoning also
# counts against it, so callers' caps get headroom added).
_FIXED_TEMPERATURE = re.compile(r"^(gpt-[5-9](\.|-|$)|o\d)", re.IGNORECASE)
REASONING_HEADROOM_TOKENS = 4000


def is_reasoning_model(model: str) -> bool:
    return bool(_FIXED_TEMPERATURE.match((model or "").strip()))


def build_chat_kwargs(
    *,
    model: str,
    messages: list[dict[str, Any]],
    temperature: float | None,
    max_tokens: int | None = None,
    response_format: dict[str, str] | None = None,
    stream: bool = False,
) -> dict[str, Any]:
    """Map our uniform call shape onto what each model family accepts."""
    kwargs: dict[str, Any] = {"model": model, "messages": messages}
    reasoning = is_reasoning_model(model)
    if temperature is not None and not reasoning:
        kwargs["temperature"] = temperature
    if max_tokens is not None:
        kwargs["max_completion_tokens"] = max_tokens + (
            REASONING_HEADROOM_TOKENS if reasoning else 0
        )
    if reasoning and settings.openai_reasoning_effort:
        kwargs["reasoning_effort"] = settings.openai_reasoning_effort
    if response_format:
        kwargs["response_format"] = response_format
    if stream:
        kwargs["stream"] = True
    return kwargs


def complete_chat(
    *,
    model: str,
    messages: list[dict[str, Any]],
    temperature: float,
    response_format: dict[str, str] | None = None,
    max_tokens: int | None = None,
) -> str:
    kwargs = build_chat_kwargs(
        model=model,
        messages=messages,
        temperature=temperature,
        max_tokens=max_tokens,
        response_format=response_format,
    )
    client = get_openai_client()
    try:
        completion = client.chat.completions.create(**kwargs)
    except OpenAIError as e:
        logger.warning("LLM request failed: %s", e.__class__.__name__)
        raise ValueError(f"LLM request failed: {e.__class__.__name__}") from e
    return completion.choices[0].message.content or ""


def complete_json(
    *,
    model: str,
    messages: list[dict[str, Any]],
    temperature: float,
) -> str:
    return complete_chat(
        model=model,
        messages=messages,
        temperature=temperature,
        response_format={"type": "json_object"},
    )


def stream_chat(
    *,
    model: str,
    messages: list[dict[str, Any]],
    temperature: float,
) -> Iterator[str]:
    """Yield text deltas from a streamed chat completion.

    Closing the returned generator (client disconnect) closes the HTTP stream so
    the provider stops generating.
    """
    client = get_openai_client()
    try:
        stream = client.chat.completions.create(
            **build_chat_kwargs(
                model=model, messages=messages, temperature=temperature, stream=True
            )
        )
    except OpenAIError as e:
        logger.warning("LLM stream failed to start: %s", e.__class__.__name__)
        raise ValueError(f"LLM request failed: {e.__class__.__name__}") from e
    try:
        for chunk in stream:
            if not chunk.choices:
                continue
            delta = chunk.choices[0].delta.content
            if delta:  # first/last chunks carry '' or None (role / finish markers)
                yield delta
    except OpenAIError as e:
        logger.warning("LLM stream interrupted: %s", e.__class__.__name__)
        raise ValueError(f"LLM request failed: {e.__class__.__name__}") from e
    finally:
        close = getattr(stream, "close", None)
        if close:
            close()
