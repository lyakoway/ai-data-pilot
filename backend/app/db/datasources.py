"""Data sources registry — decouples Atlas from the hardcoded RideGo schema.

A *data source* bundles together everything Atlas needs to answer questions:
  - a human-readable name and description
  - a schema catalog (the text injected into the LLM prompt)
  - a SQLAlchemy engine pointing at the actual database

The built-in ``ridego`` source is always available and backed by the seeded demo
DB. User-uploaded files (CSV or Excel) are stored as tables in a separate SQLite
database (``data/csv_db/<workspace_id>.db``, per-tenant since P0.4) and registered
here so Atlas can query them
with the same machinery.

Excel specifics: each **sheet** of a ``.xlsx`` workbook becomes its own data
source (e.g. a workbook with sheets "Sales" and "Customers" yields two sources).
Excel-native types (int/float/datetime) are mapped directly to SQLite affinity
instead of being guessed from strings.

Persistence: source metadata lives in the app database (``app.db``) alongside
scenarios and feedback. The uploaded data itself lives ONLY in per-workspace
files (``data/csv_db/<ws>.db``) — this is the single supported layout since
P0.4; there is deliberately no shared uploaded-data database anymore (the
one-time migration tool in scripts/ is the only reader of any pre-P0.4 file).
"""
from __future__ import annotations

import csv
import io
import re
import uuid
from datetime import date, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine

from app.config import get_settings
from app.db import app_db
from app.db.schema_catalog import SCHEMA_CATALOG as RIDEGO_CATALOG
from app.db.seed import get_engine as get_ridego_engine

# The built-in source id. Always present; cannot be deleted.
RIDEGO_SOURCE_ID = "ridego"

# Virtual source id: all uploaded CSV/Excel tables in one schema (for JOINs).
ALL_UPLOADS_ID = "all_uploads"

# ClickHouse Playground (public, read-only, for demo).
CLICKHOUSE_PLAYGROUND = {
    "host": "play.clickhouse.com",
    "port": 443,
    "database": "default",
    "username": "explorer",
    "password": "",
    "secure": True,
}

# SQLite column type affinity chosen per detected column kind.
_SQLITE_TYPE = {
    "integer": "INTEGER",
    "real": "REAL",
    "text": "TEXT",
}

# Cap on uploaded file size and ingested rows per source.
_MAX_ROWS = 50_000


# --------------------------------------------------------------------------- #
# Public API — metadata is persisted in app.db (see app_db module)
# --------------------------------------------------------------------------- #


def list_sources(workspace_id: str | None = None) -> list[dict[str, Any]]:
    """Metadata for sources visible to ``workspace_id`` (built-ins + own)."""
    from app.tenancy import require_workspace

    require_workspace(workspace_id)
    out = []
    # Virtual "All uploads" source appears when THIS workspace has CSV tables.
    csv_sources = [s for s in app_db.list_datasources(workspace_id, include_global=False)
                   if s["kind"] == "csv"]
    if csv_sources:
        out.append({
            "id": ALL_UPLOADS_ID,
            "name": "Все загрузки",
            "kind": "virtual",
            "description": f"Все загруженные таблицы ({len(csv_sources)}) — JOIN между файлами",
            "row_count": sum(s.get("row_count") or 0 for s in csv_sources),
            "created_at": None,
        })
    for s in app_db.list_datasources(workspace_id):
        out.append(
            {
                "id": s["id"],
                "name": s["name"],
                "kind": s["kind"],
                "description": s.get("description", ""),
                "row_count": s.get("row_count"),
                "created_at": s.get("created_at"),
                "suggestions": suggest_questions(s),
            }
        )
    return out


def _row_workspace(source_id: str) -> str | None:
    """Stored workspace of a source row (for re-saves that must not move it)."""
    eng = app_db.get_app_engine()
    from sqlalchemy import text as _t
    with eng.connect() as conn:
        row = conn.execute(_t("SELECT workspace_id FROM datasources WHERE id = :id"), {"id": source_id}).fetchone()
    return row[0] if row else None


def get_source_meta(source_id: str, workspace_id: str | None = None) -> dict[str, Any] | None:
    """Ownership-aware metadata read (P0.2): user sources are visible only to
    their workspace; built-in demo sources (workspace 'global') to everyone.
    Fail-closed: user-kind sources REQUIRE a workspace."""
    from app.tenancy import require_workspace

    if workspace_id is None and source_id not in (RIDEGO_SOURCE_ID,):
        # internal callers that resolve built-ins only may omit the workspace
        meta = app_db.get_datasource(source_id, workspace_id=workspace_id)
        if meta is None:
            return None
        if meta.get("kind") in ("ridego", "clickhouse"):
            return meta
        require_workspace(workspace_id)  # user source without context → refuse
        return meta
    return app_db.get_datasource(source_id, workspace_id=workspace_id)


def get_engine_for(source_id: str, workspace_id: str | None = None) -> Any:
    """Return the engine backing ``source_id`` (ownership-checked: user
    sources require a matching workspace; built-ins are global)."""
    if source_id == ALL_UPLOADS_ID:
        from app.tenancy import require_workspace

        require_workspace(workspace_id)  # uploads are tenant data
        return _uploaded_engine(workspace_id)
    meta = get_source_meta(source_id, workspace_id)
    if meta is None:
        raise KeyError(f"Unknown data source: {source_id!r}")
    if meta["kind"] == "ridego":
        return get_ridego_engine()
    if meta["kind"] == "csv":
        return _uploaded_engine(workspace_id)
    if meta["kind"] == "postgres":
        return _postgres_engine(meta)
    if meta["kind"] == "clickhouse":
        return _clickhouse_engine(meta)
    raise ValueError(f"Unsupported source kind: {meta['kind']!r}")


def get_schema_catalog(source_id: str, workspace_id: str | None = None) -> str:
    """Schema text for Atlas's prompt (ownership-checked)."""
    if source_id == ALL_UPLOADS_ID:
        return _build_all_uploads_catalog(workspace_id)
    meta = get_source_meta(source_id, workspace_id)
    if meta is None:
        raise KeyError(f"Unknown data source: {source_id!r}")
    if meta["kind"] == "ridego":
        return RIDEGO_CATALOG
    if meta["kind"] == "csv":
        return _build_uploaded_catalog(meta)
    if meta["kind"] == "postgres":
        return _build_postgres_catalog(meta)
    if meta["kind"] == "clickhouse":
        return _build_clickhouse_catalog(meta)
    raise ValueError(f"Unsupported source kind: {meta['kind']!r}")


def get_dialect(source_id: str, workspace_id: str | None = None) -> str:
    """Dialect for prompts (ownership-checked)."""
    if source_id == ALL_UPLOADS_ID:
        return "sqlite"
    meta = get_source_meta(source_id, workspace_id)
    if meta is None:
        return "sqlite"
    if meta.get("kind") == "postgres":
        return "postgresql"
    if meta.get("kind") == "clickhouse":
        return "clickhouse"
    return "sqlite"


def delete_source(source_id: str, workspace_id: str | None = None) -> None:
    """Delete OWN user source only (ownership-checked; ridego undeletable)."""
    if source_id == RIDEGO_SOURCE_ID:
        raise ValueError("The built-in RideGo source cannot be deleted.")
    meta = get_source_meta(source_id, workspace_id)
    if meta is None:
        raise KeyError(f"Unknown data source: {source_id!r}")
    if meta.get("table_name") and meta.get("kind") == "csv":
        # Best-effort table drop; ignore failures (table may already be gone).
        try:
            eng = _uploaded_engine(workspace_id)
            with eng.begin() as conn:
                conn.execute(text(f'DROP TABLE IF EXISTS "{meta["table_name"]}"'))
        except Exception:  # noqa: BLE001
            pass
        _cleanup_empty_ws_db(workspace_id)
    app_db.delete_datasource_row(source_id, workspace_id)
    # Dispose any cached remote engine (postgres).
    eng = _pg_engine_cache.pop(source_id, None)
    if eng is not None:
        try:
            eng.dispose()
        except Exception:  # noqa: BLE001
            pass


# --------------------------------------------------------------------------- #
# Uploaded-data SQLite engine (shared by CSV and Excel sources)
# --------------------------------------------------------------------------- #


_WS_ID_RE = __import__("re").compile(r"^[A-Za-z0-9_-]+$")

_ws_engine_cache: dict[str, Engine] = {}
_ws_engine_lock = __import__("threading").Lock()


def _uploaded_db_path(workspace_id: str | None = None) -> Path:
    """Per-tenant sqlite file for uploaded CSV/Excel tables (P0.4):
    ``data/csv_db/<workspace_id>.db`` — physical isolation between workspaces.
    No zero-arg fallback: a missing workspace NEVER resolves to a shared file."""
    from app.tenancy import require_workspace

    require_workspace(workspace_id)
    if not _WS_ID_RE.match(workspace_id):
        raise ValueError(f"invalid workspace id: {workspace_id!r}")
    return get_settings().data_dir / "csv_db" / f"{workspace_id}.db"


def _uploaded_engine(workspace_id: str | None = None) -> Engine:
    """Thread-safe cached engine per workspace (SQLite pool)."""
    path = _uploaded_db_path(workspace_id)
    key = str(path)
    with _ws_engine_lock:
        eng = _ws_engine_cache.get(key)
        if eng is None:
            path.parent.mkdir(parents=True, exist_ok=True)
            eng = create_engine(f"sqlite:///{path}")
            _ws_engine_cache[key] = eng
        return eng


def reset_ws_engine_cache() -> None:
    """Test helper: drop cached per-workspace engines."""
    with _ws_engine_lock:
        _ws_engine_cache.clear()


def _cleanup_empty_ws_db(workspace_id: str | None) -> None:
    """P0.5: after dropping the last table, remove the empty per-ws sqlite
    file (a ~12KB stub otherwise accumulates per workspace). Closes the
    cached engine first; failures are best-effort (next ingest recreates)."""
    try:
        path = _uploaded_db_path(workspace_id)
        if not path.exists():
            return
        key = str(path)
        with _ws_engine_lock:
            eng = _ws_engine_cache.pop(key, None)
        if eng is not None:
            eng.dispose()
        import sqlite3 as _sq

        con = _sq.connect(path)
        try:
            n = con.execute(
                "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            ).fetchone()[0]
        finally:
            con.close()
        if n == 0:
            path.unlink()
    except Exception:  # noqa: BLE001 — cleanup must never break deletion
        pass


# --------------------------------------------------------------------------- #
# Ingestion core — format-agnostic
# --------------------------------------------------------------------------- #


def ingest_rows(
    display_name: str,
    header: list[str],
    rows: list[list[Any]],
    *,
    description: str | None = None,
    workspace_id: str | None = None,
) -> dict[str, Any]:
    """Create a SQLite table from already-parsed ``header`` and ``rows`` and
    register a data source. This is the shared core used by both CSV and Excel
    adapters. Returns the new source's metadata.

    ``rows`` may contain typed values (int/float/datetime/str from Excel) or
    strings (from CSV); :func:`_infer_col_kind` handles both.
    """
    if not display_name:
        raise ValueError("Display name is required.")
    header = [h.strip() for h in header]
    if not header:
        raise ValueError("Header is empty.")
    # Merged/blank header cells get synthetic names instead of failing the upload.
    header = [_sanitize_col(h, i) for i, h in enumerate(header)]
    # De-duplicate column names (real sheets repeat headers): to_8 → to_8_2.
    seen: dict[str, int] = {}
    for i, h in enumerate(header):
        if h in seen:
            seen[h] += 1
            header[i] = f"{h}_{seen[h]}"
        else:
            seen[h] = 1

    rows = rows[:_MAX_ROWS]
    # Normalise row widths to match the header.
    normalised: list[list[Any]] = []
    for r in rows:
        if len(r) < len(header):
            r = list(r) + [None] * (len(header) - len(r))
        elif len(r) > len(header):
            r = list(r)[: len(header)]
        normalised.append(r)

    if not normalised:
        raise ValueError("No data rows found.")

    col_types = [
        _infer_col_kind([row[i] for row in normalised]) for i in range(len(header))
    ]
    sql_types = [_SQLITE_TYPE[t] for t in col_types]

    source_id = f"csv_{uuid.uuid4().hex[:10]}"
    table_name = f"src_{source_id}"

    from app.tenancy import require_workspace

    require_workspace(workspace_id)
    eng = _uploaded_engine(workspace_id)
    with eng.begin() as conn:
        cols_sql = ", ".join(f'"{h}" {sql_types[i]}' for i, h in enumerate(header))
        conn.execute(text(f'CREATE TABLE "{table_name}" ({cols_sql})'))
        placeholders = ", ".join(f":c{i}" for i in range(len(header)))
        insert_sql = f'INSERT INTO "{table_name}" VALUES ({placeholders})'
        batch = [_make_param_dict(header, col_types, row) for row in normalised]
        conn.execute(text(insert_sql), batch)

    meta_entry = {
        "id": source_id,
        "name": display_name,
        "kind": "csv",
        "description": description or f"Загружен источник: {len(header)} колонок, {len(normalised)} строк.",
        "table_name": table_name,
        "columns": [
            {"name": header[i], "type": col_types[i], "sqlite_type": sql_types[i]}
            for i in range(len(header))
        ],
        "row_count": len(normalised),
        "created_at": datetime.utcnow().isoformat(timespec="seconds"),
    }
    app_db.save_datasource(meta_entry, workspace_id)
    return meta_entry


# --------------------------------------------------------------------------- #
# CSV adapter
# --------------------------------------------------------------------------- #


def ingest_csv(
    raw_name: str,
    rows_text: str,
    *,
    delimiter: str = ",",
    workspace_id: str | None = None,
) -> dict[str, Any]:
    """Parse CSV text and ingest it as a single data source."""
    if not raw_name:
        raise ValueError("File name is required.")
    reader = csv.reader(rows_text.splitlines(), delimiter=delimiter)
    try:
        header = next(reader)
    except StopIteration as e:
        raise ValueError("CSV file is empty (no header row).") from e

    data_rows: list[list[str]] = list(reader)
    return ingest_rows(_human_name(raw_name), header, data_rows, workspace_id=workspace_id)


# --------------------------------------------------------------------------- #
# Excel (.xlsx) adapter — each sheet becomes its own data source
# --------------------------------------------------------------------------- #


def ingest_xlsx(raw_name: str, file_bytes: bytes, workspace_id: str | None = None) -> list[dict[str, Any]]:
    """Parse an ``.xlsx`` workbook and ingest every non-empty sheet as its own
    data source. Returns a list of metadata dicts (one per sheet ingested).

    Raises ``ValueError`` if the file is unreadable or contains no data on any
    sheet.
    """
    from openpyxl import load_workbook

    if not raw_name:
        raise ValueError("File name is required.")

    try:
        wb = load_workbook(io.BytesIO(file_bytes), read_only=True, data_only=True)
    except Exception as e:  # openpyxl raises a variety of error types
        raise ValueError(f"Could not read .xlsx file: {e}") from e

    file_stem = _human_name(raw_name)
    created: list[dict[str, Any]] = []
    try:
        for sheet in wb.worksheets:
            header, rows = _read_sheet(sheet)
            if header is None or not rows:
                # Skip empty sheets (no header or header-only).
                continue
            display_name = f"{file_stem} · {sheet.title}" if sheet.title else file_stem
            meta = ingest_rows(
                display_name,
                header,
                rows,
                description=f"Лист «{sheet.title}» из {raw_name}: {len(rows)} строк.",
                workspace_id=workspace_id,
            )
            created.append(meta)
    finally:
        wb.close()

    if not created:
        raise ValueError("The workbook contains no data on any sheet.")
    return created


def _read_sheet(sheet) -> tuple[list[str] | None, list[list[Any]]]:
    """Read a worksheet as (header, rows). Returns (None, []) for empty sheets.

    Uses ``iter_rows(values_only=True)`` so cells arrive as native Python types
    (int/float/datetime/str). Datetimes are normalised to ISO strings so the
    schema-catalog and SQL round-trip cleanly.
    """
    all_rows = list(sheet.iter_rows(values_only=True))
    # Drop fully empty rows anywhere in the sheet.
    all_rows = [
        r for r in all_rows
        if r and any(v is not None and str(v).strip() != "" for v in r)
    ]
    if not all_rows:
        return None, []

    # Auto-detect the header row: real-world sheets often start with a merged
    # title row ("Покупка авто | план | факт") while the actual column names sit
    # one or two rows below. Pick the best-filled row among the first few.
    def fill_ratio(r: list) -> float:
        return sum(1 for v in r if v is not None and str(v).strip() != "") / max(len(r), 1)

    header_idx = 0
    best_fill = 0.0
    for i, r in enumerate(all_rows[:5]):
        f = fill_ratio(r)
        if f > best_fill:
            best_fill, header_idx = f, i
        if f >= 0.6:
            break  # good enough header found
    header = [("" if v is None else str(v).strip()) for v in all_rows[header_idx]]
    if not any(header):
        return None, []
    # Empty header cells (merged ranges) first inherit values from the title
    # rows above (e.g. "Покупка авто" over a work-name column), else col_N.
    title_rows = all_rows[:header_idx]
    final_header: list[str] = []
    for i, h in enumerate(header):
        if h:
            final_header.append(h)
            continue
        inherited = ""
        for tr in title_rows:
            if i < len(tr) and tr[i] is not None and str(tr[i]).strip():
                inherited = str(tr[i]).strip()
                break
        final_header.append(inherited if inherited else f"col_{i}")
    header = final_header

    data: list[list[Any]] = []
    for raw_row in all_rows[header_idx + 1:]:
        data.append([_normalise_cell(v) for v in raw_row])
    return header, data


def _normalise_cell(v: Any) -> Any:
    """Normalise an openpyxl cell value for SQLite storage."""
    if v is None:
        return None
    if isinstance(v, bool):
        # bool is a subclass of int in Python — keep it as text to avoid surprises.
        return str(v)
    if isinstance(v, datetime):
        # openpyxl returns date-only cells as datetime with a 00:00:00 time part;
        # store those as plain ISO dates to avoid the noisy T00:00:00 suffix.
        if v.hour == 0 and v.minute == 0 and v.second == 0 and v.microsecond == 0:
            return v.date().isoformat()
        return v.isoformat()
    if isinstance(v, date):
        return v.isoformat()
    return v


# --------------------------------------------------------------------------- #
# Helpers — naming, column sanitising, type inference
# --------------------------------------------------------------------------- #

_INT_RE = re.compile(r"^-?\d+$")
_FLOAT_RE = re.compile(r"^-?\d+[.,]\d+$")
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _sanitize_col(name: str, idx: int) -> str:
    cleaned = re.sub(r"[^A-Za-zА-Яа-яЁё0-9_ ]", "_", name).strip().replace(" ", "_")
    if not cleaned:
        cleaned = f"col_{idx}"
    if cleaned[0].isdigit():
        cleaned = f"c_{cleaned}"
    return cleaned.lower()


def _human_name(raw_name: str) -> str:
    base = Path(raw_name).stem
    return base.replace("_", " ").replace("-", " ").title() or raw_name


def _infer_col_kind(values: list[Any]) -> str:
    """Infer a column kind from its sample.

    Values may be typed (int/float/str from Excel) or strings (from CSV). Typed
    values are trusted directly; strings fall back to regex heuristics. Empty
    values (None/"") are ignored when deciding; if ALL values are empty the
    column defaults to text.
    """
    non_empty = [v for v in values if v is not None and v != ""]
    if not non_empty:
        return "text"

    # If every non-empty value is already a Python number, trust the runtime type.
    if all(isinstance(v, int) and not isinstance(v, bool) for v in non_empty):
        return "integer"
    if all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in non_empty):
        return "real"

    # Otherwise (strings, or mixed) — apply string heuristics on stringified values.
    str_values = [str(v) for v in non_empty]
    if all(_ISO_DATE_RE.match(v) for v in str_values):
        return "text"  # keep dates as text to preserve formatting
    if all(_INT_RE.match(v) for v in str_values):
        return "integer"
    if all(_INT_RE.match(v) or _FLOAT_RE.match(v) for v in str_values):
        return "real"
    return "text"


def _coerce_value(kind: str, raw: Any) -> Any:
    """Coerce a raw cell value into the target column kind for SQLite."""
    if raw is None or raw == "":
        return None
    # If the value is already typed (from Excel), keep numbers as-is.
    if isinstance(raw, bool):
        return str(raw)
    if kind == "integer":
        if isinstance(raw, int):
            return raw
        if isinstance(raw, float):
            return int(raw) if raw.is_integer() else raw
        try:
            return int(str(raw))
        except ValueError:
            return raw
    if kind == "real":
        if isinstance(raw, (int, float)):
            return float(raw)
        try:
            return float(str(raw).replace(",", "."))
        except ValueError:
            return raw
    return raw


def _make_param_dict(header: list[str], col_types: list[str], row: list[Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for i in range(len(header)):
        out[f"c{i}"] = _coerce_value(col_types[i], row[i] if i < len(row) else None)
    return out


def _build_uploaded_catalog(meta: dict[str, Any]) -> str:
    """Compose a schema-catalog text for an uploaded source, describing its
    single table and columns with inferred types. This is what Atlas sees."""
    table = meta["table_name"]
    cols = meta.get("columns") or []
    lines = [f"# Uploaded data source: {meta['name']}", ""]
    lines.append(f"## {table}")
    lines.append(f"Rows: {meta.get('row_count', '?')}. Column types below.")
    for c in cols:
        kind = c.get("type", "text")
        lines.append(f"- {c['name']} {kind.upper()}")
    lines.append("")
    lines.append("Notes:")
    lines.append("- Use SQLite syntax. Quote table/column names if unsure (they are case-sensitive).")
    lines.append("- Date columns are stored as TEXT in ISO format (YYYY-MM-DD).")
    lines.append("- Only SELECT / WITH queries are allowed.")
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# PostgreSQL sources
# --------------------------------------------------------------------------- #


def _build_postgres_url(conn: dict[str, Any]) -> str:
    """Build a SQLAlchemy URL from connection parameters.

    Built with ``URL.create`` so every component (password included) is
    percent-encoded: a password containing ``@ : / ? #`` can no longer alter
    the host/port of the DSN the way raw f-string interpolation did."""
    from sqlalchemy.engine import URL

    return URL.create(
        "postgresql+psycopg2",
        username=conn["username"],
        password=conn["password"],
        host=conn["host"],
        port=int(conn.get("port", 5432)),
        database=conn["database"],
    ).render_as_string(hide_password=False)


def _open_conn_password(meta: dict[str, Any]) -> str:
    """Open the sealed credential password (P1.3, ADR-009). Fail-closed:
    the blob is bound to the ROW's workspace (HKDF salt + AAD) — a meta
    without one is refused, never defaulted to another workspace; missing
    KEK, legacy plaintext and a blob sealed elsewhere raise — a raw secret
    is never returned."""
    from app.core.crypto import DecryptionError, MissingKekError, open_password
    from app.tenancy import require_workspace

    conn = meta.get("connection") or {}
    blob = conn.get("password") or ""
    if not blob:
        return ""
    ws = meta.get("workspace_id")
    require_workspace(ws)  # fail-closed: unsealing needs the row's workspace
    try:
        return open_password(ws, blob)
    except (MissingKekError, DecryptionError) as e:
        # A failed unseal is a security signal (lost KEK, tampered row) —
        # leave a trace, then let the fail-closed error propagate (ADR-010).
        from app import audit

        audit.record(
            "credentials.unseal_failed", workspace_id=ws,
            target_type="datasource", target_id=str(meta.get("id") or ""),
            status="error", error=type(e).__name__,
        )
        raise


def _postgres_engine(meta: dict[str, Any]) -> Engine:
    """Return a cached SQLAlchemy engine for a postgres source.

    Engines are cached per source id so remote connections (cross-network
    TCP+TLS handshake) are reused instead of re-established on every query.
    The password is decrypted from the sealed blob at engine creation
    (fail-closed); it lives in the engine's memory until disposal —
    documented in ADR-009.
    """
    conn = meta.get("connection") or {}
    if not conn.get("host"):
        raise ValueError("Postgres source missing connection info.")
    sid = meta.get("id") or conn.get("host")
    eng = _pg_engine_cache.get(sid)
    if eng is None:
        conn = {**conn, "password": _open_conn_password(meta)}
        eng = create_engine(_build_postgres_url(conn), pool_pre_ping=True, pool_size=2)
        _pg_engine_cache[sid] = eng
    return eng


_pg_engine_cache: dict[str, Engine] = {}


def get_query_timeout(source_id: str, workspace_id: str | None = None) -> float:
    """Query timeout budget (ownership-checked read of source meta)."""
    meta = get_source_meta(source_id, workspace_id)
    if meta and meta.get("kind") in ("postgres", "clickhouse"):
        return get_settings().sql_timeout_pg_sec
    return get_settings().sql_timeout_sec


def _introspect_schema_pg(engine: Engine, schema: str | None, max_tables: int) -> list[dict[str, Any]]:
    """Introspect PostgreSQL via information_schema — works for restricted users
    where SQLAlchemy reflection (pg_catalog access) is denied."""
    with engine.connect() as conn:
        schema_filter = "AND table_schema = :schema" if schema else "AND table_schema = 'public'"
        rows = conn.execute(
            text(
                "SELECT table_schema, table_name FROM information_schema.tables "
                f"WHERE table_type = 'BASE TABLE' {schema_filter} "
                "ORDER BY table_schema, table_name"
            ),
            {"schema": schema} if schema else {},
        ).fetchall()[:max_tables]
        tables: list[dict[str, Any]] = []
        for tbl_schema, tbl_name in rows:
            cols = conn.execute(
                text(
                    "SELECT column_name, data_type, is_nullable "
                    "FROM information_schema.columns "
                    "WHERE table_schema = :s AND table_name = :t "
                    "ORDER BY ordinal_position"
                ),
                {"s": tbl_schema, "t": tbl_name},
            ).fetchall()
            tables.append({
                "name": tbl_name,
                "columns": [
                    {"name": c[0], "type": c[1], "nullable": c[2] == "YES"} for c in cols
                ],
            })
        return tables


def _introspect_schema(engine: Engine, max_tables: int = 50, schema: str | None = None) -> list[dict[str, Any]]:
    """Introspect table/column metadata. PostgreSQL goes through
    ``information_schema`` (restricted users often can't use reflection);
    other dialects (SQLite in tests) use the SQLAlchemy ``inspect()`` API."""
    if engine.dialect.name == "postgresql":
        return _introspect_schema_pg(engine, schema, max_tables)
    from sqlalchemy import inspect as sa_inspect

    insp = sa_inspect(engine)
    tables: list[dict[str, Any]] = []
    for table_name in insp.get_table_names(schema=schema)[:max_tables]:
        cols = []
        for col in insp.get_columns(table_name, schema=schema):
            cols.append({
                "name": col["name"],
                "type": str(col["type"]),
                "nullable": col.get("nullable", True),
            })
        tables.append({"name": table_name, "columns": cols})
    return tables


def _detect_schema(engine: Engine) -> str | None:
    """Find the first non-empty table schema (public first, then others).

    Most databases keep tables in ``public``; some (e.g. RNAcentral) use a
    dedicated schema. Returns None if the default search path already has tables
    — in that case introspection should use the default (schema=None).
    """
    from sqlalchemy import text as _text

    if engine.dialect.name != "postgresql":
        return None  # detection is PG-specific (information_schema based)
    with engine.connect() as conn:
        rows = conn.execute(
            _text(
                "SELECT table_schema, COUNT(*) AS n FROM information_schema.tables "
                "WHERE table_type = 'BASE TABLE' "
                "AND table_schema NOT IN ('pg_catalog', 'information_schema') "
                "GROUP BY table_schema ORDER BY n DESC"
            )
        ).fetchall()
    if not rows:
        return None
    schemas = {r[0] for r in rows}
    if "public" in schemas:
        return None  # default search path resolves public — no explicit schema needed
    # Default schema is empty: use the largest non-system schema explicitly.
    return rows[0][0]


def _build_postgres_catalog(meta: dict[str, Any]) -> str:
    """Build a schema-catalog text from cached introspection results."""
    tables = meta.get("columns") or []
    conn = meta.get("connection") or {}
    schema = conn.get("schema")
    lines = [f"# PostgreSQL source: {meta['name']}", ""]
    lines.append(f"Database: {conn.get('database', '?')} @ {conn.get('host', '?')}")
    if schema:
        lines.append(f"Schema: {schema} (always prefix tables: {schema}.table_name)")
    lines.append("")
    for t in tables:
        full = f"{schema}.{t['name']}" if schema else t["name"]
        lines.append(f"## {full}")
        for c in t["columns"]:
            lines.append(f"- {c['name']} {c['type']}")
        lines.append("")
    lines.append("Notes:")
    lines.append("- Use PostgreSQL syntax (DATE_TRUNC, EXTRACT, ::cast, ILIKE).")
    lines.append("- Only SELECT / WITH queries are allowed.")
    return "\n".join(lines)


def register_postgres(
    *,
    name: str,
    host: str,
    port: int = 5432,
    database: str,
    username: str,
    password: str,
    source_id: str | None = None,
    schema: str | None = None,
    workspace_id: str | None = None,
) -> dict[str, Any]:
    """Test the connection, introspect the schema, and register a postgres source.

    If ``schema`` is not given and the default search path has no tables, the
    largest non-system schema is detected and used automatically.

    Raises ``ValueError`` if the connection fails or psycopg2 is unavailable.
    """
    try:
        engine = create_engine(
            _build_postgres_url(
                {"host": host, "port": port, "database": database,
                 "username": username, "password": password}
            ),
            pool_pre_ping=True,
        )
        # Test the connection + introspect in one shot.
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        if schema is None:
            schema = _detect_schema(engine)
        tables = _introspect_schema(engine, schema=schema)
    except ValueError:
        raise
    except Exception as e:
        msg = f"Could not connect to PostgreSQL: {e}"
        if "connection refused" in str(e).lower() and host in ("127.0.0.1", "localhost"):
            msg += (
                " — no local demo PostgreSQL is running. The Docker image ships "
                "one on port 5432; for local dev start it with "
                "`docker compose -f docker-compose.test.yml up -d` (port 5433)."
            )
        raise ValueError(msg) from e
    if not tables:
        raise ValueError("Connected, but no tables found in the database.")

    from app.core.crypto import seal_password
    from app.tenancy import require_workspace

    require_workspace(workspace_id)  # credentials are sealed per workspace
    sid = source_id or f"pg_{uuid.uuid4().hex[:10]}"
    conn_info = {"host": host, "port": port, "database": database, "username": username,
                 "password": seal_password(workspace_id, password)}
    if schema:
        conn_info["schema"] = schema
    meta = {
        "id": sid,
        "name": name,
        "kind": "postgres",
        "description": f"PostgreSQL: {database}@{host}, {len(tables)} таблиц(ы).",
        "table_name": None,
        "columns": tables,  # cached introspection results
        "row_count": None,
        "created_at": datetime.utcnow().isoformat(timespec="seconds"),
        "connection": conn_info,
    }
    app_db.save_datasource(meta, workspace_id)
    # Return a copy with masked password for the API response.
    safe = dict(meta)
    safe["connection"] = {**conn_info, "password": "****"}
    return safe


def refresh_postgres_schema(source_id: str, workspace_id: str | None = None) -> dict[str, Any]:
    """Re-introspect the schema for an OWN postgres source."""
    meta = get_source_meta(source_id, workspace_id)
    if meta is None:
        raise KeyError(f"Unknown data source: {source_id!r}")
    if meta["kind"] != "postgres":
        raise ValueError("Source is not a PostgreSQL source.")
    engine = _postgres_engine(meta)
    schema = (meta.get("connection") or {}).get("schema")
    tables = _introspect_schema(engine, schema=schema)
    meta["columns"] = tables
    meta["description"] = f"PostgreSQL: {meta['connection']['database']}@{meta['connection']['host']}, {len(tables)} таблиц(ы)."
    app_db.save_datasource(meta, _row_workspace(source_id))
    safe = dict(meta)
    safe["connection"] = {**meta["connection"], "password": "****"}
    return safe


def register_env_postgres() -> dict[str, Any] | None:
    """If POSTGRES_URL is set, register/update a postgres source on startup."""
    url = get_settings().postgres_url
    if not url:
        return None
    # Parse the URL: postgresql://user:pass@host:port/db
    import re
    from urllib.parse import unquote, urlparse

    from app.tenancy import DEFAULT_WORKSPACE_ID

    parsed = urlparse(url)
    if not parsed.hostname:
        return None
    try:
        return register_postgres(
            name=f"PostgreSQL ({parsed.path.lstrip('/') or parsed.hostname})",
            host=parsed.hostname,
            port=parsed.port or 5432,
            database=parsed.path.lstrip("/"),
            # URL components are percent-encoded; the DSN builder re-encodes them.
            username=unquote(parsed.username or ""),
            password=unquote(parsed.password or ""),
            source_id="postgres-env",
            # Deployment-level source → the default workspace (same rule as the
            # P0.2 backfill of pre-tenancy rows). Without a workspace the
            # registration is refused fail-closed and would abort startup.
            workspace_id=DEFAULT_WORKSPACE_ID,
        )
    except ValueError:
        # Connection failed at startup — skip silently (user can add manually later).
        return None


# --------------------------------------------------------------------------- #
# Schema-based question suggestions
# --------------------------------------------------------------------------- #

_DATE_NAME_RE = re.compile(r"(date|day|week|month|year|период|time|дата|день|мес)", re.I)
_ID_NAME_RE = re.compile(r"(^id$|_id$|_id\b)", re.I)
_SYNTH_COL_RE = re.compile(r"^col_\d+$", re.I)
_NUMERIC_TYPE_RE = re.compile(r"(int|real|numeric|double|float|decimal)", re.I)
_TEXT_TYPE_RE = re.compile(r"(text|char|varying|varchar)", re.I)

_RIDEGO_SUGGESTIONS = {
    "ru": [
        "Выручка по регионам за 30 дней",
        "Топ-10 городов по поездкам",
        "Проникновение подписок в InHouse городах",
    ],
    "en": [
        "Revenue by region for the last 30 days",
        "Top-10 cities by rides",
        "Subscription penetration in InHouse cities",
    ],
}


def _classify_columns(cols: list[dict[str, Any]]) -> tuple[list[str], list[str], list[str]]:
    """Split a table's columns into (dates, dims, metrics) by name and type."""
    dates: list[str] = []
    dims: list[str] = []
    metrics: list[str] = []
    for c in cols:
        name = str(c.get("name", ""))
        ctype = str(c.get("type", "")).lower()
        if not name:
            continue
        if "date" in ctype or "timestamp" in ctype or _DATE_NAME_RE.search(name):
            dates.append(name)
        elif _NUMERIC_TYPE_RE.search(ctype):
            metrics.append(name)
        elif _TEXT_TYPE_RE.search(ctype) and not _ID_NAME_RE.search(name):
            dims.append(name)
    return dates, dims, metrics


def suggest_questions(meta: dict[str, Any]) -> dict[str, list[str]]:
    """Generate example questions from a source's introspected schema.

    RideGo keeps its hand-tuned defaults; uploaded CSV/Excel and PostgreSQL
    sources get questions built from their actual columns: top-N by metric,
    totals per dimension, trends over time, row counts.
    """
    if meta.get("kind") == "ridego":
        return dict(_RIDEGO_SUGGESTIONS)

    # Normalise tables: CSV sources carry a flat column list, PG a table list.
    raw_tables = meta.get("columns") or []
    if raw_tables and isinstance(raw_tables[0], dict) and "columns" in raw_tables[0]:
        tables = raw_tables  # postgres: [{name, columns: [...]}]
    else:
        tables = [{"name": meta.get("table_name") or "данные", "columns": raw_tables}]

    ru: list[str] = []
    en: list[str] = []
    # Rank tables by analytical "richness" so the juiciest fact tables
    # (measures + dims + dates) drive the suggestions, not the first alphabetically.
    scored = []
    for t in tables:
        dates, dims, metrics = _classify_columns(t.get("columns") or [])
        measures = [m for m in metrics if not _ID_NAME_RE.search(m)]
        scored.append((len(measures) * 2 + len(dims) + len(dates), t))
    scored.sort(key=lambda x: x[0], reverse=True)

    for _, t in scored[:2]:
        dates, dims, metrics = _classify_columns(t.get("columns") or [])
        # Prefer real measures; never suggest aggregating over id/_id keys.
        measures = [m for m in metrics if not _ID_NAME_RE.search(m)]
        metric = measures[0] if measures else None
        # Synthetic col_N names make useless questions — require a named dim.
        named_dims = [d for d in dims if not _SYNTH_COL_RE.match(d)]
        dim = named_dims[0] if named_dims else None
        date_col = dates[0] if dates else None
        if metric and dim:
            ru.append(f"Топ-10 {dim} по {metric}")
            en.append(f"Top-10 {dim} by {metric}")
            ru.append(f"Сумма {metric} по {dim}")
            en.append(f"Total {metric} by {dim}")
        if metric and date_col:
            ru.append(f"Динамика {metric} по месяцам")
            en.append(f"{metric} trend by month")
        if metric and not dim and not date_col:
            ru.append(f"Среднее {metric}")
            en.append(f"Average {metric}")
        if len(tables) > 1 or not ru:
            ru.append("Сколько всего записей?")
            en.append("How many rows are there?")
    if not ru:
        ru, en = ["Что есть в этих данных?"], ["What is in this data?"]
    # Dedupe preserving order, cap at 4.
    ru = list(dict.fromkeys(ru))[:4]
    en = list(dict.fromkeys(en))[:4]
    return {"ru": ru, "en": en}


_SUGGEST_LLM_CACHE: dict[tuple[str, str], list[str]] = {}

SUGGEST_LLM_SYSTEM = """Ты — продуктовый аналитик. Тебе дают схему таблиц источника данных и примеры строк.
Составь 3 вопроса, которые бизнес-пользователь задаст по ЭТИМ ДАННЫМ.
Правила:
- Вопросы о значениях: суммы, сравнения вариантов, топы, динамика — ответимые SQL-запросом.
- ЗАПРЕЩЕНЫ вопросы о структуре и именах колонок («что делает колонка», «что значит поле»).
- НЕ упоминай технические имена вида col_N или с суффиксами _2 — формулируй по-человечески
  через осмысленные колонки из схемы.
- Без повторов. Язык вопросов = язык указанный ниже.
Верни ТОЛЬКО JSON-массив из 3 строк-вопросов, без markdown.
"""


def _sample_rows_clause(engine, table_name: str, limit: int = 2) -> str:
    """Up to two sample rows so the LLM understands what the data is about."""
    if engine is None:
        return ""
    try:
        with engine.connect() as conn:
            rows = conn.execute(text(f'SELECT * FROM "{table_name}" LIMIT {limit}')).fetchall()
        if not rows:
            return ""
        rendered = []
        for r in rows:
            vals = [str(v)[:20] if v is not None else "—" for v in r[:10]]
            rendered.append(" | ".join(vals))
        return "\nПримеры строк:\n" + "\n".join(rendered)
    except Exception:  # noqa: BLE001 — samples are best-effort
        return ""


def _schema_text_for_llm(meta: dict[str, Any], engine=None) -> str:
    raw = meta.get("columns") or []
    if raw and isinstance(raw[0], dict) and "columns" in raw[0]:
        tables = raw
    else:
        tables = [{"name": meta.get("table_name") or "data", "columns": raw}]
    lines = []
    for t in tables[:5]:
        cols = ", ".join(f"{c.get('name')} ({c.get('type')})" for c in (t.get("columns") or [])[:15])
        lines.append(f"Таблица {t.get('name')}: {cols}")
        lines.append(_sample_rows_clause(engine, str(t.get("name"))))
    return "\n".join(lines)


async def suggest_questions_smart(
    source_id: str, model_id: str = "mock", lang: str = "ru",
    workspace_id: str | None = None,
) -> list[str]:
    """Suggestions for a source: LLM-crafted when a real model is available
    (cached on the source metadata), heuristic otherwise."""
    from app.tenancy import DEFAULT_WORKSPACE_ID

    meta = get_source_meta(source_id, workspace_id or DEFAULT_WORKSPACE_ID)
    if meta is None:
        return []

    if model_id == "mock" or model_id.startswith("mock"):
        return suggest_questions(meta).get(lang) or suggest_questions(meta)["ru"]

    key = (source_id, lang)
    if key in _SUGGEST_LLM_CACHE:
        return _SUGGEST_LLM_CACHE[key]

    from app.llm import registry as _llm_registry
    from app.llm.base import ChatMessage

    provider = _llm_registry.get_provider(model_id)
    if provider.provider == "mock":
        return suggest_questions(meta).get(lang) or suggest_questions(meta)["ru"]

    import json as _json

    lang_note = "Отвечай на русском." if lang == "ru" else "Answer in English."
    try:
        engine = None
        try:
            engine = get_engine_for(source_id, workspace_id or DEFAULT_WORKSPACE_ID)
        except Exception:  # noqa: BLE001 — samples are optional
            pass
        raw = await provider.complete(
            SUGGEST_LLM_SYSTEM + lang_note + "\n\nСхема:\n" + _schema_text_for_llm(meta, engine),
            [ChatMessage("user", "Составь вопросы по данным.")],
            lang=lang,
        )
        parsed = _json.loads(raw.strip().removeprefix("```json").removesuffix("```").strip())
        if isinstance(parsed, list) and len(parsed) >= 1 and all(isinstance(q, str) for q in parsed):
            questions = list(dict.fromkeys(q.strip() for q in parsed if q.strip()))[:3]
            if questions:
                _SUGGEST_LLM_CACHE[key] = questions
                return questions
    except Exception:  # noqa: BLE001 — any LLM failure falls back to heuristics
        pass
    return suggest_questions(meta).get(lang) or suggest_questions(meta)["ru"]


def _build_all_uploads_catalog(workspace_id: str | None = None) -> str:
    """Combined schema catalog from the CSV/Excel tables uploaded to THIS
    workspace (P0.2: cross-tenant tables are never visible)."""
    csv_sources = [s for s in app_db.list_datasources(workspace_id, include_global=False)
                   if s["kind"] == "csv"]
    if not csv_sources:
        return "# No uploaded tables\n\nUpload CSV or Excel files to create tables."

    lines = ["# All uploaded tables (JOIN between files is allowed)", ""]
    total_rows = 0
    for s in csv_sources:
        cols = s.get("columns") or []
        if not cols:
            continue
        table = s.get("table_name") or s["id"]
        row_count = s.get("row_count") or 0
        total_rows += row_count
        lines.append(f"## {table}")
        lines.append(f"Source file: {s['name']} · {row_count} rows")
        for c in cols:
            lines.append(f"- {c['name']} {c.get('type', 'text').upper()}")
        lines.append("")

    lines.append("Notes:")
    lines.append(f"- Total: {len(csv_sources)} tables, {total_rows} rows.")
    lines.append("- Use SQLite syntax. Quote table/column names if unsure.")
    lines.append("- You can JOIN tables from different files using common columns.")
    lines.append("- Only SELECT / WITH queries are allowed.")
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# ClickHouse sources
# --------------------------------------------------------------------------- #


def _clickhouse_engine(meta: dict[str, Any]) -> Any:
    """Create a ClickHouse engine wrapper (password decrypted fail-closed)."""
    from app.core.clickhouse_engine import ClickHouseEngine

    conn = meta.get("connection") or {}
    if not conn.get("host"):
        raise ValueError("ClickHouse source missing connection info.")
    _ch_engine_cache[meta["id"]] = ClickHouseEngine(
        host=conn["host"],
        port=conn.get("port", 8123),
        database=conn.get("database", "default"),
        username=conn.get("username", "default"),
        password=_open_conn_password(meta),
        secure=conn.get("secure", True),
    )
    return _ch_engine_cache[meta["id"]]


_ch_engine_cache: dict[str, Any] = {}


def _introspect_clickhouse(engine: Any, database: str, max_tables: int = 30) -> list[dict[str, Any]]:
    """Introspect ClickHouse tables via system.columns."""
    with engine.connect() as conn:
        rows = conn.execute(
            f"SELECT table, name, type FROM system.columns "
            f"WHERE database = '{database}' "
            f"ORDER BY table, name"
        ).fetchall()

    tables_dict: dict[str, list[dict]] = {}
    for table, col_name, col_type in rows:
        tables_dict.setdefault(table, []).append({
            "name": col_name, "type": col_type, "nullable": "Nullable" in col_type,
        })
    # Sort by column count descending (most interesting tables first)
    sorted_tables = sorted(tables_dict.items(), key=lambda x: -len(x[1]))[:max_tables]
    return [{"name": t, "columns": cols} for t, cols in sorted_tables]


def _build_clickhouse_catalog(meta: dict[str, Any]) -> str:
    """Build a schema catalog for a ClickHouse source."""
    tables = meta.get("columns") or []
    conn = meta.get("connection") or {}
    lines = [f"# ClickHouse source: {meta['name']}", ""]
    lines.append(f"Database: {conn.get('database', '?')} @ {conn.get('host', '?')}")
    lines.append("")
    for t in tables[:20]:
        lines.append(f"## {t['name']}")
        for c in t.get("columns", [])[:12]:
            lines.append(f"- {c['name']} {c['type']}")
        if len(t.get("columns", [])) > 12:
            lines.append(f"  ... and {len(t['columns']) - 12} more columns")
        lines.append("")
    lines.append("Notes:")
    lines.append("- Use ClickHouse SQL syntax (toDate, countIf, sumIf, toStartOfMonth, LIMIT x BY y).")
    lines.append("- Arrays: arrayJoin, groupArray, arrayStringConcat.")
    lines.append("- Only SELECT queries are allowed.")
    return "\n".join(lines)


def register_clickhouse(
    *,
    name: str,
    host: str,
    port: int = 8123,
    database: str = "default",
    username: str = "default",
    password: str = "",
    secure: bool = False,
    source_id: str | None = None,
    workspace_id: str | None = None,
) -> dict[str, Any]:
    """Test the connection, introspect, and register a ClickHouse source."""
    from app.core.clickhouse_engine import ClickHouseEngine

    try:
        engine = ClickHouseEngine(host=host, port=port, database=database,
                                  username=username, password=password, secure=secure)
        # Test the connection
        with engine.connect() as conn:
            conn.execute("SELECT 1")
        tables = _introspect_clickhouse(engine, database)
    except ValueError:
        raise
    except Exception as e:
        raise ValueError(f"Could not connect to ClickHouse: {e}") from e
    if not tables:
        raise ValueError("Connected, but no tables found.")

    from app.core.crypto import seal_password
    from app.tenancy import require_workspace

    require_workspace(workspace_id)
    sid = source_id or f"ch_{uuid.uuid4().hex[:10]}"
    conn_info = {
        "host": host, "port": port, "database": database,
        "username": username, "password": seal_password(workspace_id, password),
        "secure": secure,
    }
    meta = {
        "id": sid,
        "name": name,
        "kind": "clickhouse",
        "description": f"ClickHouse: {database}@{host}, {len(tables)} таблиц(ы).",
        "table_name": None,
        "columns": tables,
        "row_count": None,
        "created_at": datetime.utcnow().isoformat(timespec="seconds"),
        "connection": conn_info,
    }
    app_db.save_datasource(meta, workspace_id)
    safe = dict(meta)
    safe["connection"] = {**conn_info, "password": "****"}
    return safe


def register_clickhouse_playground() -> dict[str, Any] | None:
    """Register the free ClickHouse Playground as a demo source."""
    try:
        return register_clickhouse(
            name="ClickHouse Playground (demo)",
            source_id="clickhouse-playground",
            workspace_id="global",  # built-in demo source, not tenant data
            **CLICKHOUSE_PLAYGROUND,
        )
    except ValueError:
        return None
