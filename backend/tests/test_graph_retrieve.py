from __future__ import annotations

import re
import unittest
import tempfile
from pathlib import Path
from unittest import mock

from app import chroma_store
from app.config import settings
from app.graph import retrieve as gr
from app.graph.store import KnowledgeGraph

VOCAB = ["cough", "vata", "tulsi", "ginger", "joint", "pain", "secret", "prescription", "cold"]


def fake_embed(text: str) -> list[float]:
    words = re.findall(r"[a-z]+", text.lower())
    return [float(words.count(w)) + 0.01 for w in VOCAB]


def build_graph() -> KnowledgeGraph:
    kg = KnowledgeGraph()
    herb = lambda n, d="": kg.upsert_node(n, "Herb", d)  # noqa: E731
    tulsi, ginger, licorice, ashwa = (
        herb("Tulsi", "Holy basil."),
        herb("Ginger", "Warming rhizome."),
        herb("Licorice"),
        herb("Ashwagandha"),
    )
    vata = kg.upsert_node("Vata", "Dosha")
    cough = kg.upsert_node("Cough", "Condition")
    kg.add_relation(tulsi, "treats", cough, unit_id="u-tulsi")
    kg.add_relation(tulsi, "pacifies", vata, unit_id="u-tulsi")
    kg.add_relation(ginger, "treats", cough, unit_id="u-ginger")
    kg.add_relation(licorice, "treats", cough)
    kg.add_relation(ashwa, "pacifies", vata)
    return kg


class GraphRetrieveTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        patches = [
            mock.patch.object(settings, "chroma_path", Path(self._tmp.name)),
            mock.patch.object(settings, "graph_path", Path(self._tmp.name) / "graph.json"),
            mock.patch.object(settings, "search_mode", "local"),
            mock.patch.object(gr, "embed_query", fake_embed),
            mock.patch.object(gr, "get_graph", build_graph),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        gr._warned_no_graph = False

        def add(doc_id: str, text: str, **meta: object) -> None:
            meta = {"kind": "unit", "source": "book", "source_type": "txt", **meta}
            chroma_store.upsert_chunks([text], [meta], [fake_embed(text)], ids=[doc_id])

        add("u-tulsi", "Tulsi eases cough and pacifies vata.")
        add("u-ginger", "Ginger helps cough and cold.")
        add("u-joint", "Joint pain remedies.")
        add("up-a", "secret prescription for cough", source="rx.pdf", source_type="upload", session_id="sA")
        chroma_store.upsert_chunks(
            ["Tulsi (Herb): Holy basil."],
            [{"kind": "entity", "node_key": "tulsi", "source": "graph", "source_type": "entity"}],
            [fake_embed("tulsi")],
            ids=["entity:tulsi"],
        )

    def test_multi_seed_intersection_ranks_herb_linking_both_topics_first(self) -> None:
        ctx, sources = gr.graph_retrieve(["herbs for cough and vata"], None, 4)
        conn = ctx.split("Graph connections:")[1].split("\n\n")[0]
        lines = [l for l in conn.splitlines() if l.startswith("- ")]
        self.assertTrue(lines[0].startswith("- Tulsi"), lines)
        self.assertIn("links 2 of your topics", lines[0])
        names = [l.split(" (")[0] for l in lines]
        self.assertLess(names.index("- Tulsi"), names.index("- Ginger"))
        self.assertTrue(any(s["source_type"] == "graph" for s in sources))

    def test_hub_seed_gets_no_fact_block(self) -> None:
        ctx, _ = gr.graph_retrieve(["vata"], None, 4)
        self.assertNotIn("(graph facts) Vata", ctx)

    def test_other_sessions_uploads_are_never_returned(self) -> None:
        ctx_b, src_b = gr.graph_retrieve(["secret prescription cough"], "sB", 6)
        self.assertNotIn("secret prescription", ctx_b)
        self.assertFalse(any(s["source_type"] == "upload" for s in src_b))
        ctx_none, _ = gr.graph_retrieve(["secret prescription cough"], None, 6)
        self.assertNotIn("secret prescription", ctx_none)
        ctx_a, src_a = gr.graph_retrieve(["secret prescription cough"], "sA", 6)
        self.assertIn("secret prescription", ctx_a)
        self.assertTrue(any(s["source_type"] == "upload" for s in src_a))

    def test_degrades_to_passage_search_without_graph(self) -> None:
        with mock.patch.object(gr, "get_graph", KnowledgeGraph):
            ctx, sources = gr.graph_retrieve(["ginger cough cold"], None, 3)
        self.assertIn("Ginger helps cough", ctx)
        self.assertTrue(sources)
        self.assertTrue(all(s["source_type"] != "graph" for s in sources))

    def test_citation_numbers_are_contiguous_and_match_sources(self) -> None:
        ctx, sources = gr.graph_retrieve(["tulsi cough vata"], None, 4)
        nums = [int(n) for n in re.findall(r"--- Source \[(\d+)\]", ctx)]
        self.assertEqual(nums, list(range(1, len(sources) + 1)))
        self.assertEqual([s["rank"] for s in sources], nums)

    def test_supporting_units_from_graph_provenance_are_included(self) -> None:
        # Query mentions only 'ginger'; its provenance unit text must surface.
        ctx, _ = gr.graph_retrieve(["ginger"], None, 6)
        self.assertIn("Ginger helps cough and cold.", ctx)

    def test_empty_query_returns_nothing(self) -> None:
        self.assertEqual(gr.graph_retrieve(["  ", ""], None, 4), ("", []))


if __name__ == "__main__":
    unittest.main()
