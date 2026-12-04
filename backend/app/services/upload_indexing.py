from __future__ import annotations

import hashlib
import uuid
from typing import Any

from app import chroma_store
from app.config import settings
from app.embeddings import embed_texts
from app.graph.textunits import split_units


class UploadIndexingService:
    """Index an upload as session-private passages (not added to the shared graph)."""

    def index_parse(
        self,
        session_id: uuid.UUID,
        upload_id: uuid.UUID,
        original_filename: str,
        parsed: dict[str, Any],
    ) -> None:
        flat_text = str(parsed.get("flat_text") or "")
        units = split_units(
            flat_text, source=original_filename, max_chars=settings.unit_max_chars
        )
        if not units:
            return
        texts = [u.text for u in units]
        vectors = embed_texts(texts)
        metadatas = [
            {
                "kind": "unit",
                "source": original_filename,
                "source_type": "upload",
                "session_id": str(session_id),
                "upload_id": str(upload_id),
            }
            for _ in units
        ]
        # Unit ids hash only filename+text, so scope them to the upload: the same
        # file uploaded by two sessions must not overwrite each other's rows.
        ids = [
            hashlib.sha1(f"{upload_id}:{u.id}".encode("utf-8")).hexdigest() for u in units
        ]
        chroma_store.upsert_chunks(texts, metadatas, vectors, ids=ids)
