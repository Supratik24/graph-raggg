"""Section-aware text units (replaces the old fixed-size sliding-window chunker).

Units never cut a sentence in half, never overlap, and carry the heading they
came from. The corpus book is OCR output, so it is cleaned first.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass

_SENT_SPLIT = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9\"'(])")
_FFFD = "�"


@dataclass(frozen=True)
class TextUnit:
    id: str
    text: str
    heading: str
    index: int


def clean_ocr(text: str) -> str:
    # Soft-hyphenated words split across lines: "stimu� lates" -> "stimulates"
    text = re.sub(rf"(\w){_FFFD}\s+([a-z])", r"\1\2", text)
    # Possessives: "COW�S" -> "COW'S"
    text = re.sub(rf"(\w){_FFFD}(?=[sS]\b)", r"\1'", text)
    return text.replace(_FFFD, "-").replace("\x0c", "\n")


def _is_heading(line: str) -> bool:
    s = line.strip()
    if not (3 < len(s) < 80):
        return False
    letters = [c for c in s if c.isalpha()]
    return len(letters) >= 3 and s == s.upper() and sum(c.isdigit() for c in s) < len(s) / 3


def _sections(text: str) -> list[tuple[str, str]]:
    """Split cleaned text into (heading, body) sections."""
    out: list[tuple[str, str]] = []
    heading = ""
    body: list[str] = []

    def flush() -> None:
        joined = re.sub(r"\s+", " ", " ".join(body)).strip()
        if joined:
            out.append((heading, joined))

    for line in clean_ocr(text).splitlines():
        if _is_heading(line):
            flush()
            heading, body = line.strip().title(), []
        else:
            body.append(line)
    flush()
    return out


def split_units(
    text: str, source: str, max_chars: int, min_chars: int = 120
) -> list[TextUnit]:
    units: list[TextUnit] = []
    for heading, body in _sections(text):
        sentences = _SENT_SPLIT.split(body)
        buf: list[str] = []
        size = 0

        def emit() -> None:
            nonlocal buf, size
            piece = " ".join(buf).strip()
            if piece:
                full = f"[{heading}] {piece}" if heading else piece
                if len(piece) < min_chars and units:
                    # Short section (e.g. "AVOID: grapefruit, alcohol."): fold it into
                    # the previous unit instead of dropping it.
                    prev = units[-1]
                    merged = f"{prev.text} {full}"
                    uid = hashlib.sha1(f"{source}|{prev.index}|{merged}".encode("utf-8")).hexdigest()
                    units[-1] = TextUnit(id=uid, text=merged, heading=prev.heading, index=prev.index)
                else:
                    idx = len(units)
                    uid = hashlib.sha1(f"{source}|{idx}|{full}".encode("utf-8")).hexdigest()
                    units.append(TextUnit(id=uid, text=full, heading=heading, index=idx))
            buf, size = [], 0

        for s in sentences:
            # A single over-long "sentence" (OCR junk) is hard-wrapped on spaces.
            while len(s) > max_chars:
                cut = s.rfind(" ", 0, max_chars)
                if cut <= 0:  # no space to break on (OCR junk, CJK, blobs)
                    cut = max_chars
                if size:
                    emit()
                buf, size = [s[:cut]], cut
                emit()
                s = s[cut:].lstrip()
            if size + len(s) + 1 > max_chars and size:
                emit()
            buf.append(s)
            size += len(s) + 1
        emit()
    return units
