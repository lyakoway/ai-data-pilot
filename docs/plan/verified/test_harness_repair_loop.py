"""A runtime SQL error of the MODEL must reach the harness repair loop.

Before: `run_and_normalize` let the raw SQLAlchemy error escape, so the
`except SqlExecutionError` branches of both harnesses were dead code. No repair
round ever ran (435 recorded cases, none with a second attempt), and such a
failure was booked as a harness/infra error — outside the quality denominator.
"""
from __future__ import annotations

import argparse
import asyncio
import json

from app.db import datasources as ds
from scripts import eval_sql_full, evaluate
from tests.conftest import FakeProvider

GOOD = "SELECT COUNT(*) AS n FROM fact_rides"
BAD = "SELECT COUNT(*) AS n FROM fact_rides_x"
CASE = {"id": "t1", "category": "simple", "question": "сколько всего поездок в базе?",
        "reference_sql": GOOD, "expected_tables": ["fact_rides"], "check": "result"}


def _plan(sql: str) -> str:
    return json.dumps({"sql": sql, "chart_type": None, "wants_excel": False,
                       "tables_used": ["fact_rides"], "logic": "test"})


def _ridego():
    ws = evaluate.EVAL_WORKSPACE_ID
    return (evaluate.get_schema_catalog(ds.RIDEGO_SOURCE_ID, ws),
            evaluate.get_engine_for(ds.RIDEGO_SOURCE_ID, ws))


def test_runtime_sql_error_enters_repair_loop(tmp_db):
    schema, engine = _ridego()
    fake = FakeProvider(responses=[_plan(BAD), _plan(GOOD)], provider="openai")
    run = asyncio.run(eval_sql_full.run_case(fake, CASE["question"], schema, engine, ds.RIDEGO_SOURCE_ID))
    assert run["executed"] is True, run
    assert run["attempts"] == 2 and run["llm_calls"] == 2
    assert fake.calls == 2  # plan, then exactly one repair round


def test_unrepaired_sql_error_is_a_model_failure_not_harness(tmp_db, monkeypatch, tmp_path):
    golden = tmp_path / "golden.jsonl"
    golden.write_text(json.dumps(CASE) + "\n", encoding="utf-8")
    fake = FakeProvider(responses=[_plan(BAD)], provider="openai")  # the "repair" repeats the SQL
    monkeypatch.setattr(eval_sql_full, "get_provider", lambda model_id: fake)
    result = asyncio.run(eval_sql_full.main_async(argparse.Namespace(
        model="openai:gpt-4o-mini", golden=str(golden), limit=None, only=None)))
    row = result["details"][0]
    assert row["executed"] is False
    assert row["err_kind"] == "execution"
    assert not (row["error"] or "").startswith("harness")
    assert result["summary"]["n_infra_failures"] == 0
    assert result["summary"]["task_completion_rate"] == 0.0


def test_mock_cross_source_cases_are_not_harness_errors(tmp_db):
    # With the demo provider the cross-source cases run RideGo SQL on the
    # uploads engine: a plain execution failure, not a broken harness.
    result = asyncio.run(evaluate.eval_sql_suite("mock", None))
    harness = [d["id"] for d in result["details"] if "harness error" in (d.get("error") or "")]
    assert harness == [], harness
    assert result["n"] == 50


def test_broken_reference_sql_is_still_a_harness_error(tmp_db, monkeypatch):
    # Green before the fix as well: a failing GOLDEN query is a harness problem.
    broken = [{**CASE, "reference_sql": "SELECT nope FROM fact_rides_x"}]
    monkeypatch.setattr(evaluate, "load_jsonl", lambda path: broken)
    result = asyncio.run(evaluate.eval_sql_suite("mock", None))
    assert "harness error" in result["details"][0]["error"]
