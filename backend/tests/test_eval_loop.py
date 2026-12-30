"""eval_loop.py (B5): the ReAct loop finally has measurable semantics.

Unit tests run the harness's one_run over scripted loop decisions — the
per-question numbers themselves are the D2 owner's run with a real model.
"""
from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from app.agents import atlas as atlas_module
from app.agents.atlas import _is_complex_question
from scripts import eval_loop
from tests.conftest import FakeProvider


def _dec(tool: str, args: dict[str, Any]) -> str:
    return json.dumps({"thought": "t", "tool": tool, "args": args})


def test_loop_finishes_in_three_decisions(tmp_db, monkeypatch):
    fake = FakeProvider(responses=[
        _dec("database_query", {"sql": "SELECT COUNT(*) AS n FROM fact_rides"}),
        _dec("calculate", {"current": 10, "previous": 8}),
        _dec("finish", {"answer": "Выросло на 25%."}),
    ], provider="openai")
    monkeypatch.setattr(atlas_module, "get_provider", lambda model_id: fake)
    row = asyncio.run(eval_loop.one_run(
        "openai:gpt-4o-mini",
        {"id": "loop_01", "question": "Сравни выручку июня и мая 2026 — на сколько процентов она изменилась?"},
        1))
    assert row["path"] == "loop"
    assert row["status"] == "ok" and row["finished"] is True
    assert row["finish_called"] is True
    assert row["llm_calls"] == 3
    assert row["tools"] == ["agent", "database_query", "agent", "calculate", "agent", "finish"]
    assert row["router_hit"] is True
    assert row["prompt_tokens"] is None  # fake provider reports no usage


def test_loop_budget_exhaustion_is_detected(tmp_db, monkeypatch):
    fake = FakeProvider(responses=[
        _dec("database_query", {"sql": "SELECT COUNT(*) AS n FROM fact_rides"}),
    ], provider="openai")  # the last response repeats — never finish
    monkeypatch.setattr(atlas_module, "get_provider", lambda model_id: fake)
    row = asyncio.run(eval_loop.one_run(
        "openai:gpt-4o-mini",
        {"id": "loop_01", "question": "Сравни выручку июня и мая 2026 — на сколько процентов она изменилась?"},
        1))
    assert row["path"] == "loop"
    assert row["status"] == "error" and row["finished"] is False
    assert row["budget_exhausted"] is True
    assert row["n_steps"] == 12  # 6 × (agent reasoning + tool step)
    assert row["llm_calls"] == 6


def test_all_golden_questions_hit_the_loop_router(tmp_db):
    cases = eval_loop.load_jsonl(eval_loop.GOLDEN)
    assert len(cases) == 10
    misses = [c["id"] for c in cases if not _is_complex_question(c["question"])]
    assert misses == [], misses


def test_mock_provider_aborts(tmp_db, monkeypatch):
    monkeypatch.setattr("sys.argv", ["eval_loop.py", "--model", "mock"])
    with pytest.raises(SystemExit):
        eval_loop.main()
