from __future__ import annotations

import asyncio
import uuid

from fastapi import APIRouter, Depends, HTTPException

from app.tenancy import TenantContext, require_tenant
from app.ratelimit import require_chat_capacity

from app import audit
from app.agents.doc import run_doc
from app.agents.atlas import run_atlas
from app.db import app_db, datasources
from app.schemas.dto import ChatResponse, ScenarioCreate, ScenarioOut, ScenarioRunRequest

router = APIRouter(prefix="/api/scenarios", tags=["scenarios"])


class _SafeDict(dict):
    """dict subclass for str.format_map that leaves unknown {placeholders} intact."""

    def __missing__(self, key: str) -> str:
        return "{" + key + "}"


def _substitute(prompt: str, params: list[dict] | None, values: dict | None) -> str:
    """Replace {name} placeholders in ``prompt`` using declared ``params``.

    For each declared parameter we use the provided value from ``values`` or
    fall back to the parameter's ``default``. Unknown placeholders are left as-is.
    """
    if not params:
        return prompt
    resolved: dict[str, str] = {}
    for p in params:
        name = p.get("name")
        if not name:
            continue
        raw = (values or {}).get(name, p.get("default"))
        resolved[name] = "" if raw is None else str(raw)
    try:
        return prompt.format_map(_SafeDict(resolved))
    except (IndexError, ValueError):
        # Braces that aren't valid format specifiers — return as-is.
        return prompt


@router.get("", response_model=list[ScenarioOut])
def list_scenarios(ctx: TenantContext = Depends(require_tenant)) -> list[ScenarioOut]:
    return [ScenarioOut(**s) for s in app_db.list_scenarios(ctx.workspace_id)]


@router.post("", response_model=ScenarioOut)
def create_scenario(body: ScenarioCreate, ctx: TenantContext = Depends(require_tenant)) -> ScenarioOut:
    item = {
        "id": uuid.uuid4().hex[:10],
        "name": body.name,
        "agent": body.agent,
        "description": body.description,
        "prompt": body.prompt,
        "chart_type": body.chart_type,
        "datasource_id": body.datasource_id,
        "parameters": body.parameters,
    }
    app_db.create_scenario(item, ctx.workspace_id)
    return ScenarioOut(**item)


@router.delete("/{scenario_id}")
def delete_scenario(scenario_id: str, ctx: TenantContext = Depends(require_tenant)) -> dict:
    if not app_db.delete_scenario(scenario_id, ctx.workspace_id):
        raise HTTPException(404, "Scenario not found")
    return {"ok": True}


_INVISIBLE_SOURCE = "Источник данных недоступен в этом workspace"


def _refusal(agent: str, message: str) -> dict:
    """Body of a refused run — same shape as the ``denied`` branch of ``chat``."""
    return {
        "agent": agent, "status": "error", "warnings": [],
        "steps": [], "answer": message,
        "sql": None, "explanation": None, "columns": [], "rows": [],
        "row_count": 0, "chart": None, "excel_url": None,
        "tables_used": [], "insights": {}, "suggestions": [],
    }


def _audit_run(ctx: TenantContext, scenario_id: str, agent: str, datasource_id: str,
               status: str, final_status: str | None = None) -> None:
    """Persist the audit event of a scenario run (ADR-010). Never raises: the
    response must not depend on the audit log. Records ids and outcomes only —
    never the prompt, the answer or the SQL."""
    try:
        audit.record(
            "scenario.run", workspace_id=ctx.workspace_id, user_id=ctx.user,
            target_type="scenario", target_id=scenario_id, agent=agent,
            datasource_id=datasource_id, status=status, final_status=final_status,
        )
    except Exception:  # noqa: BLE001 — audit must never break the response
        pass


@router.post("/{scenario_id}/run", response_model=ChatResponse)
async def run_scenario(
    scenario_id: str,
    model: str = "mock",
    lang: str = "ru",
    body: ScenarioRunRequest | None = None,
    ctx: TenantContext = Depends(require_chat_capacity),
) -> ChatResponse:
    sc = app_db.get_scenario(scenario_id, ctx.workspace_id)
    if not sc:
        raise HTTPException(404, "Scenario not found")
    prompt = _substitute(sc["prompt"], sc.get("parameters"), body.values if body else None)
    datasource_id = sc.get("datasource_id") or "ridego"
    if (sc["agent"] != "doc"
            and datasource_id not in (datasources.RIDEGO_SOURCE_ID, datasources.ALL_UPLOADS_ID)
            and datasources.get_source_meta(datasource_id, ctx.workspace_id) is None):
        # unknown and foreign ids are deliberately indistinguishable
        await asyncio.to_thread(_audit_run, ctx, scenario_id, sc["agent"], datasource_id, "denied")
        return ChatResponse(**_refusal(sc["agent"], _INVISIBLE_SOURCE))
    if sc["agent"] == "doc":
        data = await run_doc(prompt, model_id=model, lang=lang, workspace_id=ctx.workspace_id)
    else:
        data = await run_atlas(
            prompt,
            model_id=model,
            lang=lang,
            force_excel=True,
            datasource_id=datasource_id,
            workspace_id=ctx.workspace_id,
        )
    final = data.get("status")
    await asyncio.to_thread(
        _audit_run, ctx, scenario_id, sc["agent"], datasource_id,
        "error" if final == "error" else "ok", final,
    )
    return ChatResponse(**data)
