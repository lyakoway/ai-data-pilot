# ADR-012: Rate limiting per workspace на LLM-маршрутах

Дата: 2026-12-30 · Статус: принято (C2) · Контекст: gap G6 из `docs/ARCHITECTURE_AUDIT.md`

## EN summary

Per-workspace token-bucket rate limiting on the three LLM routes
(`POST /api/chat`, `POST /api/chat/stream`, `POST /api/scenarios/{id}/run`):
30 requests/minute + burst 10 by default (env `RATELIMIT_CHAT_PER_MINUTE`,
`RATELIMIT_BURST`; `0` disables). In-memory, one process = one limiter.
Refusals answer `429` with an honest `Retry-After` and land in the audit log
as `chat.rate_limited` / `denied`. The limiter is fail-open: if the admission
control itself breaks, requests pass — an outage of the guard must not cost
the user their work (the opposite trade-off from the credential layer's
fail-closed, ADR-009).

## Context

Gap G6: rate limiting отсутствует. Наш замер: бесплатный эндпоинт Z.ai отдаёт
429 уже при конкурентности 5 (`docs/TRADEOFFS.md` §4) — один тенант может
исчерпать общую квоту провайдера, и соседям придётся ждать восстановления.
До OIDC (ADR-006) единственная доступная единица изоляции — workspace.

## Decision

- **Token bucket per workspace** (`app/ratelimit.py`): refill `rate/60`
  токенов в секунду, burst — мгновенный запас. Ключ — `ctx.workspace_id`;
  `require_chat_capacity` — drop-in замена `require_tenant` как dependency
  (тот же `TenantContext` на выходе; рабочее пространство резолвится как
  раньше, лимитер не знает про заголовки).
- **Только LLM-маршруты.** Остальные (списки, файлы, экспорт, документы,
  feedback) не ограничиваются: они дешёвые и не тратят квоту провайдера.
- **Fail-open.** Любое исключение внутри admission-контроля → запрос проходит.
- **Отказ честный:** `429` + `Retry-After` (ceil до секунды) + audit-событие
  `chat.rate_limited` со `status="denied"` и `retry_after_s`.
- **Настройки** — `Settings.ratelimit_chat_per_minute` (30.0),
  `Settings.ratelimit_burst` (10); `0` выключает лимитер (нагрузочные
  замеры D3/D10 идут с `RATELIMIT_CHAT_PER_MINUTE=0`).

## Alternatives — отвергнуто по существу

| Альтернатива | Почему отвергнута |
|---|---|
| Глобальный лимитер на процесс | не защищает соседей: один шумный тенант по-прежнему съедает общий лимит |
| Лимит на пользователя | пользователей нет до OIDC (ADR-006); workspace — сегодняшняя единица изоляции |
| Rate limiting на reverse-proxy | nginx не знает про workspace (заголовок — dev-механика приложения) |
| Redis/распределённый лимитер | вторая инфраструктурная зависимость без нужды: один процесс = один лимитер; пересмотреть при горизонтальном масштабировании |
| Считать только реальные LLM-вызовы внутри агента | зависимость «ответ → уже потраченные токены» не ограничивает входящий поток; лимит на входе проще и предсказуемее |

## Consequences

- В памяти процесса: `dict[workspace_id → bucket]` растёт с числом
  workspace'ов (для SaaS-масштаба — пересмотр с PostgreSQL-миграцией,
  ADR-003); рестарт сбрасывает корзины — клиент получает «ранее» доступ.
- Лимитер не распределён: несколько процессов (uvicorn workers) имеют
  независимые корзины — фактический лимит ×N. Сейчас один worker.
- Старые тесты защищены: `conftest.py` сбрасывает лимитер до/после каждого
  теста (иначе burst одного теста истощал бы следующий).
- Порог 30/min выбран с запасом против замеренного 429 при c=5 на free
  endpoint: лимит — защита соседей, а не квота; тонкая настройка — решение
  владельца после D3/D10.

## Risks

- **Распределённый злоумышленник** не ограничен (in-memory, per-process) —
  честная граница, снимается переездом на PostgreSQL + общий store.
- **Взрыв памяти**: произвольное число ключей; масштаб — десятки workspace.
- **Fail-open** означает: сломанный лимитер не виден клиенту — только в логах.
