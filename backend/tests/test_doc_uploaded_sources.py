"""Citations of uploaded documents must carry their document metadata.

The frontend opens the document viewer from `document_id`/`filename`/`page`.
Since the P0.2 hardening those fields were always None: the lookup ran
without a workspace, failed closed and was swallowed.
"""
from __future__ import annotations

import asyncio
import json
import re

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from app.agents.doc import run_doc_streaming
from app.db import app_db

WS_A, WS_B = "ws_alpha", "ws_beta"
HDR_A = {"X-Workspace-Id": WS_A}
DOC_ID, FILENAME, MARKER = "abcdef0123dd", "quarterly notes.md", "DOCPAGE_MARKER_77"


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


def _make_uploaded_doc() -> None:
    chunk = f"Уникальный маркер {MARKER}: utilization хранится в fact_rides и считается на лету"
    app_db.save_document(
        {"id": DOC_ID, "filename": FILENAME, "content_type": "text/markdown",
         "size_bytes": len(chunk), "page_count": 3, "chunk_count": 1,
         "status": "ready", "error": None, "datasource_id": None,
         "created_at": "2026-12-06 00:00:00"},
        workspace_id=WS_A,
    )
    app_db.insert_chunks(DOC_ID, [{"label": DOC_ID, "page": 3, "index": 0, "text": chunk}])


def _run(workspace_id, question: str = MARKER) -> dict:
    return asyncio.run(run_doc_streaming(question, model_id="mock", workspace_id=workspace_id))


def test_uploaded_doc_source_carries_document_metadata(two_ws):
    _make_uploaded_doc()
    sources = _run(WS_A)["sources"]
    src = next((s for s in sources if s["id"] == f"{DOC_ID}#0"), None)
    assert src is not None, [s["id"] for s in sources]
    assert src["document_id"] == DOC_ID
    assert src["filename"] == FILENAME
    assert src["page"] == 3


def test_builtin_doc_sources_have_no_document_id(two_ws):
    sources = _run(WS_A, "Где хранится utilization?")["sources"]
    builtin = [s for s in sources if re.search(r"\.md#\d+$", s["id"])]
    assert builtin
    assert all(s["document_id"] is None for s in builtin)


def test_foreign_document_metadata_not_exposed(two_ws):
    _make_uploaded_doc()
    data = _run(WS_B)
    assert all(s["id"] != f"{DOC_ID}#0" for s in data["sources"])
    assert FILENAME not in json.dumps(data, ensure_ascii=False)


def test_http_response_carries_source_metadata(two_ws, client):
    _make_uploaded_doc()
    r = client.post("/api/chat", json={"message": MARKER, "agent": "doc", "model": "mock"}, headers=HDR_A)
    assert r.status_code == 200, r.text
    assert any(s.get("document_id") == DOC_ID for s in r.json()["sources"])
