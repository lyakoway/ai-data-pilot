# ADR-010: Append-only audit log (P1.4)

## EN summary

Deleting a datasource left **zero persistent rows**: app.db had no audit
table, the only logging was two ephemeral stderr lines, Langfuse covers LLM
operations only (opt-in, external, not append-only). Fix: `audit_log` in
app.db — INSERT-only by schema (SQLite triggers abort UPDATE, DELETE and
`INSERT OR REPLACE`/upsert on an existing id, for every connection, not just
the app's); tenant-scoped and fail-closed (`record()`/`list_events()` refuse
a missing workspace); no secrets and no content by construction
(password/secret/token-like keys and sealed blobs → `[REDACTED]`, strings
over 200 chars dropped — a prompt/answer/document cannot be parked there by
accident); fail-open for infrastructure (a failed INSERT is logged, never
surfaced to the user — the opposite trade-off from ADR-009, rationale below),
strict for caller bugs. Write points: datasource create/delete (denied
attempts included), document upload/delete, chat completed/error (no prompt,
answer or SQL), workspace deletion, credential seal/rotate, failed unseal.
`user_id` stays NULL until OIDC (ADR-006) — the field is already plumbed.
Stated limits: the DB-file owner can still DROP TABLE/TRIGGER (SQLite has no
roles); no tamper-evidence chain yet; retention unbounded until P2; reads,
startup seeding, scenarios/feedback CRUD and aborted SSE streams are not
audited. Rejected: structured-logs-only (ephemeral), Langfuse-as-audit
(disableable, external, not append-only), app-level INSERT-only convention
(untestable as an invariant), a separate audit DB file (split ops for no
gain before the PostgreSQL move).

## Context

Аудит P1.4 (воспроизведено выполнением до написания кода):

- `DELETE /api/datasources/{id}` → строка metadata удалена, csv-таблица
  удалена из per-tenant файла — и **ни одного персистентного следа**.
  Таблицы app.db на момент аудита: `scenarios`, `datasources`, `feedback`,
  `documents`, `chunks`, `workspaces` — таблицы аудита нет.
- Весь logging приложения — 2 вызова (`tenancy.py`: dev-fallback warning,
  `app_db.py`: info о миграции) в stderr: переживают рестарт? нет; фильтр по
  tenant? нет; структура? нет.
- uvicorn access log — строка в stdout, без workspace/актора/статуса.
- Langfuse — только LLM-операции, opt-in, внешний сервис, не append-only.

Следствие: на вопросы «кто и когда удалил источник X», «была ли попытка
доступа к чужому объекту», «когда потерялся KEK» ответить нечем.

**Нумерация gap.** В `ARCHITECTURE_AUDIT.md` этому пробелу номера не было
(P0-строка roadmap'a упоминает «audit-log скелет»; §7 п.5 SAAS-дока —
`audit_log` таблицу). В задании на P1.4 он назван «G4», но в
ARCHITECTURE_AUDIT **G4 — это глобальный RAG-корпус** (закрыт в P0.2,
`test_rag_retrieval_never_crosses_workspaces`). Чтобы след не двоился, пробел
зарегистрирован в ARCHITECTURE_AUDIT как **G10** и закрыт этим ADR.

## Decision

### Схема (`app/audit.py`, создаётся в `app_db._init_db`)

```sql
CREATE TABLE audit_log (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    ts           TEXT NOT NULL,              -- UTC, микросекунды
    workspace_id TEXT NOT NULL,
    user_id      TEXT,                       -- NULL до OIDC (ADR-006)
    action       TEXT NOT NULL,              -- 'datasource.deleted', …
    target_type  TEXT, target_id TEXT,
    status       TEXT NOT NULL DEFAULT 'ok' CHECK (status IN ('ok','error','denied')),
    metadata     TEXT NOT NULL DEFAULT '{}'  -- JSON после redact()
);
```

`denied` заложен сразу: «попытались, отказано» — событие безопасности, а не
ошибка. С RBAC (P1.6) он станет основным.

### Append-only — инвариант в схеме, не в дисциплине

Три триггера: `BEFORE UPDATE` → `RAISE(ABORT)`, `BEFORE DELETE` →
`RAISE(ABORT)`, `BEFORE INSERT … WHEN EXISTS(id = NEW.id)` → `RAISE(ABORT)`.
Третий нужен потому, что `INSERT OR REPLACE` удаляет конфликтующую строку,
**не вызывая DELETE-триггеры** (если не включён `recursive_triggers`) —
замена блокируется до того, как начнётся. upsert (`ON CONFLICT DO UPDATE`)
также проходит через `BEFORE INSERT`.

Почему триггеры, а не только «приложение вызывает лишь INSERT»: соглашение
нельзя проверить тестом как инвариант, и оно не связывает ни скрипт, ни
ручной `sqlite3`. Триггер связывает всех. Уровень приложения дублирует его
публичным API из одного метода записи (`record()`).

**Честная граница.** SQLite не имеет ролей: владелец файла может выполнить
`DROP TRIGGER`/`DROP TABLE`. «Append-only» здесь означает «не переписывается
через SQL из любого подключения», а не «защищено от владельца БД».
Tamper-evidence (хеш-цепочка строк) — отдельный шаг, см. Consequences.

### Tenant-scoped и fail-closed

`record()` и `list_events()` требуют `workspace_id` («тенант--less» событий
не существует); листинг фильтруется по workspace первым условием.

### Без секретов и без содержимого — конструктивно

`redact()` (рекурсивно): значения ключей `password|passwd|pwd|secret|token|
api_?key|authorization|cookie|credential|private_?key|access_?key|refresh_?key`
→ `[REDACTED]`; запечатанные блобы `enc:vN:` → `[REDACTED]`; строки длиннее
200 символов → `[omitted: N chars]` (не префикс — целиком). Точки записи
дополнительно передают только идентификаторы, счётчики и тайминги: имя файла
не пишется (только расширение), текст исключения не пишется (только тип),
промпт/ответ/SQL не пишутся никогда.

### Fail-open для инфраструктуры, строгость к вызывающему

`record()` глотает и логирует ошибку БД (disk full, нет таблицы) и возвращает
`None` — пользовательский запрос не должен падать из-за аудита. Это
**противоположность** ADR-009, где отказ обязателен: там ошибка защищает
секрет, здесь поломка аудита лишь теряет событие, а упавший запрос терял бы
работу пользователя. Ошибка вызывающего (нет workspace, неизвестный status)
— исключение до обращения к БД. В async-путях (chat) запись идёт через
`asyncio.to_thread`: занятый writer-lock SQLite не блокирует event loop.

### Точки записи

| Событие | Где | Когда | metadata |
|---|---|---|---|
| `datasource.created` | `api/routes/datasources.py` | upload csv/xlsx, postgres, clickhouse | `kind`; нет KEK → `status=error`, `reason=kek_missing` (HTTP 503 вместо 500) |
| `datasource.deleted` | там же | своё удаление — `ok`; чужой/неизвестный id — `denied` | — |
| `document.uploaded` | `api/routes/documents.py` | загрузка завершена — `ok`; парсинг упал — `error` | `ext`, `size_bytes`, `page_count`, `chunk_count` |
| `document.deleted` | там же | своё — `ok`; чужой — `denied` | `ext` |
| `chat.completed` / `chat.error` | `api/routes/chat.py` (`/chat`, `/chat/stream`) | после хода; исключение → `chat.error` | `final_status`, `duration_ms`, `iterations`, `datasource_id`, `stream`, `origin`; для исключения — тип |
| `workspace.deleted` | `scripts/delete_workspace.py --apply` | после транзакции metadata; сбой → `error` | `via=cli`, счётчики строк и файлов |
| `credentials.sealed` / `.rotated` | `scripts/encrypt_credentials.py --apply` | на каждую изменённую строку | `from_version`, `to_version` |
| `credentials.unseal_failed` | там же (битые блобы) и `db/datasources.py` (построение engine) | `MissingKekError` / `DecryptionError` | тип ошибки |

Уровень API — потому что только там известен «кто» (`TenantContext.user`
сегодня `None`, после OIDC — `sub`; точки записи менять не придётся).
Dry-run скриптов ничего не записывают.

**Что сознательно НЕ аудируется** (перечислено, чтобы не выдавать за
покрытие): чтение (GET); стартовое seeding (`ridego`, ClickHouse playground,
`POSTGRES_URL`-источник — конфигурация, выполняется на каждом старте);
CRUD сценариев и feedback; оборванные клиентом SSE-потоки.

## Alternatives — отвергнуто по существу

| Альтернатива | Почему отвергнута |
|---|---|
| Только structured logs (stderr/uvicorn) | эфемерны, не запрашиваются по tenant, нет инварианта append-only |
| Langfuse как аудит | opt-in (может быть выключен), внешний SaaS, не append-only, ориентирован на LLM-операции; остаётся инструментом observability |
| Внешний audit-сервис / SIEM | нет инфраструктуры; таблица — source of truth, экспорт поверх — позже |
| «Приложение только INSERT» без триггеров | соглашение, а не инвариант: не связывает скрипты и ручной SQL, не проверяется тестом |
| Отдельный файл audit.db | изоляция от writer-lock app.db, но два бэкапа и две точки отказа; пересмотреть при переезде на PostgreSQL (ADR-003) |
| Hash-chain сразу | даёт tamper-evidence, но это отдельный дизайн (порядок при конкурентных записях, ротация ключа цепочки); после базового инварианта |

## Consequences

- Каждый аудируемый запрос — один маленький INSERT в app.db (~мс). SQLite
  сериализует писателей: аудит делит writer-lock с соседними операциями.
- `delete_workspace` **не** трогает `audit_log`: след удалённого workspace
  переживает его самого (только id и счётчики — ни имён, ни содержимого).
- Retention не ограничен до P2. Удаление строк — сознательная операция
  оператора: снять триггер → удалить → вернуть триггер; должна быть
  залогирована снаружи (сама операция удаления строк аудита в аудит не
  попадает — это и есть её след).
- Чтение журнала — `GET /api/audit` (C1): tenant-scoped, fail-closed,
  фильтры по `action`/`target_id`, `limit ≤ MAX_LIMIT`. Чтение (включая
  чтение самого журнала) в аудит не пишется — см. «сознательно НЕ
  аудируется» выше.
- Миграция не нужна: `_init_db` создаёт таблицу и триггеры при каждом старте
  (`IF NOT EXISTS`).
- При переезде на PostgreSQL (P1.5) триггеры заменяются `REVOKE UPDATE,
  DELETE ON audit_log` + отдельная роль для записи; семантика сохраняется.

## Risks

- **Fail-open теряет события молча** (только warning-лог). Митигация: на
  каждую точку записи есть тест, утверждающий наличие строки; алерт на
  warning-лог — P2.
- **Шум `denied`**: авторизованный tenant может генерировать их произвольно
  (в своём workspace). Ограничивается rate limiting (P1c).
- **`user_id` после OIDC — персональные данные** при append-only: до P1.6
  нужно решить форму хранения (псевдонимизация `sub` ключом, который можно
  ротировать без UPDATE) — требование на ADR-006.
- **Владелец файла может дропнуть триггеры** — задокументированная граница;
  hash-chain закрывает обнаружением, не предотвращением.

## Verification

Все числа — из фактического прогона (2026-12-05), а не ожидаемые:

- `tests/test_audit.py` — 20 passed; полный набор — 361 passed, 0 failed.
- Доказательство нетавтологичности: те же 20 тестов against дерево P1.3 +
  только `app/audit.py` и его DDL-хук (ни одной точки записи) → 11 failed,
  9 passed. Красные — ровно 11 тестов на write points, зелёные — 9 тестов
  самого модуля (схема, redaction, fail-open, tenancy).
- Схемный инвариант проверен сырым `sqlite3` (не через приложение):
  UPDATE, DELETE, `INSERT OR REPLACE`, `INSERT OR IGNORE`, upsert
  `ON CONFLICT DO UPDATE`, `UPDATE OR REPLACE|IGNORE` — каждый отказывает
  с `IntegrityError: … append-only`, строка не меняется.
