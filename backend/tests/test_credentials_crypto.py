"""P1.3: envelope encryption of datasource credentials (ADR-009).

Covers the confirmed audit gap G3 (plaintext passwords readable from app.db
with no key — reproduced before the fix) and the review clarifications
(a)–(j): nonce freshness, cross-tenant AAD, fail-closed reads, migration
cases, rotation states, full-DB no-plaintext regression.

The pre-commit review of this very stage found three defects the first test
pass missed (it only ever used hand-built metas for ws_default). The tests
added for them are marked REVIEW and each one fails on its defect:
- register_clickhouse had no ``workspace_id`` parameter although its callers
  pass one → TypeError on app STARTUP (lifespan) and on the clickhouse route;
- unsealing defaulted every row to ws_default, so any other tenant and the
  global playground got DecryptionError on their own credential;
- register_env_postgres passed no workspace → TenantContextError at startup
  whenever POSTGRES_URL is set.
"""
from __future__ import annotations

import base64
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url

from app.core.crypto import (
    BLOB_PREFIX,
    DecryptionError,
    MissingKekError,
    is_sealed,
    open_password,
    seal_password,
)
from app.db import app_db
from app.db import datasources as ds
from app.tenancy import DEFAULT_WORKSPACE_ID, TenantContextError

WS_A = "ws_alpha"
WS_B = "ws_beta"
WS_GLOBAL = "global"
TEST_KEK = base64.b64encode(b"k" * 32).decode()
TEST_KEK2 = base64.b64encode(b"j" * 32).decode()


@pytest.fixture()
def kek(monkeypatch):
    monkeypatch.setenv("APP_KEK_V1", TEST_KEK)
    monkeypatch.delenv("APP_KEK_V2", raising=False)
    yield
    monkeypatch.delenv("APP_KEK_V2", raising=False)


@pytest.fixture(autouse=True)
def _clean_engine_caches():
    """The module-level engine caches are process-global: start every test
    with them empty so 'nothing was cached after a failure' stays meaningful."""
    ds._pg_engine_cache.clear()
    ds._ch_engine_cache.clear()
    yield
    ds._pg_engine_cache.clear()
    ds._ch_engine_cache.clear()


def _workspaces():
    with app_db.get_app_engine().begin() as c:
        for ws, n in ((WS_A, "A"), (WS_B, "B")):
            c.execute(
                text("INSERT OR IGNORE INTO workspaces (id, name, created_at) VALUES (:i, :n, '2026')"),
                {"i": ws, "n": n},
            )


def _app_db_path(tmp_db) -> Path:
    return tmp_db.parent / "test_app.db"


# --------------------------------------------------------------------------- #
# Fakes for the remote engines (no network in tests)
# --------------------------------------------------------------------------- #


class _FakePgConn:
    """Answers the two information_schema queries register_postgres makes."""

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return None

    def execute(self, sql, *a, **k):
        s = str(getattr(sql, "text", sql))
        if "information_schema.tables" in s:
            return SimpleNamespace(fetchall=lambda: [("public", 1)])
        if "information_schema.columns" in s:
            return SimpleNamespace(fetchall=lambda: [("id", "integer", "YES")])
        return SimpleNamespace(fetchall=lambda: [])


class _FakePgEngine:
    dialect = SimpleNamespace(name="postgresql")

    def connect(self):
        return _FakePgConn()


def _fake_pg(monkeypatch) -> list[str]:
    """Intercept ``create_engine`` in the datasources module for PostgreSQL
    DSNs ONLY — uploaded CSV/Excel tables still get their real SQLite engines
    through the same module-global function. Returns the list that collects
    every PostgreSQL DSN the module builds."""
    captured: list[str] = []
    real_create_engine = ds.create_engine

    def _create(url, **kw):
        if str(url).startswith("postgresql"):
            captured.append(str(url))
            return _FakePgEngine()
        return real_create_engine(url, **kw)

    monkeypatch.setattr(ds, "create_engine", _create)
    return captured


class _FakeChResult:
    def __init__(self, rows):
        self._rows = rows

    def fetchall(self):
        return self._rows


class _FakeChConn:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return None

    def execute(self, sql):
        if "system.columns" in str(getattr(sql, "text", sql)):
            return _FakeChResult([("trips", "id", "UInt64")])
        return _FakeChResult([])


class _FakeChEngine:
    """Stand-in for app.core.clickhouse_engine.ClickHouseEngine: records the
    keyword arguments (the decrypted password included) instead of connecting."""

    instances: list["_FakeChEngine"] = []

    def __init__(self, host, port, database, username, password, secure=True):
        self.kw = dict(host=host, port=port, database=database,
                       username=username, password=password, secure=secure)
        self.url = f"clickhouse://{username}@{host}:{port}/{database}"
        _FakeChEngine.instances.append(self)

    def connect(self):
        return _FakeChConn()

    def dispose(self): ...


def _fake_ch(monkeypatch) -> list[_FakeChEngine]:
    import app.core.clickhouse_engine as che

    _FakeChEngine.instances = []
    monkeypatch.setattr(che, "ClickHouseEngine", _FakeChEngine)
    return _FakeChEngine.instances


# --------------------------------------------------------------------------- #
# Core crypto semantics
# --------------------------------------------------------------------------- #

def test_seal_open_roundtrip(kek):
    blob = seal_password(WS_A, "s3cret")
    assert blob.startswith(BLOB_PREFIX) and is_sealed(blob)
    assert open_password(WS_A, blob) == "s3cret"


def test_fresh_nonce_every_seal(kek):  # (c)
    a = seal_password(WS_A, "same-password")
    b = seal_password(WS_A, "same-password")
    assert a != b
    assert open_password(WS_A, a) == open_password(WS_A, b) == "same-password"


def test_cross_workspace_blob_rejected(kek):  # (f)
    blob = seal_password(WS_A, "tenant-a-pw")
    with pytest.raises(DecryptionError):
        open_password(WS_B, blob)  # wrong ws → AAD mismatch, never plaintext


def test_field_aad_mismatch_rejected(kek):
    blob = seal_password(WS_A, "pw", field="connection.password")
    with pytest.raises(DecryptionError):
        open_password(WS_A, blob, field="other.field")


def test_no_kek_fail_closed_both_ways(tmp_db, monkeypatch):
    monkeypatch.delenv("APP_KEK_V1", raising=False)
    monkeypatch.delenv("APP_KEK_V2", raising=False)
    with pytest.raises(MissingKekError):
        seal_password(WS_A, "x")
    # opening a sealed-format blob without any KEK → MissingKekError
    fake_blob = "enc:v1:AAAA:BBBB"
    with pytest.raises(MissingKekError):
        open_password(WS_A, fake_blob)


def test_runtime_plaintext_read_refused(kek):  # legacy plaintext → error, not secret
    with pytest.raises(DecryptionError, match="not sealed"):
        open_password(WS_A, "RAW_PLAINTEXT_PASSWORD")


def test_malformed_blob_is_an_error_not_a_secret(kek):
    for bad in ("enc:v1:AAAA", "enc:v1:@@@@:$$$$", "enc:v9:AAAA:BBBB", "enc:v1:AAAA:BBBB:extra"):
        with pytest.raises((DecryptionError, MissingKekError)):
            open_password(WS_A, bad)


def test_bad_kek_rejected(tmp_db, monkeypatch):
    monkeypatch.setenv("APP_KEK_V1", base64.b64encode(b"short").decode())
    with pytest.raises(MissingKekError, match="32 bytes"):
        seal_password(WS_A, "x")
    monkeypatch.setenv("APP_KEK_V1", "not-base64!!")
    with pytest.raises(MissingKekError, match="base64"):
        seal_password(WS_A, "x")


# --------------------------------------------------------------------------- #
# Storage layer: nothing readable without the key (G3 regression)
# --------------------------------------------------------------------------- #

def _put_source(sid: str, ws: str, password_value: str) -> None:
    """Insert a datasource row with a raw connection JSON (bypassing the
    register path — exactly how a legacy/pre-P1.3 row looks)."""
    conn = {"host": "h", "port": 5432, "database": "d", "username": "u",
            "password": password_value}
    with app_db.get_app_engine().begin() as c:
        c.execute(
            text(
                "INSERT OR REPLACE INTO datasources (id, name, kind, description, table_name, columns, row_count, created_at, connection, workspace_id) "
                "VALUES (:id, :n, 'postgres', '', NULL, NULL, NULL, '2026', :c, :ws)"
            ),
            {"id": sid, "n": sid, "c": json.dumps(conn), "ws": ws},
        )


def _read_raw_passwords() -> dict[str, str]:
    out = {}
    with app_db.get_app_engine().connect() as c:
        for rid, conn_json in c.execute(
            text("SELECT id, connection FROM datasources WHERE connection IS NOT NULL")
        ).fetchall():
            out[rid] = (json.loads(conn_json).get("password") or "")
    return out


def test_g3_regression_no_plaintext_password_in_app_db(kek, tmp_db):
    """PERMANENT regression: models the PRE-FIX state honestly. Before P1.3,
    register_postgres stored the password as PLAINTEXT JSON — reproduced by
    inserting the raw connection dict manually (no seal helper). After the
    migration, NO plaintext may remain in any connection JSON."""
    _workspaces()
    secret = "MY_PLAINTEXT_DB_PASSWORD"
    # 1) legacy row: raw plaintext, exactly as pre-P1.3 stored it
    _put_source("pg_legacy", WS_A, secret)
    assert _read_raw_passwords()["pg_legacy"] == secret, "setup: row starts as plaintext"
    # 2) migration seals it
    _run_migrate(["--apply"])
    blob = _read_raw_passwords()["pg_legacy"]
    assert secret not in blob and is_sealed(blob)
    assert open_password(WS_A, blob) == secret


def test_g3_register_postgres_stores_sealed_and_engine_unseals(kek, tmp_db, monkeypatch):
    """REVIEW. The REAL register path, for a non-default workspace, read back
    with raw sqlite3 — the exact G3 reproduction (no key, no app code)."""
    _workspaces()
    captured = _fake_pg(monkeypatch)
    secret = "PG_REGISTER_SECRET"
    meta = ds.register_postgres(
        name="Alpha PG", host="db.example", port=5432, database="shop",
        username="analyst", password=secret, workspace_id=WS_A,
    )
    sid = meta["id"]
    # the API-returned metadata never carries the password
    assert meta["connection"]["password"] == "****"
    # raw sqlite3 read (what a leaked backup exposes): sealed, no plaintext
    con = sqlite3.connect(str(_app_db_path(tmp_db)))
    raw = con.execute("SELECT connection FROM datasources WHERE id=?", (sid,)).fetchone()[0]
    whole_file = Path(con.execute("PRAGMA database_list").fetchone()[2]).read_bytes()
    con.close()
    assert secret not in raw and is_sealed(json.loads(raw)["password"])
    assert secret.encode() not in whole_file, "plaintext password present in app.db bytes"
    # the app unseals it with the ROW's workspace when building the engine
    loaded = app_db.get_datasource(sid, WS_A)
    assert loaded["workspace_id"] == WS_A
    assert ds._open_conn_password(loaded) == secret
    captured.clear()
    ds._pg_engine_cache.clear()
    ds._postgres_engine(loaded)
    assert make_url(captured[-1]).password == secret


def test_g3_register_clickhouse_stores_sealed_and_engine_unseals(kek, tmp_db, monkeypatch):
    """REVIEW: register_clickhouse must accept workspace_id (its callers pass
    it) and seal like the postgres path."""
    _workspaces()
    instances = _fake_ch(monkeypatch)
    secret = "CH_REGISTER_SECRET"
    meta = ds.register_clickhouse(
        name="Beta CH", host="ch.example", port=8443, database="analytics",
        username="u", password=secret, secure=True, source_id="ch_beta", workspace_id=WS_B,
    )
    assert meta["connection"]["password"] == "****"
    rows = _read_raw_passwords()
    assert secret not in rows["ch_beta"] and is_sealed(rows["ch_beta"])
    loaded = app_db.get_datasource("ch_beta", WS_B)
    assert loaded["workspace_id"] == WS_B
    assert ds._open_conn_password(loaded) == secret
    # another tenant cannot even see the row
    assert app_db.get_datasource("ch_beta", WS_A) is None
    # engine construction receives the unsealed password (in memory only)
    ds._ch_engine_cache.clear()
    ds._clickhouse_engine(loaded)
    assert instances[-1].kw["password"] == secret


def test_clickhouse_playground_registers_sealed_in_global(kek, tmp_db, monkeypatch):
    """REVIEW: the startup demo registration (workspace 'global', empty
    password) — its sealed empty credential must open for any tenant."""
    _workspaces()
    _fake_ch(monkeypatch)
    meta = ds.register_clickhouse_playground()
    assert meta is not None and meta["id"] == "clickhouse-playground"
    loaded = app_db.get_datasource("clickhouse-playground", WS_A)
    assert loaded["workspace_id"] == WS_GLOBAL
    assert is_sealed(loaded["connection"]["password"])
    assert ds._open_conn_password(loaded) == ""


def test_env_postgres_registers_into_default_workspace(kek, tmp_db, monkeypatch):
    """REVIEW: POSTGRES_URL is a deployment-level source → default workspace
    (the P0.2 backfill rule). A percent-encoded URL password round-trips."""
    from app import config as config_module

    _fake_pg(monkeypatch)
    monkeypatch.setattr(
        config_module.Settings, "postgres_url",
        property(lambda self: "postgresql://demo:p%40ss%3Aw0rd@db.example:5433/shop"),
        raising=False,  # pydantic keeps fields out of the class namespace
    )
    meta = ds.register_env_postgres()
    assert meta is not None and meta["id"] == "postgres-env"
    loaded = app_db.get_datasource("postgres-env", DEFAULT_WORKSPACE_ID)
    assert loaded["workspace_id"] == DEFAULT_WORKSPACE_ID
    assert ds._open_conn_password(loaded) == "p@ss:w0rd"


def test_app_startup_lifespan_succeeds(kek, tmp_db, monkeypatch):
    """REVIEW — the test the suite was missing: START the app. Lifespan runs
    register_env_postgres() and register_clickhouse_playground() with no
    blanket except: any non-ValueError there aborts startup. Both remote
    engines are faked; POSTGRES_URL is set so both paths execute."""
    import app.core.clickhouse_engine as che
    import app.main as main_module
    from fastapi.testclient import TestClient

    from app import config as config_module

    _workspaces()
    captured = _fake_pg(monkeypatch)
    instances = _fake_ch(monkeypatch)
    monkeypatch.setattr(
        config_module.Settings, "postgres_url",
        property(lambda self: "postgresql://demo:envpass@db.example:5433/shop"),
        raising=False,  # pydantic keeps fields out of the class namespace
    )
    monkeypatch.setattr(main_module, "ensure_docs", lambda: None)  # no embedding model
    monkeypatch.setattr("app.observability.observability_shutdown", lambda: None)

    with TestClient(main_module.create_app()) as client:  # enters lifespan
        r = client.get("/api/datasources", headers={"X-Workspace-Id": WS_A})
        assert r.status_code == 200

    assert any(i.kw["host"] == "play.clickhouse.com" for i in instances)
    assert any(make_url(u).host == "db.example" for u in captured)
    env_src = app_db.get_datasource("postgres-env", DEFAULT_WORKSPACE_ID)
    assert env_src is not None and ds._open_conn_password(env_src) == "envpass"


def test_dsn_builder_percent_encodes_credentials():
    """REVIEW: the DSN used to be an f-string — a password with URL-special
    characters changed the host/port of the connection."""
    secret = "p@ss:w/rd#1?z"
    url = ds._build_postgres_url(
        {"host": "h", "port": 5433, "database": "d", "username": "u@x", "password": secret}
    )
    u = make_url(url)
    assert u.password == secret and u.username == "u@x"
    assert (u.host, u.port, u.database) == ("h", 5433, "d")
    assert url.endswith("@h:5433/d") and "p@ss" not in url


def test_credential_bound_to_row_workspace_not_default(kek, tmp_db):
    """REVIEW — PERMANENT. Unsealing once defaulted every row to ws_default,
    so a credential sealed for another tenant (or the global playground)
    could never be opened by its own owner."""
    _workspaces()
    for ws in (WS_A, WS_B, WS_GLOBAL):
        blob = seal_password(ws, f"PW:{ws}")
        _put_source(f"pg_{ws}", ws, blob)
        loaded = app_db.get_datasource(f"pg_{ws}", ws)
        assert loaded["workspace_id"] == ws
        assert ds._open_conn_password(loaded) == f"PW:{ws}"
        # loaded through another tenant's eyes the same row is invisible
        if ws != WS_GLOBAL:
            assert app_db.get_datasource(f"pg_{ws}", WS_B if ws == WS_A else WS_A) is None
    # a meta without a workspace is refused fail-closed — no default
    blob = seal_password(WS_A, "x")
    with pytest.raises(TenantContextError):
        ds._open_conn_password({"id": "x", "connection": {"password": blob}})


# --------------------------------------------------------------------------- #
# Migration: cases (g) + rotation three states (e)
# --------------------------------------------------------------------------- #

def _run_migrate(argv: list[str]):
    from scripts import encrypt_credentials as ec
    import sys as _sys

    orig = _sys.argv
    try:
        _sys.argv = ["ec"] + argv
        ec.main()
    finally:
        _sys.argv = orig


def test_migration_plaintext_sealed_and_idempotent(kek, tmp_db, capsys):
    _workspaces()
    _put_source("pg_plain", WS_A, "PLAIN_PW_1")           # case 1: plaintext
    _put_source("pg_done", WS_A, seal_password(WS_A, "X"))  # case 2: valid
    _put_source("pg_broken", WS_A, "enc:v1:AAAA:BBBB")     # case 3: does not open
    _run_migrate(["--apply"])
    out = capsys.readouterr().out
    assert "SEALED: pg_plain" in out
    assert "SKIP (already sealed v1): pg_done" in out
    assert "BROKEN (untouched" in out and "pg_broken" in out
    assert "enc:v1:AAAA:BBBB" not in out, "report must never echo a stored value"
    rows = _read_raw_passwords()
    assert is_sealed(rows["pg_plain"]) and open_password(WS_A, rows["pg_plain"]) == "PLAIN_PW_1"
    assert rows["pg_broken"] == "enc:v1:AAAA:BBBB"  # untouched
    # idempotent second run
    _run_migrate(["--apply"])
    out2 = capsys.readouterr().out
    assert "valid-skipped=2" in out2  # plain is now sealed; broken not counted valid
    assert _read_raw_passwords()["pg_plain"] == rows["pg_plain"]


def test_migration_malformed_enc_blob_reported_not_sealed(kek, tmp_db, capsys):
    """REVIEW: anything starting with ``enc:`` is never a password. A
    truncated/mis-versioned blob was sealed AS IF it were plaintext — hiding
    a recoverable breakage behind a credential that opens to garbage."""
    _workspaces()
    before = {"pg_trunc": "enc:v1:AAAA", "pg_badver": "enc:vX:AAAA:BBBB", "pg_marker": "enc:"}
    for sid, blob in before.items():
        _put_source(sid, WS_A, blob)
    _run_migrate(["--apply"])
    out = capsys.readouterr().out
    assert out.count("malformed enc: blob") == 3
    assert "broken-untouched=3" in out and "SEALED:" not in out
    rows = _read_raw_passwords()
    assert {sid: rows[sid] for sid in before} == before  # byte-for-byte untouched


def test_migration_dry_run_changes_nothing(kek, tmp_db, capsys):
    _workspaces()
    _put_source("pg_dry", WS_A, "STILL_PLAIN")
    _run_migrate([])  # no --apply
    assert _read_raw_passwords()["pg_dry"] == "STILL_PLAIN"
    assert "WOULD SEAL" in capsys.readouterr().out


def test_rotate_without_new_kek_refuses_and_changes_nothing(kek, tmp_db):
    _workspaces()
    blob = seal_password(WS_A, "ROT_PW")
    _put_source("pg_rot", WS_A, blob)
    with pytest.raises(SystemExit, match="APP_KEK_V2"):
        _run_migrate(["--apply", "--rotate"])
    assert _read_raw_passwords()["pg_rot"] == blob


def test_rotation_three_states(tmp_db, monkeypatch, capsys):
    """(e): before (v1 sealed) → during (V2 in env, --rotate) → after
    (V1 removed, v2 blob opens with V2 only)."""
    monkeypatch.setenv("APP_KEK_V1", TEST_KEK)
    _workspaces()
    v1_blob = seal_password(WS_A, "ROT_PW")  # sealed under V1
    _put_source("pg_rot", WS_A, v1_blob)

    # DURING: V2 present → rotate
    monkeypatch.setenv("APP_KEK_V2", TEST_KEK2)
    _run_migrate(["--apply", "--rotate"])
    assert "ROTATED v1→v2: pg_rot" in capsys.readouterr().out
    v2_blob = _read_raw_passwords()["pg_rot"]
    assert v2_blob.startswith("enc:v2:") and v2_blob != v1_blob  # re-sealed under V2

    # AFTER: V1 removed → v2 blob opens with V2
    monkeypatch.delenv("APP_KEK_V1")
    assert open_password(WS_A, v2_blob) == "ROT_PW"
    # and the OLD v1 blob without V1 → MissingKekError (not plaintext)
    with pytest.raises(MissingKekError):
        open_password(WS_A, v1_blob)


# --------------------------------------------------------------------------- #
# (h): engine / refresh without KEK → error, no engine created
# --------------------------------------------------------------------------- #

def test_engine_build_without_kek_raises_not_plaintext(tmp_db, monkeypatch):
    from app.db import datasources as dsm

    monkeypatch.delenv("APP_KEK_V1", raising=False)
    monkeypatch.delenv("APP_KEK_V2", raising=False)
    _put_source("pg_nokey", WS_A, "enc:v1:AAAA:BBBB")  # any blob
    meta = app_db.get_datasource("pg_nokey", WS_A)
    with pytest.raises((MissingKekError, DecryptionError)):
        dsm._postgres_engine(meta)


def test_refresh_without_kek_raises_and_no_engine(kek, tmp_db, monkeypatch):
    """(h) refresh (re-introspection re-saves the credential) without a KEK
    must raise MissingKekError and must NOT create an engine."""
    _workspaces()
    _put_source("pg_refresh", WS_A, seal_password(WS_A, "REFRESH_PW"))
    monkeypatch.delenv("APP_KEK_V1", raising=False)
    monkeypatch.delenv("APP_KEK_V2", raising=False)
    with pytest.raises(MissingKekError):
        ds.refresh_postgres_schema("pg_refresh", workspace_id=WS_A)
    assert len(ds._pg_engine_cache) == 0, "no engine may be cached after a failed decrypt"


# --------------------------------------------------------------------------- #
# (i): full-DB plaintext scan — EVERY table, EVERY column, raw file bytes
# --------------------------------------------------------------------------- #

_SECRET_KEY_MARKERS = ("password", "passwd", "pwd", "secret", "token",
                       "api_key", "apikey", "authorization")
_MASKS = ("****", "[REDACTED]")


def _scan_json(obj, path: str, findings: list[str]) -> None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            key = k.lower()
            if (isinstance(v, str) and v and not is_sealed(v) and v not in _MASKS
                    and any(m in key for m in _SECRET_KEY_MARKERS)):
                findings.append(f"{path}.{k} holds a non-sealed value")
            _scan_json(v, f"{path}.{k}", findings)
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            _scan_json(v, f"{path}[{i}]", findings)


def _scan_app_db(path: Path, needles: list[str]) -> list[str]:
    con = sqlite3.connect(str(path))
    try:
        tables = [r[0] for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
        findings: list[str] = []
        for t in tables:
            cols = [r[1] for r in con.execute(f'PRAGMA table_info("{t}")')]
            for row in con.execute(f'SELECT * FROM "{t}"'):
                for col, val in zip(cols, row):
                    if not isinstance(val, str):
                        continue
                    for n in needles:
                        if n in val:
                            findings.append(f"{t}.{col} contains a planted secret")
                    try:
                        parsed = json.loads(val)
                    except ValueError:
                        continue
                    _scan_json(parsed, f"{t}.{col}", findings)
    finally:
        con.close()
    raw = path.read_bytes()
    findings += [f"raw file bytes contain {n!r}" for n in needles if n.encode() in raw]
    return findings


def test_full_db_scan_no_plaintext_password_like_fields(kek, tmp_db, monkeypatch):
    """(i) PERMANENT: walk EVERY table and column of app.db — any
    password-like JSON key holding a value that is neither sealed nor a mask
    is a failure; plus a raw-bytes scan of the file for every planted secret.
    Register paths (postgres + clickhouse), a legacy plaintext row, the
    migration — and every table that will ever be added to app.db."""
    _workspaces()
    _fake_pg(monkeypatch)
    _fake_ch(monkeypatch)
    needles = ["SCAN_PG_SECRET", "SCAN_CH_SECRET", "SCAN_LEGACY_SECRET"]

    ds.register_postgres(name="scan pg", host="db.example", database="shop", username="u",
                         password=needles[0], source_id="pg_scan", workspace_id=WS_A)
    ds.register_clickhouse(name="scan ch", host="ch.example", database="analytics", username="u",
                           password=needles[1], source_id="ch_scan", workspace_id=WS_B)
    _put_source("pg_legacy", WS_A, needles[2])  # pre-P1.3 row
    _run_migrate(["--apply"])  # the state being verified: post-migration

    findings = _scan_app_db(_app_db_path(tmp_db), needles)
    assert findings == [], f"plaintext credentials found: {findings}"
