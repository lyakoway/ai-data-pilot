"""Agents can stream answer tokens via ``on_token`` (B2a) — first half of
token streaming, without touching the SSE contract.

The fake provider cuts ``complete()``'s text into tokens with ``\\S+\\s*`` so
``stream()`` consumes a scripted response just like ``complete()`` does.
"""
from __future__ import annotations

import asyncio
import re

from app.agents.atlas import run_atlas_streaming
from app.agents.doc import run_doc_streaming
from tests.conftest import FakeProvider

ATLAS_PLAN = '{"sql": "SELECT COUNT(*) AS n FROM fact_rides", "chart_type": null, ' \
    '"wants_excel": false, "tables_used": ["fact_rides"], "logic": "t"}'
ATLAS_ANSWER = "Всего 42 поездки за период."
DOC_ANSWER = "По документации всё ясно."


class _StreamingFake(FakeProvider):
    def __init__(self, **kw):
        super().__init__(**kw)
        self.stream_calls = 0

    async def stream(self, system: str, messages: list, lang: str = "ru"):
        self.stream_calls += 1
        text = await self.complete(system, messages, lang)
        for token in re.findall(r"\S+\s*", text or ""):
            yield token


def test_atlas_streams_answer_tokens(tmp_db, monkeypatch):
    fake = _StreamingFake(responses=[ATLAS_PLAN, ATLAS_ANSWER], provider="openai")
    monkeypatch.setattr("app.agents.atlas.get_provider", lambda model_id: fake)
    collected: list[str] = []

    async def collect(token: str) -> None:
        collected.append(token)

    result = asyncio.run(run_atlas_streaming(
        "Сколько всего поездок в базе?", model_id="openai:gpt-4o-mini", on_token=collect))
    assert "".join(collected) == result["answer"]
    assert len(collected) >= 3
    assert fake.calls == 2  # plan + answer; the streaming answer consumes a response


def test_atlas_without_on_token_is_unchanged(tmp_db, monkeypatch):
    fake = _StreamingFake(responses=[ATLAS_PLAN, ATLAS_ANSWER], provider="openai")
    monkeypatch.setattr("app.agents.atlas.get_provider", lambda model_id: fake)

    result = asyncio.run(run_atlas_streaming("Сколько всего поездок в базе?",
                                             model_id="openai:gpt-4o-mini"))
    assert result["answer"] == ATLAS_ANSWER
    assert fake.calls == 2  # plan + answer via complete, as before
    assert fake.stream_calls == 0


def test_doc_streams_answer_tokens(tmp_db, monkeypatch):
    fake = _StreamingFake(responses=[DOC_ANSWER], provider="openai")
    monkeypatch.setattr("app.agents.doc.get_provider", lambda model_id: fake)
    collected: list[str] = []

    async def collect(token: str) -> None:
        collected.append(token)

    result = asyncio.run(run_doc_streaming("Где хранится utilization?",
                                           model_id="openai:gpt-4o-mini", on_token=collect))
    assert "".join(collected) == result["answer"]
    assert len(collected) >= 3


def test_failing_on_token_does_not_lose_answer(tmp_db, monkeypatch):
    fake = _StreamingFake(responses=[ATLAS_PLAN, ATLAS_ANSWER], provider="openai")
    monkeypatch.setattr("app.agents.atlas.get_provider", lambda model_id: fake)
    seen: list[str] = []

    async def dying_consumer(token: str) -> None:
        seen.append(token)
        if len(seen) == 2:
            raise RuntimeError("consumer died mid-stream")

    result = asyncio.run(run_atlas_streaming("Сколько всего поездок в базе?",
                                             model_id="openai:gpt-4o-mini",
                                             on_token=dying_consumer))
    assert result["answer"] == ATLAS_ANSWER  # the consumer's death lost nothing
    assert len(seen) >= 2


def test_mock_mode_never_calls_stream(tmp_db, monkeypatch):
    fake = _StreamingFake(responses=[], provider="mock")
    monkeypatch.setattr("app.agents.atlas.get_provider", lambda model_id: fake)

    result = asyncio.run(run_atlas_streaming("Сколько всего поездок в базе?", model_id="mock"))
    assert result["status"] == "demo"
    assert fake.stream_calls == 0 and fake.calls == 0
