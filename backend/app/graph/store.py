"""In-process knowledge graph (networkx) persisted as JSON.

Sized for a single small server: a few thousand nodes load in milliseconds, so
there is no need for a separate graph database service.
"""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any, Iterable

import networkx as nx

from app.config import settings
from app.graph.schema import HUB_TYPES, coerce_type, normalize_key

_MAX_NGRAM = 4


class KnowledgeGraph:
    def __init__(self) -> None:
        self.g: nx.MultiDiGraph = nx.MultiDiGraph()

    # ---- construction -------------------------------------------------
    def upsert_node(
        self,
        name: str,
        node_type: str = "Concept",
        description: str = "",
        url: str | None = None,
        unit_id: str | None = None,
    ) -> str | None:
        key = normalize_key(name)
        if len(key) < 2:
            return None
        node_type = coerce_type(node_type)
        if key not in self.g:
            self.g.add_node(
                key, name=name.strip(), type=node_type, description="", url=None, units=[]
            )
        n = self.g.nodes[key]
        # A specific type beats the generic fallback; first specific type wins.
        if n["type"] == "Concept" and node_type != "Concept":
            n["type"] = node_type
        if description and len(description) > len(n["description"]):
            n["description"] = description.strip()
        if url and not n.get("url"):
            n["url"] = url
        if unit_id and unit_id not in n["units"]:
            n["units"].append(unit_id)
        return key

    def add_relation(
        self, src: str, relation: str, dst: str, unit_id: str | None = None
    ) -> None:
        if src is None or dst is None or src == dst:
            return
        if self.g.has_edge(src, dst, key=relation):
            data = self.g.edges[src, dst, relation]
            data["weight"] += 1
        else:
            self.g.add_edge(src, dst, key=relation, weight=1, units=[])
            data = self.g.edges[src, dst, relation]
        if unit_id and unit_id not in data["units"]:
            data["units"].append(unit_id)

    # ---- persistence --------------------------------------------------
    def save(self, path: Path | None = None) -> None:
        path = path or settings.graph_path
        path.parent.mkdir(parents=True, exist_ok=True)
        data = nx.node_link_data(self.g, edges="edges")
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        tmp.replace(path)

    @classmethod
    def load(cls, path: Path | None = None) -> "KnowledgeGraph":
        path = path or settings.graph_path
        kg = cls()
        if path.is_file():
            data = json.loads(path.read_text(encoding="utf-8"))
            kg.g = nx.node_link_graph(data, edges="edges", multigraph=True, directed=True)
        return kg

    # ---- lookup -------------------------------------------------------
    def find_entities(self, text: str, limit: int = 8) -> list[str]:
        """Exact-name entity mentions in free text (longest n-gram first)."""
        toks = normalize_key(text).split()
        found: list[str] = []
        used: set[int] = set()
        for size in range(_MAX_NGRAM, 0, -1):
            for i in range(0, len(toks) - size + 1):
                if any(j in used for j in range(i, i + size)):
                    continue
                cand = " ".join(toks[i : i + size])
                if cand in self.g and (size > 1 or len(cand) >= 4):
                    found.append(cand)
                    used.update(range(i, i + size))
        return found[:limit]

    def node(self, key: str) -> dict[str, Any]:
        return self.g.nodes[key]

    def is_hub(self, key: str) -> bool:
        return self.g.nodes[key]["type"] in HUB_TYPES

    def edges_of(self, key: str) -> Iterable[tuple[str, str, str, dict[str, Any]]]:
        for u, v, rel, d in self.g.out_edges(key, keys=True, data=True):
            yield u, rel, v, d
        for u, v, rel, d in self.g.in_edges(key, keys=True, data=True):
            yield u, rel, v, d

    def fact_text(self, src: str, rel: str, dst: str) -> str:
        return f"{self.g.nodes[src]['name']} {rel.replace('_', ' ')} {self.g.nodes[dst]['name']}"


_lock = threading.Lock()
_cached: tuple[float, KnowledgeGraph] | None = None


def get_graph() -> KnowledgeGraph:
    """Process-wide graph, reloaded automatically after a rebuild."""
    global _cached
    path = settings.graph_path
    mtime = path.stat().st_mtime if path.is_file() else -1.0
    with _lock:
        if _cached is None or _cached[0] != mtime:
            _cached = (mtime, KnowledgeGraph.load(path))
        return _cached[1]
