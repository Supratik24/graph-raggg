"""Deterministic herb.json -> knowledge graph (no LLM needed: data is structured)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from app.graph.schema import normalize_key
from app.graph.store import KnowledgeGraph
from app.ingest.herb_formatter import herb_record_to_document

DOSHAS = ("Vata", "Pitta", "Kapha")

# json field -> (relation, node type)
_LIST_FIELDS: dict[str, tuple[str, str]] = {
    "pacify": ("pacifies", "Dosha"),
    "aggravate": ("aggravates", "Dosha"),
    "rasa": ("has_rasa", "Rasa"),
    "guna": ("has_guna", "Guna"),
    "prabhav": ("has_action", "Action"),
}
_SCALAR_FIELDS: dict[str, tuple[str, str]] = {
    "virya": ("has_virya", "Virya"),
    "vipaka": ("has_vipaka", "Vipaka"),
}


def _as_list(value: Any) -> list[str]:
    if value is None or value == "":
        return []
    if isinstance(value, (list, tuple, set)):
        return [str(v).strip() for v in value if str(v).strip()]
    return [str(value).strip()]


def herb_unit_id(source: str, name: str, text: str) -> str:
    return hashlib.sha1(f"herb|{source}|{name}|{text}".encode("utf-8")).hexdigest()


def add_herbs(
    kg: KnowledgeGraph, herb_json_path: Path
) -> list[tuple[str, str, dict[str, Any]]]:
    """Add herbs to ``kg``; return (unit_id, document_text, metadata) per herb."""
    data = json.loads(herb_json_path.read_text(encoding="utf-8"))
    units: list[tuple[str, str, dict[str, Any]]] = []
    if not isinstance(data, list):
        return units
    for rec in data:
        if not isinstance(rec, dict):
            continue
        name = str(rec.get("name") or "").strip()
        if not name or len(normalize_key(name)) < 2:
            continue
        text = herb_record_to_document(rec)
        link = str(rec.get("link") or "").strip()
        uid = herb_unit_id("herb_json", name, text)
        herb = kg.upsert_node(
            name,
            "Herb",
            description=str(rec.get("preview") or "").strip(),
            url=link or None,
            unit_id=uid,
        )
        if herb is None:
            continue
        preview = str(rec.get("preview") or "").strip()
        if preview:
            kg.g.nodes[herb].setdefault("desc_snips", [preview[:300]])
        for field, (rel, ntype) in _LIST_FIELDS.items():
            for val in _as_list(rec.get(field)):
                tgt = kg.upsert_node(val, ntype)
                kg.add_relation(herb, rel, tgt, uid)
        for field, (rel, ntype) in _SCALAR_FIELDS.items():
            for val in _as_list(rec.get(field)):
                tgt = kg.upsert_node(val, ntype)
                kg.add_relation(herb, rel, tgt, uid)
        if rec.get("tridosha") is True:
            for d in DOSHAS:
                tgt = kg.upsert_node(d, "Dosha")
                kg.add_relation(herb, "balances", tgt, uid)
        units.append(
            (
                uid,
                text,
                {
                    "source": link or name,
                    "source_type": "herb_json",
                    "heading": name,
                    "herb_name": name,
                },
            )
        )
    return units
