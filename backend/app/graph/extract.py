"""LLM entity/relation extraction over text units, cached and resumable."""

from __future__ import annotations

import hashlib
import json
import logging
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

from app.config import settings
from app.graph.schema import NODE_TYPES, RELATIONS, coerce_relation, coerce_type
from app.graph.store import KnowledgeGraph
from app.graph.textunits import TextUnit
from app.llm.client import complete_chat, complete_json

logger = logging.getLogger(__name__)

PROMPT_VERSION = "v2"
SUMMARY_VERSION = "s1"
MAX_SNIPPETS = 8
# Bound LLM spend on description merging; the rest fall back to joined snippets.
MAX_NODE_SUMMARIES = 500
MAX_EDGE_SUMMARIES = 300
MAX_NAME_LEN = 80
MAX_ENTITIES_PER_UNIT = 25
MAX_RELATIONS_PER_UNIT = 40

SYSTEM_PROMPT = f"""You extract a knowledge graph from Ayurveda reference text.
Return ONLY JSON: {{"entities": [{{"name": str, "type": str, "description": str}}],
"relations": [{{"source": str, "relation": str, "target": str, "description": str}}]}}

Entity types (use exactly one): {", ".join(NODE_TYPES)}.
Relations (use exactly one): {", ".join(RELATIONS)}.

Rules:
- Only extract what the text explicitly states. Never add outside knowledge.
- Prefer the common English or Sanskrit name; use singular, no parentheses.
- Skip figure captions, page numbers, author names and generic words.
- Entity "description" is ONE sentence from the text about that entity (may be empty).
- Relation "description" is ONE sentence explaining why the two are related.
- Relation source/target must be names that appear in "entities".
- Doshas are Vata, Pitta, Kapha (type Dosha). An herb that reduces a dosha
  "pacifies" it; one that increases it "aggravates" it.
- If the text has nothing useful, return {{"entities": [], "relations": []}}."""


def cache_key(unit_text: str) -> str:
    return hashlib.sha1(f"{PROMPT_VERSION}|{unit_text}".encode("utf-8")).hexdigest()


class ExtractCache:
    """Append-only jsonl cache; thread-safe; survives crashes (resumable)."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()
        self._data: dict[str, dict[str, Any]] = {}
        if path.is_file():
            for line in path.read_text(encoding="utf-8").splitlines():
                try:
                    row = json.loads(line)
                    self._data[row["key"]] = row["value"]
                except (ValueError, KeyError):
                    continue  # tolerate a truncated last line

    def get(self, key: str) -> dict[str, Any] | None:
        return self._data.get(key)

    def put(self, key: str, value: dict[str, Any]) -> None:
        with self._lock:
            self._data[key] = value
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as f:
                f.write(json.dumps({"key": key, "value": value}, ensure_ascii=False) + "\n")


def parse_extraction(raw: str) -> dict[str, list[dict[str, str]]]:
    """Tolerant JSON parsing: strips code fences, finds the outer object."""
    empty: dict[str, list[dict[str, str]]] = {"entities": [], "relations": []}
    s = (raw or "").strip()
    if s.startswith("```"):
        s = s.strip("`")
        if s.lower().startswith("json"):
            s = s[4:]
    start, end = s.find("{"), s.rfind("}")
    if start < 0 or end <= start:
        return empty
    try:
        obj = json.loads(s[start : end + 1])
    except ValueError:
        return empty
    if not isinstance(obj, dict):
        return empty
    ents = [e for e in obj.get("entities") or [] if isinstance(e, dict)]
    rels = [r for r in obj.get("relations") or [] if isinstance(r, dict)]
    return {
        "entities": ents[:MAX_ENTITIES_PER_UNIT],
        "relations": rels[:MAX_RELATIONS_PER_UNIT],
    }


def _valid_name(name: Any) -> str | None:
    if not isinstance(name, str):
        return None
    n = " ".join(name.split()).strip(" .,;:-\"'")
    if not (2 <= len(n) <= MAX_NAME_LEN):
        return None
    if sum(c.isalpha() for c in n) < 2:
        return None
    return n


def _extract_one(unit: TextUnit) -> dict[str, Any]:
    model = settings.extract_model or settings.openai_chat_model
    raw = complete_json(
        model=model,
        messages=[
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": unit.text},
        ],
        temperature=0.0,
    )
    return parse_extraction(raw)


def extract_units(
    kg: KnowledgeGraph, units: list[TextUnit], cache: ExtractCache
) -> dict[str, int]:
    """Extract entities/relations for ``units`` into ``kg``. Returns counters."""
    stats = {"llm_calls": 0, "skipped_cached": 0, "failed": 0}
    results: dict[str, dict[str, Any]] = {}
    todo: list[TextUnit] = []
    for u in units:
        hit = cache.get(cache_key(u.text))
        if hit is not None:
            results[u.id] = hit
            stats["skipped_cached"] += 1
        else:
            todo.append(u)

    workers = max(1, settings.extract_workers)
    done = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(_extract_one, u): u for u in todo}
        for fut in as_completed(futures):
            u = futures[fut]
            done += 1
            try:
                res = fut.result()
                stats["llm_calls"] += 1
                cache.put(cache_key(u.text), res)
                results[u.id] = res
            except Exception as exc:  # one bad unit must not kill the build
                stats["failed"] += 1
                logger.warning("extraction failed for unit %s: %s", u.id[:8], exc.__class__.__name__)
            if done % 25 == 0:
                logger.info("extraction progress %d/%d", done, len(todo))

    for u in units:  # deterministic merge order
        res = results.get(u.id)
        if res:
            _merge(kg, res, u.id)
    return stats


def _merge(kg: KnowledgeGraph, res: dict[str, Any], unit_id: str) -> None:
    keys: dict[str, str] = {}
    for e in res.get("entities", []):
        name = _valid_name(e.get("name"))
        if not name:
            continue
        key = kg.upsert_node(
            name,
            coerce_type(e.get("type")),
            description=str(e.get("description") or "")[:300],
            unit_id=unit_id,
        )
        if key:
            keys[" ".join(name.lower().split())] = key
            _add_snippet(kg.g.nodes[key], e.get("description"))
    for r in res.get("relations", []):
        s, t = _valid_name(r.get("source")), _valid_name(r.get("target"))
        if not s or not t:
            continue
        sk = keys.get(" ".join(s.lower().split())) or kg.upsert_node(s, "Concept", unit_id=unit_id)
        tk = keys.get(" ".join(t.lower().split())) or kg.upsert_node(t, "Concept", unit_id=unit_id)
        if sk and tk:
            rel = coerce_relation(r.get("relation"))
            kg.add_relation(sk, rel, tk, unit_id)
            if sk != tk:
                _add_snippet(kg.g.edges[sk, tk, rel], r.get("description"))


def _add_snippet(data: dict[str, Any], text: Any) -> None:
    """Remember every distinct description seen for a node/edge (capped)."""
    if not isinstance(text, str):
        return
    t = " ".join(text.split())[:300]
    if len(t) < 8:
        return
    snips: list[str] = data.setdefault("desc_snips", [])
    if t.lower() not in {s.lower() for s in snips} and len(snips) < MAX_SNIPPETS:
        snips.append(t)


def _summarise(cache: ExtractCache, subject: str, snips: list[str]) -> tuple[str, bool]:
    """Merge several descriptions into one. Returns (text, was_llm_call)."""
    key = hashlib.sha1(
        f"{SUMMARY_VERSION}|{subject}|{'|'.join(sorted(snips))}".encode("utf-8")
    ).hexdigest()
    hit = cache.get(key)
    if hit is not None:
        return hit["text"], False
    text = complete_chat(
        model=settings.extract_model or settings.openai_chat_model,
        messages=[
            {
                "role": "system",
                "content": "Merge the descriptions below into ONE coherent description "
                "of at most 2 sentences. Use only the given text; keep every distinct "
                "fact; resolve duplicates. Reply with the description only.",
            },
            {
                "role": "user",
                "content": f"Subject: {subject}" + "".join(f"\n- {s}" for s in snips),
            },
        ],
        temperature=0.0,
    ).strip()
    if not text:
        raise ValueError("empty summary")
    cache.put(key, {"text": text})
    return text, True


def summarize_descriptions(kg: KnowledgeGraph, cache: ExtractCache) -> dict[str, int]:
    """Collapse each node's/edge's description snippets into one description.

    One snippet -> used as-is. Several -> LLM merge (cached), capped by
    MAX_NODE_SUMMARIES / MAX_EDGE_SUMMARIES; beyond the cap the first snippets
    are joined so nothing is lost silently.
    """
    stats = {"llm_calls": 0, "skipped_cached": 0, "failed": 0}
    jobs: list[tuple[dict[str, Any], str, list[str]]] = []
    for key, data in kg.g.nodes(data=True):
        snips = data.get("desc_snips") or []
        if len(snips) == 1:
            data["description"] = snips[0]
        elif snips:
            jobs.append((data, data["name"], snips))
    node_jobs = sorted(jobs, key=lambda j: -len(j[2]))
    edge_jobs: list[tuple[dict[str, Any], str, list[str]]] = []
    for u, v, rel, data in kg.g.edges(keys=True, data=True):
        snips = data.get("desc_snips") or []
        if len(snips) == 1:
            data["description"] = snips[0]
        elif snips:
            edge_jobs.append((data, kg.fact_text(u, rel, v), snips))
    edge_jobs.sort(key=lambda j: -len(j[2]))

    work = node_jobs[:MAX_NODE_SUMMARIES] + edge_jobs[:MAX_EDGE_SUMMARIES]
    for data, _, snips in node_jobs[MAX_NODE_SUMMARIES:] + edge_jobs[MAX_EDGE_SUMMARIES:]:
        data["description"] = " ".join(snips[:3])[:600]

    def run(job):
        data, subject, snips = job
        return data, _summarise(cache, subject, snips)

    with ThreadPoolExecutor(max_workers=max(1, settings.extract_workers)) as pool:
        futs = {pool.submit(run, j): j for j in work}
        for fut in as_completed(futs):
            data, _, snips = futs[fut]
            try:
                d, (text, called) = fut.result()
                d["description"] = text
                stats["llm_calls" if called else "skipped_cached"] += 1
            except Exception as exc:
                stats["failed"] += 1
                logger.warning("description merge failed: %s", exc.__class__.__name__)
                data["description"] = " ".join(snips[:3])[:600]
    return stats
