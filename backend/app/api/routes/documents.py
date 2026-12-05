"""Document endpoints: upload, list, file download, delete.

Uploads and deletions leave an audit event (P1.4, ADR-010): refused attempts
included (``status='denied'``), and never a filename — only the extension.
"""
from __future__ import annotations

import shutil
import uuid
from datetime import datetime
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, File, UploadFile

from app import audit
from app.tenancy import TenantContext, require_tenant
from fastapi.responses import FileResponse

from app.config import get_settings
from app.core.storage import (
    StoragePathError,
    delete_upload_file,
    resolve_upload_path,
    write_upload,
)
from app.db import app_db

router = APIRouter(prefix="/api/documents", tags=["documents"])

ALLOWED_EXT = {".pdf", ".docx", ".doc", ".txt", ".md", ".xlsx", ".xls"}
_MAX_BYTES = 25 * 1024 * 1024


def _upload_dir() -> Path:
    d = get_settings().data_dir / "uploads"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _chunk_segments(segments, char_size: int = 1500, overlap: int = 200) -> list[dict]:
    """Char-window chunking with overlap; each chunk carries page provenance."""
    chunks: list[dict] = []
    idx = 0
    for seg in segments:
        text = seg.text.strip()
        if not text:
            continue
        if len(text) <= char_size:
            chunks.append({"text": text, "page": seg.page, "label": seg.label, "index": idx})
            idx += 1
            continue
        step = max(char_size - overlap, 1)
        for start in range(0, len(text), step):
            piece = text[start : start + char_size].strip()
            if piece:
                chunks.append({"text": piece, "page": seg.page, "label": seg.label, "index": idx})
                idx += 1
            if start + char_size >= len(text):
                break
    return chunks


DATA_EXT = {".csv", ".xlsx", ".xls"}  # Files that also become SQL sources for Atlas


@router.post("")
async def upload_document(file: UploadFile = File(...), ctx: TenantContext = Depends(require_tenant)) -> dict:
    ext = Path(file.filename or "").suffix.lower()
    if ext not in ALLOWED_EXT:
        raise HTTPException(400, f"Формат {ext or '?'} не поддерживается. Разрешены: PDF, Word, Excel, TXT, MD.")

    raw = await file.read()
    if len(raw) > _MAX_BYTES:
        raise HTTPException(413, "File is too large (max 25 MB).")

    doc_id = uuid.uuid4().hex[:12]
    try:
        dest = write_upload(ctx.workspace_id, doc_id, ext, raw)
    except StoragePathError as e:  # workspace ids are validated upstream
        raise HTTPException(400, str(e)) from e

    doc = {
        "id": doc_id,
        "filename": file.filename or "document",
        "content_type": file.content_type or "application/octet-stream",
        "size_bytes": len(raw),
        "page_count": 0,
        "chunk_count": 0,
        "status": "processing",
        "error": None,
        "created_at": datetime.utcnow().isoformat(timespec="seconds"),
        "datasource_id": None,  # set if CSV/Excel also becomes a SQL source
    }

    from app.parsers.base import ParseError, parse_document

    try:
        segments = parse_document(dest, doc["content_type"])
        chunks = _chunk_segments(segments)
        app_db.insert_chunks(doc_id, chunks)
        doc["page_count"] = max((s.page for s in segments), default=0)
        doc["chunk_count"] = len(chunks)
        doc["status"] = "ready"

        # CSV/Excel: also create a SQL data source so Atlas can query it.
        if ext in DATA_EXT:
            try:
                from app.db.datasources import ingest_csv, ingest_xlsx
                filename = file.filename or "upload"
                if ext == ".csv":
                    text = raw.decode("utf-8-sig")
                    meta = ingest_csv(filename, text, workspace_id=ctx.workspace_id)
                    sources = [meta]
                else:
                    sources = ingest_xlsx(filename, raw, workspace_id=ctx.workspace_id)
                if sources:
                    doc["datasource_id"] = sources[0]["id"]
            except Exception:  # noqa: BLE001 — SQL ingestion is additive
                pass

    except ParseError as e:
        doc["status"] = "error"
        doc["error"] = str(e)
        dest.unlink(missing_ok=True)
    except Exception as e:  # noqa: BLE001
        doc["status"] = "error"
        doc["error"] = f"Ошибка обработки: {e}"
        dest.unlink(missing_ok=True)

    app_db.save_document(doc, ctx.workspace_id)
    audit.record(
        "document.uploaded", workspace_id=ctx.workspace_id, user_id=ctx.user,
        target_type="document", target_id=doc_id,
        status="ok" if doc["status"] == "ready" else "error",
        ext=ext, size_bytes=doc["size_bytes"], page_count=doc["page_count"],
        chunk_count=doc["chunk_count"],
    )
    return doc


@router.get("")
def list_documents(ctx: TenantContext = Depends(require_tenant)) -> list[dict]:
    return app_db.list_documents(ctx.workspace_id)


@router.get("/{document_id}/file")
def get_document_file(document_id: str, ctx: TenantContext = Depends(require_tenant)):
    # Ownership FIRST: a foreign document id never reaches storage at all.
    doc = app_db.get_document(document_id, ctx.workspace_id)
    if not doc:
        raise HTTPException(404, "Документ не найден")
    ext = Path(doc["filename"]).suffix.lower()
    try:
        path = resolve_upload_path(ctx.workspace_id, document_id, ext)
    except StoragePathError:
        raise HTTPException(404, "Документ не найден") from None
    if path is None:
        raise HTTPException(404, "Файл отсутствует на диске")
    return FileResponse(path, filename=doc["filename"], media_type=doc["content_type"],
                        content_disposition_type="inline")


@router.delete("/{document_id}")
def delete_document(document_id: str, ctx: TenantContext = Depends(require_tenant)) -> dict:
    # Ownership FIRST: a foreign document id never deletes anything.
    doc = app_db.get_document(document_id, ctx.workspace_id)
    if not doc:
        # unknown and foreign ids are deliberately indistinguishable (404)
        audit.record("document.deleted", workspace_id=ctx.workspace_id, user_id=ctx.user,
                     target_type="document", target_id=document_id, status="denied",
                     reason="not_found_in_workspace")
        raise HTTPException(404, "Документ не найден")
    ext = Path(doc["filename"]).suffix.lower()
    try:
        delete_upload_file(ctx.workspace_id, document_id, ext)
    except StoragePathError:
        raise HTTPException(404, "Документ не найден") from None
    # Also remove the linked SQL data source (CSV/Excel files).
    ds_id = doc.get("datasource_id")
    if ds_id:
        try:
            from app.db.datasources import delete_source
            delete_source(ds_id, ctx.workspace_id)
        except Exception:  # noqa: BLE001
            pass
    app_db.delete_document_row(document_id, ctx.workspace_id)
    audit.record("document.deleted", workspace_id=ctx.workspace_id, user_id=ctx.user,
                 target_type="document", target_id=document_id, ext=ext)
    return {"ok": True}
