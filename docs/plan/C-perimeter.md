# Фаза C — периметр SaaS

C1–C3 делает исполнитель (C2 и C3 — с ревью архитектора). C4–C7 начинаются с
дизайна: архитектор дописывает в карточку раздел «Дизайн» (файлы, функции,
схема), и только потом исполнитель реализует. Все шаги пишутся без API-ключа.
Порядок: C1 → C2 → C3 → (C4, C5, C6, C7 — по остатку сил).

---

## C1. `GET /api/audit` — чтение журнала  ·  `[F]` · S

**Ценность.** Журнал append-only есть, но посмотреть его можно только через
sqlite. Endpoint с tenant-scoping превращает его в инструмент: «кто и когда
удалял источники в этом workspace».

**Факты (чтением, `252d851`).** `audit.list_events(workspace_id, *, limit=100,
action=None, target_id=None)` (`backend/app/audit.py`) уже fail-closed и
ограничивает `limit` сверху (`MAX_LIMIT = 1000`). Роутеры подключаются в
`backend/app/main.py :: create_app` (строки 93–98). Чтения не аудируются —
это осознанно (ADR-010), чтение самого журнала тоже не записывается.

**Файлы (и только они).**
- `backend/app/api/routes/audit.py` — создать
- `backend/app/main.py` — изменить (подключить роутер)
- `backend/tests/test_audit_api.py` — создать
- `docs/ADR-010-append-only-audit-log.md`, `docs/AI_HANDOFF.md` — поправить заявления «нет read API»

**Что сделать.**
1. Новый роутер:
   ```python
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
   ```
2. `main.py`: импорт и `app.include_router(audit.router)` — рядом с остальными.
3. Документы: в ADR-010 (Consequences) добавить строку про endpoint; в
   `AI_HANDOFF.md` убрать «no read API» из перечня ограничений аудита.

**Тесты — `backend/tests/test_audit_api.py`** (заготовки — README §1.2):

| Тест | Проверяет |
|---|---|
| `test_audit_events_are_tenant_scoped` | по событию в A и B; `GET /api/audit` с `HDR_A` → только A, с `HDR_B` → только B |
| `test_unknown_workspace_403` | заголовок с несуществующим workspace → 403 |
| `test_filters_by_action_and_target` | `?action=datasource.created` → только эти события; `?target_id=<id из B>` с `HDR_A` → пусто |
| `test_limit_bounds_are_enforced` | `?limit=0` и `?limit=<MAX_LIMIT + 1>` → 422; `?limit=5` → не больше 5 событий |
| `test_metadata_is_an_object` | у каждого события `metadata` — словарь |
| `test_newest_first` | порядок — по убыванию `id` |

Дымовой тест всех route'ов (шаг A1) после подключения роутера начнёт проверять
и этот endpoint автоматически.

**Критерии готовности.** `pytest tests/test_audit_api.py tests/test_audit.py -q` →
passed; полный набор без падений; в `git status --short` — пять файлов из списка.

**Не делать.** Не добавлять пагинацию, экспорт, аудит чтения, роли.

**Коммит.** Заголовок: `Feat: tenant-scoped audit read API (GET /api/audit)`.

---

## C2. Rate limiting per workspace (G6)  ·  `[F+S]` · M

**Ценность.** Один тенант может исчерпать общую квоту провайдера: бесплатный
эндпоинт отдавал 429 уже при конкурентности 5 (`docs/TRADEOFFS.md` §4). Ограничение
на workspace с честным `Retry-After` закрывает G6 и даёт клиенту предсказуемое
поведение вместо случайных отказов.

**Факты (чтением и grep, `252d851`).** Rate limiting в коде нет (G6 в
`docs/ARCHITECTURE_AUDIT.md` — открыт). LLM-маршруты: `POST /api/chat`,
`POST /api/chat/stream`, `POST /api/scenarios/{id}/run` (после A1). Настройки —
`backend/app/config.py :: Settings`.

**Файлы (и только они).**
- `backend/app/ratelimit.py` — создать
- `backend/app/config.py`, `backend/.env.example` — изменить
- `backend/app/api/routes/chat.py`, `backend/app/api/routes/scenarios.py` — изменить (по одной строке на route)
- `backend/tests/conftest.py` — изменить (autouse-reset)
- `backend/tests/test_ratelimit.py` — создать
- `docs/ADR-012-rate-limiting.md` — создать
- `README.md`, `ARCHITECTURE.md`, `docs/ARCHITECTURE_AUDIT.md` — поправить (G6)

**Что сделать.**

1. `backend/app/ratelimit.py`:
   ```python
   """Per-workspace rate limiting for the LLM routes (G6, ADR-012).

   Token bucket per workspace, in memory: one process = one limiter (not
   distributed, not persisted — a restart resets the buckets). Fail-open: an
   admission control must never be the reason a request fails.
   """
   from __future__ import annotations

   import threading
   import time
   from dataclasses import dataclass

   from fastapi import Depends, HTTPException

   from app import audit
   from app.config import get_settings
   from app.tenancy import TenantContext, require_tenant


   @dataclass
   class _Bucket:
       tokens: float
       updated: float


   class RateLimiter:
       def __init__(self, rate_per_minute: float, burst: int, clock=time.monotonic) -> None:
           self.rate = max(float(rate_per_minute), 0.0) / 60.0  # tokens per second
           self.burst = max(int(burst), 1)
           self._clock = clock
           self._buckets: dict[str, _Bucket] = {}
           self._lock = threading.Lock()

       def allow(self, key: str, cost: float = 1.0) -> tuple[bool, float]:
           """(allowed, retry_after_seconds). rate == 0 disables the limiter."""
           if self.rate <= 0:
               return True, 0.0
           now = self._clock()
           with self._lock:
               b = self._buckets.get(key)
               if b is None:
                   b = _Bucket(float(self.burst), now)
                   self._buckets[key] = b
               b.tokens = min(float(self.burst), b.tokens + (now - b.updated) * self.rate)
               b.updated = now
               if b.tokens >= cost:
                   b.tokens -= cost
                   return True, 0.0
               return False, (cost - b.tokens) / self.rate


   _limiter: RateLimiter | None = None


   def get_limiter() -> RateLimiter:
       global _limiter
       if _limiter is None:
           s = get_settings()
           _limiter = RateLimiter(s.ratelimit_chat_per_minute, s.ratelimit_burst)
       return _limiter


   def reset_for_testing() -> None:
       global _limiter
       _limiter = None


   def require_chat_capacity(ctx: TenantContext = Depends(require_tenant)) -> TenantContext:
       """Drop-in replacement of ``require_tenant`` on the LLM routes."""
       try:
           allowed, retry_after = get_limiter().allow(ctx.workspace_id)
       except Exception:  # noqa: BLE001 — fail-open
           return ctx
       if allowed:
           return ctx
       wait = int(retry_after) + 1
       audit.record("chat.rate_limited", workspace_id=ctx.workspace_id, user_id=ctx.user,
                    status="denied", retry_after_s=wait)
       raise HTTPException(status_code=429, detail="Too many requests, retry later",
                           headers={"Retry-After": str(wait)})
   ```
2. `config.py :: Settings`: `ratelimit_chat_per_minute: float = 30.0`,
   `ratelimit_burst: int = 10`. В `.env.example` — те же два ключа с комментарием
   «0 = выключено; для нагрузочных замеров выключайте».
3. В трёх LLM-route заменить `ctx: TenantContext = Depends(require_tenant)` на
   `Depends(require_chat_capacity)`. Остальные route — без изменений.
4. `backend/tests/conftest.py` — autouse-fixture (иначе лимитер накапливает
   запросы между тестами процесса):
   ```python
   @pytest.fixture(autouse=True)
   def _fresh_rate_limiter():
       from app import ratelimit

       ratelimit.reset_for_testing()
       yield
       ratelimit.reset_for_testing()
   ```
5. `docs/ADR-012-rate-limiting.md` — RU-оригинал + EN summary по образцу ADR-010:
   контекст (G6, замер 429 при c=5), решение (token bucket per workspace,
   fail-open, `Retry-After`, только LLM-маршруты), альтернативы (глобальный лимитер
   на процесс — не защищает соседей; лимит на пользователя — до OIDC пользователей
   нет; лимитирование на reverse-proxy — не знает workspace; Redis/распределённый
   лимитер — инфраструктура без нужды), ограничения (память процесса, сброс при
   рестарте, не защищает от распределённого злоумышленника).
6. README (безопасность и надёжность), ARCHITECTURE (Failure boundaries),
   ARCHITECTURE_AUDIT (строка G6 — «ЗАКРЫТО (C2, ADR-012)»).

**Тесты — `backend/tests/test_ratelimit.py`**:

| Тест | Проверяет |
|---|---|
| `test_burst_then_refill_with_fake_clock` | `RateLimiter(60, 2, clock=fake)`: два `allow` → True; третий → False с `retry_after > 0`; сдвинуть часы на 1 с → True |
| `test_zero_rate_disables` | `RateLimiter(0, 2)` → всегда True |
| `test_keys_are_isolated` | ключ A исчерпан, ключ B пропускается |
| `test_http_429_with_retry_after` | `monkeypatch.setattr(ratelimit, "get_limiter", lambda: RateLimiter(0.001, 2))`; три `POST /api/chat` (demo-модель, один workspace) → 200, 200, 429; у третьего заголовок `Retry-After` ≥ 1; событие `chat.rate_limited` со `status == "denied"` |
| `test_other_workspace_unaffected` | после исчерпания A первый запрос B → 200 |
| `test_limiter_failure_is_fail_open` | `get_limiter` бросает → запрос проходит |

**Доказательство (мутация).** Убрать вызов `audit.record` → красный 4-й тест.
Вернуть `Depends(require_tenant)` на `/api/chat` → красный 4-й тест.

**Критерии готовности.** `pytest tests/test_ratelimit.py -q` → 6 passed; полный
набор без падений. Если после шага какой-то старый тест стал получать 429 —
не менять лимиты: этот тест делает больше 10 запросов в один workspace, и это
надо указать в эскалации.

**Не делать.** Не ограничивать не-LLM route. Не хранить счётчики в БД.
Не возвращать 429 без `Retry-After`.

**Чек-лист ревью (5.4).**
- [ ] Limiter fail-open; недоступность настроек не блокирует запросы.
- [ ] 429 записывается в аудит как `denied`.
- [ ] Старые тесты не правились (кроме autouse-reset в conftest).
- [ ] Заголовок `Retry-After` согласован с `retry_after_s` в аудите.

**Коммит.** Заголовок: `Feat: per-workspace rate limiting for LLM routes (G6, ADR-012)`.

### C2b. Ограничение одновременных LLM-запросов  ·  `[F+S]` · M · опционально

Назначение: не более N одновременных ходов агента на процесс, с коротким
ожиданием и честным `503 + Retry-After`. Делать после C2 и только если D3/D10
показывают upstream-429 при обычной нагрузке. Ловушка — README §1.4 п. 6:
примитив хранится в `app.state.llm_admission`, создаётся в `create_app()`;
dependency — async generator (`yield` внутри `try/finally` с освобождением
слота). Настройки: `max_concurrent_chat: int = 8`, `chat_admission_wait_s: float = 2.0`.
Событие аудита `chat.admission_denied`. Тесты: класс `LlmAdmission` на
`asyncio.gather` (слот, таймаут, освобождение); HTTP — `max_inflight=1`,
`wait=0`, два одновременных запроса через `httpx.AsyncClient(transport=ASGITransport(app))`
→ один 200, один 503. Дизайн перед реализацией подтверждает архитектор.

---

## C3. История запросов (G7)  ·  `[F+S]` · M

**Ценность.** G7 открыт с самого аудита: ответы живут только в SSE-ответе.
История — продуктовая фича и связь «audit-событие ↔ usage ↔ текст хода»,
на которой строится разбор ошибок и стоимости.

**Факты (чтением, `252d851`).** Таблицы `app.db`: `scenarios`, `datasources`,
`feedback`, `documents`, `chunks`, `workspaces`, `audit_log` — истории нет.
`feedback` уже хранит обрезанные тексты вопроса и ответа. Оба chat-route
заканчиваются полным словарём `data` (`chat.py`).

**Предусловие.** B1 слит (в истории сохраняются токены).

**Файлы (и только они).**
- `backend/app/db/app_db.py` — изменить (таблица + 4 функции)
- `backend/app/api/routes/history.py` — создать
- `backend/app/schemas/dto.py` — изменить (`ChatResponse.turn_id`)
- `backend/app/api/routes/chat.py`, `backend/app/main.py` — изменить
- `backend/tests/test_chat_history.py` — создать
- `docs/ADR-011-chat-history.md` — создать

**Что сделать.**
1. Таблица (в строку `DDL` в `app_db.py`):
   ```sql
   CREATE TABLE IF NOT EXISTS chat_turns (
       id            INTEGER PRIMARY KEY AUTOINCREMENT,
       workspace_id  TEXT NOT NULL,
       user_id       TEXT,
       agent         TEXT NOT NULL,
       model         TEXT,
       message       TEXT NOT NULL,
       status        TEXT NOT NULL,
       answer        TEXT,
       response_json TEXT,
       created_at    TEXT NOT NULL
   );
   CREATE INDEX IF NOT EXISTS idx_chat_turns_ws ON chat_turns (workspace_id, id);
   ```
2. Функции в `app_db.py`, все с `require_workspace(workspace_id)` первым делом:
   `save_chat_turn(turn, workspace_id) -> int`; `list_chat_turns(workspace_id,
   limit=50)` (поля `id`, `agent`, `model`, `message[:200]`, `status`,
   `created_at`, новыми сверху); `get_chat_turn(turn_id, workspace_id)` (полная,
   с разобранным `response`); `delete_chat_turn(turn_id, workspace_id) -> bool`.
3. Роутер `backend/app/api/routes/history.py` (`prefix="/api/history"`):
   `GET ""` (`limit: int = Query(50, ge=1, le=200)`), `GET "/{turn_id}"`,
   `DELETE "/{turn_id}"` (чужой/неизвестный → 404; аудит `history.deleted`,
   отказ — `denied`). Подключить в `main.py`.
4. Запись в обоих chat-route — после хода, до ответа:
   `await asyncio.to_thread(_save_turn, ctx, body, msg, data)`; `_save_turn`
   берёт `json.dumps` от `data` без `sources[*]["full_text"]`, завёрнут в
   `try/except Exception` с `logging.getLogger("app.history").warning(...)`
   — сбой истории не ломает чат. `data["turn_id"] = <id>`.
   Неудавшийся ход (ветка `except` в route) сохраняется со `status="error"`,
   `answer=None`, но только если `data` не получено — если получено, пишется оно.
5. `ChatResponse`: `turn_id: int | None = None`.
6. `docs/ADR-011-chat-history.md`: контекст (G7), решение (app.db, per workspace,
   полные ходы без `full_text` источников), пределы (без retention и квота в v1;
   тексты вопросов и ответов хранятся в app.db открыто — как `feedback`),
   альтернативы (отдельное хранилище, только идентификаторы, только клиентское
   состояние).

**Тесты — `backend/tests/test_chat_history.py`**:

| Тест | Проверяет |
|---|---|
| `test_chat_turn_is_saved` | `POST /api/chat` (demo-модель) → в ответе `turn_id` — число; `GET /api/history` → одна строка с `agent`, `model`, `status` |
| `test_history_is_tenant_scoped` | ход A: список B пуст; `GET`/`DELETE` по id с `HDR_B` → 404; `GET` с `HDR_A` → 200 и в `response` есть `steps` |
| `test_failed_turn_is_saved` | агент бросает → 500; строка со `status == "error"`, `answer is None` |
| `test_stream_route_saves_turn` | `/api/chat/stream` → в `done` есть `turn_id`; он есть в истории |
| `test_history_delete_is_audited` | удаление → `history.deleted` со `status == "ok"`; чужой id → `denied` |
| `test_history_write_failure_does_not_break_chat` | `save_chat_turn` бросает → чат отвечает 200 |

**Доказательство (мутация).** Убрать фильтр `AND workspace_id = :ws` из
`get_chat_turn` → красный 2-й тест.

**Критерии готовости.** `pytest tests/test_chat_history.py -q` → 6 passed;
полный набор без падений.

**Чек-лист ревью (5.4).**
- [ ] Все четыре функции начинают с `require_workspace`; читающие — с `WHERE workspace_id`.
- [ ] `full_text` источников в историю не попадает.
- [ ] Сбой записи истории не меняет ответ чата.
- [ ] Мутация из карточки краснит указанный тест.

**Коммит.** Заголовок: `Feat: per-workspace chat history (G7, ADR-011)`.

---

## C4. Hash-chain для audit log  ·  `[S→F+S]` · M · опционально

**Ценность.** Append-only держится на триггерах, но владелец файла может их
сбросить и переписать журнал без следов. Hash-chain превращает «нельзя изменить
через SQL» в «изменение заметно» — проверяемой верификацией.

**Факты (чтением, `252d851`).** ADR-010, Risks: «владелец файла может дропнуть
триггеры; hash-chain закрывает обнаружением, не предотвращением». Вставка идёт
через `eng.begin()` (`audit.py :: record`), транзакция откладывается до первого
DML — `SELECT` последнего хеша и `INSERT` из двух подключений могут
переплестись.

**Требования к дизайну (задание архитектору).**
1. Колонки `prev_hash`, `row_hash` (nullable), добавляются через
   `app_db._ensure_column`. Существующие строки остаются без хешей — «доцепь»;
   цепочка начинается с первой хешируемой строки.
2. `row_hash = sha256(prev_hash ‖ canonical_json(ts, workspace_id, user_id,
   action, target_type, target_id, status, metadata))`; `prev_hash` — `row_hash`
   предыдущей строки по `id` (для первой — 64 нуля). Канонический JSON
   фиксируется (отсортированные ключи, `ensure_ascii=False`, разделители без пробелов).
3. Чтение цепочки и вставка — в **одной** транзакции `BEGIN IMMEDIATE`
   (иначе гонка двух писателей). Как именно получить `BEGIN IMMEDIATE` через
   текущий SQLAlchemy-engine, — решение архитектора; оно должно быть
   подтверждено тестом на конкурентную запись.
4. `audit.verify_chain() -> {"ok": bool, "checked": int, "first_hashed_id": int | None,
   "broken_ids": [...]}`; CLI `scripts/audit_verify.py` печатает результат и
   возвращает код 1 при `ok=False`.
5. fail-open записи сохраняется: если хеш посчитать не удалось, событие всё равно
   записывается (без хеша) и попадает в предупреждение в лог.

**Критерии приёмки дизайна.** В карточку дописан раздел «Дизайн» с файлами,
функциями и точным SQL; перечислены тесты: чистый журнал верифицируется ·
изменение строки (триггеры сняты) обнаруживается · удаление средней строки
обнаруживается · усечение хвоста **не** обнаруживается (написано прямо) ·
8 потоков пишут одновременно — цепочка цела · строки до цепочки не мешают.

**Коммит (после реализации).** Заголовок: `Feat: hash chain for the audit log (ADR-010)`.

---

## C5. OIDC + RBAC (ADR-006)  ·  `[S→F+S]` · L · опционально

**Ценность.** Самое крупное «не реализовано» в README: workspace выбирается
заголовком, пользователей нет, `user_id` в аудите пуст. Реализация по уже
принятому ADR-006 закрывает G5 до конца.

**Факты (чтением, `252d851`).** `backend/app/tenancy.py`: `require_tenant` —
единственная точка разрешения workspace; `TenantContext(user=None, origin=…)`.
ADR-006: внешний OIDC-провайдер, RS256 через JWKS, маппинг пользователь →
workspace в своей БД, 4 роли, `AUTH_MODE=dev|oidc`. ADR-010, Risks: до OIDC нужно
решить, как хранить `user_id` в append-only таблице.

**Требования к дизайну (задание архитектору).**
1. Настройки: `auth_mode`, `oidc_issuer_url`, `oidc_audience` (+ при необходимости
   `oidc_jwks_url`), `auth_user_hmac_key`. Старт: `auth_mode=oidc` без
   обязательных настроек — отказ; `auth_mode=dev` в `production` — отказ.
2. `app/auth.py`: JWKS-кэш (TTL, `kid`), проверка подписи, `exp` (допуск 60 с),
   `iss`, `aud`; любая ошибка → 401 (fail-closed, не open).
3. `workspace_members(workspace_id, user_id, role)`; роли и матрица — из ADR-006.
4. `require_tenant` в режиме oidc: `sub` → членства; `X-Workspace-Id` должен быть
   среди них, иначе 403; `TenantContext(user=<псевдоним>, origin="oidc")`.
5. `require_role(*roles)` на изменяющие route (источники, документы, сценарии):
   `viewer` получает 403 на запись. Чтение журнала и истории — любая роль.
6. **Псевдонимизация `user_id`** — решение архитектора: предложение по умолчанию
   `v1:<HMAC-SHA256(auth_user_hmac_key, sub)>[:32]`; ротация без `UPDATE`
   в append-only журнале описана явно.
7. API-ключи — вне рамок шага (написать в ADR-006 как отложенное).

**Критерии приёмки дизайна.** Все тесты идут без сети: JWKS подменяется,
токены подписываются локально сгенерированным RSA-ключом. Перечислены тесты:
валидный токен → 200, в аудите `user_id` заполнен · просроченный → 401 · чужая
`aud`/`iss` → 401 · не член workspace → 403 · `viewer` удаляет источник → 403
и событие `denied` · режим `dev` не изменился ни на байт (весь набор зелёный
без правок тестов).

**Коммит (после реализации).** Заголовок: `Feat: OIDC authn + workspace RBAC (ADR-006)`.

---

## C6. Фоновые jobs: `document_ingest` (ADR-005)  ·  `[S→F+S]` · L · опционально

**Ценность.** G9: загрузка документа (parse → chunk → embed) выполняется внутри
HTTP-запроса и держит воркер. ADR-005 принят, но ничего не реализовано.

**Факты (чтением, `252d851`).** `backend/app/api/routes/documents.py :: upload_document`
— весь пайплайн синхронно. ADR-005 предполагает PostgreSQL `SKIP LOCKED`; на
SQLite его нет — очередь должна опираться на один писатель в одном процессе.

**Требования к дизайну (задание архитектору).**
1. Таблицы `jobs`, `job_steps` по ADR-005 (статусы `queued → running →
   succeeded | failed | cancelled`, `heartbeat_at`, `cancel_requested`).
2. Воркер — задача asyncio внутри процесса приложения (пуск в `lifespan`),
   без внешних компонентов. Захват задания — один атомарный `UPDATE`.
3. `POST /api/documents` при включённых jobs: сохраняет файл и строку
   `documents.status = 'queued'`, отвечает сразу. Прогресс — статус в
   `GET /api/documents`; SSE-события job'а не обязательны.
4. Восстановление: `running` без heartbeat дольше TTL → `queued` при старте.
5. Отмена — флагом, проверяется между шагами.
6. Аудит `job.started` / `job.succeeded` / `job.failed` / `job.cancelled`.
7. Режим `JOBS_ENABLED=false` сохраняет сегодняшний синхронный путь — все
   существующие тесты остаются зелёными без правок.

**Критерии приёмки дизайна.** Тесты: upload отвечает `queued` до завершения
обработки · `process_once()` доводит до `ready`, чанки записаны · «убитый»
воркер (job остался `running`, heartbeat устарел) → при старте перезапущен и
завершён · отмена между шагами · чужой workspace не видит job (404).

**Коммит (после реализации).** Заголовок: `Feat: background document_ingest job (G9, ADR-005)`.

---

## C7. PostgreSQL + RLS для app.db (ADR-003)  ·  `[S]` · L · только по остатку сил

**Почему последним.** Для портфолио LLM-инженера это не дифференциатор, а самый
рискованный шаг: `app_db.py`, `audit.py`, `datasources.py` полны SQLite-специфики
(`INSERT OR REPLACE`, `PRAGMA table_info`, триггеры, `AUTOINCREMENT`), а locally
проверить нечем — Docker и `psql` отсутствуют (проверено). Любая ошибка будет
видна только в CI.

**Если делать.** Интеграционные тесты — только в GitHub Actions с сервисным
контейнером PostgreSQL (`services: postgres`), локально — `skip`. Первый же
коммит — CI-фреймворк с пустой миграцией, и только потом таблицы по одной.
Критерий приёмки из ADR-003 — «тенант A не видит Б» на уровне БД при
забытом `SET LOCAL`. Дизайн и порядок — целиком задача архитектора.
