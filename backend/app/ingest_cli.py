"""Run from backend directory: python -m app.ingest_cli [--clear] [--no-extract] [--max-units N]"""

from __future__ import annotations

import argparse
import logging

from app.graph.build import build_knowledge_base

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


def main() -> None:
    p = argparse.ArgumentParser(description="Build the GraphRAG index (graph + vectors)")
    p.add_argument("--clear", action="store_true", help="Rebuild the index from scratch")
    p.add_argument(
        "--no-extract",
        action="store_true",
        help="Skip LLM entity extraction (herb graph + passages only; no extraction cost)",
    )
    p.add_argument(
        "--max-units",
        type=int,
        default=None,
        help="Limit prose units processed (useful for a cheap trial run)",
    )
    args = p.parse_args()
    out = build_knowledge_base(
        clear=args.clear, extract=not args.no_extract, max_units=args.max_units
    )
    logger.info("Ingest complete: %s", out)


if __name__ == "__main__":
    main()
