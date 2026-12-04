"""Chat streaming: SSE endpoint, orchestrator event order, persistence, disconnects."""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.llm import client as llm_client
from app.routers import sessions as sessions_router
from app.services import chat_agent_graph as graph_mod
from app.services.auth import AuthUser, require_user
from app.services.chat_agent_graph import ChatAgentGraph
from app.services.chat_models import RetrievalPlan, UploadContext
from app.services.chat_orchestrator import STOPPED_NOTE, ChatOrchestrator, to_sse
from app.services.rate_limit import reset_rate_limits

SESSION_ID = uuid.uuid4()


def parse_sse(text: str) -> list[tuple[str, dict]]:
    events: list[tuple[str, dict]] = []
    for block in text.split("\n\n"):
        block = block.strip()
        if not block or block.startswith(":"):
            continue
        name, data = "message", ""
        for line in block.splitlines():
            if line.startswith("event:"):
                name = line[6:].strip()
            elif line.startswith("data:"):
                data += line[5:].strip()
        events.append((name, json.loads(data)))
    return events


# --------------------------------------------------------------------------
# OpenAI streaming helper
# --------------------------------------------------------------------------
class FakeStream:
    def __init__(self, deltas: list[str | None], fail_after: int | None = None) -> None:
        self.deltas = deltas
        self.fail_after = fail_after
        self.closed = False

    def __iter__(self):
        for i, d in enumerate(self.deltas):
            if self.fail_after is not None and i == self.fail_after:
                from openai import APIConnectionError
                import httpx

                raise APIConnectionError(request=httpx.Request("POST", "https://x"))
            yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=d))])
        yield SimpleNamespace(choices=[])  # usage-style chunk with no choices

    def close(self) -> None:
        self.closed = True


def _client_with(stream: FakeStream):
    create = MagicMock(return_value=stream)
    return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create))), create


def test_stream_chat_yields_deltas_and_closes() -> None:
    stream = FakeStream(["Hel", None, "lo", ""])
    fake, create = _client_with(stream)
    with patch.object(llm_client, "get_openai_client", return_value=fake):
        out = list(llm_client.stream_chat(model="m", messages=[], temperature=0.2))
    assert out == ["Hel", "lo"]
    assert create.call_args.kwargs["stream"] is True
    assert stream.closed


def test_stream_chat_closes_provider_stream_when_consumer_stops() -> None:
    stream = FakeStream(["a", "b", "c"])
    fake, _ = _client_with(stream)
    with patch.object(llm_client, "get_openai_client", return_value=fake):
        gen = llm_client.stream_chat(model="m", messages=[], temperature=0.2)
        assert next(gen) == "a"
        gen.close()
    assert stream.closed


def test_stream_chat_maps_provider_errors_to_value_error() -> None:
    stream = FakeStream(["a", "b"], fail_after=1)
    fake, _ = _client_with(stream)
    with patch.object(llm_client, "get_openai_client", return_value=fake):
        gen = llm_client.stream_chat(model="m", messages=[], temperature=0.2)
        assert next(gen) == "a"
        with pytest.raises(ValueError, match="LLM request failed"):
            next(gen)
    assert stream.closed


# --------------------------------------------------------------------------
# Orchestrator: real ChatAgentGraph stage code with fakes at the edges
# --------------------------------------------------------------------------
class FakeRepo:
    def __init__(self) -> None:
        self.session = SimpleNamespace(
            id=SESSION_ID, title="New chat", clerk_user_id="user_1", summary_text=None
        )
        self.messages: list[SimpleNamespace] = []

    def get_session(self, db, session_id):
        return self.session

    def load_uploads(self, db, session_id, upload_ids):
        return []

    def add_message(self, db, session_id, role, content, sources=None):
        row = SimpleNamespace(
            id=uuid.uuid4(),
            role=role,
            content=content,
            sources_json=sources,
            created_at=datetime.now(timezone.utc),
        )
        self.messages.append(row)
        return row

    def load_messages(self, db, session_id, limit=200):
        return list(self.messages)

    def touch_session(self, session):
        pass

    def set_initial_title(self, session, content):
        session.title = content[:40]


class FakeMemory:
    def get_summary(self, session):
        return None

    def merge_summary_delta(self, session, delta):
        pass

    def remember_turn(self, session, user, answer):
        pass


def make_orchestrator(deltas, *, context="CTX", fail_after=None, off_topic=False):
    repo = FakeRepo()
    orch = ChatOrchestrator()
    g: ChatAgentGraph = orch.graph
    g.repo = repo
    g.planner = SimpleNamespace(build_plan=lambda msgs, summary, text: RetrievalPlan(text, ""))
    g.upload_context = SimpleNamespace(
        build_context=lambda uploads: UploadContext(None, None, []),
        attachment_items=lambda uploads: None,
    )
    g.verification = SimpleNamespace(is_needed=lambda *a, **k: False, verify=lambda *a: "")
    g.retrieval = SimpleNamespace(
        retrieve=lambda q, sec, sid: (context, [{"rank": 1, "source": "s", "snippet": "x"}])
    )

    def answer_stream(*_a, **_k):
        for i, d in enumerate(deltas):
            if fail_after is not None and i == fail_after:
                raise ValueError("provider down")
            yield d

    g.answerer = SimpleNamespace(stream=answer_stream)
    return orch, repo


@pytest.fixture(autouse=True)
def _patch_memory_and_topic(monkeypatch):
    monkeypatch.setattr(graph_mod, "get_memory_store", lambda: FakeMemory())
    monkeypatch.setattr(graph_mod, "is_ayurveda_related", lambda *a, **k: True)
    reset_rate_limits()


def run_stream(orch, content="tell me about tulsi"):
    db = MagicMock()
    return list(orch.stream_turn(db, SESSION_ID, content, None, auth_user=None)), db


def test_event_order_and_persistence() -> None:
    orch, repo = make_orchestrator(["Tulsi is ", "great [1]."])
    events, _db = run_stream(orch)
    names = [e for e, _ in events]
    assert names[0] == "step"
    assert names.index("sources") > max(i for i, n in enumerate(names) if n == "step" and events[i][1]["key"] == "context")
    assert names.index("sources") < names.index("token")
    assert names[-1] == "done"
    assert "".join(d["text"] for e, d in events if e == "token") == "Tulsi is great [1]."
    assert "replace" not in names

    done = events[-1][1]
    assert done["answer"] == "Tulsi is great [1]."
    assert done["trace_id"] and done["session_title"]
    assert done["assistant_message"]["content"] == "Tulsi is great [1]."
    assert [m.role for m in repo.messages] == ["user", "assistant"]
    assert repo.messages[1].content == "Tulsi is great [1]."
    keys = [d["key"] for e, d in events if e == "step"]
    assert keys[0] == "understand" and "answer" in keys
    # every event must be JSON serialisable through the SSE encoder (datetimes!)
    for e, d in events:
        to_sse(e, d)


def test_missing_citation_triggers_replace_before_done() -> None:
    orch, repo = make_orchestrator(["No citation here."], context="some context")
    events, _ = run_stream(orch)
    names = [e for e, _ in events]
    assert names[-2:] == ["replace", "done"]
    replaced = events[-2][1]["text"]
    assert replaced.endswith("Source: [1]")
    assert events[-1][1]["answer"] == replaced
    assert repo.messages[-1].content == replaced


def test_off_topic_is_streamed_without_llm(monkeypatch) -> None:
    monkeypatch.setattr(graph_mod, "is_ayurveda_related", lambda *a, **k: False)
    orch, repo = make_orchestrator(["SHOULD NOT BE USED"])
    events, _ = run_stream(orch, "who won the cricket match")
    tokens = [d["text"] for e, d in events if e == "token"]
    assert len(tokens) == 1 and "SHOULD NOT" not in tokens[0]
    assert events[-1][0] == "done"
    assert repo.messages[-1].role == "assistant"


def test_provider_failure_mid_answer_emits_generic_error_and_saves_partial() -> None:
    orch, repo = make_orchestrator(["Partial ", "text", "boom"], fail_after=2)
    events, _ = run_stream(orch)
    assert events[-1][0] == "error"
    assert events[-1][1]["message"] == "The assistant is temporarily unavailable. Please try again."
    assert "provider down" not in json.dumps(events)
    assert "done" not in [e for e, _ in events]
    saved = repo.messages[-1]
    assert saved.role == "assistant"
    assert saved.content == "Partial text" + STOPPED_NOTE


def test_failure_before_any_token_saves_no_assistant_message() -> None:
    orch, repo = make_orchestrator(["x"], fail_after=0)
    events, _ = run_stream(orch)
    assert events[-1][0] == "error"
    assert [m.role for m in repo.messages] == ["user"]


def test_disconnect_closes_generator_and_persists_partial() -> None:
    orch, repo = make_orchestrator(["One ", "Two ", "Three"])
    gen = orch.stream_turn(MagicMock(), SESSION_ID, "tulsi?", None, auth_user=None)
    seen = []
    for event, data in gen:
        seen.append(event)
        if event == "token" and data["text"] == "Two ":
            break
    gen.close()  # what the server does when the client goes away
    saved = repo.messages[-1]
    assert saved.role == "assistant"
    assert saved.content == "One Two " + STOPPED_NOTE
    assert "done" not in seen


def test_empty_message_rejected_before_streaming() -> None:
    orch, _ = make_orchestrator(["x"])
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as ctx:
        list(orch.stream_turn(MagicMock(), SESSION_ID, "   ", None))
    assert ctx.value.status_code == 400


def test_user_message_is_committed_before_streaming_starts() -> None:
    """The DB connection must not be held open across the slow LLM stream."""
    orch, _ = make_orchestrator(["a", "b"])
    db = MagicMock()
    committed_before_first_token = []
    gen = orch.stream_turn(db, SESSION_ID, "tulsi?", None, auth_user=None)
    for event, _data in gen:
        if event == "token":
            committed_before_first_token.append(db.commit.called)
            break
    gen.close()
    assert committed_before_first_token == [True]


# --------------------------------------------------------------------------
# HTTP endpoint
# --------------------------------------------------------------------------
class FakeSessionDb:
    def __init__(self, session) -> None:
        self.session = session
        self.closed = False

    def get(self, model, pk):
        return self.session

    def rollback(self):
        pass

    def close(self):
        self.closed = True


def make_app(owner: str | None = "user_1", user: str = "user_1", session_exists: bool = True):
    app = FastAPI()
    app.include_router(sessions_router.router)
    app.dependency_overrides[require_user] = lambda: AuthUser(user, {"sub": user})
    sess = SimpleNamespace(id=SESSION_ID, clerk_user_id=owner) if session_exists else None
    db = FakeSessionDb(sess)
    return app, db


@pytest.fixture
def patched_server(monkeypatch):
    monkeypatch.setattr(sessions_router.settings, "database_url", "postgresql://x/y")

    def install(db, fake_stream):
        monkeypatch.setattr(sessions_router, "get_session_factory", lambda: (lambda: db))
        monkeypatch.setattr(
            sessions_router.chat_repo, "load_uploads", lambda *a, **k: []
        )
        monkeypatch.setattr(ChatOrchestrator, "stream_turn", fake_stream)

    return install


def _fake_events(self, db, session_id, content, language, upload_ids=None, auth_user=None):
    yield ("step", {"key": "understand", "label": "Reading your question"})
    yield ("sources", {"sources": []})
    yield ("token", {"text": "Hi"})
    yield ("done", {"answer": "Hi"})


def test_endpoint_streams_sse_with_proxy_safe_headers(patched_server) -> None:
    app, db = make_app()
    patched_server(db, _fake_events)
    with TestClient(app) as c:
        r = c.post(f"/sessions/{SESSION_ID}/chat/stream", json={"content": "hello"})
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/event-stream")
    assert r.headers["cache-control"].startswith("no-cache")
    assert r.headers["x-accel-buffering"] == "no"
    names = [e for e, _ in parse_sse(r.text)]
    assert names == ["step", "sources", "token", "done"]
    assert db.closed  # session released once the stream ends


def test_endpoint_denies_other_users_session(patched_server) -> None:
    app, db = make_app(owner="someone_else", user="user_1")
    patched_server(db, _fake_events)
    with TestClient(app) as c:
        r = c.post(f"/sessions/{SESSION_ID}/chat/stream", json={"content": "hello"})
    assert r.status_code == 403
    assert db.closed


def test_endpoint_404_for_missing_session(patched_server) -> None:
    app, db = make_app(session_exists=False)
    patched_server(db, _fake_events)
    with TestClient(app) as c:
        r = c.post(f"/sessions/{SESSION_ID}/chat/stream", json={"content": "hello"})
    assert r.status_code == 404


def test_endpoint_rejects_blank_and_bad_upload_ids(patched_server) -> None:
    app, db = make_app()
    patched_server(db, _fake_events)
    with TestClient(app) as c:
        assert c.post(f"/sessions/{SESSION_ID}/chat/stream", json={"content": "   "}).status_code == 400
        bad = c.post(
            f"/sessions/{SESSION_ID}/chat/stream",
            json={"content": "hi", "upload_ids": ["not-a-uuid"]},
        )
        assert bad.status_code == 400


def test_endpoint_requires_auth() -> None:
    app = FastAPI()
    app.include_router(sessions_router.router)
    with TestClient(app) as c:
        r = c.post(f"/sessions/{SESSION_ID}/chat/stream", json={"content": "hello"})
    assert r.status_code == 401


def test_endpoint_shares_chat_rate_limit(patched_server) -> None:
    app, db = make_app()
    patched_server(db, _fake_events)
    with TestClient(app) as c:
        codes = [
            c.post(f"/sessions/{SESSION_ID}/chat/stream", json={"content": "hi"}).status_code
            for _ in range(22)
        ]
    assert codes[:20] == [200] * 20
    assert codes[20:] == [429, 429]


def test_endpoint_turns_unexpected_crash_into_generic_error_event(patched_server) -> None:
    def crashing(self, *a, **k):
        yield ("token", {"text": "x"})
        raise RuntimeError("secret internals /srv/app.py")

    app, db = make_app()
    patched_server(db, crashing)
    with TestClient(app) as c:
        r = c.post(f"/sessions/{SESSION_ID}/chat/stream", json={"content": "hello"})
    events = parse_sse(r.text)
    assert events[-1][0] == "error"
    assert "secret" not in r.text and "/srv" not in r.text


def test_endpoint_closes_inner_generator_when_client_disconnects(patched_server) -> None:
    closed = {"flag": False}

    def endless(self, *a, **k):
        try:
            for i in range(10_000):
                yield ("token", {"text": f"t{i} "})
        finally:
            closed["flag"] = True

    app, db = make_app()
    patched_server(db, endless)
    with TestClient(app) as c:
        with c.stream(
            "POST", f"/sessions/{SESSION_ID}/chat/stream", json={"content": "hello"}
        ) as r:
            for i, _line in enumerate(r.iter_lines()):
                if i > 3:
                    break  # client walks away mid-stream
    import time

    for _ in range(50):
        if closed["flag"] and db.closed:
            break
        time.sleep(0.05)
    assert closed["flag"], "orchestrator generator was not closed on disconnect"
    assert db.closed


def test_to_sse_framing_and_unicode() -> None:
    out = to_sse("token", {"text": "नमस्ते\n[1]", "when": datetime(2026, 1, 1, tzinfo=timezone.utc)})
    assert out.startswith("event: token\ndata: ")
    assert out.endswith("\n\n")
    assert "\n" not in out[len("event: token\n") : -2]  # JSON escapes the newline
    assert "नमस्ते" in out and "2026-01-01T00:00:00+00:00" in out


# --------------------------------------------------------------------------
# Model-family parameter mapping (gpt-5*/o-series reject temperature/max_tokens)
# --------------------------------------------------------------------------
@pytest.mark.parametrize(
    "model,reasoning",
    [
        ("gpt-5.6-luna", True),
        ("gpt-5", True),
        ("gpt-5-mini", True),
        ("gpt-6-preview", True),
        ("o3-mini", True),
        ("o4", True),
        ("gpt-4o-mini", False),
        ("gpt-4.1", False),
        ("gpt-4o", False),
        ("", False),
    ],
)
def test_reasoning_model_detection(model: str, reasoning: bool) -> None:
    assert llm_client.is_reasoning_model(model) is reasoning


def test_reasoning_models_omit_temperature_and_use_completion_token_cap(monkeypatch) -> None:
    monkeypatch.setattr(llm_client.settings, "openai_reasoning_effort", "low")
    kw = llm_client.build_chat_kwargs(
        model="gpt-5.6-luna", messages=[], temperature=0.9, max_tokens=3000, stream=True
    )
    assert "temperature" not in kw and "max_tokens" not in kw
    # headroom for hidden reasoning tokens on top of the caller's cap
    assert kw["max_completion_tokens"] == 3000 + llm_client.REASONING_HEADROOM_TOKENS
    assert kw["reasoning_effort"] == "low" and kw["stream"] is True


def test_classic_models_keep_temperature_and_no_reasoning_effort(monkeypatch) -> None:
    monkeypatch.setattr(llm_client.settings, "openai_reasoning_effort", "low")
    kw = llm_client.build_chat_kwargs(
        model="gpt-4o-mini", messages=[], temperature=0.2, max_tokens=500
    )
    assert kw["temperature"] == 0.2
    assert kw["max_completion_tokens"] == 500
    assert "reasoning_effort" not in kw and "max_tokens" not in kw and "stream" not in kw


def test_no_token_cap_means_none_sent_and_json_format_passes_through() -> None:
    kw = llm_client.build_chat_kwargs(
        model="gpt-5.6-luna",
        messages=[],
        temperature=0.0,
        response_format={"type": "json_object"},
    )
    assert "max_completion_tokens" not in kw
    assert kw["response_format"] == {"type": "json_object"}


def test_complete_chat_and_stream_use_the_mapping() -> None:
    stream = FakeStream(["", "ok", None])
    fake, create = _client_with(stream)
    with patch.object(llm_client, "get_openai_client", return_value=fake):
        assert list(llm_client.stream_chat(model="gpt-5.6-luna", messages=[], temperature=0.2)) == ["ok"]
    assert "temperature" not in create.call_args.kwargs

    completion = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="hi"))])
    fake2 = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=MagicMock(return_value=completion)))
    )
    with patch.object(llm_client, "get_openai_client", return_value=fake2):
        out = llm_client.complete_chat(
            model="gpt-5.6-luna", messages=[], temperature=0.9, max_tokens=100
        )
    sent = fake2.chat.completions.create.call_args.kwargs
    assert out == "hi" and "temperature" not in sent and "max_completion_tokens" in sent
