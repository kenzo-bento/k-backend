"""Text embeddings for behavioral memory (Google Gemini).

Memories are embedded once, when they're written (``task="document"``);
a request is embedded when it is planned (``task="query"``). Vectors are
normalized to unit length, so cosine distance and dot product agree.

Needs GEMINI_API_KEY (or GOOGLE_API_KEY). Without one, or when Gemini
fails, ``embed`` raises ``EmbeddingUnavailable``: callers keep working
without vectors (feedback stays stored, memories are embedded later by the
sweep, retrieval ranks by structure, confidence and recency).
"""

import logging
import math
import os

logger = logging.getLogger(__name__)

MODEL = os.getenv("EMBEDDING_MODEL", "gemini-embedding-001")
DIMENSIONS = 768  # matches user_memories.embedding

_TASK_TYPES = {"document": "RETRIEVAL_DOCUMENT", "query": "RETRIEVAL_QUERY"}

_client = None


class EmbeddingUnavailable(Exception):
    """No embedding could be made (no key, or the provider failed)."""


def _api_key() -> str | None:
    return os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY") or None


def configured() -> bool:
    return _api_key() is not None


def _get_client():
    global _client
    if _client is None:
        from google import genai
        _client = genai.Client(api_key=_api_key())
    return _client


def _normalize(values) -> list[float]:
    norm = math.sqrt(sum(v * v for v in values)) or 1.0
    return [v / norm for v in values]


async def embed(texts: list[str], task: str = "document") -> list[list[float]]:
    """One unit-length vector per text, in order, in a single request."""
    if not texts:
        return []
    if not configured():
        raise EmbeddingUnavailable("No GEMINI_API_KEY is set")

    from google.genai import types

    try:
        result = await _get_client().aio.models.embed_content(
            model=MODEL,
            contents=list(texts),
            config=types.EmbedContentConfig(task_type=_TASK_TYPES[task], output_dimensionality=DIMENSIONS),
        )
        vectors = [_normalize(e.values) for e in result.embeddings]
    except Exception as exc:
        logger.warning("Embedding %s text(s) failed: %s", len(texts), exc)
        raise EmbeddingUnavailable(str(exc)) from exc

    if len(vectors) != len(texts) or any(len(v) != DIMENSIONS for v in vectors):
        raise EmbeddingUnavailable("Unexpected embedding response")
    return vectors


def to_sql(vector: list[float] | None) -> str | None:
    """A vector as pgvector's text input ('[0.1,0.2,...]')."""
    return None if vector is None else "[" + ",".join(f"{v:.7f}" for v in vector) + "]"
