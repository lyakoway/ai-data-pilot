"""P1.4: append-only audit log (ADR-010).

Covers the gap reproduced before the fix — a datasource could be deleted
without a single persistent trace (no audit table existed; the only logging
was ephemeral stderr) — and the properties the log has to keep:

- append-only at the SCHEMA level: UPDATE, DELETE, INSERT OR REPLACE/IGNORE
  and upserts all abort, from any connection;
- tenant-scoped, fail-closed (no tenant-less events, no cross-tenant listing);
- no secrets and no content: redaction, sealed blobs, over-long strings;
- fail-open writes (an audit outage never breaks the request);
- a write point on every user and operator action found by the audit.
"""
from __future__ import annotations

import io
import json
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from app import audit
from app.core.crypto import MissingKekError, seal_password
from app.db import app_db
from app.db import datasources as ds
from app.tenancy import TenantContextError
from tests.test_credentials_crypto import (  # test doubles shared with P1.3
    TEST_KEK2,
    _fake_ch,
    _fake_pg,
    _put_source,
    kek,  # noqa: F401 — pytest fixture: importing registers it for the signatures below
)

WS_A = "ws_alpha"
WS_B = "ws_beta"
HDR_A = {"X-Workspace-Id": WS_A}
HDR_B = {"X-Workspace-Id": WS_B}


@pytest.fixture()
def two_ws(tmp_db):
    with app_db.get_app_engine().begin() as conn:
        for ws, name in ((WS_A, "Alpha"), (WS_B, "Beta")):
            conn.execute(
                text("INSERT OR IGNORE INTO workspaces (id, name, created_at) VALUES (:i, :n, '2026')"),
                {"i": ws, "n": name},
            )
    yield


def _db_file(tmp_db) -> Path:
    return tmp_db.parent / "test_app.db"


def _events(ws: str, action: str | None = None) -> list[dict]:
    return audit.list_events(ws, action=action)


def _client(*, raise_server_exceptions: bool = True) -> TestClient:
    from app.main import create_app

    return TestClient(create_app(), raise_server_exceptions=raise_server_exceptions)


# --------------------------------------------------------------------------- #
# Schema-level invariant: the log cannot be rewritten through SQL
# --------------------------------------------------------------------------- #

def test_record_inserts_row_with_valid_json_metadata(two_ws, tmp_db):
    rid = audit.record(
        "datasource.created", workspace_id=WS_A, target_type="datasource",
        target_id="csv_1", kind="csv", nested={"a": 1, "flags": [True, None]},
    )
    assert isinstance(rid, int) and rid >= 1
    ev = _events(WS_A)
    assert len(ev) == 1
    assert ev[0]["action"] == "datasource.created" and ev[0]["target_id"] == "csv_1"
    assert ev[0]["workspace_id"] == WS_A and ev[0]["user_id"] is None  # dev: no authn yet
    assert ev[0]["status"] == "ok"
    assert ev[0]["metadata"] == {"kind": "csv", "nested": {"a": 1, "flags": [True, None]}}
    con = sqlite3.connect(str(_db_file(tmp_db)))
    try:
        raw = con.execute("SELECT metadata, status FROM audit_log").fetchall()
    finally:
        con.close()
    assert json.loads(raw[0][0]) == ev[0]["metadata"]  # the column is real JSON
    assert raw[0][1] == "ok"


def test_append_only_update_and_delete_abort(two_ws, tmp_db):
    audit.record("x.y", workspace_id=WS_A, note="original")
    con = sqlite3.connect(str(_db_file(tmp_db)))
    try:
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            con.execute("UPDATE audit_log SET metadata = '{}'")
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            con.execute("UPDATE audit_log SET action = 'forged' WHERE id = 1")
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            con.execute("DELETE FROM audit_log")
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            con.execute("DELETE FROM audit_log WHERE id = 1")
        assert con.execute("SELECT action, metadata FROM audit_log").fetchall() == [
            ("x.y", '{"note": "original"}')
        ]
    finally:
        con.close()


def test_replace_ignore_and_upsert_cannot_rewrite_a_row(two_ws, tmp_db):
    """INSERT OR REPLACE deletes the conflicting row without firing DELETE
    triggers (unless recursive_triggers is on) — the replacement is refused
    by the BEFORE INSERT trigger instead."""
    first = audit.record("a.b", workspace_id=WS_A, note="first")
    forged = (first, "2026-01-01T00:00:00+00:00", WS_A, "forged", "{}")
    insert = "INTO audit_log (id, ts, workspace_id, action, metadata) VALUES (?, ?, ?, ?, ?)"
    attempts = [
        "INSERT OR REPLACE " + insert,
        "INSERT OR IGNORE " + insert,
        "INSERT " + insert,
        "INSERT " + insert + " ON CONFLICT(id) DO UPDATE SET action = 'forged', metadata = '{}'",
    ]
    con = sqlite3.connect(str(_db_file(tmp_db)))
    try:
        for stmt in attempts:
            with pytest.raises(sqlite3.IntegrityError, match="append-only"):
                con.execute(stmt, forged)
        for stmt in ("UPDATE OR REPLACE audit_log SET action = 'forged'",
                     "UPDATE OR IGNORE audit_log SET action = 'forged'"):
            with pytest.raises(sqlite3.IntegrityError, match="append-only"):
                con.execute(stmt)
        assert con.execute("SELECT action, metadata FROM audit_log WHERE id = ?", (first,)).fetchone() == (
            "a.b", '{"note": "first"}'
        )
        assert con.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0] == 1
    finally:
        con.close()
    # an ordinary append still works after the refused attempts
    assert audit.record("a.c", workspace_id=WS_A) > first


def test_triggers_present_after_init(two_ws, tmp_db):
    con = sqlite3.connect(str(_db_file(tmp_db)))
    try:
        names = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'trigger'")}
    finally:
        con.close()
    assert set(audit.TRIGGER_NAMES) <= names


# --------------------------------------------------------------------------- #
# No secrets, no content
# --------------------------------------------------------------------------- #

def test_secret_keys_and_sealed_blobs_redacted(two_ws, tmp_db):
    blob = seal_password(WS_A, "SEALED_PW_7XQ")
    audit.record(
        "credentials.rotated", workspace_id=WS_A,
        password="PLAIN_PW_7XQ", apikey="API_7XQ", Authorization="Bearer bearer_7XQ",
        nested={"client_secret": "CS_7XQ", "keep": "kept"},
        items=[{"refresh_token": "RT_7XQ"}, "plain-item"],
        blob=blob,
    )
    raw = _db_file(tmp_db).read_bytes()
    for planted in (b"PLAIN_PW_7XQ", b"SEALED_PW_7XQ", b"API_7XQ", b"bearer_7XQ", b"CS_7XQ", b"RT_7XQ", blob.encode()):
        assert planted not in raw, planted
    meta = _events(WS_A)[0]["metadata"]
    assert meta["password"] == audit.REDACTED and meta["apikey"] == audit.REDACTED
    assert meta["Authorization"] == audit.REDACTED and meta["blob"] == audit.REDACTED
    assert meta["nested"] == {"client_secret": audit.REDACTED, "keep": "kept"}
    assert meta["items"] == [{"refresh_token": audit.REDACTED}, "plain-item"]


def test_long_strings_are_dropped_not_truncated(two_ws, tmp_db):
    """A prompt, an answer or a document body handed to record() by mistake
    leaves nothing behind — not even a prefix."""
    long_text = "A" * 5000
    audit.record("chat.completed", workspace_id=WS_A, target_type="agent", target_id="atlas",
                 answer=long_text, prompt=["B" * 400])
    assert b"A" * 100 not in _db_file(tmp_db).read_bytes()
    assert b"B" * 100 not in _db_file(tmp_db).read_bytes()
    meta = _events(WS_A)[0]["metadata"]
    assert meta["answer"] == "[omitted: 5000 chars]" and meta["prompt"] == ["[omitted: 400 chars]"]


# --------------------------------------------------------------------------- #
# Tenancy (fail-closed) and availability (fail-open)
# --------------------------------------------------------------------------- #

def test_missing_workspace_or_bad_status_is_a_caller_bug(two_ws):
    with pytest.raises(TenantContextError):
        audit.record("x.y", workspace_id=None)
    with pytest.raises(TenantContextError):
        audit.record("x.y", workspace_id="")
    with pytest.raises(TenantContextError):
        audit.list_events(None)
    with pytest.raises(ValueError, match="unknown audit status"):
        audit.record("x.y", workspace_id=WS_A, status="maybe")
    assert _events(WS_A) == []


def test_record_survives_db_failure(two_ws, monkeypatch):
    """Fail-open: an audit outage is logged, never surfaced to the user."""
    def _boom():
        raise RuntimeError("disk full")

    monkeypatch.setattr(app_db, "get_app_engine", _boom)
    assert audit.record("x.y", workspace_id=WS_A) is None  # no exception


def test_listing_is_tenant_scoped_newest_first(two_ws):
    for i in range(3):
        audit.record("datasource.created", workspace_id=WS_A, target_type="datasource", target_id=f"a{i}")
    audit.record("datasource.created", workspace_id=WS_B, target_type="datasource", target_id="b0")
    audit.record("document.uploaded", workspace_id=WS_A, target_type="document", target_id="d0")
    assert [e["target_id"] for e in _events(WS_A, action="datasource.created")] == ["a2", "a1", "a0"]
    assert [e["target_id"] for e in _events(WS_B)] == ["b0"]
    assert [e["target_id"] for e in audit.list_events(WS_A, limit=1)] == ["d0"]
    # guessing another tenant's target id returns nothing — the filter is by workspace first
    assert [e["target_id"] for e in _events(WS_B, action="datasource.created")] == ["b0"]
    assert audit.list_events(WS_A, target_id="b0") == []


# --------------------------------------------------------------------------- #
# Write points — the gap itself: a deletion now leaves a trace
# --------------------------------------------------------------------------- #

def test_g4_regression_datasource_delete_leaves_trace(two_ws):
    """PERMANENT regression. Before P1.4 this exact flow left ZERO persistent
    rows: no audit table existed. A foreign tenant's attempt is a trace too —
    and changes nothing."""
    client = _client()
    meta = ds.ingest_csv("secret.csv", "k\nALPHA_DATA\n", workspace_id=WS_A)
    assert client.delete(f"/api/datasources/{meta['id']}", headers=HDR_A).status_code == 200
    assert app_db.get_datasource(meta["id"], WS_A) is None

    ev = _events(WS_A, action="datasource.deleted")
    assert len(ev) == 1 and ev[0]["target_id"] == meta["id"] and ev[0]["status"] == "ok"

    other = ds.ingest_csv("secret2.csv", "k\n2\n", workspace_id=WS_A)
    assert client.delete(f"/api/datasources/{other['id']}", headers=HDR_B).status_code == 404
    assert app_db.get_datasource(other["id"], WS_A) is not None
    denied = _events(WS_B, action="datasource.deleted")
    assert len(denied) == 1 and denied[0]["status"] == "denied" and denied[0]["target_id"] == other["id"]
    assert len(_events(WS_A, action="datasource.deleted")) == 1  # A's trail is unaffected


def test_datasource_created_events_via_api(two_ws, tmp_db, monkeypatch):
    _fake_pg(monkeypatch)
    _fake_ch(monkeypatch)
    client = _client()

    r = client.post("/api/datasources/upload",
                    files={"file": ("sales.csv", b"region,amount\nRU,10\n", "text/csv")}, headers=HDR_A)
    assert r.status_code == 200 and r.json()["count"] == 1
    csv_id = r.json()["sources"][0]["id"]

    # .xlsx through this route used to pass no workspace → TenantContextError → 500
    from openpyxl import Workbook

    wb = Workbook()
    wb.active.append(["k", "v"])
    wb.active.append([1, 2])
    buf = io.BytesIO()
    wb.save(buf)
    r = client.post("/api/datasources/upload", files={"file": ("book.xlsx", buf.getvalue())}, headers=HDR_A)
    assert r.status_code == 200 and r.json()["count"] == 1
    xlsx_id = r.json()["sources"][0]["id"]

    r = client.post("/api/datasources/postgres",
                    json={"name": "pg", "host": "db.example", "port": 5432, "database": "shop",
                          "username": "u", "password": "PG_PW_517"}, headers=HDR_A)
    assert r.status_code == 200
    pg_id = r.json()["id"]
    r = client.post("/api/datasources/clickhouse",
                    json={"name": "ch", "host": "ch.example", "database": "analytics",
                          "username": "u", "password": "CH_PW_631", "secure": True}, headers=HDR_A)
    assert r.status_code == 200
    ch_id = r.json()["id"]

    # a request rejected before anything happens leaves no trace
    n = len(_events(WS_A))
    assert client.post("/api/datasources/upload", files={"file": ("x.txt", b"nope")}, headers=HDR_A).status_code == 400
    assert len(_events(WS_A)) == n

    created = _events(WS_A, action="datasource.created")
    assert [e["target_id"] for e in created] == [ch_id, pg_id, xlsx_id, csv_id]  # newest first
    assert [e["metadata"]["kind"] for e in created] == ["clickhouse", "postgres", "csv", "csv"]
    assert all(e["status"] == "ok" for e in created)
    # ids and kinds only — never the connection details or the passwords
    dumped = json.dumps(created)
    assert "db.example" not in dumped and "ch.example" not in dumped
    assert "PG_PW" not in dumped and "CH_PW" not in dumped


def test_register_pg_without_kek_is_503_and_audited(two_ws, tmp_db, monkeypatch):
    """Fail-closed with an honest answer: before, a missing KEK surfaced as an
    unhandled 500 on this route."""
    _fake_pg(monkeypatch)
    monkeypatch.delenv("APP_KEK_V1", raising=False)
    monkeypatch.delenv("APP_KEK_V2", raising=False)
    r = _client(raise_server_exceptions=False).post(
        "/api/datasources/postgres",
        json={"name": "pg", "host": "db.example", "port": 5432, "database": "shop",
              "username": "u", "password": "NO_KEK_PW_9182"}, headers=HDR_A,
    )
    assert r.status_code == 503 and "NO_KEK_PW_9182" not in r.text and "APP_KEK_V1" in r.text
    ev = _events(WS_A, action="datasource.created")
    assert len(ev) == 1 and ev[0]["status"] == "error" and ev[0]["metadata"]["reason"] == "kek_missing"
    assert "NO_KEK_PW_9182" not in json.dumps(ev)


def test_document_upload_and_delete_events_via_api(two_ws):
    client = _client()
    body_text = "# Doc\n\n" + "para " * 40
    r = client.post("/api/documents",
                    files={"file": ("quarterly notes.md", body_text.encode(), "text/markdown")}, headers=HDR_A)
    assert r.status_code == 200 and r.json()["status"] == "ready"
    doc = r.json()

    uploaded = _events(WS_A, action="document.uploaded")
    assert len(uploaded) == 1 and uploaded[0]["target_id"] == doc["id"] and uploaded[0]["status"] == "ok"
    m = uploaded[0]["metadata"]
    assert m["ext"] == ".md" and m["size_bytes"] == len(body_text.encode())
    assert m["chunk_count"] == doc["chunk_count"] and m["page_count"] == doc["page_count"]
    assert "filename" not in m and "notes" not in json.dumps(uploaded[0])  # names are not logged

    # a file that cannot be parsed is still an upload — recorded as an error
    r = client.post("/api/documents",
                    files={"file": ("broken.pdf", b"not a pdf at all", "application/pdf")}, headers=HDR_A)
    assert r.status_code == 200 and r.json()["status"] == "error"
    failed = _events(WS_A, action="document.uploaded")
    assert len(failed) == 2 and failed[0]["status"] == "error" and failed[0]["target_id"] == r.json()["id"]

    # a rejected request is not an upload
    assert client.post("/api/documents", files={"file": ("x.sh", b"echo")}, headers=HDR_A).status_code == 400
    assert len(_events(WS_A, action="document.uploaded")) == 2

    # deletion: a foreign tenant is refused (and traced), the owner succeeds
    assert client.delete(f"/api/documents/{doc['id']}", headers=HDR_B).status_code == 404
    assert client.delete(f"/api/documents/{doc['id']}", headers=HDR_A).status_code == 200
    assert [e["status"] for e in _events(WS_A, action="document.deleted")] == ["ok"]
    assert _events(WS_A, action="document.deleted")[0]["metadata"]["ext"] == ".md"
    denied = _events(WS_B, action="document.deleted")
    assert len(denied) == 1 and denied[0]["status"] == "denied" and denied[0]["target_id"] == doc["id"]
    assert app_db.get_document(doc["id"], WS_A) is None


def test_chat_event_has_no_prompt_or_answer(two_ws):
    client = _client()
    question = "QUESTION_MARKER_7731 сколько городов?"
    r = client.post("/api/chat", json={"message": question, "agent": "atlas", "model": "mock", "lang": "ru"},
                    headers=HDR_A)
    assert r.status_code == 200
    body = r.json()
    chat = [e for e in _events(WS_A) if e["action"].startswith("chat.")]
    assert len(chat) == 1 and chat[0]["action"] == "chat.completed" and chat[0]["status"] == "ok"
    assert chat[0]["target_type"] == "agent" and chat[0]["target_id"] == "atlas"
    meta = chat[0]["metadata"]
    assert meta["final_status"] == body["status"] and meta["stream"] is False
    assert meta["iterations"] == len(body["steps"]) and isinstance(meta["duration_ms"], int)
    assert meta["origin"] == "dev-header"
    dumped = json.dumps(chat[0])
    assert "QUESTION_MARKER_7731" not in dumped
    assert body["answer"] and body["answer"][:60] not in dumped
    assert not body.get("sql") or body["sql"][:40] not in dumped

    with client.stream("POST", "/api/chat/stream",
                       json={"message": question, "agent": "doc", "model": "mock", "lang": "ru"},
                       headers=HDR_A) as resp:
        assert resp.status_code == 200
        sse = "".join(resp.iter_lines())
    assert "event: done" in sse
    chat = [e for e in _events(WS_A) if e["action"].startswith("chat.")]
    assert len(chat) == 2 and chat[0]["metadata"]["stream"] is True and chat[0]["target_id"] == "doc"
    assert "QUESTION_MARKER_7731" not in json.dumps(chat)


def test_chat_exception_is_audited(two_ws, monkeypatch):
    import app.api.routes.chat as chat_route

    async def _boom(*a, **k):
        raise RuntimeError("agent exploded on QUESTION_SECRET_552")

    monkeypatch.setattr(chat_route, "_run_agent", _boom)
    r = _client(raise_server_exceptions=False).post(
        "/api/chat", json={"message": "QUESTION_SECRET_552?", "agent": "atlas", "model": "mock", "lang": "ru"},
        headers=HDR_A,
    )
    assert r.status_code == 500
    chat = [e for e in _events(WS_A) if e["action"].startswith("chat.")]
    assert len(chat) == 1 and chat[0]["action"] == "chat.error" and chat[0]["status"] == "error"
    assert chat[0]["metadata"]["final_status"] == "exception"
    assert chat[0]["metadata"]["error"] == "RuntimeError"  # the type, never the message
    assert "QUESTION_SECRET_552" not in json.dumps(chat)


# --------------------------------------------------------------------------- #
# Operator actions: workspace deletion and credential migration
# --------------------------------------------------------------------------- #

@pytest.fixture()
def dw_sandbox(monkeypatch, tmp_path):
    from scripts import delete_workspace as dw

    class _S:
        data_dir = tmp_path

    monkeypatch.setattr(dw, "get_settings", lambda: _S)


def _run_dw(argv: list[str]) -> None:
    from scripts import delete_workspace as dw
    import sys

    orig = sys.argv
    try:
        sys.argv = ["dw"] + argv
        dw.main()
    finally:
        sys.argv = orig


def test_delete_workspace_records_event_and_keeps_trail(two_ws, dw_sandbox):
    from app.core.export_xlsx import export_rows

    meta = ds.ingest_csv("gone.csv", "x\n1\n", workspace_id=WS_B)
    export_rows(["k"], [["V"]], name="gone", workspace_id=WS_B)
    audit.record("datasource.created", workspace_id=WS_B, target_type="datasource", target_id=meta["id"])

    _run_dw(["--ws", WS_B])  # dry run: nothing happens, nothing recorded
    assert _events(WS_B, action="workspace.deleted") == []
    assert app_db.workspace_exists(WS_B)

    _run_dw(["--ws", WS_B, "--apply"])
    ev = _events(WS_B, action="workspace.deleted")
    assert len(ev) == 1 and ev[0]["status"] == "ok" and ev[0]["target_type"] == "workspace"
    m = ev[0]["metadata"]
    assert m["via"] == "cli"
    assert m["datasources"] == 1 and m["workspaces"] == 1 and m["documents"] == 0
    # file counts are taken at planning time; the exports dir is shared with
    # other tests, so only the lower bound is asserted
    assert m["files"]["uploads"] == 0 and m["files"]["csv_db"] == 1 and m["files"]["exports"] >= 1
    # the trail of the deleted workspace OUTLIVES the deletion (append-only)
    assert [e["action"] for e in _events(WS_B)] == ["workspace.deleted", "datasource.created"]


def test_delete_workspace_failure_is_audited_as_error(two_ws, dw_sandbox, monkeypatch):
    from scripts import delete_workspace as dw

    ds.ingest_csv("stay.csv", "x\n1\n", workspace_id=WS_B)
    real_text = dw.text

    def boom_text(sql, *a, **k):
        if "DELETE FROM datasources" in str(sql):
            raise RuntimeError("simulated mid-transaction failure")
        return real_text(sql, *a, **k)

    monkeypatch.setattr(dw, "text", boom_text)
    with pytest.raises(RuntimeError):
        _run_dw(["--ws", WS_B, "--apply"])
    ev = _events(WS_B, action="workspace.deleted")
    assert len(ev) == 1 and ev[0]["status"] == "error" and ev[0]["metadata"]["error"] == "RuntimeError"
    assert app_db.workspace_exists(WS_B)  # metadata rolled back — the error event is honest


def _run_migrate(argv: list[str]) -> None:
    from scripts import encrypt_credentials as ec
    import sys

    orig = sys.argv
    try:
        sys.argv = ["ec"] + argv
        ec.main()
    finally:
        sys.argv = orig


def test_credentials_migration_is_audited(kek, tmp_db, monkeypatch):
    _put_source("pg_plain_a", WS_A, "PLAIN_A_882")
    _put_source("pg_plain_b", WS_B, "PLAIN_B_883")
    _put_source("pg_broken", WS_A, "enc:v1:AAAA")  # malformed

    _run_migrate([])  # dry run: changes nothing, records nothing
    assert _events(WS_A) == [] and _events(WS_B) == []

    _run_migrate(["--apply"])
    assert [(e["action"], e["target_id"], e["status"]) for e in _events(WS_A)] == [
        ("credentials.unseal_failed", "pg_broken", "error"),
        ("credentials.sealed", "pg_plain_a", "ok"),
    ]
    assert [(e["action"], e["target_id"], e["status"]) for e in _events(WS_B)] == [
        ("credentials.sealed", "pg_plain_b", "ok"),
    ]
    # idempotent re-run: nothing sealed again, only the still-broken row re-reports
    _run_migrate(["--apply"])
    assert len(_events(WS_A, action="credentials.sealed")) == 1
    assert len(_events(WS_A, action="credentials.unseal_failed")) == 2

    monkeypatch.setenv("APP_KEK_V2", TEST_KEK2)
    _run_migrate(["--apply", "--rotate"])
    rotated = _events(WS_A, action="credentials.rotated")
    assert [e["target_id"] for e in rotated] == ["pg_plain_a"]
    assert rotated[0]["metadata"]["from_version"] == 1
    assert rotated[0]["metadata"]["to_version"] == 2 and rotated[0]["metadata"]["via"] == "cli"

    trail = json.dumps(_events(WS_A) + _events(WS_B))
    assert "PLAIN_A_882" not in trail and "PLAIN_B_883" not in trail and "enc:v" not in trail


def test_unseal_failure_is_audited(tmp_db, monkeypatch):
    with app_db.get_app_engine().begin() as conn:
        conn.execute(text("INSERT OR IGNORE INTO workspaces (id, name, created_at) VALUES (:i, :n, '2026')"),
                     {"i": WS_A, "n": "A"})
    blob = seal_password(WS_A, "UNSEAL_PW_4471")
    _put_source("pg_unseal", WS_A, blob)
    monkeypatch.delenv("APP_KEK_V1", raising=False)
    monkeypatch.delenv("APP_KEK_V2", raising=False)
    loaded = app_db.get_datasource("pg_unseal", WS_A)
    with pytest.raises(MissingKekError):
        ds._postgres_engine(loaded)
    ev = _events(WS_A, action="credentials.unseal_failed")
    assert len(ev) == 1 and ev[0]["status"] == "error" and ev[0]["target_id"] == "pg_unseal"
    assert ev[0]["metadata"]["error"] == "MissingKekError"
    assert "UNSEAL_PW" not in json.dumps(ev) and blob not in json.dumps(ev)


def test_end_to_end_audit_rows_hold_no_secrets(two_ws, tmp_db, monkeypatch):
    """PERMANENT: a full flow with a real sealed credential — register, delete,
    chat — then every stored audit row is inspected raw."""
    _fake_pg(monkeypatch)
    _fake_ch(monkeypatch)
    client = _client()
    secret = "E2E_PG_SECRET_3141"
    r = client.post("/api/datasources/postgres",
                    json={"name": "pg", "host": "db.example", "port": 5432, "database": "shop",
                          "username": "u", "password": secret}, headers=HDR_A)
    assert r.status_code == 200
    pg_id = r.json()["id"]
    blob = app_db.get_datasource(pg_id, WS_A)["connection"]["password"]
    assert client.delete(f"/api/datasources/{pg_id}", headers=HDR_A).status_code == 200
    assert client.post("/api/chat", json={"message": "E2E_QUESTION_SECRET_5926", "agent": "atlas",
                                          "model": "mock", "lang": "ru"}, headers=HDR_A).status_code == 200

    con = sqlite3.connect(str(_db_file(tmp_db)))
    try:
        rows = ["|".join(str(c) for c in row) for row in con.execute("SELECT * FROM audit_log")]
    finally:
        con.close()
    assert len(rows) >= 3
    trail = "\n".join(rows)
    assert secret not in trail
    assert ":".join(blob.split(":", 3)[2:]) not in trail  # nonce+ciphertext of the sealed blob
    assert "E2E_QUESTION_SECRET_5926" not in trail
    assert secret.encode() not in _db_file(tmp_db).read_bytes()  # and nowhere else in app.db
