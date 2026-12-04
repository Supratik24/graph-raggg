"""GraphRAG hybrid retrieval.

Pipeline for one question (or a question + an upload-derived query):

1. Embed the query/queries.
2. Vector search three layers of the index: text units (passages), entities
   and community summaries.
3. Link entities lexically in the query text (exact names) and merge them with
   the vector-matched entities -> "seeds".
4. Expand across the knowledge graph. Non-hub neighbours are scored by how many
   *distinct seeds* they connect to (multi-seed intersection, e.g. herbs that
   treat "cough" AND pacify "vata"), damped by node degree so generic hub nodes
   never flood the context.
5. Gather readable fact triples (with provenance) and fetch the passages that
   support them; merge with the vector-hit passages.
6. Compose numbered ``--- Source [n] ...`` blocks so ``[n]`` citations stay valid.

If the graph has not been built yet, retrieval degrades to plain passage search.
Uploaded documents are only ever returned for the session that owns them.
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass, field
from typing import Any

from app import chroma_store
from app.config import settings
from app.embeddings import embed_query
from app.graph import constraints, global_search
from app.graph.store import KnowledgeGraph, get_graph

logger = logging.getLogger(__name__)

_MAX_QUERIES = 3
_ENTITY_HITS = 6
_COMMUNITY_HITS = 2
_MAX_SEEDS = 8
_MAX_FACTS_PER_ENTITY = 14
_MAX_FACTS_PER_CANDIDATE = 4
_SNIPPET = 400
# Cosine distances; vector hits further away than this are noise, not evidence.
_ENTITY_MAX_DIST = 0.6
_COMMUNITY_MAX_DIST = 0.7

_warned_no_graph = False

Row = tuple[str, str, dict[str, Any], float]  # id, document, metadata, distance


# --------------------------------------------------------------------------
# vector layer
# --------------------------------------------------------------------------
def _rows(res: dict[str, Any]) -> list[Row]:
    ids = (res.get("ids") or [[]])[0]
    docs = (res.get("documents") or [[]])[0]
    metas = (res.get("metadatas") or [[]])[0]
    dists = (res.get("distances") or [[]])[0]
    out: list[Row] = []
    for i, doc_id in enumerate(ids):
        out.append(
            (
                str(doc_id),
                (docs[i] if i < len(docs) else "") or "",
                (metas[i] if i < len(metas) else None) or {},
                float(dists[i]) if i < len(dists) and dists[i] is not None else 1.0,
            )
        )
    return out


def _search(
    embeddings: list[list[float]],
    n: int,
    session_id: str | None,
    kinds: tuple[str, ...],
) -> list[Row]:
    """Search every query embedding, merge by best distance, dedupe by id."""
    best: dict[str, Row] = {}
    for emb in embeddings:
        res = chroma_store.query_collection(emb, n_results=n, session_id=session_id, kinds=kinds)
        for row in _rows(res):
            cur = best.get(row[0])
            if cur is None or row[3] < cur[3]:
                best[row[0]] = row
    return sorted(best.values(), key=lambda r: r[3])[:n]


def _allowed(meta: dict[str, Any], session_id: str | None) -> bool:
    """Defence in depth: never surface another session's uploads."""
    if meta.get("source_type") == "upload":
        return bool(session_id) and meta.get("session_id") == session_id
    return True


# --------------------------------------------------------------------------
# graph layer
# --------------------------------------------------------------------------
def _seed_keys(
    kg: KnowledgeGraph, queries: list[str], entity_rows: list[Row]
) -> list[str]:
    seeds: list[str] = []

    def add(key: str | None) -> None:
        if key and key in kg.g and key not in seeds:
            seeds.append(key)

    for q in queries:  # exact mentions are the most precise signal
        for key in kg.find_entities(q):
            add(key)
    for doc_id, _doc, meta, _dist in entity_rows:
        add(str(meta.get("node_key") or doc_id.removeprefix("entity:")))
    return seeds[:_MAX_SEEDS]


def _other_end(src: str, dst: str, key: str) -> str:
    return dst if src == key else src


def _expand(
    kg: KnowledgeGraph, seeds: list[str], limit: int
) -> list[tuple[str, float, set[str]]]:
    """Rank non-hub neighbours of the seeds -> [(node_key, score, touched_seeds)]."""
    seed_set = set(seeds)
    touched: dict[str, set[str]] = {}
    weight: dict[str, float] = {}
    for s in seeds:
        for u, _rel, v, d in kg.edges_of(s):
            other = _other_end(u, v, s)
            if other == s or other in seed_set or kg.is_hub(other):
                continue
            touched.setdefault(other, set()).add(s)
            damp = 1.0 / math.log2(2 + kg.g.degree(other))
            weight[other] = weight.get(other, 0.0) + float(d.get("weight", 1)) * damp
    ranked = [
        (k, len(touched[k]) * 10.0 + weight[k], touched[k]) for k in touched
    ]
    # More distinct seeds first; then damped weight; name as stable tie-break.
    ranked.sort(key=lambda t: (-len(t[2]), -t[1], kg.node(t[0])["name"].lower()))
    return ranked[: max(0, limit)]


def _entity_facts(
    kg: KnowledgeGraph,
    key: str,
    focus: set[str],
    cap: int,
) -> tuple[list[str], list[str]]:
    """Readable facts + provenance unit ids for one entity.

    Hub entities (a dosha, a rasa...) touch hundreds of herbs, so for them we only
    keep facts that link to the other nodes already in play (``focus``).
    """
    hub = kg.is_hub(key)
    scored: list[tuple[float, str, list[str]]] = []
    for u, rel, v, d in kg.edges_of(key):
        other = _other_end(u, v, key)
        if hub and other not in focus:
            continue
        pri = 1000.0 if other in focus else 0.0
        scored.append((pri + float(d.get("weight", 1)), kg.fact_text(u, rel, v), d.get("units") or []))
    scored.sort(key=lambda t: -t[0])
    facts: list[str] = []
    units: list[str] = []
    seen: set[str] = set()
    for _s, text, us in scored:
        if text in seen:
            continue
        seen.add(text)
        facts.append(text)
        units.extend(us)
        if len(facts) >= cap:
            break
    return facts, units


# --------------------------------------------------------------------------
# composition
# --------------------------------------------------------------------------
def _similarities(
    keys: list[str], embeddings: list[list[float]], query: str, kg: KnowledgeGraph
) -> dict[str, float]:
    """Query-vs-herb similarity: stored entity embeddings, else lexical overlap."""
    sims: dict[str, float] = {}
    try:
        import numpy as np

        col = chroma_store.get_collection()
        qv = [np.asarray(e, dtype=float) for e in embeddings]
        qv = [v / (np.linalg.norm(v) or 1.0) for v in qv]
        for i in range(0, len(keys), 300):
            part = keys[i : i + 300]
            got = col.get(ids=[f"entity:{k}" for k in part], include=["embeddings"])
            for gid, vec in zip(got.get("ids") or [], got.get("embeddings") if got.get("embeddings") is not None else []):
                v = np.asarray(vec, dtype=float)
                v = v / (np.linalg.norm(v) or 1.0)
                sims[str(gid).removeprefix("entity:")] = max(float(v @ q) for q in qv)
    except Exception as exc:  # similarity only breaks ties; never fail retrieval on it
        logger.info("Entity-embedding similarity unavailable (%s); using lexical overlap", exc.__class__.__name__)
    for k in keys:
        sims.setdefault(k, constraints.lexical_overlap(query, kg, k))
    return sims


def _constraint_blocks(
    kg: KnowledgeGraph,
    query: str,
    embeddings: list[list[float]],
    cons: list[constraints.Constraint],
    topic_seeds: list[str],
    blocks: "_Blocks",
) -> int:
    """Relation-aware candidate search. Returns the number of herb blocks emitted."""
    matched = constraints.match_herbs(kg, cons)
    desc = constraints.describe_all(kg, cons)
    if not matched:
        body = f"No herb in the knowledge graph satisfies all of: {desc}."
        blocks.add("graph constraint match", "knowledge graph", "graph", body, body)
        return 0

    topic = set(topic_seeds)

    def topic_hits(herb: str) -> int:
        return sum(
            1
            for u, _r, v, _d in kg.edges_of(herb)
            if _other_end(u, v, herb) in topic
        )

    sims = _similarities(matched, embeddings, query, kg)
    ranked = sorted(
        matched,
        key=lambda h: (-topic_hits(h), -sims.get(h, 0.0), kg.node(h)["name"].lower()),
    )
    if topic:  # a named topic (e.g. "for cough") must matter: prefer herbs that link to it
        linked = [h for h in ranked if topic_hits(h) > 0]
        ranked = linked + [h for h in ranked if h not in set(linked)]
    shown = ranked[: max(1, settings.graph_herb_blocks)]

    header = (
        f"{len(matched)} herbs in the knowledge graph satisfy ALL of: {desc} "
        f"(a herb that balances all three doshas counts as pacifying each). "
        f"Showing the {len(shown)} most relevant."
    )
    blocks.add("graph constraint match", "knowledge graph", "graph", header, header)

    focus = {c.dosha for c in cons} | topic
    for h in shown:
        node = kg.node(h)
        facts, _units = _entity_facts(kg, h, focus, 10)
        verified = "; ".join(c.describe(kg) for c in cons)
        head = f"{node['name']} (Herb)" + (f": {node['description']}" if node["description"] else "")
        nl = chr(10)
        body = f"{head}{nl}Verified in graph: {verified}{nl}Facts:{nl}" + nl.join(f"- {f}" for f in facts)
        blocks.add("graph facts", node["name"], "graph", body, body)
    return len(shown)


class _Blocks:
    def __init__(self) -> None:
        self.texts: list[str] = []
        self.sources: list[dict[str, Any]] = []

    def add(self, label: str, source: str, source_type: str, body: str, snippet: str) -> None:
        rank = len(self.sources) + 1
        self.texts.append(f"--- Source [{rank}] ({label}) {source} ---\n{body}")
        self.sources.append(
            {
                "rank": rank,
                "source": source,
                "source_type": source_type,
                "snippet": snippet[:_SNIPPET],
            }
        )

    def result(self) -> tuple[str, list[dict[str, Any]]]:
        return "\n\n".join(self.texts), self.sources


def _normalise_queries(queries: list[str]) -> list[str]:
    out: list[str] = []
    for q in queries:
        q = (q or "").strip()
        if q and q not in out:
            out.append(q)
    return out[:_MAX_QUERIES]


@dataclass
class RetrievalResult:
    context: str
    sources: list[dict[str, Any]]
    mode: str  # 'local' | 'global' (the mode that actually produced the context)
    # How well the index covers the question: 'strong' | 'weak' | 'none'. Callers use it
    # to avoid confident answers from irrelevant passages (vector search always returns
    # *something*, so "no hits" never happens by itself).
    quality: str = "strong"
    # Closest known topics (entity names) to offer when quality is weak/none.
    suggestions: list[str] = field(default_factory=list)


_SPECIFIC_TYPES = frozenset(
    {"Herb", "Condition", "Formulation", "Food", "Therapy", "Practice", "BodySystem"}
)
# Cosine-distance bands (text-embedding-3-small); calibrated on the real index.
_UNIT_STRONG = 0.55
_UNIT_WEAK = 0.70
_ENTITY_STRONG = 0.45


def assess_quality(
    unit_best: float | None,
    entity_best: float | None,
    specific_seed_count: int,
    herb_blocks: int,
) -> str:
    """Pure helper: 'strong' | 'weak' | 'none' from retrieval evidence."""
    if herb_blocks or specific_seed_count:
        return "strong"
    if entity_best is not None and entity_best <= _ENTITY_STRONG:
        return "strong"
    if unit_best is not None and unit_best <= _UNIT_STRONG:
        return "strong"
    if (unit_best is not None and unit_best <= _UNIT_WEAK) or (
        entity_best is not None and entity_best <= _ENTITY_MAX_DIST
    ):
        return "weak"
    return "none"


def graph_retrieve(
    queries: list[str],
    session_id: str | None = None,
    top_k: int | None = None,
    mode: str | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    """Retrieve context for answering. Returns (context, sources); see retrieve_detailed."""
    r = retrieve_detailed(queries, session_id, top_k, mode)
    return r.context, r.sources


def _global_blocks(points: list[global_search.Point]) -> _Blocks:
    """One numbered block per community, ordered by its best point's score."""
    groups: dict[str, list[global_search.Point]] = {}
    for p in points:  # points arrive sorted best-first
        groups.setdefault(str(p.community_id), []).append(p)
    blocks = _Blocks()
    for pts in groups.values():
        lines = [f"- {p.description}" for p in pts]
        title = pts[0].title
        body = chr(10).join(lines)
        blocks.add("community report", f"Community: {title}", "graph", f"{title}{chr(10)}{body}", body)
    return blocks


def retrieve_detailed(
    queries: list[str],
    session_id: str | None = None,
    top_k: int | None = None,
    mode: str | None = None,
) -> RetrievalResult:
    """GraphRAG query. ``mode``: 'local' | 'global' | 'auto' (default: settings.search_mode).

    Local search is the fast default (no extra LLM calls). Global search is a
    map-reduce over community reports and is used for broad/thematic questions; it
    falls back to local when reports are unavailable or yield nothing.
    """
    global _warned_no_graph

    qs = _normalise_queries(queries)
    if not qs:
        return RetrievalResult("", [], "local")
    k = max(1, top_k or settings.retrieval_top_k)

    kg = get_graph()
    has_graph = kg.g.number_of_nodes() > 0

    requested = (mode or settings.search_mode or "auto").lower()
    if len(qs) > 1 and requested == "auto":
        requested = "local"  # an upload-derived second query means a specific, grounded question
    chosen = global_search.choose_mode(qs[0], kg if has_graph else None, requested) if has_graph else "local"
    if chosen == "global":
        reports = global_search.load_reports()
        points = global_search.global_points(qs[0], reports) if reports else []
        if points:
            blocks = _global_blocks(points)
            ctx, srcs = blocks.result()
            return RetrievalResult(ctx, srcs, "global")
        logger.info("Global search unavailable or empty; falling back to local search.")

    embeddings = [embed_query(q) for q in qs]
    if not has_graph and not _warned_no_graph:
        logger.warning("Knowledge graph is empty or missing; using passage search only.")
        _warned_no_graph = True

    unit_rows = [r for r in _search(embeddings, k, session_id, ("unit",)) if _allowed(r[2], session_id)]

    blocks = _Blocks()
    support_ids: list[str] = []
    herb_blocks = 0
    entity_rows: list[Row] = []
    specific_seeds = 0

    if has_graph:
        entity_rows = [
            r
            for r in _search(embeddings, _ENTITY_HITS, session_id, ("entity",))
            if r[3] <= _ENTITY_MAX_DIST
        ]
        community_rows = [
            r
            for r in _search(embeddings, _COMMUNITY_HITS, session_id, ("community",))
            if r[3] <= _COMMUNITY_MAX_DIST
        ]
        seeds = _seed_keys(kg, qs, entity_rows)
        specific_seeds = sum(
            1
            for q in qs
            for key in kg.find_entities(q)
            if kg.node(key)["type"] in _SPECIFIC_TYPES and kg.g.degree(key) >= 2
        )
        candidates = _expand(kg, seeds, settings.graph_expand_candidates) if seeds else []
        cand_keys = [c[0] for c in candidates]
        focus = set(seeds) | set(cand_keys)
        topic_seeds = [s for s in seeds if not kg.is_hub(s)]

        # Hub seeds (a dosha, a rasa...) are CONSTRAINTS, never topics: they get no fact
        # block. "Which herbs pacify vata and kapha but not pitta?" is answered by
        # filtering herbs on those relations, not by dumping a hub's arbitrary neighbours.
        cons = constraints.parse_constraints(qs[0], kg)
        if cons:
            herb_blocks = _constraint_blocks(
                kg, qs[0], embeddings, cons, topic_seeds, blocks
            )

        # One facts block per topic (non-hub) seed entity.
        for key in topic_seeds:
            facts, units = _entity_facts(kg, key, focus, _MAX_FACTS_PER_ENTITY)
            node = kg.node(key)
            if not facts and not node["description"]:
                continue
            head = f"{node['name']} ({node['type']})"
            if node["description"]:
                head += f": {node['description']}"
            body = head + ("\nFacts:\n" + "\n".join(f"- {f}" for f in facts) if facts else "")
            blocks.add("graph facts", node["name"], "graph", body, body)
            support_ids.extend(units)
            support_ids.extend(node.get("units") or [])

        # One block listing the best multi-seed connections.
        if candidates and not herb_blocks:
            lines: list[str] = []
            seed_set = set(seeds)
            for key, _score, touched in candidates:
                node = kg.node(key)
                parts: list[str] = []
                for u, rel, v, d in kg.edges_of(key):
                    if _other_end(u, v, key) in seed_set:
                        parts.append(kg.fact_text(u, rel, v))
                        support_ids.extend(d.get("units") or [])
                        if len(parts) >= _MAX_FACTS_PER_CANDIDATE:
                            break
                tag = f" [links {len(touched)} of your topics]" if len(seeds) > 1 else ""
                lines.append(f"- {node['name']} ({node['type']}){tag}: " + "; ".join(parts))
            body = "Graph connections:\n" + "\n".join(lines)
            blocks.add("graph connections", "knowledge graph", "graph", body, body)

        # Community reports of the communities the matched entities belong to.
        shown_communities: set[str] = set()
        for rep_ in global_search.reports_for_entities(global_search.load_reports(), topic_seeds, 2):
            shown_communities.add(str(rep_.get("community_id")))
            text = global_search.report_text(rep_)
            blocks.add("community report", f"Community: {rep_.get('title') or 'topic'}", "graph", text, text)
        for _id, doc, meta, _dist in community_rows:
            if str(meta.get("community_id")) in shown_communities or not doc.strip():
                continue
            title = str(meta.get("title") or "topic overview")
            blocks.add("community report", f"Community: {title}", "graph", doc, doc)

    # Passages: vector hits first, then passages that back the graph facts.
    support: list[tuple[str, str, dict[str, Any]]] = []
    if support_ids:
        uniq = list(dict.fromkeys(support_ids))[: k * 2]
        try:
            support = [(i, d, m or {}) for i, d, m in chroma_store.get_by_ids(uniq)]
        except Exception as exc:  # provenance is a bonus; never fail the answer on it
            logger.warning("Fetching supporting units failed: %s", exc)

    # Herb blocks already carry the facts; keep fewer raw passages to bound the context.
    passage_cap = max(2, k // 2) if herb_blocks else k
    seen_ids: set[str] = set()
    seen_text: set[str] = set()
    passages: list[tuple[str, dict[str, Any]]] = []
    for pid, doc, meta in [(r[0], r[1], r[2]) for r in unit_rows] + support:
        if pid in seen_ids or not doc.strip() or not _allowed(meta, session_id):
            continue
        key = doc[:240]
        if key in seen_text:
            continue
        seen_ids.add(pid)
        seen_text.add(key)
        passages.append((doc, meta))
        if len(passages) >= passage_cap:
            break

    for doc, meta in passages:
        src = str(meta.get("source", "unknown"))
        blocks.add("passage", src, str(meta.get("source_type") or "document"), doc, doc)

    ctx, srcs = blocks.result()
    unit_best = unit_rows[0][3] if unit_rows else None
    entity_best = entity_rows[0][3] if entity_rows else None
    quality = assess_quality(unit_best, entity_best, specific_seeds, herb_blocks)
    suggestions: list[str] = []
    if quality != "strong" and has_graph:
        suggestions = _nearest_topics(kg, embeddings, session_id)
    return RetrievalResult(ctx, srcs, "local", quality, suggestions)


def _nearest_topics(
    kg: KnowledgeGraph, embeddings: list[list[float]], session_id: str | None, n: int = 3
) -> list[str]:
    """Closest herbs/conditions/etc. in the index, ignoring the relevance cutoff."""
    try:
        rows = _search(embeddings, 12, session_id, ("entity",))
    except Exception as exc:  # suggestions are a nicety; never fail retrieval on them
        logger.warning("Nearest-topic lookup failed: %s", exc)
        return []
    out: list[str] = []
    for doc_id, _doc, meta, _dist in rows:
        key = str(meta.get("node_key") or doc_id.removeprefix("entity:"))
        if key not in kg.g or kg.is_hub(key):
            continue
        node = kg.node(key)
        if node["type"] not in _SPECIFIC_TYPES or kg.g.degree(key) < 2:
            continue
        if node["name"] not in out:
            out.append(node["name"])
        if len(out) >= n:
            break
    return out
