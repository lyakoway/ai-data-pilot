"""Local vector embeddings via fastembed (ONNX, no API key, multilingual).

Uses paraphrase-multilingual-MiniLM-L12-v2 (384 dim, ~50 languages).
The model downloads on first use into ``Settings.embeddings_cache_dir`` — a
stable directory of our own. The library default is the OS temp directory,
which the OS purges; the model then fails to load and is never re-downloaded
by itself, because its snapshot folder still exists (dangling symlinks).
"""
from __future__ import annotations

import logging
import time
from typing import Any

import numpy as np

_MODEL_NAME = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
# After a failed load: no retry and no network call for this long.
RETRY_INTERVAL_S = 60.0

logger = logging.getLogger("app.embeddings")

# Lazy singleton — the model loads once and stays in memory.
_model = None
_available: bool | None = None
_failed_at: float | None = None


def cache_dir():
    """Stable model cache directory (never the OS temp directory)."""
    from app.config import get_settings

    return get_settings().embeddings_cache_dir


def reset_for_testing() -> None:
    """Forget the loaded model and the last failed load."""
    global _model, _available, _failed_at
    _model = None
    _available = None
    _failed_at = None


def _get_model():
    global _model, _available, _failed_at
    if _model is None:
        if _failed_at is not None and time.monotonic() - _failed_at < RETRY_INTERVAL_S:
            return None  # a recent failure: do not hammer the network on every request
        try:
            from fastembed import TextEmbedding

            _model = TextEmbedding(_MODEL_NAME, cache_dir=str(cache_dir()))
            _available = True
        except Exception as e:  # noqa: BLE001 — not installed, or not cached and not downloadable
            _available = False
            _failed_at = time.monotonic()
            logger.warning(
                "Embeddings unavailable (%s: %s) — vector search falls back to "
                "keyword-only until the model loads",
                type(e).__name__, str(e)[:160],
            )
    return _model


def embeddings_available() -> bool:
    """True only if the model actually loads (the lazy singleton, loaded once)."""
    return _get_model() is not None


def embed_texts(texts: list[str]) -> list[list[float]] | None:
    """Embed a batch of texts. Returns None if the model is unavailable."""
    model = _get_model()
    if model is None:
        return None
    try:
        vectors = [np.array(e).tolist() for e in model.embed(texts)]
        return vectors
    except Exception:  # noqa: BLE001
        return None


def embed_query(text: str) -> list[float] | None:
    """Embed a single query string."""
    result = embed_texts([text])
    return result[0] if result else None


def cosine_similarity(a: list[float], b: list[float]) -> float:
    """Compute cosine similarity between two vectors."""
    va, vb = np.array(a), np.array(b)
    norm = np.linalg.norm(va) * np.linalg.norm(vb)
    if norm == 0:
        return 0.0
    return float(np.dot(va, vb) / norm)
