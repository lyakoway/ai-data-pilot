"""Per-workspace rate limiting on the LLM routes (C2, G6, ADR-012).

Token bucket per workspace, in memory, fail-open; 429 carries an honest
Retry-After and lands in the audit log as chat.rate_limited / denied.
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from app import audit, ratelimit
from app.db import app_db
from app.ratelimit import RateLimiter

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


class _FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def test_burst_then_refill_with_fake_clock():
    clock = _FakeClock()
    limiter = RateLimiter(60, 2, clock=clock)  # 1 token/s refill, burst 2
    assert limiter.allow("ws_x") == (True, 0.0)
    assert limiter.allow("ws_x") == (True, 0.0)
    allowed, retry_after = limiter.allow("ws_x")
    assert allowed is False and retry_after > 0
    clock.now += 1.0  # one second: one token refilled
    assert limiter.allow("ws_x") == (True, 0.0)


def test_zero_rate_disables():
    limiter = RateLimiter(0, 2)
    for _ in range(50):
        assert limiter.allow("ws_x") == (True, 0.0)


def test_keys_are_isolated():
    clock = _FakeClock()
    limiter = RateLimiter(60, 2, clock=clock)
    assert limiter.allow("ws_a") == (True, 0.0)
    assert limiter.allow("ws_a") == (True, 0.0)
    assert limiter.allow("ws_a")[0] is False
    assert limiter.allow("ws_b") == (True, 0.0)  # the neighbour's bucket is intact


def test_http_429_with_retry_after(two_ws, client, monkeypatch):
    # one shared instance: a lambda building a new limiter per call would
    # hand every request a fresh full bucket
    tiny = RateLimiter(0.001, 2)
    monkeypatch.setattr(ratelimit, "get_limiter", lambda: tiny)
    bodies = {"message": "сколько всего поездок в базе?", "agent": "atlas",
              "model": "mock", "datasource_id": "ridego"}
    codes = [client.post("/api/chat", json=bodies, headers=HDR_A).status_code for _ in range(3)]
    assert codes == [200, 200, 429]
    r = client.post("/api/chat", json=bodies, headers=HDR_A)
    assert int(r.headers["Retry-After"]) >= 1
    events = audit.list_events(WS_A, action="chat.rate_limited")
    assert events and events[0]["status"] == "denied"


def test_other_workspace_unaffected(two_ws, client, monkeypatch):
    tiny = RateLimiter(0.001, 2)
    monkeypatch.setattr(ratelimit, "get_limiter", lambda: tiny)
    bodies = {"message": "сколько всего поездок в базе?", "agent": "atlas",
              "model": "mock", "datasource_id": "ridego"}
    for _ in range(3):  # drain WS_A's bucket
        client.post("/api/chat", json=bodies, headers=HDR_A)
    assert client.post("/api/chat", json=bodies, headers=HDR_B).status_code == 200


def test_limiter_failure_is_fail_open(two_ws, client, monkeypatch):
    def _boom():
        raise RuntimeError("limiter storage down")

    monkeypatch.setattr(ratelimit, "get_limiter", _boom)
    r = client.post("/api/chat", json={"message": "сколько всего поездок в базе?",
                                       "agent": "atlas", "model": "mock",
                                       "datasource_id": "ridego"}, headers=HDR_A)
    assert r.status_code == 200  # admission control must never break a request
