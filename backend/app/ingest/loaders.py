from __future__ import annotations

from pathlib import Path
import pymupdf


def read_pdf_text(path: Path) -> str:
    doc = pymupdf.open(path)
    try:
        parts: list[str] = []
        for page in doc:
            parts.append(page.get_text())
        return "\n".join(parts)
    finally:
        doc.close()


def read_plain_path(path: Path) -> str:
    if path.suffix.lower() == ".pdf":
        return read_pdf_text(path)
    return path.read_text(encoding="utf-8", errors="ignore")


def discover_file_sources(data_dir: Path) -> list[Path]:
    patterns = ("*.txt", "*.md", "*.pdf")
    paths: list[Path] = []
    for pat in patterns:
        paths.extend(data_dir.rglob(pat))
    skip_names = {
        "LICENSE",
        "CODE_OF_CONDUCT.md",
        "CONTRIBUTING.md",
        "CITATION.cff",
    }
    out: list[Path] = []
    for p in paths:
        if p.name in skip_names:
            continue
        if "herb.json" in str(p).replace("\\", "/"):
            continue
        if p.name.lower() == "linkss.txt":
            continue
        out.append(p)
    return sorted(set(out))
