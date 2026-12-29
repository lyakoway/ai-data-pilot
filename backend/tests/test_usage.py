"""Per-request LLM token usage (B1): collectors, providers, route, audit, harness.

Nothing here may estimate tokens: usage exists only when the provider reports
it. Demo mode keeps the old response shape (usage=None).
"""
from __future__ import annotations

import argparse
import asyncio
import json
from types import SimpleNamespace

from fastapi.testclient import TestClient

from app.agents import atlas as atlas_module
from app.llm.base import ChatMessage
from app.llm.providers import OpenAIProvider
from app.llm.usage import collect_usage, record_usage, usage_from_openai
from app.tenancy import DEFAULT_WORKSPACE_ID
from scripts import eval_sql_full
from tests.conftest import FakeProvider

HDR = {"X-Workspace-Id": DEFAULT_WORKSPACE_ID}
PLAN = json.dumps({"sql": "SELECT COUNT(*) AS n FROM fact_rides", "chart_type": None,
                   "wants_excel": False, "tables_used": ["fact_rides"], "logic": "t"})


class _UsageFake(FakeProvider):
    """Scripted provider that reports the same usage on every call (11/7/5)."""

    async def complete(self, system: str, messages: list, lang: str = "ru") -> str:
        record_usage(11, 7, 5)
        return await super().complete(system, messages, lang)


def test_collect_usage_captures_openai_complete():
    resp = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="ok"))],
        usage=SimpleNamespace(prompt_tokens=11, completion_tokens=7,
                              prompt_tokens_details=SimpleNamespace(cached_tokens=5)),
    )
    provider = OpenAIProvider("gpt-4o-mini")
    provider._client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(
            create=lambda **kwargs: asyncio.sleep(0, result=resp))))

    async def run():
        with collect_usage() as usage:
            answer = await provider.complete("system", [ChatMessage("user", "вопрос")])
        return answer, usage.as_dict()

    answer, reported = asyncio.run(run())
    assert answer == "ok"
    assert reported == {"prompt_tokens": 11, "completion_tokens": 7,
                        "cached_prompt_tokens": 5, "total_tokens": 18, "llm_calls": 1}


def test_usage_absent_or_malformed_is_tolerated():
    assert usage_from_openai(None) is None
    assert usage_from_openai(object()) is None  # no attributes at all
    broken = SimpleNamespace(prompt_tokens="not-a-number")
    assert usage_from_openai(broken) is None
    with collect_usage() as usage:
        pass
    assert usage.as_dict() is None  # nothing recorded → caller keeps the old shape


def test_record_outside_collector_is_noop():
    record_usage(5, 5)  # must not raise and must not accumulate anywhere
    with collect_usage() as usage:
        assert usage.prompt_tokens == 0


def test_usage_isolated_between_concurrent_requests():
    async def one(mul: int) -> dict:
        with collect_usage() as usage:
            for _ in range(2):
                record_usage(11 * mul, 7 * mul, 5 * mul)
            return usage.as_dict()

    async def main():
        return await asyncio.gather(one(1), one(3))

    a, b = asyncio.run(main())
    assert a["prompt_tokens"] == 22 and a["cached_prompt_tokens"] == 10
    assert b["prompt_tokens"] == 66 and b["cached_prompt_tokens"] == 30


def test_chat_response_and_audit_carry_usage(tmp_db, monkeypatch):
    fake = _UsageFake(responses=[PLAN, "Ответ."], provider="openai")
    monkeypatch.setattr(atlas_module, "get_provider", lambda model_id: fake)
    from app.main import create_app

    client = TestClient(create_app(), raise_server_exceptions=False)
    r = client.post("/api/chat", json={"message": "сколько всего поездок в базе?",
                                       "agent": "atlas", "model": "openai:gpt-4o-mini",
                                       "datasource_id": "ridego"}, headers=HDR)
    assert r.status_code == 200, r.text
    assert fake.calls == 2  # plan + answer, both reported usage
    assert r.json()["usage"] == {"prompt_tokens": 22, "completion_tokens": 14,
                                 "cached_prompt_tokens": 10, "total_tokens": 36,
                                 "llm_calls": 2}
    from app import audit

    events = audit.list_events(DEFAULT_WORKSPACE_ID, action="chat.completed")
    assert events and events[0]["metadata"]["prompt_tokens"] == 22


def test_chat_without_usage_keeps_old_shape(tmp_db, monkeypatch):
    fake = FakeProvider(responses=[PLAN, "Ответ."], provider="openai")
    monkeypatch.setattr(atlas_module, "get_provider", lambda model_id: fake)
    from app.main import create_app

    client = TestClient(create_app(), raise_server_exceptions=False)
    r = client.post("/api/chat", json={"message": "сколько всего поездок в базе?",
                                       "agent": "atlas", "model": "openai:gpt-4o-mini",
                                       "datasource_id": "ridego"}, headers=HDR)
    assert r.status_code == 200, r.text
    assert r.json()["usage"] is None


def test_sql_eval_records_tokens_per_case(tmp_db, monkeypatch, tmp_path):
    golden = tmp_path / "golden.jsonl"
    golden.write_text(json.dumps({
        "id": "t1", "category": "simple", "question": "сколько всего поездок в базе?",
        "reference_sql": "SELECT COUNT(*) AS n FROM fact_rides",
        "expected_tables": ["fact_rides"], "check": "result",
    }) + "\n", encoding="utf-8")
    fake = _UsageFake(responses=[PLAN], provider="openai")
    monkeypatch.setattr(eval_sql_full, "get_provider", lambda model_id: fake)
    result = asyncio.run(eval_sql_full.main_async(argparse.Namespace(
        model="openai:gpt-4o-mini", golden=str(golden), limit=None, only=None)))
    row = result["details"][0]
    assert row["executed"] is True
    # run_case performs exactly ONE provider call (the plan); there is no
    # answer step in the harness
    assert row["prompt_tokens"] == 11 and row["completion_tokens"] == 7
    tokens = result["summary"]["tokens"]
    assert tokens["cases_with_usage"] == 1
    assert tokens["prompt"] == 11 and tokens["completion"] == 7


def test_stream_usage_counted_when_provider_reports_it(tmp_db, monkeypatch):
    """The usage frame arrives with empty choices — it must be read BEFORE the
    empty-choices skip, or streaming accounting never happens."""
    class _Delta:
        def __init__(self, content=None):
            self.content, self.reasoning_content = content, None

    class _Choice:
        def __init__(self, delta):
            self.delta = delta

    class _Chunk:
        def __init__(self, choices, usage=None):
            self.choices, self.usage = choices, usage

    class _Client:
        async def create(self, **kwargs):
            async def gen():
                yield _Chunk([_Choice(_Delta("Ответ"))])
                yield _Chunk([], usage=SimpleNamespace(
                    prompt_tokens=11, completion_tokens=7,
                    prompt_tokens_details=None))
            return gen()

    provider = OpenAIProvider("gpt-4o-mini")
    provider._client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=lambda **kw: _Client().create(**kw))))

    async def run():
        with collect_usage() as usage:
            events = [ev async for ev in provider.stream_events("sys", [ChatMessage("user", "вопрос")])]
        return events, usage.as_dict()

    events, reported = asyncio.run(run())
    assert [ev["type"] for ev in events] == ["answer_delta"]
    assert reported == {"prompt_tokens": 11, "completion_tokens": 7,
                        "cached_prompt_tokens": 0, "total_tokens": 18, "llm_calls": 1}
