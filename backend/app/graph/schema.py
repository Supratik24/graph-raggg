"""Ontology + name normalisation for the Ayurveda knowledge graph."""

from __future__ import annotations

import re
import unicodedata

NODE_TYPES = (
    "Herb",
    "Dosha",
    "Rasa",
    "Guna",
    "Virya",
    "Vipaka",
    "Action",
    "Condition",
    "BodySystem",
    "Therapy",
    "Formulation",
    "Food",
    "Practice",
    "Concept",
)

RELATIONS = (
    "pacifies",
    "aggravates",
    "balances",
    "treats",
    "causes",
    "contraindicated_for",
    "recommended_for",
    "has_rasa",
    "has_guna",
    "has_virya",
    "has_vipaka",
    "has_action",
    "contains",
    "part_of",
    "used_in",
    "related_to",
)

# Property-style nodes connect to hundreds of herbs; they are hubs, not topics.
HUB_TYPES = frozenset({"Dosha", "Rasa", "Guna", "Virya", "Vipaka", "Action"})

_NON_ALNUM = re.compile(r"[^a-z0-9]+")


def normalize_key(name: str) -> str:
    """Accent/case/punctuation-insensitive key used to merge duplicate entities."""
    s = unicodedata.normalize("NFKD", str(name))
    s = "".join(c for c in s if not unicodedata.combining(c)).lower()
    return _NON_ALNUM.sub(" ", s).strip()


def coerce_type(raw: str | None) -> str:
    t = (raw or "").strip().title().replace(" ", "")
    for known in NODE_TYPES:
        if t.lower() == known.lower():
            return known
    return "Concept"


def coerce_relation(raw: str | None) -> str:
    r = (raw or "").strip().lower().replace(" ", "_").replace("-", "_")
    return r if r in RELATIONS else "related_to"
