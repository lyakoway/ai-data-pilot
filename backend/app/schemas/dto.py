from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field


class ChatRequest(BaseModel):
    # Upper bound: an unbounded message is forwarded verbatim into LLM prompts
    # (cost/abuse vector). 20k chars ≈ 5-7k tokens — above any sane analytics question.
    message: str = Field(min_length=1, max_length=20_000)
    # "auto" lets the router pick the agent per question.
    agent: Literal["auto", "atlas", "doc"] = "auto"
    model: str = "mock"
    lang: Literal["ru", "en"] = "ru"
    force_excel: bool = False
    datasource_id: str | None = None
    # B2b: opt-in — stream answer tokens as SSE `token` events (stream route only).
    stream_tokens: bool = False


class ScenarioCreate(BaseModel):
    name: str
    agent: Literal["atlas", "doc"] = "atlas"
    description: str = ""
    prompt: str
    chart_type: str | None = None
    datasource_id: str | None = None
    parameters: list[dict[str, Any]] | None = None


class FeedbackCreate(BaseModel):
    vote: Literal["up", "down"]
    agent: Literal["atlas", "doc"] = "atlas"
    message: str | None = None
    answer: str | None = None
    datasource_id: str | None = None
    model: str | None = None
    lang: Literal["ru", "en"] = "ru"


class FeedbackOut(BaseModel):
    id: int
    ok: bool = True


class ScenarioOut(BaseModel):
    id: str
    name: str
    agent: str
    description: str
    prompt: str
    chart_type: str | None = None
    datasource_id: str | None = None
    parameters: list[dict[str, Any]] | None = None


class ScenarioRunRequest(BaseModel):
    values: dict[str, Any] = {}


class ChatResponse(BaseModel):
    agent: str
    answer: str
    # ok = real model + query executed; demo = offline deterministic mode;
    # partial = real model but degraded (e.g. self-correction kicked in);
    # error = query could not be executed.
    status: Literal["ok", "demo", "partial", "error"] = "ok"
    warnings: list[str] = []
    insights: dict[str, Any] = {}
    steps: list[dict[str, Any]] = []
    sql: str | None = None
    explanation: str | None = None
    columns: list[str] = []
    rows: list[list[Any]] = []
    row_count: int = 0
    chart: dict[str, Any] | None = None
    excel_url: str | None = None
    tables_used: list[str] = []
    sources: list[dict[str, Any]] = []
    suggestions: list[str] = []
    # Per-request token usage as reported by the provider (B1). None when no
    # provider call reported usage (demo mode, or a provider without accounting).
    usage: dict[str, Any] | None = None
    # B2b: present only when token streaming was requested and at least one
    # answer token arrived. ttft_ms — time to the FIRST ANSWER token.
    timing: dict[str, int] | None = None
