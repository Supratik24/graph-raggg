from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from app import chroma_store
from app.config import settings
from app.graph import build, extract
from app.graph.store import KnowledgeGraph
from app.graph.textunits import split_units


def _fake_embed(texts, batch_size=96):
    out = []
    for t in texts:
        h = hashlib.sha256(t.encode()).digest()
        out.append([b / 255 for b in h[:8]])
    return out


HERBS = [
    {
        "name": "Tulsi", "link": "https://example.org/tulsi", "preview": "Holy basil.",
        "pacify": ["Kapha", "Vata"], "aggravate": ["Pitta"], "tridosha": False,
        "rasa": ["Katu"], "guna": ["Laghu"], "virya": "Ushna", "vipaka": "Katu",
        "prabhav": ["Kasahara"],
    },
    {
        "name": "Amla", "link": "https://example.org/amla", "preview": "Gooseberry.",
        "pacify": [], "aggravate": [], "tridosha": True,
        "rasa": ["Amla"], "guna": ["Guru"], "virya": "Sheeta", "vipaka": "Madhura",
        "prabhav": [],
    },
]

def _extra_herbs():
    out = []
    for i in range(8):
        grp = i % 2
        out.append(
            {
                "name": f"Herb{i} Plant", "link": f"https://example.org/h{i}", "preview": f"Herb {i}.",
                "pacify": ["Vata"] if grp else ["Pitta"], "aggravate": [], "tridosha": False,
                "rasa": ["Madhura"] if grp else ["Tikta"], "guna": ["Guru"], "virya": "Sheeta",
                "vipaka": "Madhura", "prabhav": [],
            }
        )
    return out


HERBS = HERBS + _extra_herbs()

BOOK = (
    "COUGH AND COLD\n\n"
    + "Tulsi is used to treat cough and asthma in Kapha conditions. " * 30
    + "\n\nGINGER TEA\n\n"
    + "Ginger tea relieves congestion and warms the body. " * 30
)


CALLS = {"extract": 0, "report": 0, "merge": 0}


def _fake_json(*, model, messages, temperature):
    if "community of related" in messages[0]["content"]:
        CALLS["report"] += 1
        return json.dumps(
            {
                "title": "Respiratory herbs",
                "summary": "Herbs for cough.",
                "rating": 14,  # out of range on purpose: must be clamped
                "findings": [{"summary": "Tulsi helps", "explanation": "Per the text."}],
            }
        )
    CALLS["extract"] += 1
    tag = messages[1]["content"][:12]  # differs per unit -> distinct snippets
    return json.dumps(
        {
            "entities": [
                {"name": "Tulsi", "type": "Herb", "description": f"Used for cough ({tag})."},
                {"name": "Cough", "type": "Condition", "description": ""},
                {"name": "x" * 200, "type": "Herb"},
            ],
            "relations": [
                {"source": "Tulsi", "relation": "treats", "target": "Cough",
                 "description": f"Tulsi eases cough ({tag})."}
            ],
        }
    )


def _fake_chat(*, model, messages, temperature, response_format=None):
    CALLS["merge"] += 1
    return "Merged: Tulsi is used for cough."


class GraphIngestTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)  # Windows keeps chroma files open
        root = Path(self.tmp.name)
        data = root / "data"
        herb_dir = data / "herb-database-main" / "herb-database-main"
        herb_dir.mkdir(parents=True)
        (herb_dir / "herb.json").write_text(json.dumps(HERBS), encoding="utf-8")
        (herb_dir / "README.md").write_text("dataset readme " * 20, encoding="utf-8")
        (data / "book.txt").write_text(BOOK, encoding="utf-8")
        (data / "Linkss.txt").write_text("https://example.org " * 20, encoding="utf-8")
        for k in CALLS:
            CALLS[k] = 0
        self.patches = [
            mock.patch.object(settings, "data_dir", data),
            mock.patch.object(settings, "chroma_path", root / "chroma"),
            mock.patch.object(settings, "graph_path", root / "graph.json"),
            mock.patch.object(settings, "extract_cache_path", root / "cache.jsonl"),
            mock.patch.object(settings, "extract_workers", 2),
            mock.patch("app.graph.build.embed_texts", _fake_embed),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        try:
            client = chroma_store.get_client()
            client._system.stop()
            client.clear_system_cache()
        except Exception:
            pass
        self.tmp.cleanup()

    def test_herb_only_build(self):
        res = build.build_knowledge_base(clear=True, extract=False)
        kg = KnowledgeGraph.load(settings.graph_path)
        self.assertEqual(res["llm_calls"], 0)
        self.assertEqual(res["reports"], 0)  # reports need the LLM
        self.assertGreater(res["levels"], 0)  # hierarchy still computed
        self.assertIn("tulsi", kg.g)
        rels = {(u, r, v) for u, v, r in kg.g.edges(keys=True)}
        self.assertIn(("tulsi", "pacifies", "kapha"), rels)
        self.assertIn(("tulsi", "aggravates", "pitta"), rels)
        self.assertIn(("amla", "balances", "vata"), rels)
        self.assertIn(("tulsi", "has_virya", "ushna"), rels)
        self.assertEqual(kg.node("tulsi")["url"], "https://example.org/tulsi")
        self.assertTrue(kg.node("tulsi")["units"])
        # unit source is the herb link, never a server path; README skipped
        units = chroma_store.get_collection().get(where={"kind": "unit"})
        sources = {m["source"] for m in units["metadatas"]}
        self.assertIn("https://example.org/tulsi", sources)
        self.assertNotIn("README.md", sources)
        self.assertFalse(any(str(settings.data_dir) in s for s in sources))

    def test_extraction_and_communities(self):
        with mock.patch.object(extract, "complete_json", _fake_json), mock.patch.object(
            extract, "complete_chat", _fake_chat
        ), mock.patch("app.graph.communities.complete_json", _fake_json):
            res = build.build_knowledge_base(clear=True, extract=True)
            self.assertGreater(res["llm_calls"], 0)
            kg = KnowledgeGraph.load(settings.graph_path)
            self.assertIn(("tulsi", "cough"), {(u, v) for u, v, _ in kg.g.edges(keys=True)})
            self.assertEqual(kg.node("tulsi")["type"], "Herb")  # herb.json type wins
            self.assertFalse(any(len(k) > 80 for k in kg.g.nodes))  # junk dropped
            ent = chroma_store.get_by_ids(["entity:tulsi"])
            self.assertEqual(len(ent), 1)
            self.assertIn("Tulsi (Herb)", ent[0][1])
            # (1) descriptions: several snippets merged by the LLM into one
            self.assertGreater(CALLS["merge"], 0)
            self.assertEqual(kg.node("tulsi")["description"], "Merged: Tulsi is used for cough.")
            self.assertGreater(len(kg.node("tulsi")["desc_snips"]), 1)
            self.assertTrue(kg.g.edges["tulsi", "cough", "treats"]["description"])
            # (2) hierarchy: string-keyed level -> community id, hubs excluded
            self.assertGreater(res["levels"], 0)
            comm = kg.node("herb0 plant")["communities"]
            self.assertTrue(all(isinstance(k, str) for k in comm))
            self.assertNotIn("communities", kg.node("vata"))
            # (3) reports: clamped rating, chroma record + sidecar
            self.assertGreater(res["reports"], 0)
            sidecar = json.loads(
                settings.graph_path.with_name("community_reports.json").read_text(encoding="utf-8")
            )
            self.assertEqual(len(sidecar), res["reports"])
            r0 = sidecar[0]
            self.assertEqual(r0["rating"], 10.0)
            self.assertIn("# Respiratory herbs", r0["doc"])
            self.assertNotIn("_called", r0)
            rec = chroma_store.get_by_ids([r0["id"]])[0]
            self.assertEqual(rec[2]["kind"], "community")
            self.assertEqual(rec[2]["level"], r0["level"])
            self.assertEqual(rec[2]["size"], r0["size"])
            self.assertLessEqual(res["reports"], settings.community_max_summaries)
            # second run is fully served from the cache
            before = dict(CALLS)
            res2 = build.build_knowledge_base(clear=True, extract=True)
            self.assertEqual(CALLS, before)  # nothing re-called
            self.assertEqual(res2["llm_calls"], 0)
            self.assertGreater(res2["skipped_cached"], 0)

    def test_report_cap(self):
        with mock.patch.object(extract, "complete_json", _fake_json), mock.patch.object(
            extract, "complete_chat", _fake_chat
        ), mock.patch("app.graph.communities.complete_json", _fake_json), mock.patch.object(
            settings, "community_max_summaries", 1
        ):
            res = build.build_knowledge_base(clear=True, extract=True)
        self.assertEqual(res["reports"], 1)

    def test_query_privacy_and_kinds(self):
        col = chroma_store.get_collection()
        vec = _fake_embed(["a", "b", "c"])
        chroma_store.upsert_chunks(
            ["shared", "mine", "theirs"],
            [
                {"source": "s", "source_type": "txt"},
                {"source": "m", "source_type": "upload", "session_id": "S1"},
                {"source": "t", "source_type": "upload", "session_id": "S2"},
            ],
            vec,
            ids=["u1", "u2", "u3"],
        )
        res = chroma_store.query_collection(vec[0], 10, session_id="S1")
        self.assertEqual(sorted(res["documents"][0]), ["mine", "shared"])
        res = chroma_store.query_collection(vec[0], 10)
        self.assertEqual(res["documents"][0], ["shared"])
        res = chroma_store.query_collection(vec[0], 10, session_id="S1", kinds=("entity",))
        self.assertEqual(res["documents"][0], [])
        self.assertEqual(col.count(), 3)

    def test_split_units_sentence_boundaries(self):
        text = "HEADING ONE\n\n" + ("This is a sentence about herbs. " * 40)
        units = split_units(text, "t.txt", 300)
        self.assertGreater(len(units), 1)
        for u in units:
            self.assertLessEqual(len(u.text), 300 + len("[Heading One] "))
            self.assertTrue(u.text.rstrip().endswith("."))

    def test_parse_extraction_tolerant(self):
        self.assertEqual(extract.parse_extraction("not json")["entities"], [])
        fenced = '```json\n{"entities": [{"name": "A b"}], "relations": []}\n```'
        self.assertEqual(len(extract.parse_extraction(fenced)["entities"]), 1)


if __name__ == "__main__":
    unittest.main()
