"""Hierarchical community detection + community reports (GraphRAG indexing).

Microsoft GraphRAG uses hierarchical Leiden. This module uses
``networkx.community.louvain_partitions`` (seeded) as the substitute: it yields
one partition per aggregation pass, i.e. a nested hierarchy from fine (level 0)
to coarse (last level). Leiden proper needs igraph+leidenalg, which are not
required dependencies; the report/level structure here is identical, so swapping
the partitioner later does not change any consumer.

Hub nodes (HUB_TYPES: doshas, rasas, gunas...) take part in detection with
heavily damped edge weights so they connect herbs without gluing the whole
graph into one blob, and are then removed from the member lists.
"""

from __future__ import annotations

import hashlib
import json
import logging
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any

import networkx as nx
from networkx.algorithms.community import louvain_partitions

from app.config import settings
from app.graph.extract import ExtractCache
from app.graph.store import KnowledgeGraph
from app.llm.client import complete_json

logger = logging.getLogger(__name__)

MIN_COMMUNITY_SIZE = 4
HUB_EDGE_DAMPING = 0.15
MAX_MEMBERS_IN_PROMPT = 25
MAX_FACTS_IN_PROMPT = 30
MAX_CHILD_REPORTS_IN_PROMPT = 12
REPORT_VERSION = "r1"

REPORT_PROMPT = """You write a report on a community of related Ayurveda entities from a knowledge graph.
Return ONLY JSON:
{"title": str (max 8 words, specific),
 "summary": str (2-4 sentences: what unites these entities),
 "rating": number 0-10 (importance of this community for answering Ayurveda questions),
 "findings": [{"summary": str (one line), "explanation": str (1-3 sentences)}]}
Give 3-6 findings. Use ONLY the entities, descriptions, facts and sub-community
reports provided. Do not add outside knowledge."""


def _undirected(kg: KnowledgeGraph) -> nx.Graph:
    und = nx.Graph()
    und.add_nodes_from(kg.g.nodes)
    for u, v, d in kg.g.edges(data=True):
        w = float(d.get("weight", 1))
        if kg.is_hub(u) or kg.is_hub(v):
            w *= HUB_EDGE_DAMPING
        if und.has_edge(u, v):
            und[u][v]["weight"] += w
        else:
            und.add_edge(u, v, weight=w)
    und.remove_nodes_from(list(nx.isolates(und)))
    return und


def detect_hierarchy(kg: KnowledgeGraph) -> list[list[list[str]]]:
    """Return levels (0 = finest); each level is a list of member-key lists
    (hub nodes removed, communities below MIN_COMMUNITY_SIZE dropped, identical
    repeats of a lower level skipped)."""
    und = _undirected(kg)
    if und.number_of_nodes() == 0:
        return []
    levels: list[list[list[str]]] = []
    seen: set[frozenset[str]] = set()
    for partition in louvain_partitions(und, weight="weight", seed=42):
        level: list[list[str]] = []
        for comm in partition:
            members = frozenset(n for n in comm if not kg.is_hub(n))
            if len(members) < MIN_COMMUNITY_SIZE or members in seen:
                continue
            seen.add(members)
            level.append(sorted(members))
        if level:
            level.sort(key=len, reverse=True)
            levels.append(level)
    return levels


def _facts(kg: KnowledgeGraph, members: list[str]) -> list[str]:
    ms = set(members)
    facts: list[str] = []
    for m in members:
        for u, rel, v, d in kg.g.out_edges(m, keys=True, data=True):
            if v in ms:
                desc = d.get("description")
                facts.append(kg.fact_text(u, rel, v) + (f" — {desc}" if desc else ""))
        if len(facts) >= MAX_FACTS_IN_PROMPT:
            break
    return facts[:MAX_FACTS_IN_PROMPT]


def _render(report: dict[str, Any]) -> str:
    lines = [f"# {report['title']}", "", report["summary"]]
    if report["findings"]:
        lines += ["", "## Findings"]
        for f in report["findings"]:
            lines.append(f"- **{f['summary']}**: {f['explanation']}")
    return "\n".join(lines)


def _parse_report(raw: str) -> dict[str, Any] | None:
    s = (raw or "").strip()
    a, b = s.find("{"), s.rfind("}")
    if a < 0 or b <= a:
        return None
    try:
        obj = json.loads(s[a : b + 1])
    except ValueError:
        return None
    if not isinstance(obj, dict) or not str(obj.get("summary") or "").strip():
        return None
    try:
        rating = max(0.0, min(10.0, float(obj.get("rating", 5))))
    except (TypeError, ValueError):
        rating = 5.0
    findings = []
    for f in obj.get("findings") or []:
        if isinstance(f, dict) and str(f.get("summary") or "").strip():
            findings.append(
                {
                    "summary": str(f["summary"]).strip()[:300],
                    "explanation": str(f.get("explanation") or "").strip()[:800],
                }
            )
    return {
        "title": str(obj.get("title") or "").strip()[:100] or "Untitled community",
        "summary": str(obj["summary"]).strip(),
        "rating": rating,
        "findings": findings[:8],
    }


def _report_prompt(
    kg: KnowledgeGraph, members: list[str], child_reports: list[dict[str, Any]]
) -> str:
    ents = []
    for m in members[:MAX_MEMBERS_IN_PROMPT]:
        n = kg.node(m)
        desc = f": {n['description']}" if n.get("description") else ""
        ents.append(f"- {n['name']} ({n['type']}){desc[:240]}")
    parts = ["Entities:", *ents, "", "Relationships:"]
    parts += [f"- {f}" for f in _facts(kg, members)] or ["- (none)"]
    if child_reports:
        parts += ["", "Sub-community reports:"]
        for r in child_reports[:MAX_CHILD_REPORTS_IN_PROMPT]:
            parts.append(f"- {r['title']}: {r['summary']}")
    return "\n".join(parts)


def build_reports(
    kg: KnowledgeGraph,
    levels: list[list[list[str]]],
    cache: ExtractCache,
) -> list[dict[str, Any]]:
    """Generate a report per community (lower levels first, bigger first), capped
    at settings.community_max_summaries in total. Also records
    ``node['communities'] = {"<level>": id}`` for every member (string keys so the
    value is identical before and after the JSON round-trip)."""
    model = settings.extract_model or settings.openai_chat_model
    cap = max(0, settings.community_max_summaries)

    # ids + node membership are recorded for every community, reported or not
    comm_index: dict[tuple[int, int], list[str]] = {}
    for lvl, comms in enumerate(levels):
        for cid, members in enumerate(comms):
            comm_index[(lvl, cid)] = members
            for m in members:
                kg.g.nodes[m].setdefault("communities", {})[str(lvl)] = cid

    # parent/child links: a community's parent is the next level community that
    # contains its members (partitions are nested)
    def parent_of(lvl: int, members: list[str]) -> int | None:
        if lvl + 1 >= len(levels):
            return None
        first = kg.g.nodes[members[0]].get("communities", {}).get(str(lvl + 1))
        return first

    order = sorted(comm_index, key=lambda k: (k[0], -len(comm_index[k])))[:cap]
    reports: dict[tuple[int, int], dict[str, Any]] = {}

    def make(
        key: tuple[int, int], prev: list[dict[str, Any]]
    ) -> dict[str, Any] | None:
        lvl, cid = key
        members = comm_index[key]
        children = [r for r in prev if r["parent"] == cid]
        children.sort(key=lambda r: -r["rating"])
        prompt = _report_prompt(kg, members, children)
        ck = hashlib.sha1(f"{REPORT_VERSION}|{prompt}".encode("utf-8")).hexdigest()
        hit = cache.get(ck)
        parsed = hit
        called = False
        if parsed is None:
            raw = complete_json(
                model=model,
                messages=[
                    {"role": "system", "content": REPORT_PROMPT},
                    {"role": "user", "content": prompt},
                ],
                temperature=0.0,
            )
            parsed = _parse_report(raw)
            if parsed is None:
                return None
            cache.put(ck, parsed)
            called = True
        rep = {
            **parsed,
            "id": f"community:{lvl}:{cid}",
            "level": lvl,
            "community_id": cid,
            "size": len(members),
            "members": members,
            "parent": parent_of(lvl, members),
            "children": [c["community_id"] for c in children],
            "_called": called,
        }
        rep["doc"] = _render(rep)
        return rep

    done = 0
    for lvl in sorted({k[0] for k in order}):
        keys = [k for k in order if k[0] == lvl]
        # snapshot lower-level reports in this thread; workers only read it
        prev = [r for r in reports.values() if r["level"] == lvl - 1]
        with ThreadPoolExecutor(max_workers=max(1, settings.extract_workers)) as pool:
            futs = {pool.submit(make, k, prev): k for k in keys}
            for fut in as_completed(futs):
                k = futs[fut]
                done += 1
                try:
                    rep = fut.result()
                except Exception as exc:
                    logger.warning("report %s failed: %s", k, exc.__class__.__name__)
                    continue
                if rep:
                    reports[k] = rep
        logger.info("community reports level %d done (%d/%d)", lvl, done, len(order))
    out = [reports[k] for k in order if k in reports]
    return out
