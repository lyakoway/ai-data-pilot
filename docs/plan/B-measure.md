# Фаза B — измеримость: usage, streaming, харнессы оценки

Все шаги пишутся и проверяются **без API-ключа** (фейковые провайдеры,
детерминированные тесты). Прогоны с ключом — Фаза D.
Порядок: B1 → B2a → B2b → B3 → B4 → B6 → B5 → (B7, B8 — по желанию).
Предусловие для B4–B7: шаг A2 слит (иначе харнессы падают на старте). Для B4 и
B6 — также A2b: без него цикл ремонта в харнессе недостижим (см. A-truth.md).

Общее: `atlas.py`, `doc.py`, `providers.py` — критичный путь. Правки только те,
что перечислены; каждый шаг с меткой `[F+S]` до коммита смотрит архитектор.

---

## B1. Учёт токенов на запрос  ·  `[F+S]` · M

**Ценность.** Приложение выбрасывает `usage` из ответов провайдера: неизвестно,
сколько стоит запрос, какая доля промпта попала в кэш, сколько токенов съедает
кейс golden-набора. После шага usage есть в ответе `/api/chat`, в audit-событии,
в спанах Langfuse и в артефактах оценки — это база для D4, D5 и любой стоимости.

**Факты (чтением, `252d851`).** `OpenAIProvider.complete` (`backend/app/llm/providers.py`,
строки 134–151) возвращает только `resp.choices[0].message.content`; `resp.usage`
не читается. `AnthropicProvider.complete` и `OllamaProvider.stream` — то же.
Протокол `LLMProvider` (`backend/app/llm/base.py`) менять нельзя: его реализуют
фейковые провайдеры в тестах.

**Файлы (и только они).**
- `backend/app/llm/usage.py` — создать
- `backend/app/llm/providers.py` — изменить
- `backend/app/schemas/dto.py` — изменить (`ChatResponse`)
- `backend/app/api/routes/chat.py` — изменить
- `backend/scripts/eval_sql_full.py` — изменить
- `backend/tests/test_usage.py` — создать

**Что сделать.**

1. Создать `backend/app/llm/usage.py` ровно с таким содержанием:

```python
"""Per-request LLM token usage, collected through a context variable.

A request wraps its agent run in ``with collect_usage() as usage``; every
provider call that reports usage adds to it. Outside a collector, recording
is a no-op. Nothing here may raise into the request path.
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Iterator


@dataclass
class Usage:
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cached_prompt_tokens: int = 0
    calls: int = 0  # provider calls that reported usage

    def add(self, prompt_tokens: int, completion_tokens: int, cached_prompt_tokens: int = 0) -> None:
        self.prompt_tokens += max(int(prompt_tokens or 0), 0)
        self.completion_tokens += max(int(completion_tokens or 0), 0)
        self.cached_prompt_tokens += max(int(cached_prompt_tokens or 0), 0)
        self.calls += 1


    def as_dict(self) -> dict[str, int] | None:
        """None when no provider reported usage — the caller keeps its old shape."""
        if not self.calls:
            return None
        return {
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "cached_prompt_tokens": self.cached_prompt_tokens,
            "total_tokens": self.prompt_tokens + self.completion_tokens,
            "llm_calls": self.calls,
        }


_current: ContextVar[Usage | None] = ContextVar("llm_usage", default=None)


@contextmanager
def collect_usage() -> Iterator[Usage]:
    usage = Usage()
    token = _current.set(usage)
    try:
        yield usage
    finally:
        _current.reset(token)


def record_usage(prompt_tokens: int, completion_tokens: int, cached_prompt_tokens: int = 0) -> None:
    usage = _current.get()
    if usage is not None:
        usage.add(prompt_tokens, completion_tokens, cached_prompt_tokens)


def usage_from_openai(u: Any) -> dict[str, int] | None:
    """Map an OpenAI-style usage object; None when absent or unreadable."""
    try:
        if u is None or getattr(u, "prompt_tokens", None) is None:
            return None
        details = getattr(u, "prompt_tokens_details", None)
        return {
            "prompt_tokens": int(u.prompt_tokens or 0),
            "completion_tokens": int(getattr(u, "completion_tokens", 0) or 0),
            "cached_prompt_tokens": int(getattr(details, "cached_tokens", 0) or 0),
        }
    except Exception:  # noqa: BLE001 — accounting never breaks the call
        return None


def usage_from_anthropic(u: Any) -> dict[str, int] | None:
    try:
        if u is None or getattr(u, "input_tokens", None) is None:
            return None
        return {
            "prompt_tokens": int(u.input_tokens or 0),
            "completion_tokens": int(getattr(u, "output_tokens", 0) or 0),
            "cached_prompt_tokens": int(getattr(u, "cache_read_input_tokens", 0) or 0),
        }
    except Exception:  # noqa: BLE001
        return None
```

2. `providers.py`:
   - `OpenAIProvider.complete`: блок сейчас открывается как `with obs_span(` без
     `as` — добавить `as sp`; после `create` (внутри блока) —
     `u = usage_from_openai(getattr(resp, "usage", None))`; если `u` — `record_usage(**u)`
     и `sp.set_metadata({"usage": u})`.
   - `OpenAIProvider.stream_events`: в цикле по чанкам — та же пара строк для
     `getattr(chunk, "usage", None)`, **первой строкой тела цикла, до**
     `if not chunk.choices: continue`: кадр с usage приходит с пустым `choices`,
     и после этой проверки он никогда не читается. Usage в streaming есть, только
     если провайдер его прислал; параметр запроса (`stream_options`) не добавлять.
   - `AnthropicProvider.complete`: `u = usage_from_anthropic(getattr(resp, "usage", None))`.
   - `OllamaProvider.stream`: после `data = json.loads(line)` — если `data.get("done")`,
     `record_usage(data.get("prompt_eval_count") or 0, data.get("eval_count") or 0)`.
3. `dto.py :: ChatResponse`: добавить последним полем `usage: dict[str, Any] | None = None`.
4. `chat.py`: в обоих route (`chat` и `runner` внутри `chat_stream`) выполнение агента
   обернуть в `with collect_usage() as usage:`; в `_audit_chat` и `_audit_chat_failure`
   добавить именованный параметр `usage: dict | None = None`, его пары — в `metadata`;
   перед возвратом ответа (и перед `queue.put(("done", data))`) —
   `if usage.as_dict(): data["usage"] = usage.as_dict()`. Порядок: коллекционер
   открыт, пока работают агенты и маршрутизаторы (у них тоже LLM-вызовы).
5. `eval_sql_full.py`: существующее тело `run_case` переименовать в `_run_case`;
   новая обёртка `run_case` открывает `collect_usage()` и добавляет в результат
   `prompt_tokens`, `completion_tokens`, `cached_prompt_tokens` (`None`, если
   провайдер не отчитался). В `main_async` эти три поля попадают в строку кейса,
   а в `summary` — блок `tokens: {prompt, completion, cached_prompt, cases_with_usage}`.

**Тесты — `backend/tests/test_usage.py`**:

| Тест | Проверяет |
|---|---|
| `test_collect_usage_captures_openai_complete` | `OpenAIProvider` с подменённым `_get_client` (ответ: `choices[0].message.content="ok"`, `usage` с `prompt_tokens=11, completion_tokens=7, prompt_tokens_details.cached_tokens=5`) → внутри `collect_usage()` поля 11/7/5, `calls == 1` |
| `test_usage_absent_or_malformed_is_tolerated` | `usage=None` и «объект без атрибутов» → исключений нет, `as_dict() is None` |
| `test_record_outside_collector_is_noop` | `record_usage(5, 5)` вне коллекционера не бросает |
| `test_usage_isolated_between_concurrent_requests` | `asyncio.gather` двух корутин с разными числами → каждая видит своё |
| `test_chat_response_and_audit_carry_usage` | fake-провайдер, который в `complete` вызывает `record_usage(11, 7, 5)`; `POST /api/chat` (`agent="atlas"`, `datasource_id="ridego"` и `model="openai:gpt-4o-mini"` — явно, README §1.4 п. 10; заголовок — любой существующий workspace; простой вопрос) → `usage == {"prompt_tokens": 22, "completion_tokens": 14, "cached_prompt_tokens": 10, "total_tokens": 36, "llm_calls": 2}`; у audit-события `chat.completed` в `metadata` `prompt_tokens == 22` |
| `test_chat_without_usage_keeps_old_shape` | обычный `FakeProvider` (не пишет usage) → ключ `usage` в ответе `None` |
| `test_sql_eval_records_tokens_per_case` | прогон `eval_sql_full.main_async` (как в A2) с провайдером, пишущим usage → в `details[0]["prompt_tokens"]` число, в `summary["tokens"]["cases_with_usage"] == 1` |
| `test_stream_usage_counted_when_provider_reports_it` | настоящий `OpenAIProvider` с фейковым клиентом (даблы `_Chunk/_Choice/_Delta/_FakeStream` — из `tests/test_providers_stream.py`): поток из двух кадров, у последнего `choices` пустой и `usage` с `prompt_tokens=11, completion_tokens=7` → внутри `collect_usage()` (обходит `stream_events` в цикле) `prompt_tokens == 11`, `llm_calls == 1` |

**Доказательство (мутация).** Закомментировать `record_usage(**u)` в
`OpenAIProvider.complete` → красные 1-й и 5-й тесты. В `stream_events`
перенести чтение usage после `if not chunk.choices: continue` → красный 8-й
тест. Вернуть.

**Критерии готовности.** `pytest tests/test_usage.py tests/test_providers_stream.py -q` →
всё passed; полный набор без падений (ответы без usage не изменились — это
гарантируют старые SSE-тесты).

**Не делать.** Не менять протокол `LLMProvider` и возвращаемый тип `complete()`.
Не добавлять `stream_options` в запросы. Не оценивать токены, если провайдер их
не сообщил (никаких «≈ длина/4»).

**Чек-лист ревью (5.4).**
- [ ] Ни одна новая строка в `providers.py` не может бросить в request-путь.
- [ ] Коллекционер охватывает и маршрутизаторы, и агента.
- [ ] В demo/mock-режиме форма ответа не изменилась.

**Коммит.** Заголовок: `Feat: per-request LLM token usage accounting`.

---

## B2a. Агенты отдают токены ответа через `on_token`  ·  `[F+S]` · M

**Ценность.** `provider.stream()` существует и протестирован, но ни один агент
его не использует: пользователь ждёт весь ответ целиком. Это первая половина
токенного streaming — без изменения существующего SSE-контракта.

**Факты (чтением, `252d851`).**
- `OpenAIProvider.stream_events` (`providers.py`, строки 102–124) разделяет
  `reasoning_delta` и `answer_delta`; `stream()` отдаёт только ответ — внутренние
  рассуждения наружу не идут (тесты `tests/test_providers_stream.py`).
- Финальный ответ Atlas — шаг 5 в `run_atlas_streaming` (`atlas.py`, строки 1001–1038),
  вызов `provider.complete(ANSWER_SYSTEM, …)`. Дока — шаг 2 в `run_doc_streaming`
  (`doc.py`, строки 133–162).

**Файлы (и только они).**
- `backend/app/agents/atlas.py` — изменить
- `backend/app/agents/doc.py` — изменить
- `backend/tests/test_agent_on_token.py` — создать

**Что сделать.**
1. В обоих модулях рядом с `StepCallback`: `TokenCallback = Callable[[str], Awaitable[None]]`.
2. `run_atlas_streaming(...)` — последний параметр `on_token: TokenCallback | None = None`.
   В шаге ответа, при `not is_mock`, сообщение пользователя вынести в переменную
   (сейчас оно строится внутри вызова), затем:
   ```python
   if on_token is None:
       answer = await provider.complete(ANSWER_SYSTEM, messages, lang=lang)
   else:
       parts: list[str] = []
       async for token in provider.stream(ANSWER_SYSTEM, messages, lang=lang):
           parts.append(token)
           try:
               await on_token(token)
           except Exception:  # noqa: BLE001 — a dead consumer must not lose the answer
               pass
       answer = "".join(parts)
   ```
   Спан `atlas.answer` и всё остальное — без изменений.
3. `run_doc_streaming(...)` — то же для шага 2 (`SYSTEM.format(context=context)`).
4. Обёртки `run_atlas` и `run_doc` не менять.

**Связка с B1 (учёт токенов).** Ответ через `stream()` не отчитывается об
usage, пока провайдер не пришлёт его в потоке (см. B1). Поэтому путь с
`on_token` даёт `llm_calls` на один меньше — ответный вызов не учтён. Это
ожидаемое ограничение; токены «на глаз» не оценивать. Следствия: (а) путь без
`on_token` (обычный `/api/chat` и `/api/chat/stream` без флага) не меняется —
тест B1 `test_chat_response_and_audit_carry_usage` остаётся зелёным без правок;
(б) эксперименты, где важны токены (D4), гоняются без `stream_tokens`;
(в) тест 1-й этой карточки использует `on_token`, поэтому `llm_calls` там не
проверяется.

**Тесты — `backend/tests/test_agent_on_token.py`** (fake-провайдер — наследник
`tests.conftest.FakeProvider` с добавленным `async def stream(...)`, который
режет текст `complete()` на токены регуляркой `\S+\s*`):

| Тест | Проверяет |
|---|---|
| `test_atlas_streams_answer_tokens` | `run_atlas_streaming("Сколько всего поездок в базе?", model_id="openai:gpt-4o-mini", on_token=collect)` → `"".join(collected) == result["answer"]`, `len(collected) >= 3` |
| `test_atlas_without_on_token_is_unchanged` | без `on_token` ответ тот же, у fake `calls == 2` (план + ответ через `complete`) |
| `test_doc_streams_answer_tokens` | то же для `run_doc_streaming` |
| `test_failing_on_token_does_not_lose_answer` | `on_token` бросает на втором токене → `result["answer"]` полный |
| `test_mock_mode_never_calls_stream` | `model_id="mock"` → у fake `stream` не вызывался |

**Доказательство (мутация).** Убрать ветку `else` (всегда `complete`) → красные 1-й и 3-й тесты.

**Критерии готовности.** `pytest tests/test_agent_on_token.py tests/test_atlas.py tests/test_doc.py -q` → passed; полный набор без падений.

**Не делать.** Не трогать `/api/chat`, `/api/chat/stream`, промпты, ReAct-цикл.

**Коммит.** Заголовок: `Feat: agents stream answer tokens via on_token callback`.

---

## B2b. Route: событие `token`, TTFT, аудит  ·  `[F+S]` · M

**Ценность.** Для thinking-моделей время до первого токена ответа — это главная
ожидаемая пользователем величина, и она никогда не измерялась в приложении.
После шага `/api/chat/stream` по флагу отдаёт `token`-события и сообщает `ttft_ms`.

**Факты (чтением, `252d851`).**
- `chat_stream` (`backend/app/api/routes/chat.py`) кладёт в очередь пары
  `("step" | "done" | "error", payload)`; `_sse(event, payload)` формирует кадр.
- Клиент (`frontend/src/lib/api.ts`, строки 172–230) разбирает `event:`/`data:`
  и реагирует только на `step`, `done`, `error` — неизвестные события игнорирует.

**Предусловие.** B2a и B1 слиты.

**Файлы (и только их).**
- `backend/app/schemas/dto.py`, `backend/app/api/routes/chat.py` — изменить
- `backend/tests/test_token_stream.py` — создать

**Что сделать.**
1. `ChatRequest`: `stream_tokens: bool = False`. `ChatResponse`: `timing: dict[str, int] | None = None`.
2. `_run_agent(...)`: добавить параметр `on_token=None` и передать его обоим агентам.
3. В `chat_stream.runner`: если `body.stream_tokens`, определить
   ```python
   ttft: float | None = None

   async def on_token(token: str) -> None:
       nonlocal ttft
       if ttft is None:
           ttft = time.perf_counter() - t_start
       await queue.put(("token", {"delta": token}))
   ```
   и передать в `_run_agent`; иначе `on_token=None`. Перед `queue.put(("done", data))`:
   `if ttft is not None: data["timing"] = {"ttft_ms": int(ttft * 1000), "total_ms": timing_ms(t_start)}`.
4. `_audit_chat`: в metadata добавить `ttft_ms=data.get("timing", {}).get("ttft_ms")`.
5. Route `/chat` (без streaming) не менять: токенов там нет, `timing` остаётся `None`.

Контракт: `event: token` + `data: {"delta": "<текст>"}`; идут между последним
`step` и `done`; `done` по-прежнему последним и содержит полный ответ.

**Тесты — `backend/tests/test_token_stream.py`** (разбор кадров — как в
`tests/test_observability.py::test_sse_contract_unchanged_with_obs`):

| Тест | Проверяет |
|---|---|
| `test_token_events_absent_by_default` | без флага в теле события только `step`/`done` |
| `test_token_events_streamed_when_requested` | `"stream_tokens": true`, streaming-fake из B2a → ≥ 2 события `token`; конкатенация `delta` равна `answer` из `done`; `done.timing.ttft_ms` — целое ≥ 0; последний кадр — `done` |
| `test_reasoning_never_leaks_to_the_client` | настоящий `OpenAIProvider` с фейковым клиентом: первый вызов `create` (без `stream`) возвращает план JSON, второй (`stream=True`) — поток с `reasoning_content="думаю"` и `content="Ответ: 42"`, `"."` (даблы `_Chunk/_Choice/_Delta/_FakeStream` — из `tests/test_providers_stream.py`) → в теле ответа нет «думаю», токены — `["Ответ: 42", "."]` |
| `test_audit_metadata_has_ttft` | у `chat.completed` в `metadata` ключ `ttft_ms` — целое число |
| `test_failed_turn_has_no_timing` | агент бросает исключение → `timing` отсутствует, `chat.error` записан |

**Доказательство (мутация).** Убрать `queue.put(("token", …))` → красные 2-й и
3-й тесты. Убрать строку `ttft = time.perf_counter() - t_start` → красный 4-й тест.

**Критерии готовности.** `pytest tests/test_token_stream.py tests/test_observability.py -q` → passed; полный набор без падений.

**Не делать.** Не слать текст рассуждений клиенту ни в каком виде. Не менять
порядок `step`/`done`. Не добавлять coalescing кадров.

**Чек-лист ревью (5.4).**
- [ ] Существующий SSE-контракт не изменился (тесты `test_observability` зелёные без правок).
- [ ] Отмена (`task.cancel()` в `event_stream`) по-прежнему работает при потоке `token`.
- [ ] `ttft_ms` — время до первого токена **ответа**, не до первого события.

**Коммит.** Заголовок: `Feat: opt-in token streaming over SSE with TTFT`.

---

## B3. `e2e_bench.py --stream-tokens`  ·  `[F]` · S

**Ценность.** Скрипт E2E-замера умеет мерить только «первое событие» (шаг, 40–90 мс).
Нужен TTFT первого токена ответа — чтобы получить честную E2E-цифру для D3.

**Факты (чтением, `252d851`).** `backend/scripts/e2e_bench.py :: one_request`
(строки 100–157) читает SSE, знает `step`/`done`/`error`, пишет `time_to_first_event_s`.
Аргументы: `--models`, `--runs`, `--port`, `--timeout`.

**Предусловие.** B2b слит.

**Файлы (и только они).**
- `backend/scripts/e2e_bench.py` — изменить

**Что сделать.**
1. `one_request(client, model, question, timeout_s, stream_tokens: bool = False)`:
   при флаге — `"stream_tokens": True` в теле; в разборе — `event_name == "token"`:
   первый такой кадр фиксирует `t_first_token`, считается `n_token_events`.
   В результат: `time_to_first_token_s` (`None`, если токенов не было), `n_token_events`.
2. CLI: `--stream-tokens` (store_true) → прокинуть в `one_request`.
3. В агрегации по `(model, question_kind)`: при наличии значений —
   `ttft_p50_s`, `ttft_p95_s` (тот же `_p`, что для остальных перцентилей).

**Проверка.** Юнит-теста нет (нужен живой сервер). Локальная дымовая проверка:
`cd backend && .venv/bin/python scripts/e2e_bench.py --models mock --runs 1` →
завершается с кодом 0, таблица на месте, `time_to_first_token_s` пуст для mock
(в demo-режиме токенов нет — это ожидаемо).

**Не делать.** Не менять существующие поля результата и формат артефакта.

**Коммит.** Заголовок: `Feat: e2e_bench measures time to first answer token`.

---

## B4. `eval_repair.py`: самокоррекция на внедрённых дефектах  ·  `[F]` · M

**Ценность.** «Самокоррекция ≤ 2 раунда» — заявленная фича агента и метрика в
`docs/EVALUATION.md` §2, которая ни разу не измерена. Причина — не безошибочность
модели: до A2b харнесс не мог войти в цикл ремонта (435 кейсов в артефактах,
ни одной второй попытки). A2b чинит сам цикл; этот шаг добавляет измерение на
**внедрённых** дефектах — там, где ошибка гарантирована, — и гоняет через
настоящий `_repair_plan` (прогон — D1).

**Факты (чтением, `252d851`).**
- `_repair_plan(provider, question, broken_sql, error, lang, schema_catalog)`
  (`atlas.py`, строки 395–405) — та же функция, что в агенте; `MAX_SQL_REPAIR_ROUNDS = 2`.
- В `eval_sql_full.py` метрика `self_correction_rate` считается по `repaired_cases`;
  до A2b они не возникали никогда — по причине харнесса, а не модели (A2b).
- Эталонный SQL живёт в `backend/tests/golden/sql_golden.jsonl` (поле `reference_sql`);
  сравнение результатов — `normalize_rows` и `run_and_normalize` из `scripts/evaluate.py`
  (после A2b `run_and_normalize` заворачивает ошибку БД в `SqlExecutionError` —
  на этом и строится цикл ремонта в новом скрипте).

**Предусловие.** A2 и A2b слиты.

**Файлы (и только они).**
- `backend/scripts/eval_repair.py` — создать
- `backend/tests/test_eval_repair.py` — создать

**Что сделать.** Новый скрипт по образцу `eval_sql_full.py` (manifest, Wilson,
артефакт JSON+CSV, `--model`, `--golden`, `--limit`, `--only`; mock-провайдер → отказ).

1. Инжекторы — чистые функции `sql -> (broken_sql, description) | None`, применяются
   к `reference_sql` (маркеры `{{name}}` уже заменены на имена таблиц):
   - `wrong_table`: первую из известных таблиц (`fact_rides`, `fact_subscriptions`,
     `dim_city`, `dim_user`) заменить на `<имя>x`.
   - `wrong_column`: первый из известных столбцов схемы заменить на `<имя>_x`
     (без учёта регистра). Список столбцов получить регуляркой `^- (\w+) [A-Z]+`
     по тексту `app.db.schema_catalog.SCHEMA_CATALOG`.
   - `unknown_function`: первую из `ROUND`, `COUNT`, `SUM`, `strftime` заменить на `<имя>X`.
   - `syntax`: `GROUP BY` → `GROUP BYY`, иначе `WHERE` → `WHER`.
   Если заменить нечего — инжектор возвращает `None`, пара пропускается.
2. На каждый кейс golden (только `check == "result"`) и каждый применимый инжектор —
   один экземпляр. Предпроверка: сломанный SQL должен упасть с `SqlExecutionError`
   на реальном движке; если выполнился — экземпляр помечается `not_reproducible`
   и в знаменатель не входит.
3. Исправление — как в агенте: до `MAX_SQL_REPAIR_ROUNDS + 1` выполнений, между
   ними `_repair_plan(provider, question, broken, str(e)[:200], "ru", schema)`;
   если модель вернула тот же SQL — стоп, `unchanged = True`.
4. Поля экземпляра: `id`, `injector`, `question`, `broken_sql`, `db_error`,
   `repaired_sql`, `rounds`, `unchanged`, `executed`, `result_match`, `latency_ms`,
   плюс токены из B1 (`prompt_tokens`, `completion_tokens`).
5. Сводка: по каждому инжектору и всего — `n`, `executed_pct`, `match_pct` с Wilson,
   `mean_rounds`, `unchanged_pct`, `p50/p95 latency_ms`. Manifest: модель, git rev,
   sha golden, sha `REPAIR_SYSTEM`, версия списка инжекторов.
6. Артефакт: `bench_results/eval_repair_<model>_<stamp>.json` и `.csv`.

**Тесты — `backend/tests/test_eval_repair.py`** (все — на `tmp_db`, без сети):

| Тест | Проверяет |
|---|---|
| `test_injectors_are_deterministic_and_break_the_sql` | для трёх эталонных SQL каждый применимый инжектор даёт другую строку, и `run_and_normalize(engine, broken)` бросает `SqlExecutionError` |
| `test_injector_returns_none_when_not_applicable` | SQL без известных таблиц/столбцов → `None` |
| `test_harness_scores_a_successful_repair` | golden из одного кейса, fake-провайдер возвращает план с эталонным SQL → `result_match is True`, `rounds == 1` |
| `test_harness_scores_an_unchanged_answer` | fake возвращает план с тем же сломанным SQL (вырезает его из system-промпта после строки `ПРОВЛЕМНЫЙ SQL:` — в промпте `REPAIR_SYSTEM` опечатка; **не исправлять её**: изменится хеш промпта, а старые артефакты считались с этим текстом) → `unchanged is True`, `executed is False` |
| `test_mock_provider_aborts` | `--model mock` → `SystemExit` |

**Критерии готовности.** `pytest tests/test_eval_repair.py -q` → 5 passed; полный набор без падений.
Прогон с моделью — D1.

**Не делать.** Не менять `_repair_plan`, промпт `REPAIR_SYSTEM`, agent-цикл.

**Коммит.** Заголовок: `Feat: eval_repair measures SQL self-correction on injected faults`.

---

## B5. `eval_loop.py` + golden для ReAct-цикла  ·  `[F+S]` · M

**Ценность.** ReAct-цикл (≤ 6 шагов) — центральная часть агента, и у него нет ни
одной цифры: SQL-оценка гоняет линейный путь (`_generate_plan`), про цикл известно
только «на бесплатной модели исчерпывает бюджет». Харнесс даёт измеримую
завершаемость; на нём ставится эксперимент D2.

**Факты (чтением и выполнением, `252d851`).**
- `_run_loop` (`atlas.py`, строки 499–644), `MAX_LOOP_STEPS = 6` (`app/agents/tools.py:28`).
- В цикл попадают вопросы RideGo, совпавшие с `_COMPLEX_RE` (`почему|сравн|причин|динамик|…`).
- `eval_sql_full.py` импортирует только `_generate_plan`/`_repair_plan` — цикл не оценивается.
- Шаги «размышления» имеют `tool == "agent"`, завершение — шаг с `tool == "finish"`.

**Предусловие.** A2 слит.

**Файлы (и только они).**
- `backend/scripts/eval_loop.py` — создать
- `backend/tests/golden/loop_golden_v1.jsonl` — создать
- `backend/tests/test_eval_loop.py` — создать

**Что сделать.**

1. Golden — 10 вопросов (`{"id", "question", "required_tools", "notes"}`). Черновик
   ниже составлен по схеме RideGo (данные: `fact_rides.ride_date` 2026-04-01 …
   2026-07-15). **Перед первым прогоном его смотрит архитектор** (см. ревью).

   | id | question | required_tools |
   |---|---|---|
   | loop_01 | Сравни выручку июня и мая 2026 — на сколько процентов она изменилась? | `database_query`, `calculate` |
   | loop_02 | Сравни число поездок на самокатах и велосипедах в июле 2026 — какова доля самокатов? | `database_query`, `calculate` |
   | loop_03 | Сравни среднюю длительность поездки в Москве со средней по всем городам. | `database_query`, `calculate` |
   | loop_04 | Сравни выручку топ-3 городов за последние 30 дней с общей выручкой — какова их совокупная доля? | `database_query`, `calculate` |
   | loop_05 | Сравни число активных подписок boost с числом всех активных подписок. | `database_query`, `calculate` |
   | loop_06 | Сравни выручку лучшего и худшего города по выручке за всё время. | `database_query`, `calculate` |
   | loop_07 | Как изменилось число уникальных пользователей в первой половине июля по сравнению со второй половиной июня? | `database_query`, `calculate` |
   | loop_08 | Сравни среднюю выручку на поездку у партнёрских и собственных поездок. | `database_query`, `calculate` |
   | loop_09 | Сравни число новых пользователей по месяцам — какой месяц показал наибольший рост? | `database_query`, `calculate` |
   | loop_10 | Сравни долю отменённых подписок boost с долей отменённых подписок ridego_plus. | `database_query`, `calculate` |

   Все 10 формулировок проверены выполнением: `_is_complex_question` истинна
   для каждой. Ловушка для будущих вопросов: `изменен` в `_COMPLEX_RE` не
   ловит «изменилось» — формулировка «Как изменилось число…» в цикл не попадает;
   начинайте со слова «Сравни».

2. `scripts/eval_loop.py --model X [--limit N] [--runs K]`: для каждого вопроса
   `run_atlas(question, model_id=model, workspace_id=DEFAULT_WORKSPACE_ID)`;
   записать: `path` (`"loop"`, если есть шаг с `tool == "agent"`, иначе `"linear"`),
   `router_hit` (`_is_complex_question(question)`), `status`, `finished`
   (`status == "ok"` на loop-пути), `finish_called` (есть шаг `tool == "finish"`),
   `budget_exhausted` (`status == "error"` и в `answer` «не завершил анализ»),
   `n_steps`, `tools` (последовательность `tool` шагов), `llm_calls` (число шагов `agent`),
   `row_count`, `numeric_grounding` (функция `numeric_grounding` из `scripts/e2e_bench.py`),
   `latency_ms`, токены из B1, `sql`, `answer[:300]`.
3. Сводка: `loop_completion_rate` (Wilson), `mean_steps`, `budget_exhausted_pct`,
   `linear_routed_pct`, `numeric_grounding_rate`, токены; таблица по вопросам.
   Manifest как в `eval_sql_full.py`. Артефакт `bench_results/eval_loop_<model>_<stamp>.json`.
4. Mock-провайдер → отказ (как в остальных харнессах).

**Тесты — `backend/tests/test_eval_loop.py`** (fake-провайдер со сценариями решений):

| Тест | Проверяет |
|---|---|
| `test_loop_finishes_in_three_decisions` | решения: `database_query` (COUNT по `fact_rides`), `calculate`, `finish` → `finished`, `finish_called`, `path == "loop"`, `llm_calls == 3` |
| `test_loop_budget_exhaustion_is_detected` | всегда `database_query` → `budget_exhausted`, `finished is False`, `n_steps == 12` (6 × «размышление» + «инструмент») |
| `test_all_golden_questions_hit_the_loop_router` | `_is_complex_question` истинно для всех 10 вопросов golden |
| `test_mock_provider_aborts` | `SystemExit` |

**Критерии готовности.** `pytest tests/test_eval_loop.py -q` → 4 passed; полный набор без падений.

**Чек-лист ревью (5.4) — ревью golden до первого прогона.**
- [ ] Каждый вопрос решается по схеме RideGo за ≤ 6 шагов; `required_tools` корректны.
- [ ] Нет вопроса, ответ на который лежит в одном SQL (иначе цикл не нужен).
- [ ] Формулировки не дублируют кейсы `sql_golden*.jsonl`.

**Коммит.** Заголовок: `Feat: eval_loop measures the ReAct loop (completion rate)`.

---

## B6. Переключатель thinking on/off для планировщика  ·  `[F+S]` · S

**Ценность.** `docs/TRADEOFFS.md` §1 объясняет победу flash-модели «глубоким
thinking» — это причинное заявление без контролируемого замера. Переключатель
позволяет поставить paired A/B (D4): та же модель, та же сессия, thinking вкл/выкл.

**Факты (чтением, `252d851`).**
- Манифест `eval_sql_full.py`: «the app does not disable thinking».
- Способ отключить уже используется в этом же файле: `probe_model_version` шлёт
  `extra_body={"thinking": {"type": "disabled"}}` в Z.ai.

**Предусловие.** A2 и A2b слиты: A/B считает и токены, и ошибки SQL — с
неработающим циклом ремонта (до A2b) эти числа несопоставимы с будущими.

**Файлы (и только они).**
- `backend/app/llm/providers.py` — изменить
- `backend/scripts/eval_sql_full.py` — изменить
- `backend/tests/test_think_mode.py` — создать

**Что сделать.**
1. `OpenAIProvider.__init__`: `self.thinking: str | None = None`. Хелпер
   `_extra_body() -> dict | None`: `{"thinking": {"type": self.thinking}}`, если
   `self.thinking in {"enabled", "disabled"}`, иначе `None`.
2. В `complete()` и `stream_events()`: если `_extra_body()` не `None` — передать
   `extra_body=...` в `create(...)`; иначе вызов без этого аргумента (поведение по
   умолчанию не меняется ни на байт).
3. `eval_sql_full.py`: аргумент `--think-mode {default,on,off}` (по умолчанию `default`).
   В `main_async` читать его как `getattr(args, "think_mode", "default")` — тест A2
   строит `Namespace` без этого поля. Проверка **до** обращения к провайдеру: если
   режим не `default` и модель не начинается с `zai:` —
   `SystemExit("--think-mode applies to zai models only")`.
   При `off`/`on` — `provider.thinking = "disabled"/"enabled"`. В manifest:
   `generation_params.thinking_mode` и уточнённая строка `thinking_mode` (сейчас
   там написано «the app does not disable thinking»).

**Тесты — `backend/tests/test_think_mode.py`** (тесты 1–2 — настоящий
`OpenAIProvider` с фейковым клиентом, который запоминает kwargs `create`):

| Тест | Проверяет |
|---|---|
| `test_thinking_disabled_adds_extra_body` | `provider.thinking = "disabled"` → `extra_body == {"thinking": {"type": "disabled"}}` |
| `test_default_sends_no_extra_body` | `thinking is None` → среди kwargs нет `extra_body` |
| `test_harness_rejects_think_mode_for_non_zai` | `main_async(Namespace(model="openai:gpt-4o-mini", think_mode="off", …))` → `SystemExit` |
| `test_manifest_records_thinking_mode` | прогон `main_async` с fake-провайдером (подменён в `eval_sql_full.get_provider`), модель `zai:glm-test`, `think_mode="off"` → в manifest `thinking_mode == "off"`. **Обязательно** подменить `eval_sql_full.probe_model_version` асинхронной заглушкой: для `zai:`-модели она делает настоящий запрос в сеть, если в `.env` есть ключ |

**Критерии готовности.** `pytest tests/test_think_mode.py tests/test_providers_stream.py -q` → passed; полный набор без падений.

**Не делать.** Не включать/выключать thinking в приложении — только в харнессе.
Не менять температуру и прочие параметры генерации.

**Коммит.** Заголовок: `Feat: planner thinking on/off switch for the eval harness`.

---

## B7. `eval_selfconsistency.py` (голосование N выборок)  ·  `[F+S]` · M · опционально

**Ценность.** Классический обмен «test-time compute → точность»: N независимых
планов, голосование по нормализованному результату. Позволяет ответить на вопрос
«сколько токенов стоит +X п.п.» на собственном наборе (прогон — D5).

**Предусловия.** A2, B1 слиты.

**Файлы (и только они).**
- `backend/scripts/eval_selfconsistency.py` — создать
- `backend/tests/test_eval_selfconsistency.py` — создать

**Что сделать.** `scripts/eval_selfconsistency.py --model X --samples 3 [--golden …] [--limit N]`.
На кейс (только `check == "result"`): `samples` независимых вызовов `_generate_plan`;
каждый SQL выполняется один раз (без repair; ошибка — выборка не удалась);
`normalize_rows` → голос = самый частый из **успешных** множеств (ничья — более
ранняя выборка). Поля: `vote_match`, `first_match` (выборка № 1), `any_match`
(оракул), `n_executed`, `agreement` (доля успешных выборок, равных голосу),
`distinct_results`, токены за все выборки, `latency_ms`. Сводка: точность
vote / first / oracle с Wilson, flips (vote против first), суммарные токены,
`tokens_per_case_ratio` (к первому сэмплу). Manifest и артефакт — как в B4.

**Тесты**: `test_majority_vote_picks_the_common_result` (2 из 3 выборок дают
правильный результат → `vote_match`, `first_match is False`, если первая — неверная);
`test_tie_goes_to_the_earliest_sample`; `test_failed_samples_do_not_vote`;
`test_mock_provider_aborts`.

**Коммит.** Заголовок: `Feat: eval_selfconsistency — majority vote over N plans`.

---

## B8. Отображение токенов во frontend  ·  `[F]` · M · опционально

**Предусловие.** B2b слит. Frontend-тестов в проекте нет — приёмка ручная.

**Файлы (и только они).** `frontend/src/lib/api.ts`, `frontend/src/App.tsx` (и, если
ответ рендерится в компоненте — не более одного компонента; имя сообщить в отчёте).

**Что сделать.**
1. `api.ts`: в тип запроса `chatStream` — `stream_tokens?: boolean`; в `handlers` —
   необязательный `onToken?: (delta: string) => void`. Если `onToken` задан — в теле
   запроса `"stream_tokens": true`; в разборе кадров —
   `else if (currentEvent === 'token' && handlers.onToken) handlers.onToken(payload.delta ?? '')`.
2. UI: там, где вызывается `api.chatStream`, завести состояние «ответ набирается»,
   накапливать `delta`, показывать текст по мере поступления (на месте ответа);
   при `onDone` — заменить финальным ответом.

**Критерии готовности.** `cd frontend && npm run build` проходит (tsc без ошибок).
Вручную (владелец): с реальной моделью текст появляется постепенно; с demo-моделью
поведение прежнее.

**Коммит.** Заголовок: `Feat(UI): render streamed answer tokens`.
