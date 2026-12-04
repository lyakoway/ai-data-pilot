# ADR-009: Envelope encryption для credentials источников (P1.3)

## EN summary

Datasource passwords (PostgreSQL/ClickHouse connections) were stored as
plaintext JSON inside app.db — audit gap G3, confirmed by reading the
sqlite file directly with no key. Fix: envelope encryption in
`app/core/crypto.py` — KEK from env (`APP_KEK_V1`, `APP_KEK_V2` during
rotation; 32 bytes base64), DEK per workspace via HKDF-SHA256(salt=
workspace_id, info="ai-data-pilot/credentials/v1"), AES-256-GCM with a
fresh 12-byte nonce on every seal and AAD = "<ws>:<field>" (second layer
against blob substitution between workspaces). Blob format
`enc:vN:<nonce>:<ct>`. Fail-closed everywhere: no KEK → MissingKekError;
runtime reads of legacy plaintext → error, never a raw secret. Migration
script (`encrypt_credentials.py`): dry-run default, three cases —
plaintext→seal, valid→skip (idempotent), broken→report untouched;
`--rotate` re-seals v1→v2 under both keys. Rotation states covered by
tests (before/during/after). Passwords inevitably live in engine memory
while an engine exists; re-creation re-reads from the sealed blob.
A pre-commit review of the diff itself found and fixed three defects the
first test pass missed (a startup TypeError in the ClickHouse registration,
unsealing defaulted to ws_default for every row, env-registered PostgreSQL
without a workspace); each has a test that fails on it, including one that
boots the whole app.
Rejected: single global KEK (blast radius), plaintext-in-env (no scale,
rotation=restart), Vault/KMS (no infra yet — P2), pynacl/pycryptodome
(cryptography chosen: AEAD+HKDF+de-facto standard).

## Context

Аудит P1.3 (воспроизведено выполнением): `sqlite3 data/app.db` →
`SELECT connection FROM datasources` возвращает пароли клиентов открытым
текстом без какого-либо ключа (G3 из ARCHITECTURE_AUDIT). Любой доступ к
файлу БД (дамп, бэкап, резервная копия dev-машины) = утечка credentials
клиентских БД.

## Decision

Envelope-шифрование в `app/core/crypto.py`:

- **KEK** из env: `APP_KEK_V1` (текущий), `APP_KEK_V2` (на время ротации);
  32 байта base64. Генерация: `crypto.generate_kek()`.
- **DEK per workspace** (b): HKDF-SHA256(KEK, salt=workspace_id,
  info=`b"ai-data-pilot/credentials/v1"`) — блоб одного ws невскрываем
  derivation'ом другого ws.
- **Nonce** (c): `os.urandom(12)` на КАЖДОЕ шифрование (включая refresh и
  ротацию) — два seal одного пароля дают разные блобы (пин-тест).
- **AAD** (d): `<ws_id>:<field_name>` (поле — второй слой поверх DEK-per-ws:
  защита от подмены блоба между ws/полями).
- Формат: `enc:vN:<nonce-b64>:<ct-b64>`, AES-256-GCM.
- **Fail-closed**: нет KEK → `MissingKekError`; runtime-чтение legacy
  plaintext → ошибка (миграция обязательна до первого прод-запуска);
  AAD/шифротекст mismatch → `DecryptionError`. Блоб привязан к workspace
  **строки** (`workspace_id` едет вместе с загруженным meta) — meta без
  workspace не распечатывается вовсе, default-workspace нет.
- **Ротация** (e): `APP_KEK_V1` + `APP_KEK_V2` в env →
  `encrypt_credentials.py --apply --rotate` перешифровывает v1→v2 → V1
  удаляется из env. Блоб v1 без `APP_KEK_V1` → `MissingKekError` (не
  plaintext). Тест на все три состояния (до/во время/после).
- **Engine memory** (h): пароль живёт в памяти engine, пока engine в кеше —
  неизбежно; при пересоздании перечитывается из запечатанного блоба.

## Alternatives (j) — отвергнуто по существу

| Альтернатива | Почему отвергнута |
|---|---|
| Один KEK на всё (без DEK per ws) | blast radius = все ws сразу; компрометация/ротация затрагивает всех |
| Plaintext в env | не масштабируется на N workspace; ротация = рестарт приложения; env часто утекает в дампы процессов |
| Vault/KMS | отложено (P2): нет инфраструктуры и учёток; envelope с KEK-from-env — минимальное изменение, совместимое с будущим KMS (KEK просто начинает приходить оттуда) |
| pynacl / pycryptodome | у cryptography есть и AEAD (AESGCM), и HKDF из коробки, и это де-факто стандарт Python — вторая криптобиблиотека без нужды |
| stdlib-only | в stdlib нет AES-GCM |

Версия `cryptography==46.0.7` запинена (поднято с 44.0.3 по итогам
pip-audit: три advisory, затрагивающие 44.0.3 — subgroup-валидация публичных
ключей, name-constraint bypass, PKCS#7 Bleichenbacher-oracle; для нашего
сценария AES-GCM+HKDF они неэксплуатируемы, но security-критичная
зависимость обновляется без обсуждений). Wheels проверены скачиванием:
macOS `cp39-abi3-macosx_10_9_universal2.whl` и Linux
`cp39-abi3-manylinux2014_x86_64.whl` (abi3 = покрывает py3.9+; Rust-тулчейн
не требуется ни на macOS, ни на Linux). Docker-сборка не прогонялась
(нет Docker на машине аудита), но наличие manylinux-wheel исключает
sdist-сборку в стандартных Linux-образах.
CVE-скан 2026-11-11 (pip-audit -r requirements.txt): для 46.0.7 остаются
2 advisory — оба в X.509-верификаторе (name constraints) и PKCS#7-расшифровке
(SMIME), наш use-case — AESGCM.encrypt/decrypt + HKDF — не затрагивается
ни одним (проверено чтением advisory-текста). Полный upgrade до 49/50 возможен,
но несёт API-риски вне рамки P1.3; регулярный pip-audit — отдельная гигиена
(не входит в P1.4, который посвящён audit log).
Остальные findings (starlette/python-multipart/pypdf/pillow) — вне рамки
этого ADR, отдельный тикет hygiene-апгрейда.

## Pre-commit review (найдено перечитыванием дифа ДО коммита — исправлено здесь же)

Первый набор тестов проходил (15 passed), но работал только с hand-built
meta для `ws_default` — и пропустил три дефекта самого этого дифа. Каждый
исправлен и закрыт тестом, который на дефекте падает:

1. `register_clickhouse` не принимал `workspace_id`, хотя его передают
   startup (`register_clickhouse_playground`) и route → `TypeError` обрывал
   **старт приложения** (lifespan). Тест: `test_app_startup_lifespan_succeeds`
   — поднимает приложение целиком с фейковыми engine.
2. Распечатывание всегда использовало `ws_default`: `get_source_meta` не
   возвращал `workspace_id` строки → у любого другого workspace и у
   playground (`global`) salt/AAD не совпадали → `DecryptionError` на своём
   же пароле. Теперь workspace строки едет вместе с загруженным meta, а meta
   без workspace отказывает fail-closed (без default).
3. `register_env_postgres` не передавал workspace → `TenantContextError` на
   старте при заданном `POSTGRES_URL` (латентно с P0.2). Deployment-level
   источник регистрируется в `ws_default` — то же правило, что backfill
   легаси-строк в P0.2.

Дополнительно: DSN строится через `URL.create` (пароль с `@ : / ? #` больше
не меняет host/port соединения — было f-string-интерполяция); миграция
считает «битым» и не трогает любой malformed `enc:*` (усечённый блоб ранее
запечатывался как будто это пароль); отчёт миграции не печатает значения.

## Consequences

- Регистрация/чтение источников требует KEK в env (register_postgres/
  register_clickhouse также требуют workspace — он salt для HKDF).
- Существующие plaintext-строки: миграция `encrypt_credentials.py`
  (dry-run default, `--apply`); битые блобы — репорт, НЕ трогаются
  (неверный KEK = потеря пароля; решение за оператором).
- KMS/секрет-менеджер для KEK — P2; ротация как регулярная операция — P1.4
  (вместе с audit log, фиксирующим ротации).

## Risks

- Потеря KEK = credentials невосстановимы (by design; бэкап KEK —
  ответственность оператора, задокументировано).
- ClickHouse-playground (демо-источник, workspace `global`) тоже
  шифруется/мигрируется — без KEK демо-источник не подключится (честный
  отказ лучше тихого plaintext).

## Migration strategy

1. Сгенерировать KEK, прописать `APP_KEK_V1` в env (локально — `.env`,
   прод — секрет-хранилище).
2. `python scripts/encrypt_credentials.py` (dry-run) → просмотр →
   `--apply`.
3. Ротация при компрометации: поднять `APP_KEK_V2` → `--apply --rotate` →
   убрать V1.
