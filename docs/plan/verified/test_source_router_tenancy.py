"""The source auto-router must choose among the CALLER's sources.

Since the P0.2 hardening the router listed the sources of `ws_default` for
every tenant: a tenant's own uploads were invisible to auto-routing, and other
tenants' source names and columns went into the routing prompt.
"""
from __future__ import annotations

import asyncio

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from app.agents import source_router
from app.db import app_db
from app.db import datasources as ds
from app.tenancy import DEFAULT_WORKSPACE_ID

WS_A, WS_B = "ws_alpha", "ws_beta"
HDR_B = {"X-Workspace-Id": WS_B}
QUESTION = "сколько beta_utilization?"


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


def _ids(workspace_id) -> set:
    return {o["id"] for o in source_router._source_options(workspace_id)}


def _auto_chat(client: TestClient) -> dict:
    r = client.post("/api/chat", json={"message": QUESTION, "agent": "atlas", "model": "mock",
                                       "datasource_id": "auto"}, headers=HDR_B)
    assert r.status_code == 200, r.text
    body = r.json()
    step = next(s for s in body["steps"] if s.get("tool") == "source_router")
    return step


def test_source_router_lists_only_caller_workspace_sources(two_ws):
    meta_a = ds.ingest_csv("alpha_sales.csv", "alpha_revenue\n1\n", workspace_id=WS_A)
    meta_b = ds.ingest_csv("beta_fleet.csv", "beta_utilization\n2\n", workspace_id=WS_B)
    assert meta_a["id"] in _ids(WS_A) and meta_b["id"] not in _ids(WS_A)
    assert meta_b["id"] in _ids(WS_B) and meta_a["id"] not in _ids(WS_B)
    assert asyncio.run(source_router.route_source(QUESTION, model_id="mock", workspace_id=WS_B)) == meta_b["id"]
    assert asyncio.run(source_router.route_source(QUESTION, model_id="mock", workspace_id=WS_A)) != meta_b["id"]


def test_source_router_default_workspace_unchanged(two_ws):
    # Parity with the eval scripts, which run in the dev workspace.
    meta_default = ds.ingest_csv("gamma.csv", "g\n1\n", workspace_id=DEFAULT_WORKSPACE_ID)
    meta_b = ds.ingest_csv("beta_fleet.csv", "beta_utilization\n2\n", workspace_id=WS_B)
    ids = _ids(None)
    assert ids == _ids(DEFAULT_WORKSPACE_ID)
    assert "ridego" in ids
    assert meta_default["id"] in ids and meta_b["id"] not in ids


def test_chat_auto_source_uses_caller_workspace(two_ws, client):
    ds.ingest_csv("alpha_sales.csv", "alpha_revenue\n1\n", workspace_id=WS_A)
    meta_b = ds.ingest_csv("beta_fleet.csv", "beta_utilization\n2\n", workspace_id=WS_B)
    step = _auto_chat(client)
    assert step["detail"]["decision"] == meta_b["id"]


def test_source_step_shows_source_name(two_ws, client):
    meta_b = ds.ingest_csv("beta_fleet.csv", "beta_utilization\n2\n", workspace_id=WS_B)
    step = _auto_chat(client)
    assert meta_b["name"] in step["summary"]
