"""Conversation memory helpers: focus entities, durable user facts, follow-up resolution.

The session summary (``ChatSession.summary_text``) holds a few *typed* lines so it
stays small and incremental without a schema change:

    Focus: tulsi; ginger          <- what the conversation is currently about
    Fact: allergic to peanuts     <- durable, user-stated (allergy, condition, ...)
    Pref: prefers Kannada         <- language etc.
    Recent: Q tulsi cough | A ... <- last few turns, one compact line each

Everything is derived with rules and the knowledge graph (no extra LLM calls).
Facts are kept per session on purpose: a cross-session table would need a migration
and a consent/erase story for health data; the per-user Prakriti result is the one
durable cross-session fact and it is read straight from its own table.
"""

from __future__ import annotations

import logging
import re
from typing import Any

from app.config import settings

logger = logging.getLogger(__name__)

FOCUS_PREFIX = "Focus:"
FACT_PREFIX = "Fact:"
PREF_PREFIX = "Pref:"
RECENT_PREFIX = "Recent:"
MAX_FOCUS = 3
MAX_FACTS = 8
MAX_RECENT = 3

_SPECIFIC_TYPES = {"Herb", "Condition", "Formulation", "Food", "Therapy", "Practice", "BodySystem"}


# --------------------------------------------------------------------------
# focus entities
# --------------------------------------------------------------------------
def _graph():
    from app.graph.store import get_graph

    return get_graph()


def find_focus_entities(text: str, limit: int = MAX_FOCUS) -> list[str]:
    """Display names of specific graph entities mentioned in ``text`` (in order)."""
    if not (text or "").strip():
        return []
    try:
        kg = _graph()
        names: list[str] = []
        for key in kg.find_entities(text, limit=12):
            node = kg.node(key)
            if node.get("type") not in _SPECIFIC_TYPES or kg.is_hub(key):
                continue
            if kg.g.degree(key) < 2:
                continue
            name = str(node.get("name") or key)
            if name not in names:
                names.append(name)
            if len(names) >= limit:
                break
        return names
    except Exception as exc:  # no graph built yet: memory just has no entities
        logger.debug("focus entity lookup skipped: %s", exc.__class__.__name__)
        return []


# --------------------------------------------------------------------------
# durable user facts
# --------------------------------------------------------------------------
_CONDITIONS = (
    "diabetes|diabetic|type 2 diabetes|type 1 diabetes|hypertension|high blood pressure|low blood pressure|"
    "asthma|thyroid|hypothyroid\\w*|hyperthyroid\\w*|pcos|pcod|epilepsy|arthritis|migraine|anaemia|anemia|"
    "kidney (?:disease|stones?)|liver (?:disease|problems?)|heart (?:disease|problems?)|cholesterol|"
    "gerd|acidity|ibs|depression|anxiety|eczema|psoriasis|cancer|gout|ulcer|insomnia|obesity"
)
_FACT_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\bi(?:'m| am)\s+(?:currently\s+)?(\d+\s*(?:weeks?\s+)?pregnant|pregnant)\b"), "pregnant"),
    (re.compile(r"\bi(?:'m| am| was)?\s*(?:currently\s+)?(?:breast ?feeding|nursing)\b"), "breastfeeding"),
    (re.compile(r"\b(?:i(?:'m| am)|i have been|i was)\s+(?:allergic|sensitive|intolerant)\s+to\s+([a-z][a-z \-]{2,40}?)(?=[.,;!?]|\s+(?:and|but|so|because|since)\b|$)"), "allergic to {0}"),
    (re.compile(r"\bmy allerg(?:y|ies)\s+(?:is|are|include)\s+([a-z][a-z ,\-]{2,40}?)(?=[.;!?]|\s+(?:and|but|so)\b|$)"), "allergic to {0}"),
    (re.compile(rf"\b(?:i have|i've got|i am suffering from|i suffer from|i was diagnosed with|diagnosed with|i(?:'m| am) diabetic|my (?:doctor|dr) says i have)\s+(?:a\s+|an\s+)?({_CONDITIONS})\b"), "has {0}"),
    (re.compile(rf"\bi(?:'m| am)\s+(diabetic|hypertensive|asthmatic|epileptic)\b"), "is {0}"),
    (re.compile(r"\bi(?:'m| am)\s+(?:currently\s+)?(?:taking|on|using)\s+([a-z][a-z0-9 \-]{2,40}?)(?=[.,;!?]|\s+(?:and|but|so|for|since|because)\b|$)"), "takes {0}"),
    (re.compile(r"\bi take\s+([a-z][a-z0-9 \-]{2,40}?)\s+(?:daily|every day|regularly|twice a day|once a day|for\b)"), "takes {0}"),
    (re.compile(r"\b(?:my|the) (?:dosha|prakriti|constitution) is\s+(vata|pitta|kapha)(?:[- ](?:pitta|kapha|vata))?"), "dosha: {0}"),
    (re.compile(r"\bi(?:'m| am) (?:a )?(vata|pitta|kapha)\b"), "dosha: {0}"),
    (re.compile(r"\bi(?:'m| am)\s+(\d{1,2})\s*(?:years? old|yo|y/o)\b"), "age {0}"),
]
_FILLER = {"a", "an", "the", "some", "any", "it", "this", "that", "them", "these"}


def extract_user_facts(text: str) -> list[str]:
    """Durable, user-stated facts as short normalised phrases. Rule based, cheap."""
    low = re.sub(r"\s+", " ", (text or "").lower())
    out: list[str] = []
    for rx, template in _FACT_PATTERNS:
        for m in rx.finditer(low):
            groups = [g.strip(" ,.") for g in m.groups() if g]
            if not groups:
                if template not in out:
                    out.append(template)
                continue
            val = groups[0]
            if val in _FILLER or len(val) < 3:
                continue
            fact = template.format(val)
            if fact not in out:
                out.append(fact)
    return out


# --------------------------------------------------------------------------
# structured summary
# --------------------------------------------------------------------------
def _split(summary: str | None) -> dict[str, list[str]]:
    parts: dict[str, list[str]] = {"focus": [], "facts": [], "prefs": [], "recent": [], "other": []}
    for raw in (summary or "").splitlines():
        line = re.sub(r"\s+", " ", raw).strip(" -")
        if not line:
            continue
        if line.startswith(FOCUS_PREFIX):
            parts["focus"] = [x.strip() for x in line[len(FOCUS_PREFIX):].split(";") if x.strip()]
        elif line.startswith(FACT_PREFIX):
            parts["facts"].append(line[len(FACT_PREFIX):].strip())
        elif line.startswith(PREF_PREFIX):
            parts["prefs"].append(line[len(PREF_PREFIX):].strip())
        elif line.startswith(RECENT_PREFIX):
            parts["recent"].append(line[len(RECENT_PREFIX):].strip())
        else:
            parts["other"].append(line)
    return parts


def _render(parts: dict[str, list[str]], max_chars: int) -> str:
    def build() -> str:
        lines: list[str] = []
        if parts["focus"]:
            lines.append(f"- {FOCUS_PREFIX} " + "; ".join(parts["focus"][:MAX_FOCUS]))
        lines += [f"- {FACT_PREFIX} {f}" for f in parts["facts"][-MAX_FACTS:]]
        lines += [f"- {PREF_PREFIX} {p}" for p in parts["prefs"]]
        lines += [f"- {o}" for o in parts["other"]]
        lines += [f"- {RECENT_PREFIX} {r}" for r in parts["recent"][-MAX_RECENT:]]
        return "\n".join(lines)

    # Shrink from the least valuable end: recent digests, then free-text lines, then old facts.
    text = build()
    while len(text) > max_chars:
        for key in ("recent", "other", "facts"):
            if parts[key]:
                parts[key].pop(0)
                break
        else:
            text = text[:max_chars]
            break
        text = build()
    return text


def user_facts(summary: str | None) -> list[str]:
    parts = _split(summary)
    return parts["facts"] + [p for p in parts["prefs"]]


def focus_from_summary(summary: str | None) -> list[str]:
    return _split(summary)["focus"]


def _digest(user: str, answer: str) -> str:
    u = re.sub(r"\s+", " ", user).strip()[:90]
    a = re.sub(r"\[\d+\]|[*_#>`]", "", answer or "")
    a = re.sub(r"\s+", " ", a).strip()[:110]
    return f"Q: {u} | A: {a}" if a else f"Q: {u}"


def update_summary(
    summary: str | None,
    user_content: str,
    assistant_answer: str,
    extra_delta: str = "",
    max_chars: int | None = None,
) -> str | None:
    """Incrementally fold one finished turn into the bounded structured summary."""
    parts = _split(summary)
    for line in (extra_delta or "").splitlines():
        line = re.sub(r"\s+", " ", line).strip(" -")
        if not line:
            continue
        if line.lower() not in {x.lower() for x in parts["other"] + parts["prefs"]}:
            (parts["prefs"] if "prefer" in line.lower() else parts["other"]).append(line)

    for fact in extract_user_facts(user_content):
        if fact.lower() not in {f.lower() for f in parts["facts"]}:
            parts["facts"].append(fact)

    # Focus: entities of this turn first (user text wins over the answer), then the old ones.
    new_focus = find_focus_entities(user_content)
    if not new_focus:
        new_focus = find_focus_entities(assistant_answer)[:2]
    merged: list[str] = []
    for name in new_focus + parts["focus"]:
        if name.lower() not in {m.lower() for m in merged}:
            merged.append(name)
    parts["focus"] = merged[:MAX_FOCUS]

    if (user_content or "").strip():
        parts["recent"].append(_digest(user_content, assistant_answer))
    text = _render(parts, max_chars or settings.session_summary_max_chars)
    return text or None


# --------------------------------------------------------------------------
# follow-up resolution (rule first)
# --------------------------------------------------------------------------
_PRONOUN_RE = re.compile(
    r"\b(it|its|it's|this|that|they|them|their|these|those|this one|that one|the same|"
    r"iske|iska|iski|isko|uske|uska|uski|usko|ye|yeh|woh|vo)\b",
    re.I,
)
_ELLIPSIS_RE = re.compile(
    r"^\s*(and|also|what about|how about|and what about|what of|then|so|or|but|why|how|is it|does it|can i|can we|should i|any|"
    r"aur|iske baare mein|ab|phir)\b",
    re.I,
)
_STOP_WORDS = {"it", "this", "that", "they", "them", "these", "those"}


def has_reference(text: str) -> bool:
    return bool(_PRONOUN_RE.search(text or ""))


def _is_elliptical(text: str) -> bool:
    t = (text or "").strip()
    return bool(_ELLIPSIS_RE.match(t)) or len(t.split()) <= 4


def resolve_followup(
    user_content: str,
    focus: list[str],
    has_prior_turns: bool,
) -> tuple[str, bool]:
    """Make the retrieval query self-contained.

    Returns ``(query, needs_llm)``. Rules handle the common cases; ``needs_llm`` is True
    only when the message clearly refers back to something but we know no entity to
    substitute (so a model should read the dialogue).
    """
    text = re.sub(r"\s+", " ", user_content or "").strip()
    if not text or not has_prior_turns:
        return text[:500], False

    # Entities already named in the message: nothing to resolve
    mentioned = find_focus_entities(text)
    lowered = {m.lower() for m in mentioned}
    referring = has_reference(text)
    elliptical = _is_elliptical(text)

    if referring and focus:
        subject = focus[0]
        # "compare it with ginger" -> "compare tulsi with ginger"; keep the other named entity.
        if subject.lower() in lowered and len(focus) > 1:
            subject = next((f for f in focus if f.lower() not in lowered), subject)

        def sub(m: re.Match[str]) -> str:
            word = m.group(0).lower()
            if word in {"its", "it's", "uska", "uske", "uski", "iska", "iske", "iski", "their"}:
                return f"{subject}'s"
            return subject

        done = _PRONOUN_RE.sub(sub, text, count=1)
        if done != text:
            return done[:500], False
    if mentioned:
        return text[:500], False
    if focus and (elliptical or referring):
        return f"{text} (about {', '.join(focus[:2])})"[:500], False
    if referring or (elliptical and not focus):
        return text[:500], bool(referring)
    return text[:500], False


# --------------------------------------------------------------------------
# dosha / Prakriti
# --------------------------------------------------------------------------
_DOSHA_Q = re.compile(
    r"\b(my (?:own )?(?:dosha|prakriti|constitution|body type)|which dosha am i|what(?:'s| is) my dosha|"
    r"am i (?:a )?(?:vata|pitta|kapha)|suit(?:s|able)? (?:for )?me|for my (?:type|dosha|prakriti)|"
    r"according to my (?:dosha|prakriti)|मेरी प्रकृति|मेरा दोष|ನನ್ನ (?:ದೋಷ|ಪ್ರಕೃತಿ))\b|मेरी प्रकृति|मेरा दोष|ನನ್ನ ದೋಷ|ನನ್ನ ಪ್ರಕೃತಿ",
    re.I,
)


def asks_about_own_dosha(text: str) -> bool:
    return bool(_DOSHA_Q.search(text or ""))


def prakriti_block(db: Any, auth_user: Any) -> str | None:
    """Latest saved Prakriti result of THIS authenticated user (never anyone else's)."""
    user_id = getattr(auth_user, "user_id", None)
    if db is None or not user_id:
        return None
    try:
        from sqlalchemy import select

        from app.models.prakriti import PrakritiResult

        row = db.execute(
            select(PrakritiResult)
            .where(PrakritiResult.clerk_user_id == str(user_id))
            .order_by(PrakritiResult.created_at.desc())
            .limit(1)
        ).scalar_one_or_none()
    except Exception as exc:
        logger.warning("Prakriti lookup failed: %s", exc.__class__.__name__)
        try:
            db.rollback()
        except Exception:
            pass
        return None
    if row is None:
        return None
    return (
        f"The user's saved Prakriti quiz result: {row.prakriti_name} "
        f"(primary {row.primary_dosha}, secondary {row.secondary_dosha}; "
        f"Vata {row.vata_pct:.0f}%, Pitta {row.pitta_pct:.0f}%, Kapha {row.kapha_pct:.0f}%). "
        "This is a self-assessment quiz, not a diagnosis."
    )


def facts_block(summary: str | None) -> str | None:
    items = user_facts(summary)
    if not items:
        return None
    return "; ".join(items[-MAX_FACTS:])
