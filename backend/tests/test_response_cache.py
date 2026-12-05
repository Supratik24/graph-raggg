"""Response/retrieval caches: eligibility, keys, privacy, fail-open, streaming replay."""

from __future__ import annotations

import time
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app.cache import response_cache as rc
from app.config import settings
from app.services import chat_agent_graph as graph_mod
from app.services import chat_memory
from app.services.chat_intents import asks_own_facts, triage
from app.services.chat_orchestrator import ChatOrchestrator
from app.services.rate_limit import reset_rate_limits

from test_chat_stream import FakeMemory, FakeRepo, SESSION_ID  # noqa: F401
from app.services.chat_models import RetrievalPlan, UploadContext


class FakeRedis:
    def __init__(self) -> None:
        self.data: dict[str, str] = {}
        self.ttls: dict[str, int] = {}
        self.fail = False

    def _chk(self):
        if self.fail:
            raise ConnectionError("down")

    def get(self, k):
        self._chk()
        return self.data.get(k)

    def setex(self, k, ttl, v):
        self._chk()
        self.data[k] = v
        self.ttls[k] = ttl

    def scan_iter(self, match=None, count=None):
        self._chk()
        prefix = (match or "*").rstrip("*")
        return iter([k for k in list(self.data) if k.startswith(prefix)])

    def delete(self, *keys):
        self._chk()
        for k in keys:
            self.data.pop(k, None)
        return len(keys)


@pytest.fixture()
def redis(monkeypatch):
    fake = FakeRedis()
    rc.reset_client()
    monkeypatch.setattr(rc, "_get_client", lambda: fake)
    monkeypatch.setattr(settings, "response_cache_enabled", True)
    monkeypatch.setattr(settings, "cache_stream_delay_ms", 0)
    monkeypatch.setattr(graph_mod, "get_memory_store", lambda: FakeMemory())
    monkeypatch.setattr(graph_mod, "is_ayurveda_related", lambda *a, **k: True)
    reset_rate_limits()
    return fake


def make(calls: dict, *, quality="strong", sources=None, uploads=False, needs_verification=False):
    repo = FakeRepo()
    orch = ChatOrchestrator()
    g = orch.graph
    g.repo = repo
    g.planner = SimpleNamespace(build_plan=lambda m, s, t: RetrievalPlan(t, ""))
    g.upload_context = SimpleNamespace(
        build_context=lambda u: UploadContext(None, None, []),
        attachment_items=lambda u: None,
    )
    g.verification = SimpleNamespace(
        is_needed=lambda *a, **k: needs_verification, verify=lambda *a: ""
    )
    src = sources if sources is not None else [{"rank": 1, "source": "s", "source_type": "text", "snippet": "x"}]

    def retrieve(q, sec, sid, extra_queries=None):
        calls["retrieve"] = calls.get("retrieve", 0) + 1
        return "CTX", src, quality, []

    g.retrieval = SimpleNamespace(retrieve_with_quality=retrieve)

    def stream(*a, **k):
        calls["llm"] = calls.get("llm", 0) + 1
        yield "Tulsi soothes cough "
        yield "and kapha [1]."

    g.answerer = SimpleNamespace(stream=stream)
    return orch, repo


def run(orch, text="tell me about tulsi"):
    return list(orch.stream_turn(MagicMock(), SESSION_ID, text, None, auth_user=None))


def test_second_identical_question_is_a_cache_hit(redis) -> None:
    calls: dict = {}
    orch, repo = make(calls)
    first = run(orch)
    assert calls["llm"] == 1 and first[-1][1]["cached"] is False

    orch2, repo2 = make(calls)
    second = run(orch2, "Tell me about  TULSI?")  # normalised to the same key
    assert calls["llm"] == 1 and calls["retrieve"] == 1  # no retrieval, no LLM
    done = second[-1][1]
    assert done["cached"] is True and done["answer"] == first[-1][1]["answer"]
    tokens = [d["text"] for e, d in second if e == "token"]
    assert len(tokens) > 1 and "".join(tokens) == done["answer"]
    names = [e for e, _ in second]
    assert names.index("sources") < names.index("token") and names[-1] == "done"
    assert [m.role for m in repo2.messages] == ["user", "assistant"]  # still persisted
    assert repo2.messages[1].content == done["answer"]


def test_replay_is_fast_with_fakes(redis) -> None:
    calls: dict = {}
    run(make(calls)[0])
    orch, _ = make(calls)
    t = time.perf_counter()
    run(orch)
    assert time.perf_counter() - t < 0.5


def test_ttl_and_size_cap(redis, monkeypatch) -> None:
    run(make({})[0])
    keys = [k for k in redis.data if k.startswith(rc.RESPONSE_PREFIX)]
    assert keys and redis.ttls[keys[0]] == settings.response_cache_ttl_seconds
    monkeypatch.setattr(settings, "cache_max_value_bytes", 10)
    assert rc._set("rc:v1:big", {"answer": "x" * 100}, 60) is False


def test_key_changes_with_language_model_kb_and_mode(redis, monkeypatch) -> None:
    base = rc.response_key("tulsi", "en")
    assert rc.response_key("Tulsi!", "en") == base
    assert rc.response_key("tulsi", "hi") != base
    monkeypatch.setattr(settings, "openai_chat_model", "other-model")
    assert rc.response_key("tulsi", "en") != base
    monkeypatch.undo()
    monkeypatch.setattr(rc, "kb_version", lambda: "v2")
    assert rc.response_key("tulsi", "en") != base


@pytest.mark.parametrize(
    "kw",
    [
        {"needs_verification": True},  # web-verified, time sensitive
        {"quality": "none"},
        {"sources": [{"rank": 1, "source": "mine.pdf", "source_type": "upload", "snippet": "x"}]},
    ],
)
def test_ineligible_answers_are_not_stored(redis, kw) -> None:
    run(make({}, **kw)[0])
    assert not [k for k in redis.data if k.startswith(rc.RESPONSE_PREFIX)]


def test_personal_facts_prakriti_and_caution_are_never_cached() -> None:
    base = {"reply_kind": "", "retrieval_quality": "strong", "answer": "a", "sources": [], "extras": {}}
    assert rc.can_store_answer(base)
    for extras in ({"user_facts": "- pregnant"}, {"prakriti": "vata"}, {"caution": "child"}):
        assert not rc.can_store_answer({**base, "extras": extras})
    assert not rc.can_store_answer({**base, "uploads": [object()]})
    assert not rc.can_store_answer({**base, "preamble": "I can't change my instructions"})
    assert not rc.can_store_answer({**base, "reply_kind": "no_info"})


def test_user_with_facts_neither_reads_nor_writes_shared_cache(redis, monkeypatch) -> None:
    run(make({})[0])  # a shared entry exists
    calls: dict = {}
    orch, _ = make(calls)
    monkeypatch.setattr(chat_memory, "facts_block", lambda s: "- pregnant")
    out = run(orch)
    assert calls["llm"] == 1 and out[-1][1]["cached"] is False
    assert len([k for k in redis.data if k.startswith(rc.RESPONSE_PREFIX)]) == 1


def test_retrieval_cache_skips_uploads_and_private_sources(redis) -> None:
    ok = [{"source_type": "text"}]
    assert rc.put_retrieval("q", None, "ctx", ok, "strong", [])
    assert rc.get_retrieval("Q", None) == ("ctx", ok, "strong", [])
    assert not rc.put_retrieval("q2", None, "ctx", [{"source_type": "upload"}], "strong", [])
    assert rc.get_retrieval("q2", None) is None
    assert rc.get_retrieval("q", ["native text"]) is None  # different key


def test_retrieval_cache_saves_second_search(redis, monkeypatch) -> None:
    calls: dict = {}
    run(make(calls)[0], "tell me about tulsi")
    monkeypatch.setattr(graph_mod.response_cache, "get_response", lambda *a: None)  # force LLM path
    run(make(calls)[0], "tell me about tulsi")
    assert calls["retrieve"] == 1 and calls["llm"] == 2


def test_redis_down_is_fail_open(redis) -> None:
    redis.fail = True
    calls: dict = {}
    out = run(make(calls)[0])
    assert out[-1][0] == "done" and calls["llm"] == 1
    assert rc.clear_caches() == 0


def test_no_redis_configured(monkeypatch) -> None:
    rc.reset_client()
    monkeypatch.setattr(settings, "redis_url", "")
    assert rc.get_response("tulsi", "en") is None
    assert rc.clear_caches() == 0


def test_clear_caches_removes_entries(redis) -> None:
    run(make({})[0])
    assert redis.data
    assert rc.clear_caches() >= 1
    assert not redis.data


def test_disabled_flag(redis, monkeypatch) -> None:
    monkeypatch.setattr(settings, "response_cache_enabled", False)
    run(make({})[0])
    assert not redis.data


def test_chunk_text_roundtrip() -> None:
    text = "Tulsi is a sacred herb.\n\n- calms kapha\n- eases cough [1]"
    parts = rc.chunk_text(text, 12)
    assert "".join(parts) == text and len(parts) > 2


# ---------------------------------------------------------------- own facts
@pytest.mark.parametrize(
    "q",
    ["Am I pregnant?", "What am I allergic to?", "what did I tell you earlier", "do you remember me",
     "What medicines am I taking?", "what do you know about me"],
)
def test_own_facts_questions_detected(q) -> None:
    assert asks_own_facts(q)


@pytest.mark.parametrize(
    "q", ["Is tulsi safe in pregnancy?", "What is my dosha?", "am I vata", "what is ashwagandha"]
)
def test_other_questions_not_own_facts(q) -> None:
    assert not asks_own_facts(q)


def test_own_facts_answers_from_memory_instead_of_offtopic() -> None:
    summary = "- Fact: pregnant\n- Fact: allergic to peanuts"
    t = triage("Am I pregnant?", session_summary=summary)
    assert t.kind == "ownfacts" and "pregnant" in t.reply and "peanuts" in t.reply
    none = triage("What am I allergic to?", session_summary=None)
    assert none.kind == "ownfacts" and "haven't told me" in none.reply
    hi = triage("do you remember me", request_language="hi", session_summary=summary)
    assert "pregnant" in hi.reply and "चैट" in hi.reply


def test_own_facts_through_the_chat_flow(redis, monkeypatch) -> None:
    monkeypatch.setattr(graph_mod, "is_ayurveda_related", lambda *a, **k: False)
    calls: dict = {}
    out = run(make(calls)[0], "Am I pregnant?")
    done = out[-1][1]
    assert done["kind"] == "ownfacts" and "haven't told me" in done["answer"]
    assert "llm" not in calls and "retrieve" not in calls
