"""GET /api/audit — tenant-scoped read API over the append-only log (C1).

The journal itself is written by audit.record (ADR-010); the read endpoint
serves exactly one workspace (fail-closed) and is NOT audited itself.
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from app import audit
from app.db import app_db

WS_A, WS_B = "ws_alpha", "ws_beta"
HDR_A, HDR_B = {"X-Workspace-Id": WS_A}, {"X-Workspace-Id": WS_B}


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


def _seed():
    audit.record("datasource.created", workspace_id=WS_A, target_type="datasource",
                 target_id="src_a1", status="ok", kind="csv")
    audit.record("chat.completed", workspace_id=WS_A, target_type="agent",
                 target_id="atlas", status="ok", final_status="ok")
    audit.record("datasource.created", workspace_id=WS_B, target_type="datasource",
                 target_id="src_b1", status="ok", kind="csv")


def test_audit_events_are_tenant_scoped(two_ws, client):
    _seed()
    r_a = client.get("/api/audit", headers=HDR_A)
    assert r_a.status_code == 200, r_a.text
    ev_a = r_a.json()["events"]
    assert {e["workspace_id"] for e in ev_a} == {WS_A}
    assert len(ev_a) == 2
    r_b = client.get("/api/audit", headers=HDR_B)
    ev_b = r_b.json()["events"]
    assert {e["workspace_id"] for e in ev_b} == {WS_B}
    assert len(ev_b) == 1


def test_unknown_workspace_403(two_ws, client):
    r = client.get("/api/audit", headers={"X-Workspace-Id": "ws_ghost"})
    assert r.status_code == 403


def test_filters_by_action_and_target(two_ws, client):
    _seed()
    r = client.get("/api/audit", params={"action": "datasource.created"}, headers=HDR_A)
    ev = r.json()["events"]
    assert len(ev) == 1 and ev[0]["action"] == "datasource.created"
    assert ev[0]["metadata"]["kind"] == "csv"
    # a foreign target id is indistinguishable from an unknown one
    r = client.get("/api/audit", params={"target_id": "src_b1"}, headers=HDR_A)
    assert r.json()["events"] == []
    r = client.get("/api/audit", params={"target_id": "src_a1"}, headers=HDR_A)
    assert len(r.json()["events"]) == 1


def test_limit_bounds_are_enforced(two_ws, client):
    for i in range(7):
        audit.record("chat.completed", workspace_id=WS_A, target_type="agent",
                     target_id=f"turn_{i}", status="ok")
    assert client.get("/api/audit", params={"limit": 0}, headers=HDR_A).status_code == 422
    assert client.get("/api/audit",
                      params={"limit": audit.MAX_LIMIT + 1}, headers=HDR_A).status_code == 422
    ev = client.get("/api/audit", params={"limit": 5}, headers=HDR_A).json()["events"]
    assert len(ev) == 5


def test_metadata_is_an_object(two_ws, client):
    _seed()
    ev = client.get("/api/audit", headers=HDR_A).json()["events"]
    assert ev
    assert all(isinstance(e["metadata"], dict) for e in ev)


def test_newest_first(two_ws, client):
    _seed()
    ids = [e["id"] for e in client.get("/api/audit", headers=HDR_A).json()["events"]]
    assert ids == sorted(ids, reverse=True)
