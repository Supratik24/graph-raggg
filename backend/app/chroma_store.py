from __future__ import annotations

import hashlib
from typing import Any, Iterable

import chromadb
from chromadb.config import Settings as ChromaSettings

from app.config import settings


COLLECTION_NAME = "rag_documents_openai_v1"  # 1536-dim OpenAI embeddings; old 384-dim collection is not reused


def get_client():
    settings.chroma_path.mkdir(parents=True, exist_ok=True)
    return chromadb.PersistentClient(
        path=str(settings.chroma_path),
        settings=ChromaSettings(anonymized_telemetry=False),
    )


def get_collection():
    client = get_client()
    return client.get_or_create_collection(
        name=COLLECTION_NAME,
        metadata={"hnsw:space": "cosine"},
    )


def _fallback_ids(documents: list[str], metadatas: list[dict[str, Any]]) -> list[str]:
    seen_ids: dict[str, int] = {}
    ids: list[str] = []
    for doc, meta in zip(documents, metadatas, strict=False):
        body = hashlib.sha1(doc.encode("utf-8", errors="ignore")).hexdigest()
        base_id = hashlib.sha1(
            f"{meta.get('source', '')}:{meta.get('chunk_index', '')}:{body}".encode(
                "utf-8", errors="ignore"
            )
        ).hexdigest()
        count = seen_ids.get(base_id, 0)
        seen_ids[base_id] = count + 1
        ids.append(base_id if count == 0 else f"{base_id}-{count}")
    return ids


def upsert_chunks(
    documents: list[str],
    metadatas: list[dict[str, Any]],
    embeddings: list[list[float]],
    ids: list[str] | None = None,
) -> None:
    """Upsert documents. Every record gets a ``kind`` ('unit' by default)."""
    if not documents:
        return
    if ids is not None and len(ids) != len(documents):
        raise ValueError("ids must be the same length as documents")
    col = get_collection()
    batch = max(1, settings.chromadb_upsert_batch_size)
    for start in range(0, len(documents), batch):
        end = start + batch
        chunk_docs = documents[start:end]
        chunk_meta = [{"kind": "unit", **m} for m in metadatas[start:end]]
        chunk_ids = (
            list(ids[start:end]) if ids is not None else _fallback_ids(chunk_docs, chunk_meta)
        )
        col.upsert(
            ids=chunk_ids,
            documents=chunk_docs,
            metadatas=chunk_meta,
            embeddings=embeddings[start:end],
        )


def query_collection(
    query_embedding: list[float],
    n_results: int,
    session_id: str | None = None,
    kinds: Iterable[str] = ("unit",),
) -> dict[str, Any]:
    """Query records of the given ``kinds``.

    Privacy rule: uploads (source_type == 'upload') are only visible to the
    session that owns them; shared knowledge is visible to everyone.
    """
    col = get_collection()
    kinds = list(kinds)
    kind_clause: dict[str, Any] = (
        {"kind": kinds[0]} if len(kinds) == 1 else {"kind": {"$in": kinds}}
    )
    visible: dict[str, Any] = {"source_type": {"$ne": "upload"}}
    if session_id:
        visible = {"$or": [visible, {"session_id": session_id}]}
    where = {"$and": [kind_clause, visible]}
    total = col.count()
    if total == 0:
        return {"documents": [[]], "metadatas": [[]], "distances": [[]], "ids": [[]]}
    return col.query(
        query_embeddings=[query_embedding],
        n_results=max(1, min(n_results, total)),
        where=where,
        include=["documents", "metadatas", "distances"],
    )


def get_by_ids(ids: list[str]) -> list[tuple[str, str, dict[str, Any]]]:
    """Fetch (id, document, metadata) for ids; missing ids are skipped."""
    if not ids:
        return []
    col = get_collection()
    res = col.get(ids=list(dict.fromkeys(ids)), include=["documents", "metadatas"])
    out: list[tuple[str, str, dict[str, Any]]] = []
    for i, d, m in zip(
        res.get("ids") or [],
        res.get("documents") or [],
        res.get("metadatas") or [],
        strict=False,
    ):
        out.append((i, d or "", m or {}))
    return out


def clear_collection() -> None:
    client = get_client()
    try:
        client.delete_collection(COLLECTION_NAME)
    except Exception:
        pass
    get_collection()


def clear_shared() -> None:
    """Delete shared knowledge (units, entities, communities) but keep every
    session's private upload vectors."""
    col = get_collection()
    try:
        col.delete(where={"source_type": {"$ne": "upload"}})
    except Exception:
        pass


def delete_by_session(session_id: str) -> None:
    col = get_collection()
    try:
        col.delete(where={"session_id": session_id})
    except Exception:
        pass
