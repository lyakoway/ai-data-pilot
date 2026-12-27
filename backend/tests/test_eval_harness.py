"""The evaluation scripts must run offline and clean up after themselves.

Since the P0.2 hardening (2026-11-08) every SQL/latency eval script crashed on
start with TenantContextError: they resolved sources without a workspace. No
pytest covered them, so the suite stayed green. These are plumbing checks —
the numbers they produce say nothing about model quality.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import re

from app.db import app_db
from app.db import datasources as ds
from app.tenancy import DEFAULT_WORKSPACE_ID
from scripts import eval_sql_full, evaluate, latency_benchmark
from tests.conftest import FakeProvider

WS = evaluate.EVAL_WORKSPACE_ID


def test_sql_suite_runs_offline_and_leaves_no_fixtures(tmp_db):
    result = asyncio.run(evaluate.eval_sql_suite("mock", None))
    assert result["n"] == 50
    # Under the demo provider the five cross-source cases fail; how that failure
    # is booked is the subject of step A2b, not of this test.
    assert app_db.list_datasources(WS, include_global=False) == []


def test_sql_eval_full_runs_offline_and_leaves_no_fixtures(tmp_db, monkeypatch, tmp_path):
    golden = tmp_path / "golden_v1.jsonl"
    golden.write_text(json.dumps({
        "id": "t1", "category": "cross_source", "question": "покажи всё",
        "reference_sql": "SELECT region, amount FROM {{sales}}",
        "expected_tables": ["sales"], "check": "result",
        "prepare": [{"name": "sales", "csv": "region,amount\nRU,10\n"}],
    }) + "\n", encoding="utf-8")

    class _PlanFromCatalog(FakeProvider):
        """The fixture table name is random: plan against the one in the prompt."""

        async def complete(self, system: str, messages: list, lang: str = "ru") -> str:
            self.calls += 1
            table = re.search(r"## (src_\w+)", system).group(1)
            return json.dumps({"sql": f"SELECT region, amount FROM {table}", "chart_type": None,
                               "wants_excel": False, "tables_used": [table], "logic": "test"})

    monkeypatch.setattr(eval_sql_full, "get_provider",
                        lambda model_id: _PlanFromCatalog(provider="openai"))
    result = asyncio.run(eval_sql_full.main_async(argparse.Namespace(
        model="openai:gpt-4o-mini",  # not "zai:": no model-version probe over the network
        golden=str(golden), limit=None, only=None,
    )))
    assert result["summary"]["n"] == 1
    assert result["details"][0]["executed"] is True
    assert result["details"][0]["result_match"] is True
    assert app_db.list_datasources(WS, include_global=False) == []
    assert not ds._uploaded_db_path(WS).exists()


def test_eval_fixtures_never_touch_default_workspace(tmp_db):
    asyncio.run(evaluate.eval_sql_suite("mock", None))
    default_csv = [s for s in app_db.list_datasources(DEFAULT_WORKSPACE_ID, include_global=False)
                   if s["kind"] == "csv"]
    assert default_csv == []


def test_latency_benchmark_runs_offline(tmp_db):
    row = asyncio.run(latency_benchmark.bench_model(
        "mock", latency_benchmark.DEFAULT_QUESTION, latency_benchmark.load_reference(), runs=1))
    assert row["model"] == "mock"
    assert row["runs"] == 1
