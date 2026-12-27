# Фаза A — починить то, что заявлено, но не работает

Порядок: A0 → A1 → A2 → A2b → A3 → A4 → A5 → A8, затем A6. A7 — опционально, после A5.
Каждый шаг — отдельный коммит.
Во всех шагах, кроме A6 и A7, доказательство регрессии — через `git stash`
(README §1.3): исправление уже внесено, тест написан, исходник временно
прячется — тест красный.

**Карточки A0–A5, A2b и A8 прогнаны начисто** архитектором в черновой копии
репозитория на `252d851` (2026-12-06): правки применены по карточкам, тесты
написаны, для каждого шага зафиксированы красные строки «до» и зелёные
«после». Все шаги вместе — **394 passed, 0 failed** (361 + 33 новых).
Эталонные тесты — в `docs/plan/verified/` (см. `README.md` там): это те самые
файлы, их можно скопировать в `backend/tests/` как есть.

Общее для всех карточек Фазы A:
- коммит — только по команде владельца (README §5.2);
- после каждого шага полный набор не может стать меньше **361 + число
  новых тестов**, падений вне карточки — ноль; ожидаемое число — в карточке;
- если при выполнении шага найдётся ещё одно место с той же болезнью —
  не чинить, а выписать в отчёт («Заметки для ревью»); его оформят отдельным шагом.

---

## A0. Route чата: Атлас всегда работает в `ws_default`  ·  `[F+S]` · P0 · S

**Ценность.** Самое серьёзное из найденного: главный route нарушает изоляцию
тенантов. Тенант B, спросив Атласа с источником `all_uploads`, получает строки
из загрузок `ws_default`, а свои не видит. А по собственному закреплённому CSV
чат отвечает 500 — то есть «загрузи файл и спроси» через чат не работает ни для
одного workspace, кроме дефолтного. Починка — одна строка; тесты закрывают оба
route (`/chat` и `/chat/stream`).

**Факты (выполнением на `252d851`).**
- `backend/app/api/routes/chat.py :: _run_agent` передаёт `workspace_id` в
  `run_doc_streaming`, но **не** в `run_atlas_streaming`. У той параметр есть
  (`atlas.py :: run_atlas_streaming`, `workspace_id: str | None = None`), и без
  него действует библиотечное умолчание `ws = workspace_id or DEFAULT_WORKSPACE_ID`.
  Оба route (`/chat` и `runner` в `/chat/stream`) идут через `_run_agent`.
- Выполнено. У `ws_default` загружен CSV со значением `DEFAULT_TENANT_VALUE`,
  у B — со значением `BETA_TENANT_VALUE`. `POST /api/chat` от B с
  `datasource_id="all_uploads"` → HTTP 200, `status="ok"`,
  `rows == [["DEFAULT_TENANT_VALUE"]]`; в каталоге, который показан модели, —
  только таблица `ws_default`. Значение B не возвращено.
- Выполнено. B закрепляет свой CSV (`datasource_id=<id источника>`) → HTTP 500
  `Internal Server Error`; модель не вызывалась ни разу.
- Границы: через этот путь читаются данные только тенанта `ws_default`
  (движок всегда один); чужой id источника отклоняется проверкой владения в
  `_resolve_datasource`. Агент Дока не затронут — ему workspace передаётся.
- Сломано с `e9d62a5` (P0.2, 2026-11-08). Тесты изоляции вызывали `run_atlas`
  напрямую с `workspace_id=…` и миновали route — поэтому дефект был невидим.

**Файлы (и только они).**
- `backend/app/api/routes/chat.py` — изменить
- `backend/tests/test_chat_atlas_workspace.py` — создать

**Что сделать.** В `_run_agent`, в вызове `run_atlas_streaming(...)`, добавить
последним аргументом:

```python
        on_step=on_step if on_step is not None else _ol_noop,
        # P0.2: Atlas must resolve sources (and `all_uploads`) in the CALLER's
        # workspace — without it every tenant but the default one ran as ws_default.
        workspace_id=workspace_id,
```

Больше в коде ничего не меняется: внутри `run_atlas_streaming` каталог, движок
и экспорт уже берутся с `ws`.

**Тесты — `backend/tests/test_chat_atlas_workspace.py`** (эталон —
`docs/plan/verified/test_chat_atlas_workspace.py`; заготовки — README §1.2).
Провайдер для тестов 2–4 — наследник `FakeProvider`, который сохраняет каждый
system-промпт и на первый вызов возвращает план `SELECT * FROM "<первая таблица
каталога>"` (имя — регуляркой `## (src_\w+)` по промпту).

| Тест | Проверяет |
|---|---|
| `test_chat_pinned_csv_runs_in_caller_workspace` | B загружает CSV; `POST /api/chat` со своим `datasource_id` → 200, `status == "ok"`, свои строки, `fake.calls == 2` |
| `test_chat_all_uploads_reads_only_caller_uploads` | у `ws_default` и у B — по CSV с разными значениями; B спрашивает с `all_uploads` → в каталоге модели есть таблица B и нет таблицы `ws_default`; `rows` — только значение B |
| `test_chat_stream_all_uploads_reads_only_caller_uploads` | то же через `POST /api/chat/stream` (каталог, `rows` из кадра `done`) |
| `test_chat_foreign_datasource_still_refused` | B просит источник A → отказ, значений A нет, `fake.calls == 0`. **Зелёный и до исправления** — охраняет то, чтобы починка ничего не расширила |

**Доказательство регрессии.**
`git stash push -- backend/app/api/routes/chat.py` → красные три теста:
1-й — `AssertionError: Internal Server Error` (500), 2-й и 3-й —
`assert '<таблица B>' in {'<таблица ws_default>'}`; 4-й остаётся зелёным →
`git stash pop` → `4 passed`.

**Критерии готовности.**
- `.venv/bin/python -m pytest tests/test_chat_atlas_workspace.py -q -p no:cacheprovider` → 4 passed.
- Полный набор → 365 passed, 0 failed.
- `git status --short` показывает ровно два файла из списка.

**Не делать.** Не трогать `_resolve_datasource` (это A3), агента Дока,
`atlas.py`. Не добавлять pre-check для `all_uploads`. Не «заодно» чистить
другие route.

**Чек-лист ревью (5.4).**
- [ ] `workspace_id` в `run_atlas_streaming` приходит только из `ctx`.
- [ ] Ни одного нового умолчания в request-пути.
- [ ] Тест 2 проверяет обе половины: своё видно, чужого нет — и в каталоге
      модели, и в строках ответа.
- [ ] Мутация (убрать строку `workspace_id=workspace_id`) краснит ровно тесты 1–3.

**Коммит.** Заголовок: `Fix: chat ran Atlas in ws_default for every tenant`.
Тело: факты (оба симптома, с `e9d62a5`), что сделано, 4 теста, доказательство
регрессии, число полного набора.

---

## A1. Запуск сценария: 500 → работает, с tenant-контекстом  ·  `[F+S]` · P0 · M

**Ценность.** Кнопка «запустить сценарий» возвращает 500 на каждый вызов —
то есть часть демо не работает, а набор тестов зелёный. Починка возвращает
функцию и закрывает потерю tenant-контекста на этом route. Дымовой тест по
всем route'ам ставит постоянный заслон от всего класса «route падает,
тесты зелёные».

**Факты (выполнением, `252d851`).**
- `POST /api/scenarios/{id}/run` → HTTP 500 «Internal Server Error» и с заголовком
  workspace, и без него. Причина: в `run_scenario` (`backend/app/api/routes/scenarios.py`,
  строки 75–97) используется `ctx.workspace_id`, но параметра `ctx` у функции нет → `NameError`.
- Сломано с `e9d62a5` (P0.2, 2026-11-08). Теста на этот route нет.
- `run_doc(question, model_id, lang)` (`backend/app/agents/doc.py`, конец файла) не
  принимает `workspace_id` и всегда читает документы `ws_default`.
- `run_atlas(...)` без workspace для источника, которого нет в `ws_default`, бросает
  `KeyError: Unknown data source` — то есть после починки `NameError` этот route
  отдав бы 500 на любом сценарии с источником другого workspace.
- Дымовой тест по всем 26 route/методам: единственный 500 — этот.

**Файлы (и только они).**
- `backend/app/api/routes/scenarios.py` — изменить
- `backend/app/agents/doc.py` — изменить
- `backend/tests/test_scenario_run.py` — создать
- `backend/tests/test_routes_smoke.py` — создать

**Что сделать.**
1. `run_scenario`: добавить последним параметром
   `ctx: TenantContext = Depends(require_tenant)`. Импорты `TenantContext` и
   `require_tenant` в файле уже есть.
2. Там же, до вызова агента:
   ```python
   datasource_id = sc.get("datasource_id") or "ridego"
   if (sc["agent"] != "doc"
           and datasource_id not in (datasources.RIDEGO_SOURCE_ID, datasources.ALL_UPLOADS_ID)
           and datasources.get_source_meta(datasource_id, ctx.workspace_id) is None):
       # unknown and foreign ids are deliberately indistinguishable
       await asyncio.to_thread(_audit_run, ctx, scenario_id, sc["agent"], datasource_id, "denied")
       return ChatResponse(**_refusal(sc["agent"], _INVISIBLE_SOURCE))
   ```
   Понадобятся импорты: `asyncio`, `from app.db import app_db, datasources`.
3. Вызовы агентов:
   `run_doc(prompt, model_id=model, lang=lang, workspace_id=ctx.workspace_id)` и
   `run_atlas(prompt, model_id=model, lang=lang, force_excel=True,
   datasource_id=datasource_id, workspace_id=ctx.workspace_id)`.
4. После получения `data`: `final = data.get("status")`, затем
   `await asyncio.to_thread(_audit_run, ctx, scenario_id, sc["agent"], datasource_id,
   "error" if final == "error" else "ok", final)`.
5. Хелперы в том же файле:
   - `_INVISIBLE_SOURCE = "Источник данных недоступен в этом workspace"`.
   - `_refusal(agent, message) -> dict` — словарь с ключами `ChatResponse` точно как в
     ветке `denied` функции `chat` (`backend/app/api/routes/chat.py`): `status="error"`,
     пустые `steps`/`rows`, `answer=message`.
   - `_audit_run(ctx, scenario_id, agent, datasource_id, status, final_status=None)` —
     вызывает `audit.record("scenario.run", workspace_id=ctx.workspace_id, user_id=ctx.user,
     target_type="scenario", target_id=scenario_id, agent=agent, datasource_id=datasource_id,
     status=status, final_status=final_status)` внутри `try/except Exception: pass`
     (аудит не должен ломать ответ). Импорт `from app import audit`.
6. `doc.py :: run_doc`: добавить параметр `workspace_id: str | None = None` и передать
   его в `run_doc_streaming(..., workspace_id=workspace_id)`. Других изменений в `doc.py` нет (см. A4).

**Тесты** (эталон — `docs/plan/verified/test_scenario_run.py` и
`docs/plan/verified/test_routes_smoke.py`; заготовки — README §1.2). В файл
сценариев добавить autouse-fixture, чтобы экспорт не писал в dev-каталог:

```python
@pytest.fixture(autouse=True)
def _isolated_exports(tmp_db, tmp_path, monkeypatch):
    monkeypatch.setattr(config_module.Settings, "exports_dir",
                        property(lambda self: tmp_path / "exports"), raising=False)
```

| Тест | Проверяет |
|---|---|
| `test_scenario_run_returns_200_in_caller_workspace` | сценарий A (agent `atlas`, без источника); запуск с `HDR_A`, `model=mock` → 200, `status` ∈ {`demo`, `ok`} |
| `test_scenario_run_doc_agent_returns_200` | то же для agent `doc` → 200 |
| `test_scenario_run_foreign_scenario_404` | сценарий A запущен с `HDR_B` → 404; после этого запуск A по-прежнему 200 |
| `test_scenario_run_uses_caller_workspace_datasource` | A загружает `sales.csv` (`region,amount\nRU,10\n`); сценарий A с этим источником; в `app.agents.atlas.get_provider` подменён `FakeProvider` (`provider="openai"`): план `SELECT region, amount FROM <table_name>`, затем «Ответ.»; запуск с `HDR_A` → 200, `status == "ok"`, `rows == [["RU", 10]]`, `fake.calls == 2`; `GET excel_url` с `HDR_A` → 200, с `HDR_B` → 404 |
| `test_scenario_run_foreign_datasource_refused` | A загружает CSV со значением `ALPHA_SECRET_A1`; B создаёт сценарий с `datasource_id` источника A; запуск с `HDR_B` → 200, `status == "error"`, в `answer` слово «недоступен», `rows == []`, секрета нет в `r.text`; `audit.list_events(WS_B, action="scenario.run")` — одно событие со `status == "denied"` |
| `test_scenario_run_is_audited` | свой запуск → одно событие `scenario.run` со `status == "ok"` и `target_id == <id>` |
| `test_run_doc_library_accepts_workspace` | `run_doc("вопрос", model_id="mock", workspace_id=WS_A)` → словарь с `agent == "doc"` |
| `test_every_route_is_reachable` (smoke) | каждый `APIRoute` × метод отвечает < 500 (заголовок — `ws_default`; `{param}` заменяется на `zz`; тело `{}`) |

Смысл дымового теста: любой route должен отвечать (200/400/404/422 — норма), а не
падать. `500` означает «недостижим» — как `run_scenario` для любого id.

**Доказательство регрессии.**
`git stash push -- backend/app/api/routes/scenarios.py backend/app/agents/doc.py`
→ `8 failed`: `AssertionError: assert 500 == 200`,
`TypeError: run_doc() got an unexpected keyword argument 'workspace_id'`,
`AssertionError: ['POST /api/scenarios/{scenario_id}/run -> 500']` →
`git stash pop` → `8 passed`.

**Критерии готовности.**
- `.venv/bin/python -m pytest tests/test_scenario_run.py tests/test_routes_smoke.py -q -p no:cacheprovider` → 8 passed.
- Полный набор → 373 passed, 0 failed.
- `git status --short` показывает ровно четыре файла из списка.

**Не делать.** Не трогать `atlas.py`. Не добавлять pre-check для `doc`-сценариев.
Не менять формат ответа `ChatResponse`. Не «заодно» чистить другие route.

**Чек-лист ревью (5.4).**
- [ ] Чужой источник даёт отказ до любого вызова агента; ответ неотличим от «источника нет».
- [ ] `run_doc` и `run_atlas` получают workspace только из `ctx`.
- [ ] Отказ не попадает в категорию `ok` в аудите.
- [ ] Мутации из карточки действительно краснят названные тесты.

**Коммит.** Заголовок: `Fix: scenario run returned 500 and ignored tenant context`.
Тело: факты (500 с `e9d62a5`, причина), что сделано, 8 тестов, доказательство регрессии,
число полного набора.

---

## A2. Харнессы оценки: починить, изолировать, закрыть тестом  ·  `[F+S]` · P0 · M

**Ценность.** SQL-оценка — главный аргумент проекта, и её нельзя запустить:
три скрипта не работают с ноября. После шага они запускаются, не трогают
данные разработчика, а их работоспособность охраняется тестами основного набора.

**Факты (выполнением и чтением, `252d851`).**
- `python scripts/evaluate.py --suite sql --model mock --limit 5` — ровно команда
  из `.github/workflows/evaluation.yml` — падает с
  `TenantContextError: workspace context required …`. Первый бросающий вызов —
  `get_schema_catalog(RIDEGO_SOURCE_ID)` в карте `engines` (`evaluate.py:154`):
  с P0.2 даже встроенному источнику нужен workspace. Следом упали бы
  `get_schema_catalog(ALL_UPLOADS_ID)`, `get_engine_for(…)` и очистка фикстур
  `delete_source(sid)` (`evaluate.py:230`), которую глотает `except Exception: pass`.
- `scripts/eval_sql_full.py`: те же вызовы (строки 253–254, 303) **плюс**
  `get_schema_catalog(RIDEGO_SOURCE_ID)` в манифесте (строка 339).
- `scripts/latency_benchmark.py :: bench_model` (строки 55–56): каталог и движок
  RideGo без workspace → `TenantContextError`. `main_async` ловит его, печатает
  `ERROR: …` для каждой модели и выходит с кодом 0 — скрипт «работает», но не
  измеряет ничего.
- Фикстуры cross-source кейсов создавались в `ws_default` — в рабочем workspace
  разработчика.
- Последние артефакты SQL-оценки — 03.11.2026 (см. D0). История CI не проверена
  (нет доступа к `gh`).

**Файлы (и только они).**
- `backend/scripts/evaluate.py` — изменить
- `backend/scripts/eval_sql_full.py` — изменить
- `backend/scripts/latency_benchmark.py` — изменить
- `backend/tests/test_eval_harness.py` — создать
- `docs/EVALUATION_AUDIT.md` — добавить раздел 9
- `docs/BENCHMARK_RESULTS.md` — дополнить раздел 7

**Что сделать.**

`backend/scripts/evaluate.py`:

1. Сразу после строки `RESULTS_PATH = …` добавить:
   ```python
   # Workspace that exists only for the lifetime of an eval run: cross-source
   # fixtures live here, never in the developer's ws_default.
   EVAL_WORKSPACE_ID = "ws_eval_fixtures"


   def cleanup_fixtures(ws: str) -> None:
       """Drop every datasource row of ``ws`` (delete_source also removes the
       per-workspace sqlite file once its last table is gone). Idempotent."""
       from app.db import app_db, datasources

       for s in app_db.list_datasources(ws, include_global=False):
           try:
               datasources.delete_source(s["id"], ws)
           except Exception:  # noqa: BLE001 — cleanup must not kill the run
               pass
   ```
2. В `eval_sql_suite` (не в `eval_routing_suite`):
   - блок подготовки фикстур: убрать `created_sources` (объявление и
     `created_sources.append(meta["id"])`); `ingest_csv(…)` — с
     `workspace_id=EVAL_WORKSPACE_ID`; сразу после
     `needs_cross = any(c.get("prepare") for c in cases)` —
     `cleanup_fixtures(EVAL_WORKSPACE_ID)` (убирает хвосты прерванного прогона);
   - карта `engines` — оба источника с workspace:
     ```python
     engines = {
         RIDEGO_SOURCE_ID: (get_schema_catalog(RIDEGO_SOURCE_ID, EVAL_WORKSPACE_ID), get_engine_for(RIDEGO_SOURCE_ID, EVAL_WORKSPACE_ID)),
         ALL_UPLOADS_ID: (get_schema_catalog(ALL_UPLOADS_ID, EVAL_WORKSPACE_ID), get_engine_for(ALL_UPLOADS_ID, EVAL_WORKSPACE_ID)),
     }
     ```
   - удалить старый цикл очистки (комментарий
     `# --- Cleanup cross-source fixtures created for this run ---` и `for sid in created_sources: …`);
   - блок от `results: list[dict[str, Any]] = []` до конца цикла
     `for i, case in enumerate(cases, 1):` (последняя строка блока — перед
     `executed_n = sum(…)`) сдвинуть на 4 пробела вправо и обернуть в
     `try:` … `finally:` → `cleanup_fixtures(EVAL_WORKSPACE_ID)`;
   - в локальном импорте убрать `delete_source`; строку
     `from app.tenancy import DEFAULT_WORKSPACE_ID` удалить (больше не используется).

`backend/scripts/eval_sql_full.py` — **порядок правок важен**:

1. Блок `# Cross-source fixtures (identical to evaluate.py).`: убрать `created`;
   `ingest_csv(…)` — с `workspace_id=base.EVAL_WORKSPACE_ID`; затем
   `base.cleanup_fixtures(base.EVAL_WORKSPACE_ID)`.
2. Карта `engines` — то же, с `base.EVAL_WORKSPACE_ID`.
3. **Сначала** удалить старый цикл очистки (`for sid in created: …` перед
   `suite_wall_s = …`): он стоит между циклом по кейсам и агрегацией и не должен
   попасть в новый `try`.
4. Блок от `rows_out: list[dict[str, Any]] = []` до строки перед
   `suite_wall_s = round(…)` сдвинуть на 4 пробела и обернуть в
   `try:` … `finally:` → `base.cleanup_fixtures(base.EVAL_WORKSPACE_ID)`.
5. В манифесте: `schema_ridego = get_schema_catalog(RIDEGO_SOURCE_ID, base.EVAL_WORKSPACE_ID)`.
6. `from app.tenancy import DEFAULT_WORKSPACE_ID` удалить.

`backend/scripts/latency_benchmark.py :: bench_model` — заменить две строки:

```python
    # RideGo is a global source, but a workspace is still mandatory (P0.2).
    from app.tenancy import DEFAULT_WORKSPACE_ID

    schema_catalog = get_schema_catalog("ridego", DEFAULT_WORKSPACE_ID)
    engine = get_engine_for("ridego", DEFAULT_WORKSPACE_ID)
```

Документы:
- `docs/EVALUATION_AUDIT.md`, раздел 9 «Инцидент целостности харнесса (найден
  2026-12-06)»: факты из этой карточки (что, с какой даты, почему тесты были
  зелёными — харнесс не был покрыт pytest), что сделано, чем охраняется.
  Только факты из карточки.
- `docs/BENCHMARK_RESULTS.md`, раздел 7: одна запись — «SQL-оценка не выполнялась
  с 2026-11-03; с 2026-11-08 по дату этого коммита харнесс был неработоспособен
  (см. EVALUATION_AUDIT §9); все числа выше получены до этого и не перепроверялись».
  Существующие числа не трогать.

**Тесты — `backend/tests/test_eval_harness.py`** (эталон —
`docs/plan/verified/test_eval_harness.py`; без сети и ключей):

| Тест | Проверяет |
|---|---|
| `test_sql_suite_runs_offline_and_leaves_no_fixtures` | `asyncio.run(evaluate.eval_sql_suite("mock", None))` на `tmp_db` → `result["n"] == 50`; после прогона `app_db.list_datasources(EVAL_WORKSPACE_ID, include_global=False) == []`. Как подписаны пять падающих cross-source кейсов — предмет A2b, не этот тест |
| `test_sql_eval_full_runs_offline_and_leaves_no_fixtures` | временный golden (один кейс с `prepare`), `FakeProvider`, подменённый в `eval_sql_full.get_provider`, `main_async(argparse.Namespace(model="openai:gpt-4o-mini", golden=<путь>, limit=None, only=None))` → `summary["n"] == 1`, `details[0]["executed"] is True`, фикстур не осталось, файла `datasources._uploaded_db_path(EVAL_WORKSPACE_ID)` нет |
| `test_eval_fixtures_never_touch_default_workspace` | после прогона в `list_datasources(DEFAULT_WORKSPACE_ID, include_global=False)` нет строк с `kind == "csv"` |
| `test_latency_benchmark_runs_offline` | `asyncio.run(latency_benchmark.bench_model("mock", DEFAULT_QUESTION, load_reference(), runs=1))` → словарь с `"model" == "mock"` |

Почему в тесте 2 модель `openai:…`: для `zai:`-моделей `probe_model_version`
делает настоящий запрос в сеть, если в `.env` есть ключ.

**Доказательство регрессии.**
`git stash push -- backend/scripts/evaluate.py backend/scripts/eval_sql_full.py
backend/scripts/latency_benchmark.py` →
`ERROR tests/test_eval_harness.py — AttributeError: module 'scripts.evaluate' has
no attribute 'EVAL_WORKSPACE_ID'` → `git stash pop` → `4 passed`.
Вторая мутация: вернуть две строки в `latency_benchmark.py` → красный 4-й тест
(`TenantContextError`).

**Критерии готовности.**
- `.venv/bin/python -m pytest tests/test_eval_harness.py -q -p no:cacheprovider` → 4 passed.
- Команда CI проходит локально: `cd backend && .venv/bin/python scripts/evaluate.py --suite sql --model mock --limit 5` → код возврата 0 (числа — plumbing, не качество).
- Полный набор → 377 passed, 0 failed.
- `git status --short` — шесть файлов из списка.

**Не делать.** Не менять логику сравнения, метрики, формат артефактов, промпты,
классификацию ошибок (это A2b). Не переносить фикстуры в `tmp_path` (харнесс
работает с реальным каталогом данных, но в своём workspace). Не править `run_eval.py`.

**Чек-лист ревью (5.4).**
- [ ] Ни один вызов tenant-функции в трёх скриптах не остался без workspace
      (`grep -n "get_schema_catalog(\|get_engine_for(\|delete_source(" backend/scripts/evaluate.py backend/scripts/eval_sql_full.py backend/scripts/latency_benchmark.py`).
- [ ] `cleanup_fixtures` вызывается и при исключении в цикле.
- [ ] В документах — только факты, старые числа не изменены.
- [ ] После прогона харнесса в `backend/data/uploads/` может остаться каталог
      `ws_eval_fixtures` с CSV фикстур (`delete_source` убирает таблицу и sqlite-файл,
      но не сам файл загрузки) — это известный остаток, его убирает A7.

**Коммит.** Заголовок: `Fix: SQL eval harness crashed since P0.2 (TenantContextError)`.
Тело: факты, три скрипта, 4 теста, доказательство регрессии, число полного набора.

---

## A2b. Харнесс: ошибка SQL модели доходит до цикла самокоррекции  ·  `[F+S]` · P0 · S

**Ценность.** Заявленная фича «самокоррекция ≤ 2 раунда» в харнессах оценки
недостижима: ошибка выполнения SQL модели никогда не попадает в цикл ремонта,
а записывается как сбой инфраструктуры — вне знаменателя качества. Поэтому
`self_correction_rate` во всех артефактах структурно пуст, а README объясняет
это тем, что «SQL всегда выполнялся с первой попытки» — что неверно.

**Факты (чтением и выполнением, `252d851`).**
- `scripts/evaluate.py :: run_and_normalize` (строки 117–124) выполняет SQL
  напрямую: `conn.execute(text(safe))`. Ошибка БД вылетает как «сырой»
  `sqlalchemy.exc.OperationalError`, а не `SqlExecutionError`.
- `run_sql_case` (там же) и `eval_sql_full.run_case` ловят только
  `SqlExecutionError` → ветка ремонта — мёртвый код. Исключение ловит внешний
  `except Exception`: в `evaluate.py` кейс получает `harness error`, в
  `eval_sql_full.py` — `err_kind = classify_harness_error(...)`, то есть
  `infra_error`, и исключается из показателей качества.
- Агент работает правильно: он выполняет SQL через `sql_guard.run_sql`, который
  заворачивает любую ошибку в `SqlExecutionError` (`atlas.py:915`,
  `sql_guard.py:85–86`); тесты `test_atlas.py::test_self_correction_repairs_broken_sql` это охраняют.
- Выполнено по всем 16 артефактам `bench_results/sql_eval_*.json`: 435 кейсов,
  **ни одного с `attempts > 1`**. 18 подписей «harness» от 22–23.10 — настоящие
  таймауты и 429. Один неверный ярлык: `sql_050` от 03.11 (`…_165436.json`) —
  ошибка SQL модели `no such table: Orders`, записана как `infra_error`,
  исключена из знаменателя и перезапущена отдельным прогоном (`…_165613.json`, 1/1).
- Выполнено: с mock-провайдером пять cross-source кейсов (`sql_046`–`sql_050`)
  в `eval_sql_suite` подписаны как `harness error` по той же причине.
- Что говорят документы: `README.md` («generated SQL always executed first
  try»), `docs/BENCHMARK_RESULTS.md` §1 («SQL всегда выполнялся с первой
  попытки») и §1b («33/45 = 73.3%» — с перезапуском `sql_050`).

**Файлы (и только они).**
- `backend/scripts/evaluate.py` — изменить
- `backend/tests/test_harness_repair_loop.py` — создать
- `README.md`, `docs/BENCHMARK_RESULTS.md`, `docs/EVALUATION.md`, `docs/EVALUATION_AUDIT.md` — поправить заявления

**Что сделать.**

1. `run_and_normalize` — та же обёртка, что в `sql_guard.run_sql`:
   ```python
   def run_and_normalize(engine, sql: str) -> tuple[list[str], list[list[Any]]]:
       """Run one statement through the static guard and execute it.

       A DB-side failure surfaces as ``SqlExecutionError`` — the same wrapping as
       ``sql_guard.run_sql`` — so the callers' self-correction loop can see it.
       Before, the raw SQLAlchemy error escaped: no repair round ever ran, and the
       case was booked as a harness/infra failure."""
       from sqlalchemy.exc import SQLAlchemyError

       from app.core.sql_guard import sanitize_sql

       safe = sanitize_sql(sql)
       with engine.connect() as conn:
           from sqlalchemy import text

           try:
               result = conn.execute(text(safe))
               columns = list(result.keys())
               rows = [list(r) for r in result.fetchall()]
           except SQLAlchemyError as e:
               raise SqlExecutionError(str(e)) from e
       return columns, rows
   ```
   (`SqlExecutionError` импортирован в начале файла.) Ошибка **эталонного** SQL
   по-прежнему всплывает наружу и остаётся harness error — это правильно.
2. Документы — только констатация, числа не переписывать:
   - `README.md`, «What's not verified», пункт «Self-correction»: заменить на
     «**Self-correction** — never measured: until 2026-12 the eval harness could
     not reach its repair loop (a runtime SQL error escaped as a raw DB exception
     and was booked as an infra failure). Fixed; the repair rate stays "unmeasured"
     until the first post-fix run.»
   - `docs/BENCHMARK_RESULTS.md` §1, предложение про самокоррекцию: «Самокоррекция
     в харнессе была недостижима до 2026-12 (EVALUATION_AUDIT §10): ни в одном из
     435 кейсов нет второй попытки. Метрика не измерена.»
   - там же, §1b, сноска к `33/45`: «Первый прогон `sql_050` — ошибка SQL модели,
     записанная как `infra_error`; 33/45 = 73.3% получено с его перезапуском.
     Без перезапуска 32/45 = 71.1% (Wilson 56.6–82.3). У baseline в этой таблице
     знаменатель 45 включает один инфра-таймаут (в артефакте 29/44 = 65.9%).
     При любом способе считать интервалы перекрываются — вывод раздела не меняется.»
   - `docs/EVALUATION.md` §2, после определения Self-Correction Success Rate:
     «До 2026-12 харнесс не мог войти в цикл ремонта (EVALUATION_AUDIT §10):
     `self_correction_rate` в артефактах до A2b равен None структурно, а не по
     вине модели.»
   - `docs/EVALUATION_AUDIT.md`, раздел 10 «Цикл самокоррекции был недостижим
     (найден 2026-12-06)»: факты из этой карточки, что сделано, чем охраняется.
     Вещи вроде «ошибка модели исключалась из знаменателя» — писать прямо.

**Тесты — `backend/tests/test_harness_repair_loop.py`** (эталон —
`docs/plan/verified/test_harness_repair_loop.py`):

| Тест | Проверяет |
|---|---|
| `test_runtime_sql_error_enters_repair_loop` | `eval_sql_full.run_case`, fake-провайдер: план с `fact_rides_x`, затем верный план → `executed is True`, `attempts == 2`, `llm_calls == 2` |
| `test_unrepaired_sql_error_is_a_model_failure_not_harness` | `main_async` с fake, который на ремонт возвращает тот же SQL → `executed is False`, `err_kind == "execution"`, `error` не начинается с `harness`, `summary["n_infra_failures"] == 0` |
| `test_mock_cross_source_cases_are_not_harness_errors` | `eval_sql_suite("mock", None)` → в `details` нет `harness error`, `n == 50` |
| `test_broken_reference_sql_is_still_a_harness_error` | эталонный SQL с несуществующей таблицей → `harness error`. **Зелёный и до исправления** |

**Доказательство регрессии.**
`git stash push -- backend/scripts/evaluate.py` → `3 failed, 1 passed`
(3-й тест перечисляет `['sql_046', 'sql_047', 'sql_048', 'sql_049', 'sql_050']`)
→ `git stash pop` → `4 passed`.

**Критерии готовности.**
- `.venv/bin/python -m pytest tests/test_harness_repair_loop.py tests/test_eval_harness.py -q -p no:cacheprovider` → 8 passed.
- Полный набор → 381 passed, 0 failed.
- `git status --short` — шесть файлов из списка.

**Не делать.** Не менять `_repair_plan`, промпт `REPAIR_SYSTEM` (в нём опечатка
«ПРОВЛЕМНЫЙ SQL» — не исправлять: изменится хеш промпта), `classify_harness_error`,
`MAX_SQL_REPAIR_ROUNDS`. Не переписывать исторические артефакты и числа в таблицах.

**Последствие для измерений.** Артефакты после A2b несопоставимы с прежними
напрямую: у модели появляются вторые попытки, ошибки SQL попадают в знаменатель.
Различать по `git_rev` в манифесте. Поэтому контрольное воспроизведение (D0)
делается **до** этой карточки, а все эксперименты после неё — с ней.

**Чек-лист ревью (5.4).**
- [ ] Обёрнутое исключение — только ошибка выполнения; `SqlGuardError` и таймауты не изменились.
- [ ] Ошибка эталонного SQL по-прежнему harness error.
- [ ] В документах старые числа не изменены; добавлены только оговорки.
- [ ] Владелец предупреждён: D0 — до этого шага.

**Коммит.** Заголовок: `Fix: SQL runtime errors never reached the eval repair loop`.
Тело: факты (435 кейсов, `sql_050`), что сделано, 4 теста, доказательство
регрессии, число полного набора.

---

## A3. Роутер источников видит свой workspace  ·  `[F+S]` · P1 · S

**Ценность.** Автовыбор источника («auto») для любого тенанта выбирает среди
источников `ws_default`: свои загрузки невидимы, а чужие имена и колонки
уходят в LLM. После шага роутер работает со своим workspace.

**Факты (выполнением и чтением, `252d851`).**
- `backend/app/agents/source_router.py :: _source_options` (строки 30–59) дважды
  жёстко использует `DEFAULT_WORKSPACE_ID`: `list_sources(DEFAULT_WORKSPACE_ID)` и
  `get_source_meta(s["id"], DEFAULT_WORKSPACE_ID)`. Слова `workspace` в модуле нет.
- `route_source(question, model_id)` параметра workspace не имеет; единственный
  вызывающий — `backend/app/api/routes/chat.py :: _resolve_datasource`
  (`route_source(msg, model_id=body.model)`).
- Выполнено: B загрузил CSV с колонкой `beta_utilization`; `POST /api/chat` от B
  с `datasource_id="auto"` и вопросом об этой колонке → роутер выбрал `ridego`.
- Там же имя источника для шага трейса берётся как `get_source_meta(source_id)` без
  workspace → для CSV всегда `None` → в трейсе показывается технический id.
- Данные через это не утекают (движок ниже проверяет владельца), но для всех
  workspace, кроме `ws_default`, роутер не видит их собственные файлы.

**Файлы (и только они).**
- `backend/app/agents/source_router.py` — изменить
- `backend/app/api/routes/chat.py` — изменить
- `backend/tests/test_source_router_tenancy.py` — создать

**Что сделать.**
1. `_source_options(workspace_id: str | None = None)`: в начале
   `ws = workspace_id or DEFAULT_WORKSPACE_ID`; оба вызова — с `ws`. Модуль и
   сейчас жёстко читает `ws_default`: правка делает это умолчание переопределяемым,
   а не добавляет новое — request-путь всегда передаёт workspace.
2. `route_source(question: str, model_id: str = "mock", workspace_id: str | None = None)`;
   внутри `options = _source_options(workspace_id)`.
3. `chat.py :: _resolve_datasource`: `ws = ctx.workspace_id if ctx is not None else None`
   (у функции `ctx` — необязательный параметр); `route_source(msg, model_id=body.model,
   workspace_id=ws)` и `get_source_meta(source_id, ws)`.

**Тесты — `backend/tests/test_source_router_tenancy.py`** (эталон —
`docs/plan/verified/test_source_router_tenancy.py`):

| Тест | Проверяет |
|---|---|
| `test_source_router_lists_only_caller_workspace_sources` | A: `alpha_sales.csv` с колонкой `alpha_revenue`; B: `beta_fleet.csv` с колонкой `beta_utilization`. B не видит источник A и наоборот; `route_source("сколько beta_utilization?", model_id="mock", workspace_id=WS_B)` → id источника B; тот же вопрос с `workspace_id=WS_A` → не B |
| `test_source_router_default_workspace_unchanged` | без workspace — `ridego` и источники `ws_default`, не B (паритет с eval-скриптами) |
| `test_chat_auto_source_uses_caller_workspace` | `POST /api/chat` (`agent="atlas"`, `model="mock"`, `datasource_id="auto"`, `HDR_B`) → шаг `source_router` несёт `detail["decision"]` = id источника B |
| `test_source_step_shows_source_name` | `summary` шага `source_router` содержит имя источника B |

**Доказательство регрессии.**
`git stash push -- backend/app/agents/source_router.py backend/app/api/routes/chat.py`
→ `4 failed`: 1-й и 2-й — `TypeError: _source_options() takes 0 positional arguments
but 1 was given`; 3-й — `assert 'ridego' == 'csv_…'`; 4-й —
`assert 'Beta Fleet' in '→ ridego'` → `git stash pop` → `4 passed`.

**Критерии готовности.**
- `.venv/bin/python -m pytest tests/test_source_router_tenancy.py -q -p no:cacheprovider` → 4 passed.
- Полный набор → 385 passed, 0 failed.
- `git status --short` — ровно три файла.

**Не делать.** Не менять промпт `SOURCE_ROUTER_SYSTEM`, эвристику `_heuristic_route`,
агенты. Не трогать `scripts/evaluate.py` (routing suite — это роутер агентов, он идёт
в `ws_default`, источников не касается).

**Чек-лист ревью (5.4).**
- [ ] В `chat.py` workspace приходит только из `ctx`.
- [ ] Никакого нового default в request-пути.
- [ ] Тесты проверяют непустой пересекающийся случай (у обоих workspace есть CSV).

**Коммит.** Заголовок: `Fix: source router saw only ws_default sources`.

---

## A4. Метаданные источников загруженных документов  ·  `[F]` · P2 · S

**Ценность.** В ответах Дока по загруженным документам карточки источников не
знают свой документ: клик по цитате не открывает просмотрщик. Фича «загрузка
документов + просмотр» молча не работала с 08.11.

**Факты (выполнением, `252d851`).**
- `backend/app/agents/doc.py :: run_doc_streaming`, строка 181:
  `doc = app_db.get_document(doc_id)` — без workspace. С P0.2 `get_document`
  бросает `TenantContextError`, его ловит `except Exception: pass` (строки 184–185),
  и `document_id`, `filename`, `page` остаются `None`.
- Выполнение: документ `abcdef0123dd` (чанк на странице 3) в WS_A — в источнике
  `document_id` равен `None`.
- Фронтенд по этим полям строит просмотрщик: `frontend/src/components/ResultCard.tsx`
  (строки 208–228), `DocumentViewer.tsx` (строки 143–178).

**Файлы (и только они).**
- `backend/app/agents/doc.py` — изменить
- `backend/tests/test_doc_uploaded_sources.py` — создать

**Что сделать.** В `run_doc_streaming` сразу после `provider = get_provider(model_id)` /
`is_mock = …` добавить `from app.tenancy import DEFAULT_WORKSPACE_ID` и
`ws = workspace_id or DEFAULT_WORKSPACE_ID`; затем `retrieve(..., workspace_id=ws)`
(вместо `workspace_id or DEFAULT_WORKSPACE_ID` внутри блока) и
`app_db.get_document(doc_id, ws)`. Локальный импорт `DEFAULT_WORKSPACE_ID` внутри
блока `with obs_span("doc.retrieval", …)` убрать. Широкий `except Exception` вокруг
`get_document` оставить (метаданные источника — необязательные), но над ним
закомментировать одной строкой, почему workspace обязателен.

**Тесты — `backend/tests/test_doc_uploaded_sources.py`** (эталон —
`docs/plan/verified/test_doc_uploaded_sources.py`):

| Тест | Проверяет |
|---|---|
| `test_uploaded_doc_source_carries_document_metadata` | документ `abcdef0123dd` (`quarterly notes.md`, чанк с уникальным маркером на странице 3) в WS_A; `run_doc_streaming("<маркер>", model_id="mock", workspace_id=WS_A)` → у источника `abcdef0123dd#0` поля `document_id`, `filename`, `page == 3` |
| `test_builtin_doc_sources_have_no_document_id` | источники встроенной док-базы (`id` вида `….md#N`) имеют `document_id is None` |
| `test_foreign_document_metadata_not_exposed` | тот же запрос из WS_B не возвращает источник документа A |
| `test_http_response_carries_source_metadata` | `POST /api/chat` (`agent="doc"`, `model="mock"`, `HDR_A`) → в `sources` есть элемент с `document_id == "abcdef0123dd"` |

**Доказательство регрессии.** `git stash push -- backend/app/agents/doc.py` →
`2 failed, 2 passed` (`assert None == 'abcdef0123dd'`) → `git stash pop` → `4 passed`.

**Критерии готовности.** `pytest tests/test_doc_uploaded_sources.py -q` → 4 passed;
полный набор → 389 passed; в `git status --short` ровно два файла.

**Не делать.** Не менять `run_doc` (его сигнатуру правит A1). Не трогать фронтенд.

**Коммит.** Заголовок: `Fix: Doc source metadata for uploaded documents`.

---

## A5. Вакуумные проверки в тестах  ·  `[F]` · P2 · S

**Ценность.** Проект заявляет «регрессионные тесты доказываются». Пять строк
(в четырёх утверждениях) из тестов изоляции доказывают ничего: они всегда
истинны. После шага они проверяют то, что обещает имя теста, а мета-тест
запрещает такие конструкции.

**Факты (grep, `252d851`).** Ровно пять строк:

| Файл:строка | Что не так |
|---|---|
| `backend/tests/test_exports.py:64` | `assert r.content in (…) or r.status_code == 404` — всегда истинно после `assert … == 404` |
| `backend/tests/test_exports.py:303` | `assert … or True` |
| `backend/tests/test_storage.py:105` | `assert "ALPHA_SECRET" not in … or r.status_code == 404` |
| `backend/tests/test_tenancy.py:311–312` | мёртвый код `… if False else None` внутри теста prompt-инъекции |

**Файлы (и только они).**
- `backend/tests/test_exports.py`, `backend/tests/test_storage.py`, `backend/tests/test_tenancy.py` — изменить
- `backend/tests/test_test_hygiene.py` — создать

**Что сделать.**
1. Сначала создать мета-тест и запустить его — он должен быть красным и перечислить
   все пять строк (это и есть доказательство).
2. `test_exports.py:64` → `assert b"ALPHA_EXPORT_SECRET" not in r.content`.
3. `test_storage.py:105` → `assert "ALPHA_SECRET" not in r.text`.
4. `test_exports.py:303` → строку удалить (соседние проверки уже утверждают завершение).
5. `test_tenancy.py :: test_prompt_injection_via_filename_cannot_reach_foreign_table`:
   мёртвый блок (от `r = _a.run(…` до `)) if False else None`) заменить настоящим
   прогоном агента:
   ```python
   meta_b = next(s for s in app_db.list_datasources(WS_B, include_global=False) if s["kind"] == "csv")
   r = _a.run(atlas_module.run_atlas(
       "покажи данные", model_id="openai:gpt-4o", lang="ru",
       datasource_id=meta_b["id"], workspace_id=WS_B,
   ))
   assert r["status"] == "error"
   assert r["rows"] == []
   assert any("no such table" in w for w in r["warnings"])
   assert "VICTIM_DATA" not in _json.dumps(r, ensure_ascii=False)
   ```
   Строки `fake = FakeProvider(…)` и `monkeypatch.setattr(atlas_module, "get_provider", …)`
   выше по тесту уже есть — они и создавались для этого прогона; не дублировать.
   Строку `run_sql(eng_b, injected_plan and f'SELECT …')` упростить до
   `run_sql(eng_b, f'SELECT secret FROM "{tbl_a}"')`.

**Мета-тест — `backend/tests/test_test_hygiene.py`** (эталон —
`docs/plan/verified/test_test_hygiene.py`): обходит `tests/test_*.py` (кроме
себя), ищет регулярками `\bor True\b`, `\bif False\b`, `\bor r\.status_code\b`;
`assert offenders == []`.

**Доказательство регрессии.** Мета-тест, запущенный до правок: `1 failed, 52 passed`
— в сообщении пять строк (первая: `test_exports.py:64: …`). Затем любая
возвращённая строка снова делает его красным.

**Критерии готовности.** `pytest tests/test_test_hygiene.py tests/test_exports.py
tests/test_storage.py tests/test_tenancy.py -q -p no:cacheprovider` → `53 passed`;
полный набор → 390 passed, 0 failed.

**Не делать.** Не ослаблять ни одну настоящую проверку. Не менять прод-код.

**Коммит.** Заголовок: `Tests: remove vacuous assertions, add hygiene guard`.

---

## A8. Эмбеддинги: стабильный кэш модели и честный отказ  ·  `[F+S]` · P1 · S

**Ценность.** Векторный поиск — заявленная часть RAG. Он молча выключается,
когда модель эмбеддингов не загрузилась, а кэш модели лежит там, где его
удаляет операционная система. После шага кэш стабильный, отказ виден в логе,
а тест скипается с честной причиной вместо падения.

**Факты (выполнением 2026-12-06 на машине разработки).**
- fastembed по умолчанию кэширует модель в системном временном каталоге
  (`define_cache_dir()` → `$TMPDIR/fastembed_cache`). Там лежала модель
  `qdrant/paraphrase-multilingual-MiniLM-L12-v2-onnx-Q`, скачанная 02.12;
  к 06.12 её файлы (`blobs/…`) были удалены — остались «висячие» симлинки снимка.
- Модель при этом **не восстанавливается сама**: fastembed видит каталог снимка
  и считает, что модель уже скачана. Загрузка падает:
  `NoSuchFile [ONNXRuntimeError] … model_optimized.onnx … File doesn't exist`.
- `backend/app/core/embeddings.py` глотает это: `embed_query` возвращает `None`,
  векторный и гибридный поиск молча становятся ключевыми. В docstring тем
  временем обещан кэш `~/.cache/fastembed/`.
- `embeddings_available()` проверяет лишь, что пакет fastembed импортируется,
  — поэтому `tests/test_retrieval_quality.py::test_vector_mode_is_functional`
  не скипнулся, а упал: `vector recall@5: 0.25` при пороге 0.75. То есть в
  этот момент набор показывал 360 passed, 1 failed — без единой правки кода.
- Восстановлено вручную: повреждённый каталог убран, модель скачана заново
  (5 файлов, 240 МБ, та же ревизия `faf4aa42…`) → тест снова зелёный.

**Файлы (и только они).**
- `backend/app/core/embeddings.py` — переписать (проверенный текст — `docs/plan/verified/embeddings.py`)
- `backend/app/config.py` — изменить (`Settings`)
- `backend/.env.example` — изменить (задокументировать `EMBEDDINGS_CACHE_DIR`)
- `backend/tests/test_embeddings_cache.py` — создать
- `backend/tests/test_retrieval_quality.py` — изменить (причина скипа)

**Что сделать.**

1. `config.py :: Settings`, после `langfuse_capture_content`:
   ```python
       # Embedding model cache: stable on purpose. The OS temp directory (the
       # library default) gets purged, and the model then never reloads by itself.
       embeddings_cache_dir: Path = Path.home() / ".cache" / "fastembed" / "ai-data-pilot"
   ```
2. `embeddings.py` — заменить целиком проверенным текстом из
   `docs/plan/verified/embeddings.py` (скопировать как есть).
3. `.env.example`: закомментированный `# EMBEDDINGS_CACHE_DIR=…` с комментарием
   «default ~/.cache/fastembed/ai-data-pilot; override for CI caches or a
   read-only home directory».
4. `test_retrieval_quality.py`: причина скипа →
   `reason="embedding model unavailable (not cached, not downloadable) — vector mode disabled"`.

Смысл трёх изменений в `embeddings.py`: кэш в стабильном каталоге
(`cache_dir()` из настроек, переопределяется переменной окружения);
`embeddings_available()` честная — `True` только если модель реально
загрузилась; после сбоя — одно предупреждение в лог и пауза 60 с перед
повторной попыткой, чтобы не ходить в сеть на каждый запрос.

**Тесты — `backend/tests/test_embeddings_cache.py`** (эталон —
`docs/plan/verified/test_embeddings_cache.py`; без сети — `fastembed.TextEmbedding`
подменяется):

| Тест | Проверяет |
|---|---|
| `test_default_cache_dir_is_not_the_os_temp_dir` | `cache_dir()` не лежит под `tempfile.gettempdir()` |
| `test_model_is_loaded_from_the_configured_cache_dir` | модель создаётся с `cache_dir` из настроек |
| `test_unavailable_model_is_reported_once_and_not_retried_at_once` | конструктор бросает → одно WARNING с типом ошибки, три вызова — одна попытка загрузки |
| `test_retry_happens_after_the_backoff_window` | после паузы загрузка повторяется и успешна |

**Доказательство регрессии.** Тесты, запущенные на старом `embeddings.py`: `4 failed`
(`AttributeError: module 'app.core.embeddings' has no attribute 'cache_dir'`;
`assert None == '…/emb-cache'`) → после правки `4 passed`, и с ними
`tests/test_retrieval_quality.py tests/test_doc.py tests/test_doc_behavior.py
tests/test_security.py` → 53 passed. Мутации: убрать `cache_dir=str(cache_dir())`
→ красный 2-й тест; убрать строку `return None` в паузе → красный 3-й.

**Критерии готовности.**
- `.venv/bin/python -m pytest tests/test_embeddings_cache.py tests/test_retrieval_quality.py -q -p no:cacheprovider` → 9 passed.
- Полный набор → 394 passed, 0 failed.
- `git status --short` — пять файлов из списка.
- После первого запуска модель появляется в `~/.cache/fastembed/ai-data-pilot`
  (при отсутствии сети тест вектора скипается с указанной причиной — это видно в `-rs`).

**Не делать.** Не пиновать ревизию модели и не менять её имя (манифест
`scripts/eval_rag.py` ревизию модели сейчас не записывает — это отдельное
решение). Не добавлять оценку похожести без модели. Не трогать `docs_rag.py`.

**По желанию владельца (отдельный коммит).** Кэш модели в CI, чтобы не
скачивать 240 МБ на каждый прогон и не зависеть от движения `main` модели
на Hugging Face — в `.github/workflows/tests.yml`, после `actions/checkout`:
```yaml
      - uses: actions/cache@v4
        with:
          path: ~/.cache/fastembed/ai-data-pilot
          key: fastembed-paraphrase-multilingual-MiniLM-L12-v2
```
Локально не проверить; результат — во вкладке Actions.

**Чек-лист ревью (5.4).**
- [ ] Ни один запрос не ходит в сеть чаще раза в `RETRY_INTERVAL_S` после сбоя.
- [ ] Предупреждение логируется один раз на сбой и не содержит секретов.
- [ ] `tests/test_retrieval_quality.py` скипается, а не падает, без модели.

**Коммит.** Заголовок: `Fix: stable embedding model cache, honest availability`.
Тело: факты (кэш во временном каталоге, самовосстановление невозможно,
красный тест без правок кода), что сделано, 4 теста, число полного набора.

---

## A6. Пост-мортем харденинга  ·  `[F+S]` · S

**Ценность.** «Харденинг тенантности сломал работающие функции в пяти местах
(A0–A4), месяц никто не замечал — вот почему и вот заслоны» — зрелый
инженерный текст, который на собеседовании стоит дороже десятка новых фич.
Он честный: все факты подтверждены выполнением, и в нём есть самое неприятное —
дыра в изоляции (A0).

**Предусловия.** A0–A5, A2b, A8 слиты.

**Файлы (и только они).**
- `docs/POSTMORTEM_HARDENING.md` — создать
- `README.md` — добавить ссылку в раздел «What's not verified»
- `docs/AI_HANDOFF.md` — добавить один абзац в историю этапов (§4) и обновить число тестов

**Что написать** — разделы и их содержание (ничего сверх фактов карточек):

1. **Кратко.** Что сломалось, когда обнаружено, влияние, текущее состояние.
   Два разных дефекта не смешивать: A0–A4 — следствие харденинга P0.2;
   A2b — изъян харнесса с момента его написания; A8 — устойчивость окружения.
2. **Хронология.** 2026-10-22/23 — первые артефакты SQL-оценки (харнесс уже без
   работающего цикла ремонта) · 2026-11-03 — последний рабочий прогон SQL-оценки ·
   2026-11-08 — `e9d62a5` (P0.2) · 2026-11-08 → 2026-12-06 — дефекты не замечены при
   зелёном наборе тестов · 2026-12-06 — найдены аудитом кода и выполнением
   (дымовой тест route'ов, запрос из не-дефолтного workspace, разбор артефактов).
3. **Что было сломано** — таблица A0–A5, A2b из `docs/plan/README.md` §0.
4. **Почему тесты были зелёными.** (а) на route не было теста (A1); (б) тесты
   изоляции вызывали агентов напрямую с `workspace_id=` и миновали request-путь —
   поэтому отсутствие пересылки в route (A0) было невидимым; (в) eval-скрипты не
   были покрыты pytest, а еженедельный workflow никто не смотрел (статус CI не
   проверен — написать это прямо); (г) fail-closed guard в сочетании с широким
   `except Exception` превращает отказ в тишину (A2, A4); (д) ошибка модели
   подписывалась как сбой инфраструктуры (A2b); (е) проверки, которые не могут
   упасть (A5).
5. **Что сделано.** Ссылки на коммиты A0–A5, A2b, A8 (подставить фактические хеши).
6. **Какие заслоны.** Дымовой тест всех route'ов · HTTP-тесты из не-дефолтного
   workspace (A0, A3) · plumbing-тесты харнессов (A2) · тест «ошибка SQL доходит
   до цикла ремонта» (A2b) · мета-тест против вакуумных проверок (A5) · честный
   скип для эмбеддингов (A8) · правило «tenant-код проверяется на
   не-`ws_default` workspace и через настоящий route».
7. **Ограничения.** Дымовой тест ловит только «route падает», не «route делает не
   то»; CI до A2, по всей видимости, был красным — проверьте вкладку Actions.
8. **Урок.** Зелёный набор ≠ работающая система. Каждая новая граница доступа
   (`require_workspace`) требует аудита всех вызывающих — и тестов, которые идут
   через настоящий request-путь, а не вызывают библиотеку напрямую.

**Критерии готовности.** Каждое число и дата в документе совпадают с карточками
и выводами команд; `git status --short` — три файла. Ревью 5.4 — обязательно.

**Коммит.** Заголовок: `Docs: post-mortem of the tenant hardening (P0.2)`.

---

## A7. Изоляция тестов от каталога данных разработчика  ·  `[F+S]` · S · опционально

**Ценность.** Каждый полный прогон набора оставляет сотни файлов в рабочем
каталоге данных. Это мусор в окружении разработчика и потенциальный источник
недетерминизма: тест может зависеть от того, что уже лежит в `backend/data/`.

**Факты (выполнением, 2026-12-05/06).** После прогонов полного набора 05.12 в
`backend/data/` лежат: `uploads/ws_alpha` (15 записей), `exports/ws_alpha`
(108 файлов), `exports/ws_default` (261 файл) — время создания совпадает с
прогонами. Отдельно — `csv_db/ws_alpha.db` (0 байт, от 11.11). Причина: fixture
`tmp_db` (`backend/tests/conftest.py`) перенаправляет URL баз и
`_uploaded_db_path`, но не `Settings.data_dir` и `Settings.exports_dir`, а
`storage.uploads_root()` и `storage.exports_root()` читают именно их.

**Файлы (и только они).**
- `backend/tests/conftest.py` — изменить
- тесты, которые от этого сломаются (ожидается ноль или единицы; назвать в отчёте)

**Что сделать.** В `tmp_db`, рядом с существующими `monkeypatch.setattr(config_module.Settings, …)`:

```python
# Keep every artefact of a test run out of the developer's data directory.
monkeypatch.setattr(config_module.Settings, "data_dir", property(lambda self: tmp_path), raising=False)
monkeypatch.setattr(config_module.Settings, "exports_dir",
                    property(lambda self: tmp_path / "exports"), raising=False)
```

`docs_dir` не трогать: встроенная док-база общая и только читается.
Механика проверена: такая же подмена `exports_dir` свойством работает в
эталонном тесте A1 (проверено выполнением).

**Проверка.** До прогона: `touch /tmp/adp_marker`. Полный набор. Затем
`find backend/data -newer /tmp/adp_marker -type f | head` → пусто.

**Критерии готовности.** Полный набор зелёный; после прогона новых файлов в
`backend/data/` нет. Если тест сломался — он зависел от реального пути:
починить минимально (через пути из fixture) и назвать в отчёте.

**Не делать.** Не удалять уже существующие файлы в `backend/data/` — это
решение владельца. Не менять прод-код.

**Коммит.** Заголовок: `Tests: keep test artefacts out of the developer data directory`.
