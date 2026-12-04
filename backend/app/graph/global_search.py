"""GraphRAG GLOBAL search (map-reduce over community reports) + the local/global router.

Local search answers questions about specific entities ("benefits of tulsi").
Global search answers broad, thematic questions ("what are the main approaches to
digestion problems?") that no single passage or entity can answer: the community
reports (LLM summaries of graph communities) are the evidence.

MAP     batches of reports (rating-sorted, token-budgeted, small thread pool) -> an LLM
        extracts scored key points relevant to the question.
REDUCE  the highest-scoring points across all batches are merged (deduped, budgeted)
        into numbered context blocks; the normal answer step writes the final answer.

Reports come from the sidecar ``community_reports.json`` written at ingest
(list of {community_id, level, title, summary, rating, findings, members}). If it is
missing, global search reports itself as unavailable and callers fall back to local.
"""

from __future__ import annotations

import json
import logging
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any

from app.config import settings
from app.graph.store import KnowledgeGraph

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------- reports --
_lock = threading.Lock()
_cache: tuple[float, list[dict[str, Any]]] | None = None


def reports_path():
    return settings.graph_path.with_name("community_reports.json")


def load_reports() -> list[dict[str, Any]]:
    """Community reports from the sidecar JSON (cached; reloads when rebuilt)."""
    global _cache
    path = reports_path()
    if not path.is_file():
        return []
    mtime = path.stat().st_mtime
    with _lock:
        if _cache is not None and _cache[0] == mtime:
            return _cache[1]
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            logger.warning("Could not read community reports: %s", exc)
            return []
        reports = [r for r in raw if isinstance(r, dict) and (r.get("summary") or r.get("findings"))]
        _cache = (mtime, reports)
        return reports


def _findings(report: dict[str, Any], limit: int = 6) -> list[str]:
    out: list[str] = []
    for f in report.get("findings") or []:
        if isinstance(f, dict):
            text = str(f.get("summary") or f.get("explanation") or "").strip()
        else:
            text = str(f).strip()
        if text:
            out.append(text)
        if len(out) >= limit:
            break
    return out


def report_text(report: dict[str, Any]) -> str:
    parts = [str(report.get("title") or "Community"), str(report.get("summary") or "").strip()]
    finds = _findings(report)
    if finds:
        parts.append("Key findings:\n" + "\n".join(f"- {f}" for f in finds))
    return "\n".join(p for p in parts if p)


def reports_for_entities(
    reports: list[dict[str, Any]], seeds: list[str], limit: int = 2
) -> list[dict[str, Any]]:
    """Reports of the communities the matched entities belong to (local search)."""
    if not seeds:
        return []
    seed_set = set(seeds)
    scored: list[tuple[int, float, int, dict[str, Any]]] = []
    for r in reports:
        hit = len(seed_set & set(r.get("members") or []))
        if hit:
            # More matched seeds first; then rating; finer (higher level) communities first.
            scored.append((hit, float(r.get("rating") or 0), int(r.get("level") or 0), r))
    scored.sort(key=lambda t: (-t[0], -t[1], -t[2]))
    seen: set[Any] = set()
    out: list[dict[str, Any]] = []
    for _h, _rt, _lv, r in scored:
        cid = r.get("community_id")
        if cid in seen:
            continue
        seen.add(cid)
        out.append(r)
        if len(out) >= limit:
            break
    return out


# ----------------------------------------------------------------- router --
_GLOBAL_CUES = re.compile(
    r"\b(overview|summari[sz]e|summary|themes?|compare|comparison|compared|main|major|"
    r"key|across|in general|generally|big picture|categories|categorie|types of|"
    r"kinds of|approaches|different ways|various|common|principles|broadly|"
    r"what are the (?:main|major|different|various|common|best|top)|"
    r"tell me about ayurveda|how does ayurveda)\b",
    re.IGNORECASE,
)


def llm_json(system: str, user: str, model: str | None = None) -> str:
    from app.llm.client import complete_json

    return complete_json(
        model=model or settings.openai_chat_model or "gpt-4o-mini",
        messages=[
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        temperature=0.0,
    )


def choose_mode(query: str, kg: KnowledgeGraph | None, requested: str = "auto") -> str:
    """'local' (default, no LLM call) or 'global'.

    Heuristics first: a thematic cue word and no specific (non-hub) entity named in the
    question => global. A cue word *with* a named entity is ambiguous ("compare tulsi
    and ginger"): local unless SEARCH_ROUTER_LLM is on, then one cheap LLM call decides.
    """
    if requested in ("local", "global"):
        return requested
    if not _GLOBAL_CUES.search(query or ""):
        return "local"
    entities = [k for k in (kg.find_entities(query) if kg else []) if not kg.is_hub(k)]
    if not entities:
        return "global"
    if not settings.search_router_llm:
        return "local"
    try:
        out = json.loads(
            llm_json(
                'Classify the question. "global" = broad/thematic, answered by summarising '
                'many topics. "local" = about specific named things. Reply {"mode":"local|global"}.',
                query[:600],
            )
        )
        return "global" if str(out.get("mode")).lower() == "global" else "local"
    except Exception as exc:
        logger.info("Router LLM failed (%s); using local", exc.__class__.__name__)
        return "local"


# -------------------------------------------------------------- map-reduce --
@dataclass
class Point:
    community_id: Any
    title: str
    description: str
    score: float


_MAP_SYSTEM = """You help answer a broad question using community reports from an Ayurveda knowledge graph.
Given the QUESTION and a batch of REPORTS, list the key points from the reports that help answer it.
Rules:
- Use only information in the reports; do not invent facts.
- Each point: one or two sentences, with the community_id of the report it came from.
- score each point 0-100 by how directly it helps answer the question; omit irrelevant ones (score 0).
Reply ONLY as JSON: {"points":[{"community_id": "<id>", "description": "<text>", "score": <0-100>}]}"""


def _pick_level(reports: list[dict[str, Any]], wanted: int) -> list[dict[str, Any]]:
    levels = sorted({int(r.get("level") or 0) for r in reports})
    if not levels:
        return []
    level = min(levels, key=lambda lv: (abs(lv - wanted), lv))
    return [r for r in reports if int(r.get("level") or 0) == level]


def _batches(reports: list[dict[str, Any]], budget_chars: int) -> list[list[dict[str, Any]]]:
    out: list[list[dict[str, Any]]] = []
    cur: list[dict[str, Any]] = []
    size = 0
    for r in reports:  # already rating-sorted
        n = len(report_text(r))
        if cur and size + n > budget_chars:
            out.append(cur)
            cur, size = [], 0
        cur.append(r)
        size += n
    if cur:
        out.append(cur)
    return out


def _map_batch(query: str, batch: list[dict[str, Any]]) -> list[Point]:
    by_id = {str(r.get("community_id")): r for r in batch}
    body = "\n\n".join(
        f"[community_id={r.get('community_id')}] (rating {r.get('rating', '?')})\n{report_text(r)}"
        for r in batch
    )
    try:
        data = json.loads(llm_json(_MAP_SYSTEM, f"QUESTION: {query}\n\nREPORTS:\n{body}"))
    except Exception as exc:
        logger.warning("Global-search map step failed: %s", exc.__class__.__name__)
        return []
    points: list[Point] = []
    for p in data.get("points") or []:
        try:
            score = float(p.get("score") or 0)
            desc = str(p.get("description") or "").strip()
        except (TypeError, ValueError, AttributeError):
            continue
        cid = str(p.get("community_id"))
        if score <= 0 or not desc or cid not in by_id:
            continue
        points.append(Point(cid, str(by_id[cid].get("title") or "Community"), desc, score))
    return points


def global_points(query: str, reports: list[dict[str, Any]] | None = None) -> list[Point]:
    """MAP over rating-sorted, budgeted report batches; REDUCE to the best points."""
    reports = load_reports() if reports is None else reports
    pool = _pick_level(reports, settings.global_search_level)
    if not pool:
        return []
    pool.sort(key=lambda r: -float(r.get("rating") or 0))
    pool = pool[: settings.global_max_reports]
    batches = _batches(pool, settings.global_map_batch_chars)
    workers = max(1, min(settings.global_map_workers, len(batches)))
    with ThreadPoolExecutor(max_workers=workers) as ex:
        mapped = list(ex.map(lambda b: _map_batch(query, b), batches))

    best: dict[str, Point] = {}
    for pts in mapped:
        for p in pts:
            key = re.sub(r"\W+", " ", p.description.lower()).strip()
            if key not in best or p.score > best[key].score:
                best[key] = p
    ranked = sorted(best.values(), key=lambda p: -p.score)
    kept: list[Point] = []
    used = 0
    for p in ranked:
        if len(kept) >= settings.global_max_points or used + len(p.description) > settings.global_reduce_chars:
            break
        kept.append(p)
        used += len(p.description)
    return kept
