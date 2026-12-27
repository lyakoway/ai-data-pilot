"""Atlas must run in the CALLER's workspace through both chat routes.

Regression for a P0.2 hardening gap: `_run_agent` did not forward
`workspace_id` to `run_atlas_streaming`, so every tenant except the default one
had Atlas resolve sources — and `all_uploads` — in `ws_default`: a pinned own
CSV answered 500, and "all uploads" returned another tenant's rows.
"""
from __future__ import annotations

import json
import re

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from app.agents import atlas as atlas_module
from app.db import app_db
from app.db import datasources as ds
from app.tenancy import DEFAULT_WORKSPACE_ID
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


def _plan(sql: str, tables: list[str]) -> str:
    return json.dumps({"sql": sql, "chart_type": None, "wants_excel": False,
                       "tables_used": tables, "logic": "test"})


class _CatalogProvider(FakeProvider):
    """Plans a query against the FIRST table of the catalog it is shown."""

    def __init__(self) -> None:
        super().__init__(responses=[], provider="openai")
        self.system_prompts: list[str] = []

    async def complete(self, system: str, messages: list, lang: str = "ru") -> str:
        self.system_prompts.append(system)
        self.calls += 1
        tables = re.findall(r"## (src_\w+)", system)
        if self.calls == 1:
            sql = f'SELECT * FROM "{tables[0]}"' if tables else "SELECT 1"
            return _plan(sql, tables[:1])
        return "Ответ."


def _sse_done(text: str) -> dict:
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if line == "event: done":
            return json.loads(lines[i + 1][len("data: "):])
    raise AssertionError(f"no done event in SSE stream:\n{text[:600]}")


def _both_workspaces_have_uploads() -> tuple[dict, dict]:
    """The default tenant and B each hold a value the other must never see."""
    m_default = ds.ingest_csv("default_sales.csv", "default_secret\nDEFAULT_TENANT_VALUE\n",
                              workspace_id=DEFAULT_WORKSPACE_ID)
    m_b = ds.ingest_csv("beta.csv", "beta_col\nBETA_TENANT_VALUE\n", workspace_id=WS_B)
    return m_default, m_b


def test_chat_pinned_csv_runs_in_caller_workspace(two_ws, client, monkeypatch):
    meta = ds.ingest_csv("beta.csv", "beta_col\nBETA_TENANT_VALUE\n", workspace_id=WS_B)
    fake = FakeProvider(
        responses=[_plan(f'SELECT beta_col FROM "{meta["table_name"]}"', [meta["table_name"]]), "Ответ."],
        provider="openai",
    )
    monkeypatch.setattr(atlas_module, "get_provider", lambda model_id: fake)
    r = client.post("/api/chat", json={"message": "покажи всё", "agent": "atlas", "model": MODEL,
                                       "datasource_id": meta["id"]}, headers=HDR_B)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "ok", body
    assert body["rows"] == [["BETA_TENANT_VALUE"]]
    assert fake.calls == 2  # plan + answer, no repair round


def test_chat_all_uploads_reads_only_caller_uploads(two_ws, client, monkeypatch):
    m_default, m_b = _both_workspaces_have_uploads()
    fake = _CatalogProvider()
    monkeypatch.setattr(atlas_module, "get_provider", lambda model_id: fake)
    r = client.post("/api/chat", json={"message": "покажи всё", "agent": "atlas", "model": MODEL,
                                       "datasource_id": "all_uploads"}, headers=HDR_B)
    assert r.status_code == 200, r.text
    shown = set(re.findall(r"## (src_\w+)", fake.system_prompts[0]))
    assert m_b["table_name"] in shown             # own uploads are the agent's catalog
    assert m_default["table_name"] not in shown   # the default tenant's are not
    assert r.json()["rows"] == [["BETA_TENANT_VALUE"]]
    assert "DEFAULT_TENANT_VALUE" not in r.text


def test_chat_stream_all_uploads_reads_only_caller_uploads(two_ws, client, monkeypatch):
    m_default, m_b = _both_workspaces_have_uploads()
    fake = _CatalogProvider()
    monkeypatch.setattr(atlas_module, "get_provider", lambda model_id: fake)
    r = client.post("/api/chat/stream", json={"message": "покажи всё", "agent": "atlas", "model": MODEL,
                                              "datasource_id": "all_uploads"}, headers=HDR_B)
    assert r.status_code == 200, r.text
    shown = set(re.findall(r"## (src_\w+)", fake.system_prompts[0]))
    assert m_b["table_name"] in shown
    assert m_default["table_name"] not in shown
    assert _sse_done(r.text)["rows"] == [["BETA_TENANT_VALUE"]]
    assert "DEFAULT_TENANT_VALUE" not in r.text


def test_chat_foreign_datasource_still_refused(two_ws, client, monkeypatch):
    # Green before the fix as well: it guards that the fix widened nothing.
    meta_a = ds.ingest_csv("alpha.csv", "alpha_secret\nALPHA_TENANT_VALUE\n", workspace_id=WS_A)
    fake = _CatalogProvider()
    monkeypatch.setattr(atlas_module, "get_provider", lambda model_id: fake)
    r = client.post("/api/chat", json={"message": "покажи всё", "agent": "atlas", "model": MODEL,
                                       "datasource_id": meta_a["id"]}, headers=HDR_B)
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "error"
    assert "ALPHA_TENANT_VALUE" not in r.text
    assert fake.calls == 0  # refused before any model call
