"""Build the GraphRAG knowledge base: graph + vector index (units/entities/communities)."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from app import chroma_store
from app.config import settings
from app.embeddings import embed_texts
import json

from app.graph.communities import build_reports, detect_hierarchy
from app.graph.extract import ExtractCache, extract_units, summarize_descriptions
from app.graph.herb_graph import add_herbs
from app.graph.store import KnowledgeGraph
from app.graph.textunits import TextUnit, split_units
from app.ingest.loaders import discover_file_sources, read_plain_path

logger = logging.getLogger(__name__)

MIN_TEXT_CHARS = 80
TOP_FACTS_PER_ENTITY = 12


def _find_herb_json(data_dir: Path) -> Path | None:
    direct = data_dir / "herb-database-main" / "herb-database-main" / "herb.json"
    if direct.is_file():
        return direct
    alt = sorted(data_dir.rglob("herb.json"))
    return alt[0] if alt else None


def _load_text_units(
    data_dir: Path, herb_json: Path | None, max_units: int | None
) -> list[tuple[TextUnit, dict[str, Any]]]:
    herb_dir = herb_json.parent.resolve() if herb_json else None
    out: list[tuple[TextUnit, dict[str, Any]]] = []
    for path in discover_file_sources(data_dir):
        if herb_dir is not None and herb_dir in path.resolve().parents:
            continue  # dataset README/licence files, not knowledge
        try:
            text = read_plain_path(path)
        except Exception as exc:
            logger.warning("Failed to read %s: %s", path.name, exc.__class__.__name__)
            continue
        if len(text.strip()) < MIN_TEXT_CHARS:
            continue
        for u in split_units(text, path.name, settings.unit_max_chars):
            meta = {
                "source": path.name,  # file name only, never a server path
                "source_type": path.suffix.lower().lstrip(".") or "txt",
                "heading": u.heading,
                "chunk_index": u.index,
            }
            out.append((u, meta))
            if max_units is not None and len(out) >= max_units:
                return out
    return out


def entity_document(kg: KnowledgeGraph, key: str) -> str:
    n = kg.node(key)
    facts: list[tuple[int, str]] = []
    for u, rel, v, d in kg.edges_of(key):
        facts.append((d.get("weight", 1), kg.fact_text(u, rel, v)))
    facts.sort(key=lambda t: -t[0])
    head = f"{n['name']} ({n['type']})"
    if n.get("description"):
        head += f": {n['description']}"
    body = "; ".join(f for _, f in facts[:TOP_FACTS_PER_ENTITY])
    return f"{head}. Facts: {body}" if body else head


def _drop_derived_records() -> None:
    col = chroma_store.get_collection()
    try:
        col.delete(where={"kind": {"$in": ["entity", "community"]}})
    except Exception:
        pass


def _embed_upsert(
    ids: list[str], docs: list[str], metas: list[dict[str, Any]]
) -> None:
    # Chroma rejects duplicate ids in one call (the herb dataset has duplicate rows).
    seen: set[str] = set()
    keep = [i for i, uid in enumerate(ids) if not (uid in seen or seen.add(uid))]
    ids = [ids[i] for i in keep]
    docs = [docs[i] for i in keep]
    metas = [metas[i] for i in keep]
    if not docs:
        return
    vectors = embed_texts(docs)
    chroma_store.upsert_chunks(docs, metas, vectors, ids=ids)


def build_knowledge_base(
    clear: bool = False, extract: bool = True, max_units: int | None = None
) -> dict[str, Any]:
    data_dir = settings.data_dir.resolve()
    if not data_dir.is_dir():
        raise FileNotFoundError(f"DATA_DIR is not a directory: {data_dir}")

    if clear:
        chroma_store.clear_shared()  # keeps users' private upload vectors
    kg = KnowledgeGraph()

    # 1) structured herbs -> graph (deterministic, free)
    herb_json = _find_herb_json(data_dir)
    herb_units = add_herbs(kg, herb_json) if herb_json else []
    logger.info("herbs: %d records", len(herb_units))

    # 2) free text -> section-aware units
    text_units = _load_text_units(data_dir, herb_json, max_units)
    logger.info("text units: %d", len(text_units))

    # 3) LLM extraction
    stats = {"llm_calls": 0, "skipped_cached": 0, "failed": 0}
    cache = ExtractCache(settings.extract_cache_path)
    if extract and text_units:
        stats = extract_units(kg, [u for u, _ in text_units], cache)
    if extract:
        # merge repeated entity/relation descriptions into one (cached)
        ds = summarize_descriptions(kg, cache)
        for k in stats:
            stats[k] += ds.get(k, 0)

    # 4) hierarchical communities (+ LLM reports when extraction is on)
    levels = detect_hierarchy(kg) if kg.g.number_of_nodes() else []
    reports: list[dict[str, Any]] = []
    if extract and levels:
        reports = build_reports(kg, levels, cache)
        for r in reports:
            if r.pop("_called", False):
                stats["llm_calls"] += 1
            else:
                stats["skipped_cached"] += 1
    else:
        for lvl, comms in enumerate(levels):  # membership only, no reports
            for cid, members in enumerate(comms):
                for m in members:
                    kg.g.nodes[m].setdefault("communities", {})[str(lvl)] = cid
    n_communities = sum(len(c) for c in levels)

    # 5) index
    _embed_upsert(
        [uid for uid, _, _ in herb_units],
        [t for _, t, _ in herb_units],
        [m for _, _, m in herb_units],
    )
    _embed_upsert(
        [u.id for u, _ in text_units],
        [u.text for u, _ in text_units],
        [m for _, m in text_units],
    )
    # Drop stale entity/community vectors only now, after the slow LLM stages
    # succeeded, so a failed build leaves the previous index intact.
    _drop_derived_records()
    keys = list(kg.g.nodes)
    _embed_upsert(
        [f"entity:{k}" for k in keys],
        [entity_document(kg, k) for k in keys],
        [
            {
                "kind": "entity",
                "source": kg.node(k)["name"],
                "source_type": "graph",
                "node_key": k,
                "entity_type": kg.node(k)["type"],
            }
            for k in keys
        ],
    )
    _embed_upsert(
        [r["id"] for r in reports],
        [r["doc"] for r in reports],
        [
            {
                "kind": "community",
                "source": f"Community: {r['title']}",
                "source_type": "graph",
                "level": r["level"],
                "community_id": r["community_id"],
                "title": r["title"],
                "rating": r["rating"],
                "size": r["size"],
            }
            for r in reports
        ],
    )

    # sidecar so Global Search can load reports without touching Chroma
    sidecar = settings.graph_path.with_name("community_reports.json")
    sidecar.parent.mkdir(parents=True, exist_ok=True)
    sidecar.write_text(json.dumps(reports, ensure_ascii=False), encoding="utf-8")
    kg.save()
    try:  # answers/searches cached against the old index are now stale
        from app.cache.response_cache import clear_caches

        clear_caches()
    except Exception:
        logger.warning("could not clear chat caches after build", exc_info=True)
    result = {
        "nodes": kg.g.number_of_nodes(),
        "edges": kg.g.number_of_edges(),
        "units": len(herb_units) + len(text_units),
        "entities": len(keys),
        "communities": n_communities,
        "levels": len(levels),
        "reports": len(reports),
        "llm_calls": stats["llm_calls"],
        "skipped_cached": stats["skipped_cached"],
        "failed": stats.get("failed", 0),
    }
    logger.info("knowledge base built: %s", result)
    return result
