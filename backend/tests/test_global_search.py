from __future__ import annotations

import json
import re
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from app.config import settings
from app.graph import global_search as gs
from app.graph import retrieve as gr
from app.graph.store import KnowledgeGraph

REPORTS = [
    {"community_id": "c0a", "level": 0, "title": "Whole corpus", "summary": "Everything.", "rating": 1, "findings": [], "members": []},
    {"community_id": "c1a", "level": 1, "title": "Digestive herbs", "summary": "Ginger and cumin kindle agni.", "rating": 9, "findings": [{"summary": "Ginger relieves bloating"}], "members": ["ginger"]},
    {"community_id": "c1b", "level": 1, "title": "Respiratory herbs", "summary": "Tulsi eases cough.", "rating": 7, "findings": ["Tulsi pacifies kapha"], "members": ["tulsi", "cough"]},
    {"community_id": "c1c", "level": 1, "title": "Sleep", "summary": "Brahmi aids sleep.", "rating": 3, "findings": [], "members": ["brahmi"]},
    {"community_id": "c2a", "level": 2, "title": "Fine detail", "summary": "Very specific.", "rating": 5, "findings": [], "members": ["ginger"]},
]


def fake_embed(text: str) -> list[float]:
    words = re.findall(r"[a-z]+", text.lower())
    return [float(words.count(w)) + 0.01 for w in ("cough", "tulsi", "ginger", "digestion")]


def fake_map_llm_factory(calls: list[str]):
    """Fake map LLM: every report in the prompt yields one point; score = its rating."""

    def llm(system: str, user: str, model: str | None = None) -> str:
        calls.append(threading.current_thread().name)
        points = []
        for cid, rating in re.findall(r"\[community_id=(\w+)\] \(rating (\d+)", user):
            points.append({"community_id": cid, "description": f"point from {cid}", "score": int(rating) * 10})
        points.append({"community_id": "ghost", "description": "hallucinated id", "score": 99})
        points.append({"community_id": "c1a", "description": "irrelevant", "score": 0})
        return json.dumps({"points": points})

    return llm


def graph() -> KnowledgeGraph:
    kg = KnowledgeGraph()
    for n in ("Tulsi", "Ginger"):
        kg.upsert_node(n, "Herb")
    kg.upsert_node("Cough", "Condition")
    kg.upsert_node("Vata", "Dosha")
    kg.add_relation("tulsi", "treats", "cough")
    return kg


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        for p in (
            mock.patch.object(settings, "chroma_path", self.dir),
            mock.patch.object(settings, "graph_path", self.dir / "graph.json"),
            mock.patch.object(settings, "search_mode", "auto"),
            mock.patch.object(settings, "search_router_llm", False),
            mock.patch.object(settings, "global_search_level", 1),
            mock.patch.object(gr, "embed_query", fake_embed),
            mock.patch.object(gr, "get_graph", graph),
        ):
            p.start()
            self.addCleanup(p.stop)
        gs._cache = None
        gr._warned_no_graph = False

    def write_reports(self) -> None:
        (self.dir / "community_reports.json").write_text(json.dumps(REPORTS), encoding="utf-8")


class RouterTests(_Base):
    def test_thematic_question_without_entity_goes_global(self) -> None:
        self.assertEqual(gs.choose_mode("Give me an overview of the main approaches to digestion problems", graph()), "global")

    def test_entity_question_stays_local_and_makes_no_llm_call(self) -> None:
        with mock.patch.object(gs, "llm_json", side_effect=AssertionError("no LLM on fast path")):
            self.assertEqual(gs.choose_mode("benefits of tulsi for cough", graph()), "local")
            self.assertEqual(gs.choose_mode("compare tulsi and ginger", graph()), "local")

    def test_ambiguous_uses_llm_only_when_enabled(self) -> None:
        with mock.patch.object(settings, "search_router_llm", True), mock.patch.object(
            gs, "llm_json", return_value='{"mode":"global"}'
        ):
            self.assertEqual(gs.choose_mode("compare tulsi and ginger", graph()), "global")
        with mock.patch.object(settings, "search_router_llm", True), mock.patch.object(
            gs, "llm_json", side_effect=RuntimeError("boom")
        ):
            self.assertEqual(gs.choose_mode("compare tulsi and ginger", graph()), "local")

    def test_explicit_mode_wins(self) -> None:
        self.assertEqual(gs.choose_mode("benefits of tulsi", graph(), "global"), "global")
        self.assertEqual(gs.choose_mode("overview of everything", graph(), "local"), "local")


class MapReduceTests(_Base):
    def test_uses_configured_level_sorts_by_rating_and_batches(self) -> None:
        calls: list[str] = []
        with mock.patch.object(gs, "llm_json", fake_map_llm_factory(calls)), mock.patch.object(
            settings, "global_map_batch_chars", 80
        ):
            pts = gs.global_points("digestion overview", REPORTS)
        self.assertGreater(len(calls), 1)  # token budget forced several map batches
        self.assertEqual([p.community_id for p in pts], ["c1a", "c1b", "c1c"])  # level 1 only, best first
        self.assertNotIn("ghost", {p.community_id for p in pts})  # ids not in the batch are dropped
        self.assertNotIn("irrelevant", {p.description for p in pts})  # score 0 dropped

    def test_missing_level_uses_closest_available(self) -> None:
        with mock.patch.object(settings, "global_search_level", 5), mock.patch.object(
            gs, "llm_json", fake_map_llm_factory([])
        ):
            pts = gs.global_points("q", REPORTS)
        self.assertEqual({p.community_id for p in pts}, {"c2a"})

    def test_reduce_respects_point_cap_and_survives_map_failure(self) -> None:
        with mock.patch.object(settings, "global_max_points", 2), mock.patch.object(
            gs, "llm_json", fake_map_llm_factory([])
        ):
            self.assertEqual(len(gs.global_points("q", REPORTS)), 2)
        with mock.patch.object(gs, "llm_json", side_effect=ValueError("down")):
            self.assertEqual(gs.global_points("q", REPORTS), [])

    def test_no_reports_means_no_points(self) -> None:
        self.assertEqual(gs.global_points("q", []), [])


class RetrieveModeTests(_Base):
    def test_global_mode_is_citation_compatible(self) -> None:
        self.write_reports()
        with mock.patch.object(gs, "llm_json", fake_map_llm_factory([])):
            r = gr.retrieve_detailed(["overview of the main approaches to digestion"], None, 8)
        self.assertEqual(r.mode, "global")
        nums = [int(n) for n in re.findall(r"--- Source \[(\d+)\]", r.context)]
        self.assertEqual(nums, list(range(1, len(r.sources) + 1)))
        self.assertTrue(all(s["source_type"] == "graph" for s in r.sources))
        self.assertTrue(all(s["source"].startswith("Community: ") for s in r.sources))
        self.assertEqual(r.sources[0]["source"], "Community: Digestive herbs")  # highest rating first

    def test_global_without_reports_falls_back_to_local(self) -> None:
        with mock.patch.object(gr.chroma_store, "query_collection", return_value={}), mock.patch.object(
            gs, "llm_json", side_effect=AssertionError("must not call LLM without reports")
        ):
            r = gr.retrieve_detailed(["overview of everything"], None, 4, mode="global")
        self.assertEqual(r.mode, "local")

    def test_local_default_adds_report_of_matched_entities_community(self) -> None:
        self.write_reports()
        with mock.patch.object(gr.chroma_store, "query_collection", return_value={}), mock.patch.object(
            gs, "llm_json", side_effect=AssertionError("local fast path makes no LLM call")
        ):
            r = gr.retrieve_detailed(["benefits of tulsi for cough"], None, 4)
        self.assertEqual(r.mode, "local")
        self.assertIn("Community: Respiratory herbs", [s["source"] for s in r.sources])
        self.assertIn("Tulsi pacifies kapha", r.context)

    def test_upload_derived_second_query_forces_local(self) -> None:
        self.write_reports()
        with mock.patch.object(gr.chroma_store, "query_collection", return_value={}), mock.patch.object(
            gs, "llm_json", side_effect=AssertionError("no global with uploads")
        ):
            r = gr.retrieve_detailed(["overview of the main approaches", "aspirin 81 mg"], "s1", 4)
        self.assertEqual(r.mode, "local")


if __name__ == "__main__":
    unittest.main()
