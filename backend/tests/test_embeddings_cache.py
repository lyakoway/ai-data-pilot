"""The embedding model must live in a stable cache and fail loudly.

2026-12-06: the OS temp directory (the library's default cache) was purged.
The model then failed to load and was never re-downloaded by itself; every
embedding call returned None, vector search silently fell back to keywords,
and `test_vector_mode_is_functional` failed instead of skipping.
"""
from __future__ import annotations

import logging
import tempfile

import fastembed
import pytest

from app import config as config_module
from app.core import embeddings


class _FakeModel:
    def embed(self, texts):
        for _ in texts:
            yield [0.1, 0.2, 0.3]


@pytest.fixture(autouse=True)
def _fresh_embeddings(monkeypatch):
    monkeypatch.setattr(embeddings, "_model", None, raising=False)
    monkeypatch.setattr(embeddings, "_available", None, raising=False)
    monkeypatch.setattr(embeddings, "_failed_at", None, raising=False)
    config_module.get_settings.cache_clear()
    yield
    config_module.get_settings.cache_clear()


def test_default_cache_dir_is_not_the_os_temp_dir():
    path = str(embeddings.cache_dir())
    temp = tempfile.gettempdir().rstrip("/") + "/"
    assert not path.startswith(temp), path


def test_model_is_loaded_from_the_configured_cache_dir(tmp_path, monkeypatch):
    seen = {}

    class _Recording:
        def __init__(self, model_name, cache_dir=None):
            seen["model_name"], seen["cache_dir"] = model_name, cache_dir

        def embed(self, texts):
            return _FakeModel().embed(texts)

    monkeypatch.setattr(config_module.Settings, "embeddings_cache_dir",
                        property(lambda self: tmp_path / "emb-cache"), raising=False)
    monkeypatch.setattr(fastembed, "TextEmbedding", _Recording)
    assert embeddings.embeddings_available() is True
    assert embeddings.embed_query("вопрос") == [0.1, 0.2, 0.3]
    assert seen["model_name"] == embeddings._MODEL_NAME
    assert seen["cache_dir"] == str(tmp_path / "emb-cache")


def test_unavailable_model_is_reported_once_and_not_retried_at_once(monkeypatch, caplog):
    calls = []

    def _boom(model_name, cache_dir=None):
        calls.append(cache_dir)
        raise OSError("model files are missing")

    monkeypatch.setattr(fastembed, "TextEmbedding", _boom)
    with caplog.at_level(logging.WARNING, logger="app.embeddings"):
        assert embeddings.embeddings_available() is False
        assert embeddings.embed_query("вопрос") is None
        assert embeddings.embeddings_available() is False
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1, [r.getMessage() for r in warnings]
    assert "Embeddings unavailable" in warnings[0].getMessage()
    assert "OSError" in warnings[0].getMessage()
    assert len(calls) == 1  # two later calls inside the retry window: no new attempt


def test_retry_happens_after_the_backoff_window(monkeypatch):
    calls = []

    def _flaky(model_name, cache_dir=None):
        calls.append(1)
        if len(calls) == 1:
            raise OSError("network is down")
        return _FakeModel()

    monkeypatch.setattr(fastembed, "TextEmbedding", _flaky)
    assert embeddings.embeddings_available() is False
    monkeypatch.setattr(embeddings, "_failed_at", embeddings._failed_at - embeddings.RETRY_INTERVAL_S - 1)
    assert embeddings.embeddings_available() is True
    assert len(calls) == 2
