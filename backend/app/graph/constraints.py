"""Deterministic relation constraints parsed from a question.

"Which herbs pacify vata and kapha but do not aggravate pitta?" is not an
entity lookup: Vata/Kapha/Pitta are *hub* nodes linked to hundreds of herbs, so
listing their neighbours is noise. Instead the dosha mentions become
CONSTRAINTS, and herbs are filtered by the graph:

    pacifies(vata) AND pacifies(kapha) AND NOT aggravates(pitta)

No LLM call is involved; if no relation cue is present nothing is parsed and the
caller keeps its normal behaviour.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from app.graph.schema import normalize_key
from app.graph.store import KnowledgeGraph

PACIFY = "pacify"
AGGRAVATE = "aggravate"

_PACIFY_CUES = re.compile(
    r"^(pacif\w*|reduc\w*|calm\w*|balanc\w*|soothe\w*|soothing|decreas\w*|lower\w*|"
    r"alleviat\w*|neutrali[sz]\w*|suit\w*|support\w*|good|beneficial|helps?|helping)$"
)
_AGGRAVATE_CUES = re.compile(
    r"^(aggravat\w*|increas\w*|worsen\w*|provok\w*|elevat\w*|raise\w*|raising|"
    r"inflam\w*|vitiat\w*|exacerbat\w*|aggrevat\w*|agravat\w*)$"
)
_NEGATION = {"not", "no", "without", "avoid", "avoiding", "never", "non", "nor", "except", "excluding", "dont", "doesnt", "cant", "wont"}
_ALL_DOSHAS = {"tridosha", "tridoshic", "tridoshas", "doshas", "doshic"}
_DOSHA_KEYS = ("vata", "pitta", "kapha")


@dataclass(frozen=True)
class Constraint:
    relation: str  # PACIFY | AGGRAVATE
    dosha: str  # graph node key
    negated: bool = False

    def describe(self, kg: KnowledgeGraph) -> str:
        name = kg.node(self.dosha)["name"]
        if self.relation == PACIFY:
            return f"does NOT pacify {name}" if self.negated else f"pacifies {name}"
        return f"does NOT aggravate {name}" if self.negated else f"aggravates {name}"


def _tokens(query: str) -> list[str]:
    q = query.lower().replace("n't", " not").replace("’t", " not")
    q = re.sub(r"\bbut not\b", " but not ", q)
    return re.findall(r"[a-z]+", q)


def parse_constraints(query: str, kg: KnowledgeGraph) -> list[Constraint]:
    """Extract dosha constraints; returns [] when the query has no relation cue."""
    doshas = [d for d in _DOSHA_KEYS if d in kg.g]
    if not doshas:
        return []
    toks = _tokens(query)
    if not any(_PACIFY_CUES.match(t) or _AGGRAVATE_CUES.match(t) for t in toks):
        return []
    if not any(t in doshas or t in _ALL_DOSHAS for t in toks):
        return []

    out: list[Constraint] = []
    rel: str | None = None
    neg = False
    fresh_neg = False  # negation seen since the last dosha / relation cue
    pending: list[tuple[str, bool]] = []  # doshas seen before any cue: "vata pacifying herbs"

    def emit(dosha: str, relation: str, negated: bool) -> None:
        c = Constraint(relation, dosha, negated)
        if c not in out:
            out.append(c)

    for t in toks:
        if t in _NEGATION:
            neg, fresh_neg = True, True
        elif _PACIFY_CUES.match(t) or _AGGRAVATE_CUES.match(t):
            new_rel = PACIFY if _PACIFY_CUES.match(t) else AGGRAVATE
            if not fresh_neg:
                neg = False  # a new clause without "not": positive again
            rel = new_rel
            fresh_neg = False
            for d, n in pending:
                emit(d, rel, n)
            pending = []
        elif t in doshas or t in _ALL_DOSHAS:
            targets = doshas if t in _ALL_DOSHAS else [t]
            for d in targets:
                if rel is None:
                    pending.append((d, neg))
                else:
                    emit(d, rel, neg)
            fresh_neg = False
        elif t in ("but", "however", "yet", "while", "whereas"):
            neg = False  # "... but not X" re-sets negation on the next token
            fresh_neg = False
    return out


_TRI = "tridosha"  # herb.json lists "Tridosha" as a pacify/aggravate value for some herbs


def herb_has_dosha_data(kg: KnowledgeGraph, herb: str) -> bool:
    return any(
        rel in ("pacifies", "aggravates", "balances")
        and (kg.g.nodes[v]["type"] == "Dosha" or v == _TRI)
        for _u, v, rel in kg.g.out_edges(herb, keys=True)
    )


def _herb_rels(kg: KnowledgeGraph, herb: str, dosha: str) -> set[str]:
    # An edge to the "tridosha" node applies to all three doshas.
    return {
        rel
        for _u, v, rel in kg.g.out_edges(herb, keys=True)
        if v == dosha or v == _TRI
    }


def satisfies(kg: KnowledgeGraph, herb: str, c: Constraint) -> bool:
    rels = _herb_rels(kg, herb, c.dosha)
    # A herb that "balances" a dosha (tridosha) counts as pacifying it.
    holds = bool(rels & {"pacifies", "balances"}) if c.relation == PACIFY else "aggravates" in rels
    return (not holds) if c.negated else holds


def match_herbs(kg: KnowledgeGraph, constraints: list[Constraint]) -> list[str]:
    """Herbs satisfying every constraint (herbs with no dosha data are never matched)."""
    if not constraints:
        return []
    return [
        k
        for k, d in kg.g.nodes(data=True)
        if d.get("type") == "Herb"
        and herb_has_dosha_data(kg, k)
        and all(satisfies(kg, k, c) for c in constraints)
    ]


def describe_all(kg: KnowledgeGraph, constraints: list[Constraint]) -> str:
    return "; ".join(c.describe(kg) for c in constraints)


_STOP = set("which what herbs herb that for and the are with from can does do not but any good best some a an of to in is me tell give".split())


def lexical_overlap(query: str, kg: KnowledgeGraph, herb: str) -> float:
    """Cheap fallback similarity: share of query content words found in the herb's text."""
    q = {t for t in normalize_key(query).split() if t not in _STOP and t not in _DOSHA_KEYS and len(t) > 2}
    if not q:
        return 0.0
    n = kg.node(herb)
    text = set(normalize_key(f"{n['name']} {n.get('description', '')}").split())
    return len(q & text) / len(q)
