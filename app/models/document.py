"""Embedding vector settings shared by every pgvector column.

EMBEDDING_DIM comes from .env (Qwen3-Embedding-4B: 2560, 8B: 4096 truncated by Matryoshka, EmbeddingGemma: 768).
pgvector indexes ``vector`` only up to 2000 dimensions, so bigger embeddings are stored as ``halfvec``
(16-bit floats: half the size, HNSW up to 4000 dims, negligible accuracy loss for cosine search).
"""

from __future__ import annotations

from typing import Any

from pgvector.sqlalchemy import HALFVEC, Vector

from app.core.config import get_settings

__all__ = ["EMBEDDING_DIM", "EMBED_OPS", "HNSW_WITH", "embedding_type"]

#: Must match the embedding model output; changing it requires re-embedding (python manage.py reembed).
EMBEDDING_DIM: int = min(get_settings().EMBEDDING_DIM, 4000)
#: Operator class of the HNSW cosine indexes.
EMBED_OPS: str = "halfvec_cosine_ops" if EMBEDDING_DIM > 2000 else "vector_cosine_ops"
#: HNSW build parameters tuned for recall (defaults are m=16, ef_construction=64).
HNSW_WITH: dict[str, int] = {"m": 24, "ef_construction": 128}


def embedding_type() -> Any:
    return HALFVEC(EMBEDDING_DIM) if EMBEDDING_DIM > 2000 else Vector(EMBEDDING_DIM)
