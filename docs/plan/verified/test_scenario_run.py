"""POST /api/scenarios/{id}/run must work, and work in the caller's workspace.

The route answered 500 to every call since the P0.2 hardening (it read a
`ctx` variable it never declared) while the suite stayed green: no test
touched it.
"""
from __future__ import annotations

import asyncio
import json

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from app import audit
from app import config as config_module
from app.agents import atlas as atlas_module
from app.agents.doc import run_doc
from app.db import app_db
from app.db import datasources as ds
from tests.conftest import FakeProvider

WS_A, WS_B = "ws_alpha", "ws_beta"
HDR_A, HDR_B = {"X-Workspace-Id": WS_A}, {"X-Workspace-Id": WS_B}
MODEL = "openai:gpt-4o-mini"  # never resolved for real: the provider is replaced below


@pytest.fixture()
def two_ws(tmp_db):
    with app_db.get_app_engine().begin() as conn:
        for ws, name in ((WS_A, "Alpha"), (WS_B, "Beta")):
            conn.execute(
                text("INSERT OR IGNORE INTO workspaces (id, name, created_at) VALUES (:i, :n, '2026')"),
                {"i": ws, "n": name},
            )
    yield


@pytest.fixture()
def client(tmp_db):
    from app.main import create_app
    return TestClient(create_app(), raise_server_exceptions=False)


@pytest.fixture(autouse=True)
def _isolated_exports(tmp_db, tmp_path, monkeypatch):
    # A scenario run always produces an Excel export: keep it out of the
    # developer's data directory.
    monkeypatch.setattr(config_module.Settings, "exports_dir",
                        property(lambda self: tmp_path / "exports"), raising=False)


def _create(client: TestClient, hdr: dict, **overrides) -> str:
    body = {"name": "s", "agent": "atlas", "prompt": "покажи всё", **overrides}
    r = client.post("/api/scenarios", json=body, headers=hdr)
    assert r.status_code == 200, r.text
    return r.json()["id"]


def _run(client: TestClient, hdr: dict, scenario_id: str, model: str = "mock"):
    return client.post(f"/api/scenarios/{scenario_id}/run?model={model}&lang=ru",
                       json={"values": {}}, headers=hdr)


def test_scenario_run_returns_200_in_caller_workspace(two_ws, client):
    scenario_id = _create(client, HDR_A)
    r = _run(client, HDR_A, scenario_id)
    assert r.status_code == 200, r.text
    assert r.json()["status"] in ("demo", "ok")


def test_scenario_run_doc_agent_returns_200(two_ws, client):
    scenario_id = _create(client, HDR_A, agent="doc", prompt="Где хранится utilization?")
    r = _run(client, HDR_A, scenario_id)
    assert r.status_code == 200, r.text
    assert r.json()["agent"] == "doc"


def test_scenario_run_foreign_scenario_404(two_ws, client):
    scenario_id = _create(client, HDR_A)
    assert _run(client, HDR_B, scenario_id).status_code == 404
    assert _run(client, HDR_A, scenario_id).status_code == 200


def test_scenario_run_uses_caller_workspace_datasource(two_ws, client, monkeypatch):
    meta = ds.ingest_csv("sales.csv", "region,amount\nRU,10\n", workspace_id=WS_A)
    plan = json.dumps({"sql": f'SELECT region, amount FROM "{meta["table_name"]}"', "chart_type": None,
                       "wants_excel": False, "tables_used": [meta["table_name"]], "logic": "test"})
    fake = FakeProvider(responses=[plan, "Ответ."], provider="openai")
    monkeypatch.setattr(atlas_module, "get_provider", lambda model_id: fake)
    scenario_id = _create(client, HDR_A, datasource_id=meta["id"])
    r = _run(client, HDR_A, scenario_id, model=MODEL)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "ok", body
    assert body["rows"] == [["RU", 10]]
    assert fake.calls == 2  # plan + answer, no repair round
    assert body["excel_url"]
    assert client.get(body["excel_url"], headers=HDR_A).status_code == 200
    assert client.get(body["excel_url"], headers=HDR_B).status_code == 404


def test_scenario_run_foreign_datasource_refused(two_ws, client, monkeypatch):
    meta = ds.ingest_csv("alpha.csv", "alpha_secret\nALPHA_SECRET_A1\n", workspace_id=WS_A)
    fake = FakeProvider(responses=[], provider="openai")
    monkeypatch.setattr(atlas_module, "get_provider", lambda model_id: fake)
    scenario_id = _create(client, HDR_B, datasource_id=meta["id"])
    r = _run(client, HDR_B, scenario_id, model=MODEL)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "error"
    assert "недоступен" in body["answer"]
    assert body["rows"] == []
    assert "ALPHA_SECRET_A1" not in r.text
    assert fake.calls == 0  # refused before any model call
    events = audit.list_events(WS_B, action="scenario.run")
    assert len(events) == 1 and events[0]["status"] == "denied"


def test_scenario_run_is_audited(two_ws, client):
    scenario_id = _create(client, HDR_A)
    assert _run(client, HDR_A, scenario_id).status_code == 200
    events = audit.list_events(WS_A, action="scenario.run")
    assert len(events) == 1
    assert events[0]["status"] == "ok"
    assert events[0]["target_id"] == scenario_id


def test_run_doc_library_accepts_workspace(two_ws):
    data = asyncio.run(run_doc("вопрос", model_id="mock", workspace_id=WS_A))
    assert data["agent"] == "doc"
