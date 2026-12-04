from __future__ import annotations

import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from app import chroma_store
from app.config import settings
from app.graph import constraints as C
from app.graph import global_search as gs
from app.graph import retrieve as gr
from app.graph.store import KnowledgeGraph


def build() -> KnowledgeGraph:
    kg = KnowledgeGraph()
    for d in ("Vata", "Pitta", "Kapha"):
        kg.upsert_node(d, "Dosha")
    kg.upsert_node("Cough", "Condition")

    def herb(name, pac=(), agg=(), tri=False, treats=False, desc=""):
        h = kg.upsert_node(name, "Herb", desc)
        for d in pac:
            kg.add_relation(h, "pacifies", d.lower())
        for d in agg:
            kg.add_relation(h, "aggravates", d.lower())
        if tri:
            for d in ("vata", "pitta", "kapha"):
                kg.add_relation(h, "balances", d)
        if treats:
            kg.add_relation(h, "treats", "cough")

    herb("Alpha", pac=["Vata", "Kapha"], agg=[], desc="Warming herb")  # qualifies
    herb("Beta", pac=["Vata", "Kapha"], agg=["Pitta"])  # violates the negation
    herb("Gamma", tri=True, treats=True)  # tridosha counts as pacifying all three
    herb("Delta", pac=["Vata"])  # pacifies vata only
    herb("Epsilon", pac=["Kapha"], agg=["Vata"])  # aggravates vata
    kg.upsert_node("Zeta", "Herb")  # no dosha data at all -> never matched
    tri = kg.upsert_node("Tridosha", "Dosha")
    kg.add_relation(kg.upsert_node("Eta", "Herb"), "pacifies", tri)  # only a "pacifies tridosha" edge
    return kg


class ParseTests(unittest.TestCase):
    def setUp(self) -> None:
        self.kg = build()

    def parse(self, q: str) -> set[tuple[str, str, bool]]:
        return {(c.relation, c.dosha, c.negated) for c in C.parse_constraints(q, self.kg)}

    def test_positive_and_scoped_negation(self) -> None:
        got = self.parse("Which herbs pacify vata and kapha but do not aggravate pitta?")
        self.assertEqual(
            got,
            {("pacify", "vata", False), ("pacify", "kapha", False), ("aggravate", "pitta", True)},
        )

    def test_negation_only_and_variants(self) -> None:
        self.assertEqual(self.parse("herbs that don't aggravate pitta"), {("aggravate", "pitta", True)})
        self.assertEqual(self.parse("herbs without increasing vata or kapha"),
                         {("aggravate", "vata", True), ("aggravate", "kapha", True)})
        self.assertEqual(self.parse("vata pacifying herbs"), {("pacify", "vata", False)})
        self.assertEqual(self.parse("herbs that balance all doshas"),
                         {("pacify", d, False) for d in ("vata", "pitta", "kapha")})

    def test_no_cue_means_no_constraints(self) -> None:
        self.assertEqual(self.parse("tell me about vata"), set())
        self.assertEqual(self.parse("benefits of tulsi"), set())

    def test_matching_is_all_positive_and_no_negated(self) -> None:
        cons = C.parse_constraints("herbs pacify vata and kapha but do not aggravate pitta", self.kg)
        names = {self.kg.node(k)["name"] for k in C.match_herbs(self.kg, cons)}
        self.assertEqual(names, {"Alpha", "Gamma", "Eta"})  # Beta violates, Delta/Epsilon fail, Zeta has no data

    def test_negation_only_excludes_violators_and_unknowns(self) -> None:
        cons = C.parse_constraints("herbs that do not aggravate pitta", self.kg)
        names = {self.kg.node(k)["name"] for k in C.match_herbs(self.kg, cons)}
        self.assertEqual(names, {"Alpha", "Gamma", "Delta", "Epsilon", "Eta"})


class RetrieveConstraintTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        d = Path(tmp.name)
        for p in (
            mock.patch.object(settings, "chroma_path", d),
            mock.patch.object(settings, "graph_path", d / "graph.json"),
            mock.patch.object(settings, "search_mode", "local"),
            mock.patch.object(gr, "embed_query", lambda t: [1.0, 0.0, 0.0]),
            mock.patch.object(gr, "get_graph", build),
        ):
            p.start()
            self.addCleanup(p.stop)
        gs._cache = None
        # one hub-flavoured passage so the vector layer has something to return
        chroma_store.upsert_chunks(
            ["Vata is cold and dry."], [{"kind": "unit", "source": "book", "source_type": "txt"}],
            [[1.0, 0.0, 0.0]], ids=["p1"],
        )

    def headers(self, ctx: str) -> list[str]:
        return re.findall(r"--- Source \[\d+\] \(([^)]*)\) ([^\n]*?) ---", ctx)

    def test_herb_centric_blocks_and_no_hub_fact_blocks(self) -> None:
        ctx, sources = gr.graph_retrieve(["Which herbs pacify vata and kapha but do not aggravate pitta?"], None, 8)
        heads = self.headers(ctx)
        fact_names = [n for lab, n in heads if lab == "graph facts"]
        self.assertEqual(set(fact_names), {"Alpha", "Gamma", "Eta"})
        self.assertFalse({"Vata", "Pitta", "Kapha"} & set(fact_names))
        self.assertIn("3 herbs in the knowledge graph satisfy ALL of", ctx)
        self.assertIn("does NOT aggravate Pitta", ctx)
        self.assertNotIn("Beta", ctx)  # violating herbs never appear
        nums = [int(n) for n in re.findall(r"--- Source \[(\d+)\]", ctx)]
        self.assertEqual(nums, list(range(1, len(sources) + 1)))

    def test_negation_only_case(self) -> None:
        ctx, _ = gr.graph_retrieve(["herbs that do not aggravate pitta"], None, 8)
        names = {n for lab, n in self.headers(ctx) if lab == "graph facts"}
        self.assertEqual(names, {"Alpha", "Gamma", "Delta", "Epsilon", "Eta"})

    def test_topic_seed_ranks_linked_herb_first(self) -> None:
        ctx, _ = gr.graph_retrieve(["herbs for cough that pacify vata and kapha but not aggravate pitta"], None, 8)
        names = [n for lab, n in self.headers(ctx) if lab == "graph facts"]
        self.assertEqual(names[0], "Gamma")  # the only qualifying herb linked to 'cough'

    def test_unsatisfiable_constraints_are_reported_honestly(self) -> None:
        ctx, _ = gr.graph_retrieve(["herbs that aggravate pitta but do not pacify kapha and do not aggravate pitta"], None, 8)
        self.assertIn("No herb in the knowledge graph satisfies all of", ctx)

    def test_hub_only_question_emits_no_hub_block(self) -> None:
        ctx, _ = gr.graph_retrieve(["tell me about vata"], None, 8)
        self.assertNotIn("(graph facts) Vata", ctx)

    def test_herb_block_count_and_size_are_bounded(self) -> None:
        kg = build()
        for i in range(30):
            h = kg.upsert_node(f"Herb{i}", "Herb", "d" * 300)
            kg.add_relation(h, "pacifies", "vata")
            kg.add_relation(h, "pacifies", "kapha")
        with mock.patch.object(gr, "get_graph", lambda: kg):
            ctx, sources = gr.graph_retrieve(["herbs pacify vata and kapha but do not aggravate pitta"], None, 8)
        herbs = [s for s in sources if s["source_type"] == "graph"]
        self.assertLessEqual(len(herbs), settings.graph_herb_blocks + 1)  # +1 header block
        self.assertLess(len(ctx), 14000)  # ~3.5k tokens


if __name__ == "__main__":
    unittest.main()
