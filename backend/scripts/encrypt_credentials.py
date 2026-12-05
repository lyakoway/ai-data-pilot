"""Encrypt/migrate datasource credentials to envelope format (P1.3, ADR-009).

Three cases per stored connection.password (g):
- plaintext        → sealed with the current KEK (requires APP_KEK_V1 or _V2)
- valid enc:vN:    → skip (idempotent); --rotate re-seals v1→V2 if APP_KEK_V2 set
- broken enc:*:    → REPORT, never touched (a wrong guess would lose the
                    password — operator must resolve with the right KEK)

"Broken" covers BOTH a well-formed blob that does not open AND a malformed
one (truncated, bad version marker): anything that starts with ``enc:`` is
never treated as a password. Sealing a damaged blob as if it were plaintext
would turn a visible breakage into a silently wrong credential.

``--apply`` leaves an audit event per changed row and per still-broken row
(P1.4, ADR-010); a dry run leaves none.

Usage (from backend/):
    python scripts/encrypt_credentials.py               # dry run
    python scripts/encrypt_credentials.py --apply
    python scripts/encrypt_credentials.py --apply --rotate   # v1 → v2
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import text  # noqa: E402

from app import audit  # noqa: E402
from app.core.crypto import open_password, seal_password  # noqa: E402
from app.db import app_db  # noqa: E402

_BROKEN_HINT = ("BROKEN (untouched — resolve with the right KEK; if this is really a "
                "plaintext password that happens to start with 'enc:', re-register "
                "the source instead)")


def _version_of(blob: str) -> int | None:
    parts = blob.split(":")
    if len(parts) == 4 and parts[0] == "enc" and parts[1].startswith("v"):
        try:
            return int(parts[1][1:])
        except ValueError:
            return None
    return None


def _valid(blob: str, ws: str) -> bool:
    try:
        open_password(ws, blob)
        return True
    except Exception:  # noqa: BLE001
        return False


def main() -> None:
    parser = argparse.ArgumentParser(description="Envelope-encrypt stored credentials")
    parser.add_argument("--apply", action="store_true", help="write changes (default: dry run)")
    parser.add_argument("--rotate", action="store_true",
                        help="re-seal v1 blobs under APP_KEK_V2 (requires both keys)")
    args = parser.parse_args()

    if not (os.environ.get("APP_KEK_V1") or os.environ.get("APP_KEK_V2")):
        raise SystemExit("No KEK in env (APP_KEK_V1/APP_KEK_V2) — generate one: "
                         "python -c \"from app.core.crypto import generate_kek as g; print(g())\"")
    if args.rotate and not os.environ.get("APP_KEK_V2"):
        raise SystemExit("--rotate requires APP_KEK_V2 in env (the new KEK generation)")

    eng = app_db.get_app_engine()
    with eng.connect() as conn:
        rows = conn.execute(
            text("SELECT id, workspace_id, connection FROM datasources WHERE connection IS NOT NULL")
        ).fetchall()

    sealed = skipped_valid = broken = rotated = 0
    broken_ids: list[str] = []

    def report_broken(rid: str, ws: str, blob: str, why: str) -> None:
        # Never print the value: a "broken" entry may be a real secret.
        print(f"{_BROKEN_HINT}: {rid} ws={ws} [{why}, {len(blob)} chars]")

    def audit_row(action: str, ws: str, rid: str, status: str, **meta: str | int) -> None:
        # Only what was DONE is recorded — a dry run is not an operator action
        # on the data. The audit module is fail-open and logs its own failures.
        if args.apply:
            audit.record(action, workspace_id=ws, target_type="datasource", target_id=rid,
                         status=status, via="cli", **meta)

    for rid, ws_raw, conn_json in rows:
        # NULL workspace cannot occur after app_db's backfill (every legacy row
        # is stamped ws_default at init) — the fallback restates that rule.
        ws = ws_raw or "ws_default"
        info = json.loads(conn_json)
        blob = info.get("password") or ""
        if not blob:
            continue
        ver = _version_of(blob)
        if ver is None:
            if blob.startswith("enc:"):
                report_broken(rid, ws, blob, "malformed enc: blob")
                broken += 1
                broken_ids.append(rid)
                audit_row("credentials.unseal_failed", ws, rid, "error", why="malformed")
                continue
            # plaintext → seal
            if args.apply:
                info["password"] = seal_password(ws, blob)
                _save(eng, rid, info)
                audit_row("credentials.sealed", ws, rid, "ok")
            print(f"{'SEALED' if args.apply else 'WOULD SEAL'}: {rid} (ws={ws})")
            sealed += 1
            continue
        if not _valid(blob, ws):
            report_broken(rid, ws, blob, f"v{ver} blob does not open with the current KEKs")
            broken += 1
            broken_ids.append(rid)
            audit_row("credentials.unseal_failed", ws, rid, "error", why="does_not_open")
            continue
        if args.rotate and ver == 1 and os.environ.get("APP_KEK_V2"):
            if args.apply:
                plain = open_password(ws, blob)  # v1 KEK
                info["password"] = seal_password(ws, plain)  # current (v2) KEK
                _save(eng, rid, info)
                audit_row("credentials.rotated", ws, rid, "ok", from_version=1, to_version=2)
            print(f"{'ROTATED' if args.apply else 'WOULD ROTATE'} v1→v2: {rid}")
            rotated += 1
            continue
        print(f"SKIP (already sealed v{ver}): {rid}")
        skipped_valid += 1

    print(f"\n{'Applied' if args.apply else 'Dry run'}: sealed={sealed}, rotated={rotated}, "
          f"valid-skipped={skipped_valid}, broken-untouched={broken}")
    if broken:
        print("\nBROKEN blobs need operator attention (wrong/lost KEK?) — NOT modified:")
        for b in broken_ids:
            print(f"  - {b}")


def _save(eng, rid: str, info: dict) -> None:
    with eng.begin() as conn:
        conn.execute(
            text("UPDATE datasources SET connection = :c WHERE id = :id"),
            {"c": json.dumps(info, ensure_ascii=False), "id": rid},
        )


if __name__ == "__main__":
    main()
