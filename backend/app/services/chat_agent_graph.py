from __future__ import annotations

import re
import uuid
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from typing import Any, TypedDict

from sqlalchemy.orm import Session

from app.config import settings
from app.memory import get_memory_store
from app.models.chat import ChatMessage, ChatSession
from app.models.session_upload import SessionUpload
from app.services.answer_service import AnswerService, split_followups
from app.services.auth import AuthUser, verify_session_user
from app.services.chat_models import RetrievalPlan, UploadContext, agent_step
from app.cache import response_cache
from app.services import chat_memory
from app.services.chat_intents import (
    is_serious_question,
    no_info_reply,
    render as render_template,
    triage,
)
from app.services.chat_planner import ChatPlanner
from app.services.chat_repository import ChatRepository
from app.services.chat_verification import ChatVerificationService
from app.services.history_utils import messages_to_dicts, trim_messages_for_llm
from app.services.language_preferences import (
    language_acknowledgement,
    language_summary_delta,
    requested_language,
)
from app.services.observability import traced_stage
from app.services.retrieval_service import RetrievalService
from app.services.topic_classifier import classify_topic_llm, english_query, needs_english_query
from app.services.topic_guard import is_ayurveda_related, off_topic_response
from app.services.upload_context import UploadContextService
from app.services.prescription_upload_service import process_existing_upload

try:
    from langgraph.graph import END, StateGraph
except Exception:  # pragma: no cover - keeps local dev alive before pip install.
    END = "__end__"
    StateGraph = None  # type: ignore[assignment]


_HEALTH_HINT = re.compile(
    r"\b(pain|ache|aching|cough|cold|fever|sleep|insomnia|stress|anxiety|digest\w*|stomach|gas|acid\w*|"
    r"constipat\w*|skin|hair|weight|diet|food|eat|drink|tea|oil|immun\w*|energy|tired|fatigue|headache|"
    r"remed\w*|cure|natural|treat\w*|symptom\w*|health\w*|body|detox|season\w*|period|menstrua\w*|"
    r"joint|back|throat|cleanse|massage|yoga|breath\w*)\b",
    re.I,
)
_NOISE_KINDS = {"smalltalk", "gibberish", "spam", "abusive", "too_long", "injection", "offtopic", "no_info", "ownfacts"}


COMPLEX_MARKERS = {
    "compare",
    "comparison",
    "research",
    "investigate",
    "interaction",
    "interactions",
    "side effect",
    "side effects",
    "dosage",
    "dose",
    "safe",
    "safety",
    "precaution",
    "precautions",
    "contraindication",
    "contraindications",
    "versus",
    " vs ",
    "and also",
}


class ChatGraphState(TypedDict, total=False):
    db: Session
    session_id: uuid.UUID
    user_content: str
    language: str | None
    upload_ids: list[uuid.UUID] | None
    auth_user: AuthUser | None
    trace_id: str
    session: ChatSession
    uploads: list[SessionUpload]
    memory: Any
    session_summary: str | None
    user_row: ChatMessage
    assistant_row: ChatMessage
    trimmed_messages: list[dict[str, Any]]
    plan: RetrievalPlan
    upload_ctx: UploadContext
    supplement_parts: list[str]
    supplement: str | None
    context: str
    sources: list[dict[str, Any]]
    answer: str
    needs_verification: bool
    use_autonomous_loop: bool
    off_topic: bool
    direct_answer: str | None
    direct_summary_delta: str
    english_query: str | None  # English search query for non-English messages
    effective_content: str  # user text with prompt-injection sentences removed
    reply_kind: str  # smalltalk | emergency | offtopic | no_info | ... (for the client)
    lang: str
    preamble: str | None
    retrieval_quality: str  # strong | weak | none
    suggestions: list[str]
    followups: list[str]
    extras: dict[str, Any]
    tool_steps: int
    cached: bool  # answer replayed from the response cache
    steps: list[dict[str, str]]
    # Streaming only: callback(event, data) fired as agent steps happen.
    emit: Callable[[str, dict[str, Any]], None]


class ChatAgentGraph:
    def __init__(self) -> None:
        self.repo = ChatRepository()
        self.planner = ChatPlanner()
        self.upload_context = UploadContextService()
        self.retrieval = RetrievalService()
        self.verification = ChatVerificationService()
        self.answerer = AnswerService()
        self.graph = self._compile_graph()

    def invoke(self, initial_state: ChatGraphState) -> ChatGraphState:
        if self.graph is None:
            return self._invoke_without_langgraph(initial_state)
        return self.graph.invoke(initial_state)

    def _compile_graph(self):
        if StateGraph is None:
            return None
        graph = StateGraph(ChatGraphState)
        graph.add_node("validate_session", self._validate_session)
        graph.add_node("save_user_message", self._save_user_message)
        graph.add_node("refuse_off_topic", self._refuse_off_topic)
        graph.add_node("direct_answer", self._direct_answer)
        graph.add_node("plan_context", self._plan_context)
        graph.add_node("fast_tools", self._fast_tools)
        graph.add_node("bounded_tool_loop", self._bounded_tool_loop)
        graph.add_node("generate_answer", self._generate_answer)
        graph.add_node("save_assistant_message", self._save_assistant_message)

        graph.set_entry_point("validate_session")
        graph.add_edge("validate_session", "save_user_message")
        graph.add_conditional_edges(
            "save_user_message",
            self._route_after_user_message,
            {
                "refuse": "refuse_off_topic",
                "direct": "direct_answer",
                "plan": "plan_context",
            },
        )
        graph.add_conditional_edges(
            "plan_context",
            self._route_after_plan,
            {
                "loop": "bounded_tool_loop",
                "fast": "fast_tools",
            },
        )
        graph.add_edge("fast_tools", "generate_answer")
        graph.add_edge("bounded_tool_loop", "generate_answer")
        graph.add_edge("refuse_off_topic", "save_assistant_message")
        graph.add_edge("direct_answer", "save_assistant_message")
        graph.add_edge("generate_answer", "save_assistant_message")
        graph.add_edge("save_assistant_message", END)
        return graph.compile()

    def _invoke_without_langgraph(self, state: ChatGraphState) -> ChatGraphState:
        state = self._validate_session(state)
        state = self._save_user_message(state)
        if self._route_after_user_message(state) == "refuse":
            state = self._refuse_off_topic(state)
        elif self._route_after_user_message(state) == "direct":
            state = self._direct_answer(state)
        else:
            state = self._plan_context(state)
            state = self._bounded_tool_loop(state) if self._route_after_plan(state) == "loop" else self._fast_tools(state)
            state = self._generate_answer(state)
        return self._save_assistant_message(state)

    def _append_step(self, state: ChatGraphState, key: str, label: str) -> None:
        step = agent_step(key, label)
        state.setdefault("steps", []).append(step)
        emit = state.get("emit")
        if emit is not None:
            emit("step", {"key": key, "label": label})

    # ---- streaming path ------------------------------------------------
    # The LangGraph graph runs end to end, so it cannot hand tokens out mid-run.
    # For streaming we drive the same stage methods ourselves, stop before the
    # answer step, stream it, then run the same persistence step.

    def iter_prepare(self, state: ChatGraphState) -> Iterator[str]:
        """Run every stage up to (not including) answer generation.

        Yields a stage name after each stage so the caller can flush events.
        After the last stage either state["answer"] is set (refusal / language
        preference: no LLM call needed) or state["context"] is ready to stream.
        """
        self._validate_session(state)
        yield "validate"
        self._save_user_message(state)
        # Release the DB connection while the (slow) retrieval and LLM calls run.
        state["db"].commit()
        yield "save_user"
        route = self._route_after_user_message(state)
        if route == "refuse":
            self._refuse_off_topic(state)
            yield "refuse"
            return
        if route == "direct":
            self._direct_answer(state)
            yield "direct"
            return
        self._plan_context(state)
        yield "plan"
        if self._route_after_plan(state) == "loop":
            self._bounded_tool_loop(state)
        else:
            self._fast_tools(state)
        yield "tools"

    def begin_stream_answer(self, state: ChatGraphState) -> Iterator[str]:
        supplement = "\n\n".join(state.get("supplement_parts", [])).strip() or None
        state["supplement"] = supplement
        self._append_step(state, "answer", "Preparing answer")
        deltas = self.answerer.stream(
            state["trimmed_messages"],
            state.get("session_summary"),
            state["context"],
            state.get("language"),
            supplement,
            extras=state.get("extras") or None,
        )
        preamble = state.get("preamble")
        if not preamble:
            return deltas

        def with_preamble() -> Iterator[str]:
            yield preamble
            try:
                yield from deltas
            finally:
                close = getattr(deltas, "close", None)
                if close:
                    close()

        return with_preamble()

    def finish_stream(self, state: ChatGraphState) -> ChatGraphState:
        return self._save_assistant_message(state)

    def persist_partial(self, state: ChatGraphState, text: str) -> None:
        """Best effort save of an interrupted answer (client left or provider error)."""
        if "user_row" not in state or not text.strip():
            return
        db = state["db"]
        try:
            db.rollback()
            self.repo.add_message(db, state["session_id"], "assistant", text, state.get("sources") or [])
            self.repo.touch_session(db.merge(state["session"]))
            db.commit()
        except Exception:  # pragma: no cover - never mask the original problem
            db.rollback()

    def _is_complex_turn(self, user_content: str, upload_ctx: UploadContext) -> bool:
        lowered = f" {user_content.lower()} "
        has_marker = any(marker in lowered for marker in COMPLEX_MARKERS)
        multi_part = lowered.count("?") > 1 or lowered.count(" and ") >= 2
        has_upload_context = bool(upload_ctx.supplement_text)
        return has_marker or multi_part or has_upload_context

    def _validate_session(self, state: ChatGraphState) -> ChatGraphState:
        trace_id = state["trace_id"]
        session_id = state["session_id"]
        with traced_stage(trace_id, session_id, "chat.validate"):
            session = self.repo.get_session(state["db"], session_id)
            if state.get("auth_user") is not None:
                verify_session_user(session, state["auth_user"])
            uploads = self.repo.load_uploads(state["db"], session_id, state.get("upload_ids"))
            uploads = self._ensure_uploads_ready(state["db"], uploads, state["user_content"])
        memory = get_memory_store()
        state["session"] = session
        state["uploads"] = uploads
        state["memory"] = memory
        state["session_summary"] = memory.get_summary(session)
        self._append_step(state, "understand", "Reading your question")
        return state

    def _ensure_uploads_ready(
        self,
        db: Session,
        uploads: list[SessionUpload],
        user_content: str,
    ) -> list[SessionUpload]:
        ready: list[SessionUpload] = []
        for upload in uploads:
            status = getattr(upload, "status", None) or "completed"
            if status == "completed" and upload.parse_result_json:
                ready.append(upload)
                continue
            if status == "failed":
                ready.append(upload)
                continue
            ready.append(process_existing_upload(db, upload, user_content))
        return ready

    def _save_user_message(self, state: ChatGraphState) -> ChatGraphState:
        trace_id = state["trace_id"]
        session_id = state["session_id"]
        uploads = state["uploads"]
        with traced_stage(trace_id, session_id, "chat.save_user"):
            user_row = self.repo.add_message(
                state["db"],
                session_id,
                "user",
                state["user_content"],
                self.upload_context.attachment_items(uploads) if uploads else None,
            )
            self.repo.set_initial_title(state["session"], state["user_content"])
            rows = self.repo.load_messages(state["db"], session_id)
            trimmed = trim_messages_for_llm(
                messages_to_dicts(rows),
                settings.chat_history_limit,
                settings.chat_history_max_chars,
            )
        state["user_row"] = user_row
        state["trimmed_messages"] = trimmed
        self._triage(state, trimmed)
        return state

    def _triage(self, state: ChatGraphState, trimmed: list[dict[str, Any]]) -> None:
        """Decide, before any retrieval/LLM work: emergency, special input, off-topic, normal."""
        text = state["user_content"]
        has_uploads = bool(state["uploads"])
        prior_users = [
            str(m.get("content") or "") for m in trimmed[:-1] if m.get("role") == "user"
        ]
        tri = triage(
            text,
            request_language=state.get("language"),
            session_summary=state.get("session_summary"),
            recent_user_texts=prior_users,
            has_uploads=has_uploads,
        )
        state["lang"] = tri.lang
        if tri.lang != "en":
            state["language"] = tri.lang
        state["preamble"] = tri.preamble
        state["reply_kind"] = ""
        state["extras"] = {"caution": tri.caution} if tri.caution else {}
        effective = tri.text or text
        state["effective_content"] = effective
        if effective != text and trimmed:  # prompt-injection sentences never reach the model
            trimmed[-1] = {**trimmed[-1], "content": effective}

        off = not is_ayurveda_related(
            effective, has_uploads=has_uploads, recent_messages=trimmed
        )
        chitchat = False
        if not tri.direct and not has_uploads:
            native = bool(re.search(r"[\u0900-\u097F\u0C80-\u0CFF]", effective))
            if native or (off and _HEALTH_HINT.search(effective)):
                label = classify_topic_llm(effective)
                if label == "offtopic":
                    off = True
                elif label == "chitchat":
                    chitchat = True
                elif label in ("ayurveda", "contextual"):
                    off = False
        state["off_topic"] = off

        language = requested_language(text)
        state["direct_answer"] = None
        state["direct_summary_delta"] = ""
        if tri.kind in ("emergency", "self_harm"):
            state["direct_answer"], state["reply_kind"] = tri.reply, tri.kind
        elif language:
            state["language"] = language
            state["direct_answer"] = language_acknowledgement(language)
            state["direct_summary_delta"] = language_summary_delta(language)
            state["reply_kind"] = "preference"
        elif tri.direct:
            state["direct_answer"] = tri.reply
            state["reply_kind"] = "smalltalk" if tri.kind == "smalltalk" else tri.kind
        elif chitchat:
            state["direct_answer"] = render_template("greeting", tri.lang, text)
            state["reply_kind"] = "smalltalk"
        elif off:
            state["reply_kind"] = "offtopic"

    def _route_after_user_message(self, state: ChatGraphState) -> str:
        if state.get("direct_answer"):
            return "direct"
        return "refuse" if state.get("off_topic") else "plan"

    def _direct_answer(self, state: ChatGraphState) -> ChatGraphState:
        kind = state.get("reply_kind") or "preference"
        if kind in ("emergency", "self_harm"):
            self._append_step(state, "safety", "Safety check")
        elif kind == "preference":
            self._append_step(state, "preference", "Saving preference")
        else:
            self._append_step(state, "chat", "Replying")
        state["plan"] = RetrievalPlan(
            query=state["user_content"][:500],
            summary_delta=state.get("direct_summary_delta", ""),
        )
        state["sources"] = []
        state["context"] = ""
        state["supplement"] = None
        state["answer"] = state.get("direct_answer") or ""
        return state

    def _refuse_off_topic(self, state: ChatGraphState) -> ChatGraphState:
        self._append_step(state, "scope", "Checking Ayurveda scope")
        state["plan"] = RetrievalPlan(query=state["user_content"][:500], summary_delta="")
        state["sources"] = []
        state["context"] = ""
        state["supplement"] = None
        state["answer"] = render_template("offtopic", state.get("lang") or "en", state["user_content"])
        state["reply_kind"] = "offtopic"
        return state

    def _plan_context(self, state: ChatGraphState) -> ChatGraphState:
        trace_id = state["trace_id"]
        session_id = state["session_id"]
        with traced_stage(trace_id, session_id, "chat.plan"):
            plan = self.planner.build_plan(
                state["trimmed_messages"],
                state.get("session_summary"),
                state.get("effective_content") or state["user_content"],
            )
            upload_ctx = self.upload_context.build_context(state["uploads"])
        extras = state.setdefault("extras", {})
        summary = state.get("session_summary")
        extras["user_facts"] = chat_memory.facts_block(summary)
        if chat_memory.asks_about_own_dosha(state["user_content"]):
            extras["prakriti"] = chat_memory.prakriti_block(state.get("db"), state.get("auth_user"))
        state["english_query"] = None
        if needs_english_query(
            plan.query, state.get("lang") or "en", bool(chat_memory.find_focus_entities(plan.query))
        ):
            state["english_query"] = english_query(plan.query)
        state["plan"] = plan
        state["upload_ctx"] = upload_ctx
        state["supplement_parts"] = [upload_ctx.supplement_text] if upload_ctx.supplement_text else []
        state["needs_verification"] = self.verification.is_needed(
            state["user_content"],
            upload_ctx.supplement_text,
        )
        state["use_autonomous_loop"] = self._is_complex_turn(state["user_content"], upload_ctx)
        state["tool_steps"] = 0
        self._append_step(state, "context", "Searching knowledge")
        return state

    def _route_after_plan(self, state: ChatGraphState) -> str:
        return "loop" if state.get("use_autonomous_loop") else "fast"

    def _retrieval_args(self, state: ChatGraphState) -> tuple[str, str | None, str, str | None]:
        plan = state["plan"]
        english = state.get("english_query")
        return (
            english or plan.query,
            state["upload_ctx"].secondary_query,
            str(state["session_id"]),
            plan.query if english else None,
        )

    def _retrieve(
        self, query: str, secondary: str | None, session_id: str, original: str | None = None
    ) -> tuple[str, list[dict[str, Any]], str, list[str]]:
        """Retrieval plus a coverage signal; works with services lacking the signal.

        ``query`` is the English search query when one was produced; ``original`` is the
        user's own wording, searched alongside it.
        """
        with_quality = getattr(self.retrieval, "retrieve_with_quality", None)
        if with_quality is not None:
            extra = [original] if original and original != query else None
            cacheable = not secondary  # upload context makes a search request specific
            if cacheable:
                hit = response_cache.get_retrieval(query, extra)
                if hit is not None:
                    return hit
            if extra:
                result = with_quality(query, secondary, session_id, extra_queries=extra)
            else:
                result = with_quality(query, secondary, session_id)
            if cacheable:
                response_cache.put_retrieval(query, extra, *result)
            return result
        context, sources = self.retrieval.retrieve(query, secondary, session_id)
        return context, sources, "strong", []

    def _apply_quality(
        self, state: ChatGraphState, context: str, sources: list[dict[str, Any]], quality: str, suggestions: list[str]
    ) -> None:
        has_supplement = bool("".join(state.get("supplement_parts", [])).strip())
        if has_supplement and quality != "strong":
            quality = "strong"  # uploads carry the answer; retrieval only enriches
        state["retrieval_quality"] = quality
        state["suggestions"] = suggestions
        extras = state.setdefault("extras", {})
        extras["quality"] = quality
        extras["suggestions"] = suggestions
        state["context"], state["sources"] = context, sources
        if quality == "none":
            state["context"], state["sources"] = "", []
            if (state.get("lang") or "en") == "en" and not has_supplement and not state.get("english_query"):
                # Nothing relevant is indexed: a templated honest answer beats a model
                # improvising one, and skips the expensive call entirely.
                serious = is_serious_question(state["user_content"]) or bool(extras.get("caution"))
                state["answer"] = no_info_reply(
                    "en", suggestions, serious, state["user_content"]
                )
                state["reply_kind"] = "no_info"

    def _try_cache_hit(self, state: ChatGraphState) -> bool:
        """Replay a cached answer for a context-free question; False means do the real work."""
        if not response_cache.context_free(state):
            return False
        hit = response_cache.get_response(state["plan"].query, state.get("lang") or "en")
        if not hit or not str(hit.get("answer") or "").strip():
            return False
        state["answer"] = hit["answer"]
        state["sources"] = hit.get("sources") or []
        state["context"] = ""
        state["followups"] = hit.get("followups") or []
        state["retrieval_quality"] = hit.get("quality") or "strong"
        state["suggestions"] = hit.get("suggestions") or []
        state["reply_kind"] = ""
        state["cached"] = True
        state["supplement"] = None
        self._append_step(state, "answer", "Preparing answer")
        return True

    def _store_response(self, state: ChatGraphState) -> None:
        if state.get("cached"):
            return
        # Only first-turn answers are stored: with earlier turns in the prompt the
        # model may echo private conversation details, and the entry is shared.
        # Reading a cached answer stays allowed in any turn.
        if len(state.get("trimmed_messages") or []) > 1:
            return
        try:
            response_cache.put_response(state["plan"].query, state.get("lang") or "en", state)  # type: ignore[arg-type]
        except Exception:  # pragma: no cover - a cache problem never breaks a reply
            pass

    def _fast_tools(self, state: ChatGraphState) -> ChatGraphState:
        if self._try_cache_hit(state):
            return state
        trace_id = state["trace_id"]
        session_id = state["session_id"]
        upload_ctx = state["upload_ctx"]
        plan = state["plan"]
        with ThreadPoolExecutor(max_workers=2) as executor:
            retrieval_future = executor.submit(
                self._retrieve,
                *self._retrieval_args(state),
            )
            verify_future = None
            if state.get("needs_verification"):
                self._append_step(state, "safety", "Checking safety")
                verify_future = executor.submit(
                    self.verification.verify,
                    state["user_content"],
                    plan.query,
                    upload_ctx.supplement_text,
                )
            with traced_stage(trace_id, session_id, "chat.retrieve"):
                context, sources, quality, suggestions = retrieval_future.result()
            if verify_future is not None:
                with traced_stage(trace_id, session_id, "chat.verify"):
                    verify_block = verify_future.result()
                    if verify_block:
                        state["supplement_parts"].append(verify_block)
        self._apply_quality(state, context, sources, quality, suggestions)
        return state

    def _bounded_tool_loop(self, state: ChatGraphState) -> ChatGraphState:
        if self._try_cache_hit(state):
            return state
        trace_id = state["trace_id"]
        session_id = state["session_id"]
        upload_ctx = state["upload_ctx"]
        plan = state["plan"]

        with traced_stage(trace_id, session_id, "chat.agent.retrieve"):
            context, sources, quality, suggestions = self._retrieve(
                *self._retrieval_args(state)
            )
            state["tool_steps"] += 1

        if state.get("needs_verification") and state["tool_steps"] < 3:
            self._append_step(state, "safety", "Checking safety")
            with traced_stage(trace_id, session_id, "chat.agent.verify"):
                verify_block = self.verification.verify(
                    state["user_content"],
                    plan.query,
                    upload_ctx.supplement_text,
                )
                state["tool_steps"] += 1
                if verify_block:
                    state["supplement_parts"].append(verify_block)

        if upload_ctx.supplement_text and state["tool_steps"] < 3:
            self._append_step(state, "compare", "Comparing sources")
            state["tool_steps"] += 1

        self._apply_quality(state, context, sources, quality, suggestions)
        return state

    def _generate_answer(self, state: ChatGraphState) -> ChatGraphState:
        if state.get("cached"):
            return state
        trace_id = state["trace_id"]
        session_id = state["session_id"]
        supplement = "\n\n".join(state["supplement_parts"]).strip() or None
        if state.get("reply_kind") == "no_info" and state.get("answer"):
            state["supplement"] = supplement
            return state
        with traced_stage(trace_id, session_id, "chat.answer"):
            answer = self.answerer.answer(
                state["trimmed_messages"],
                state.get("session_summary"),
                state["context"],
                state.get("language"),
                supplement,
                extras=state.get("extras") or None,
            )
        if state.get("preamble"):
            answer = f"{state['preamble']}{answer}"
        answer, followups = split_followups(answer)
        state["followups"] = followups
        state["supplement"] = supplement
        state["answer"] = answer
        self._append_step(state, "answer", "Preparing answer")
        return state

    def _save_assistant_message(self, state: ChatGraphState) -> ChatGraphState:
        trace_id = state["trace_id"]
        session_id = state["session_id"]
        with traced_stage(trace_id, session_id, "chat.save_assistant"):
            state["memory"].merge_summary_delta(state["session"], state["plan"].summary_delta)
            remember_turn = getattr(state["memory"], "remember_turn", None)
            if remember_turn and state.get("reply_kind") not in _NOISE_KINDS:
                remember_turn(state["session"], state["user_content"], state["answer"])
            self.repo.touch_session(state["session"])
            assistant_row = self.repo.add_message(
                state["db"],
                session_id,
                "assistant",
                state["answer"],
                state["sources"],
            )
            state["db"].commit()
            state["db"].refresh(state["user_row"])
            state["db"].refresh(assistant_row)
        state["assistant_row"] = assistant_row
        self._store_response(state)
        return state
