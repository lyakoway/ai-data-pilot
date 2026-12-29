"""Opt-in token streaming over SSE (B2b): `token` events, TTFT, audit.

Contract: without stream_tokens the event set is unchanged (step/done);
with it, `event: token` frames carry {"delta": ...} between the last step
and done; done stays last and carries the full response plus timing —
where ttft_ms measures the first ANSWER token, never the first SSE event.
Reasoning never reaches the client.
"""
from __future__ import annotations

import json
import re
from types import SimpleNamespace

from fastapi.testclient import TestClient

from app.agents import atlas as atlas_module
from app.llm.providers import OpenAIProvider
from app.tenancy import DEFAULT_WORKSPACE_ID
from tests.conftest import FakeProvider
from tests.test_providers_stream import _Chunk, _Choice, _Delta, _FakeStream

HDR = {"X-Workspace-Id": DEFAULT_WORKSPACE_ID}
MODEL = "openai:gpt-4o-mini"  # never resolved for real: the provider is replaced
PLAN = '{"sql": "SELECT COUNT(*) AS n FROM fact_rides", "chart_type": null, ' \
    '"wants_excel": false, "tables_used": ["fact_rides"], "logic": "t"}'
ANSWER = "Всего 42 поездки за период."


class _StreamingFake(FakeProvider):
    def __init__(self, **kw):
        super().__init__(**kw)
        self.stream_calls = 0

    async def stream(self, system: str, messages: list, lang: str = "ru"):
        self.stream_calls += 1
        text = await self.complete(system, messages, lang)
        for token in re.findall(r"\S+\s*", text or ""):
            yield token


def _client(tmp_db) -> TestClient:
    from app.main import create_app

    return TestClient(create_app(), raise_server_exceptions=False)


def _sse_frames(text: str) -> list[tuple[str, dict]]:
    frames: list[tuple[str, dict]] = []
    for block in text.split("\n\n"):
        event, data = None, ""
        for line in block.splitlines():
            if line.startswith("event:"):
                event = line[6:].strip()
            elif line.startswith("data:"):
                data += line[5:].strip()
        if event and data:
            frames.append((event, json.loads(data)))
    return frames


def _stream(client: TestClient, payload: dict) -> str:
    with client.stream("POST", "/api/chat/stream", json=payload, headers=HDR) as resp:
        assert resp.status_code == 200, resp.text
        # iter_lines yields the blank SSE separators as "" — joining with "\n"
        # keeps the "\n\n" frame boundaries for the parser below
        return "\n".join(line for line in resp.iter_lines()) + "\n"


def test_token_events_absent_by_default(tmp_db, monkeypatch):
    fake = FakeProvider(responses=[PLAN, ANSWER], provider="openai")
    monkeypatch.setattr(atlas_module, "get_provider", lambda model_id: fake)
    frames = _sse_frames(_stream(_client(tmp_db), {
        "message": "сколько всего поездок в базе?", "agent": "atlas",
        "model": MODEL, "datasource_id": "ridego"}))
    events = [e for e, _ in frames]
    assert "token" not in events
    assert events[0] == "step" and events[-1] == "done"
    assert "timing" not in dict(frames)["done"]


def test_token_events_streamed_when_requested(tmp_db, monkeypatch):
    fake = _StreamingFake(responses=[PLAN, ANSWER], provider="openai")
    monkeypatch.setattr(atlas_module, "get_provider", lambda model_id: fake)
    frames = _sse_frames(_stream(_client(tmp_db), {
        "message": "сколько всего поездок в базе?", "agent": "atlas",
        "model": MODEL, "datasource_id": "ridego", "stream_tokens": True}))
    events = [e for e, _ in frames]
    assert events.count("token") >= 2
    deltas = [p["delta"] for e, p in frames if e == "token"]
    done = dict(frames)["done"]
    assert "".join(deltas) == done["answer"] == ANSWER
    assert isinstance(done["timing"]["ttft_ms"], int) and done["timing"]["ttft_ms"] >= 0
    assert done["timing"]["total_ms"] >= done["timing"]["ttft_ms"]
    assert events[-1] == "done"  # done stays last, carrying the full response


def test_reasoning_never_leaks_to_the_client(tmp_db, monkeypatch):
    class _PlanThenStreamCompletions:
        async def create(self, **kwargs):
            if not kwargs.get("stream"):
                return SimpleNamespace(
                    choices=[SimpleNamespace(message=SimpleNamespace(content=PLAN))],
                    usage=None)
            return _FakeStream([
                _Chunk([_Choice(_Delta(reasoning_content="думаю"))]),
                _Chunk([_Choice(_Delta(content="Ответ: 42"))]),
                _Chunk([_Choice(_Delta(content="."))]),
            ])

    provider = OpenAIProvider("gpt-4o-mini")
    provider._client = SimpleNamespace(chat=SimpleNamespace(completions=_PlanThenStreamCompletions()))
    monkeypatch.setattr(atlas_module, "get_provider", lambda model_id: provider)

    body = _stream(_client(tmp_db), {
        "message": "сколько всего поездок в базе?", "agent": "atlas",
        "model": MODEL, "datasource_id": "ridego", "stream_tokens": True})
    frames = _sse_frames(body)
    deltas = [p["delta"] for e, p in frames if e == "token"]
    assert deltas == ["Ответ: 42", "."]
    assert "думаю" not in body  # reasoning never reaches the client
    assert dict(frames)["done"]["answer"] == "Ответ: 42."


def test_audit_metadata_has_ttft(tmp_db, monkeypatch):
    fake = _StreamingFake(responses=[PLAN, ANSWER], provider="openai")
    monkeypatch.setattr(atlas_module, "get_provider", lambda model_id: fake)
    _stream(_client(tmp_db), {
        "message": "сколько всего поездок в базе?", "agent": "atlas",
        "model": MODEL, "datasource_id": "ridego", "stream_tokens": True})
    from app import audit

    events = audit.list_events(DEFAULT_WORKSPACE_ID, action="chat.completed")
    assert events
    ttft = events[0]["metadata"]["ttft_ms"]
    assert isinstance(ttft, int) and ttft >= 0


def test_failed_turn_has_no_timing(tmp_db, monkeypatch):
    def _boom(model_id):
        raise RuntimeError("boom")

    monkeypatch.setattr(atlas_module, "get_provider", _boom)
    body = _stream(_client(tmp_db), {
        "message": "сколько всего поездок в базе?", "agent": "atlas",
        "model": MODEL, "datasource_id": "ridego", "stream_tokens": True})
    frames = _sse_frames(body)
    events = [e for e, _ in frames]
    assert "done" not in events and events[-1] == "error"
    assert "timing" not in dict(frames)["error"]
    from app import audit

    assert audit.list_events(DEFAULT_WORKSPACE_ID, action="chat.error")
