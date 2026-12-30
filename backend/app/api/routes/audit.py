"""Audit trail read API (ADR-010). Reads are tenant-scoped and fail-closed."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Query

from app import audit
from app.tenancy import TenantContext, require_tenant

router = APIRouter(prefix="/api/audit", tags=["audit"])


@router.get("")
def list_audit_events(
    ctx: TenantContext = Depends(require_tenant),
    limit: int = Query(100, ge=1, le=audit.MAX_LIMIT),
    action: str | None = Query(None, max_length=120),
    target_id: str | None = Query(None, max_length=audit.MAX_VALUE_LEN),
) -> dict:
    return {"events": audit.list_events(
        ctx.workspace_id, limit=limit, action=action, target_id=target_id)}
