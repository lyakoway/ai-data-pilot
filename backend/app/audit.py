"""Append-only audit log (P1.4, ADR-010).

WHO did WHAT, to which tenant's object, WHEN — persisted in app.db and not
rewritable through SQL.

- ``audit_log`` is INSERT-only. Two SQLite triggers abort UPDATE and DELETE;
  a third refuses an INSERT aimed at an existing id (the ``INSERT OR REPLACE``
  road). The invariant lives in the schema, so it binds every connection:
  the app's, a script's, an ad-hoc ``sqlite3`` shell.
- Tenant-scoped and fail-closed like the rest of the DB layer: ``record()``
  and ``list_events()`` refuse to run without a workspace.
- No secrets and no content, by construction: values under password/secret/
  token-like keys and sealed credential blobs become ``[REDACTED]`` (exact
  exception: the B1 usage counters — prompt_tokens and friends — are numeric
  and pass through); any
  string longer than MAX_VALUE_LEN is dropped, not truncated — a prompt, an
  answer or a document can never be parked in the log by accident.
- Fail-open for infrastructure, strict for callers: a failed INSERT is logged
  and swallowed (an audit problem must never break the user's request — the
  opposite trade-off from ADR-009, rationale in ADR-010); a call without a
  workspace or with an unknown status is a caller bug and raises.

Not covered, stated plainly: ``DROP TABLE``/``DROP TRIGGER`` by someone who
owns the DB file (SQLite has no roles) and aborted SSE streams.
"""
from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import text

from app.core.crypto import is_sealed
from app.tenancy import require_workspace

log = logging.getLogger("app.audit")

REDACTED = "[REDACTED]"
MAX_VALUE_LEN = 200
MAX_LIMIT = 1000
STATUSES = ("ok", "error", "denied")

# Executed by app_db._init_db(). Kept as a list of whole statements: trigger
# bodies contain ';' inside BEGIN…END, so a "split on ;" DDL string cannot
# carry them.
DDL_STATEMENTS = (
    """CREATE TABLE IF NOT EXISTS audit_log (
        id           INTEGER PRIMARY KEY AUTOINCREMENT,
        ts           TEXT NOT NULL,              -- UTC, microseconds
        workspace_id TEXT NOT NULL,
        user_id      TEXT,                       -- NULL until OIDC (ADR-006)
        action       TEXT NOT NULL,              -- e.g. 'datasource.deleted'
        target_type  TEXT,
        target_id    TEXT,
        status       TEXT NOT NULL DEFAULT 'ok'
                     CHECK (status IN ('ok', 'error', 'denied')),
        metadata     TEXT NOT NULL DEFAULT '{}'  -- JSON, redacted (see record())
    )""",
    "CREATE INDEX IF NOT EXISTS idx_audit_ws ON audit_log (workspace_id, id)",
    """CREATE TRIGGER IF NOT EXISTS audit_log_no_update BEFORE UPDATE ON audit_log
       BEGIN
           SELECT RAISE(ABORT, 'audit_log is append-only: UPDATE is forbidden');
       END""",
    """CREATE TRIGGER IF NOT EXISTS audit_log_no_delete BEFORE DELETE ON audit_log
       BEGIN
           SELECT RAISE(ABORT, 'audit_log is append-only: DELETE is forbidden');
       END""",
    # INSERT OR REPLACE deletes the conflicting row silently (DELETE triggers
    # do not fire for REPLACE unless recursive_triggers is on) — so the
    # replacement is stopped before it starts.
    """CREATE TRIGGER IF NOT EXISTS audit_log_no_replace BEFORE INSERT ON audit_log
       WHEN NEW.id IS NOT NULL
            AND EXISTS (SELECT 1 FROM audit_log WHERE id = NEW.id)
       BEGIN
           SELECT RAISE(ABORT, 'audit_log is append-only: overwriting an id is forbidden');
       END""",
)

TRIGGER_NAMES = ("audit_log_no_update", "audit_log_no_delete", "audit_log_no_replace")

_SECRET_KEY_RE = re.compile(
    r"password|passwd|pwd|secret|token|api_?key|authorization|cookie|credential"
    r"|private_?key|access_?key|refresh_?key",
    re.I,
)

# B1 token-accounting counters: numeric values whose names merely CONTAIN
# "token". Exact keys only — the substring rule stays authoritative for
# everything else (refresh_token, session_token, api_token, ...).
_USAGE_COUNTER_KEYS = {
    "prompt_tokens",
    "completion_tokens",
    "cached_prompt_tokens",
    "total_tokens",
    "llm_calls",
}


def _is_secret_key(key: Any) -> bool:
    k = str(key)
    if k in _USAGE_COUNTER_KEYS:
        return False
    return bool(_SECRET_KEY_RE.search(k))


def redact(value: Any) -> Any:
    """Return a copy of ``value`` that is safe to persist.

    Recursively: secret-like keys → ``[REDACTED]``; sealed credential blobs →
    ``[REDACTED]``; strings over MAX_VALUE_LEN → a length marker; anything
    that is not a JSON scalar/container → its str()."""
    if isinstance(value, dict):
        return {
            str(k): (REDACTED if _is_secret_key(k) else redact(v))
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple, set)):
        return [redact(v) for v in value]
    if isinstance(value, str):
        if is_sealed(value):
            return REDACTED
        if len(value) > MAX_VALUE_LEN:
            return f"[omitted: {len(value)} chars]"
        return value
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return redact(str(value))


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def record(
    action: str,
    *,
    workspace_id: str | None,
    target_type: str | None = None,
    target_id: str | None = None,
    status: str = "ok",
    user_id: str | None = None,
    **metadata: Any,
) -> int | None:
    """Append one event; returns the row id, or None when the write failed.

    Raises only for caller bugs (missing workspace, unknown status) — before
    anything touches the database. Every infrastructure failure is logged and
    swallowed: the caller's request must survive an audit outage.
    """
    require_workspace(workspace_id)  # fail-closed tenancy: no tenant-less events
    if status not in STATUSES:
        raise ValueError(f"unknown audit status {status!r}; expected one of {STATUSES}")
    row = {
        "ts": _utc_now(),
        "ws": workspace_id,
        "user": user_id,
        "action": str(action)[:120],
        "ttype": target_type,
        "tid": None if target_id is None else str(target_id)[:MAX_VALUE_LEN],
        "status": status,
        "meta": json.dumps(redact(metadata), ensure_ascii=False, default=str),
    }
    try:
        from app.db import app_db  # local import: app_db runs our DDL at init

        eng = app_db.get_app_engine()
        with eng.begin() as conn:
            res = conn.execute(
                text(
                    "INSERT INTO audit_log "
                    "(ts, workspace_id, user_id, action, target_type, target_id, status, metadata) "
                    "VALUES (:ts, :ws, :user, :action, :ttype, :tid, :status, :meta)"
                ),
                row,
            )
            row_id = res.lastrowid
        return row_id
    except Exception as e:  # noqa: BLE001 — audit must never break the caller
        log.warning(
            "audit record FAILED (action=%s workspace=%s): %s: %s",
            action, workspace_id, type(e).__name__, e,
        )
        return None


def list_events(
    workspace_id: str | None,
    *,
    limit: int = 100,
    action: str | None = None,
    target_id: str | None = None,
) -> list[dict[str, Any]]:
    """Newest-first events of ONE workspace (fail-closed). Reads raise —
    unlike record(), a failed read is the caller's problem to see."""
    require_workspace(workspace_id)
    query = (
        "SELECT id, ts, workspace_id, user_id, action, target_type, target_id, status, metadata "
        "FROM audit_log WHERE workspace_id = :ws"
    )
    params: dict[str, Any] = {"ws": workspace_id, "limit": max(1, min(int(limit), MAX_LIMIT))}
    if action:
        query += " AND action = :action"
        params["action"] = action
    if target_id:
        query += " AND target_id = :tid"
        params["tid"] = str(target_id)[:MAX_VALUE_LEN]
    query += " ORDER BY id DESC LIMIT :limit"

    from app.db import app_db

    with app_db.get_app_engine().connect() as conn:
        rows = conn.execute(text(query), params).fetchall()
    return [
        {
            "id": r[0], "ts": r[1], "workspace_id": r[2], "user_id": r[3],
            "action": r[4], "target_type": r[5], "target_id": r[6], "status": r[7],
            "metadata": json.loads(r[8]),
        }
        for r in rows
    ]
