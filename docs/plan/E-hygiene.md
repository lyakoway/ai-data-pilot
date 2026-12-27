# Фаза E — CI, зависимости, README.ru, финальная сверка

E1 можно делать в любой момент после Фазы A (он ни от чего не зависит).
E2 — когда README перестанет часто меняться. E3 и E4 — самые последние.

---

## E1. CI: ruff, pip-audit, docker build; выравнивание зависимостей  ·  `[F]` · M

**Ценность.** Три вещи заявлены, но не проверяются: Dockerfile ни разу не
собирался на машине аудита (Docker нет), уязвимости зависимостей видны только
при ручном запуске, линтера нет вовсе. После шага каждое push-событие
показывает все три.

**Факты (проверено 2026-12-06).**
- `.github/workflows/tests.yml`: только `pytest -v` (push в `main`, pull_request).
  `evaluation.yml`: еженедельно/вручную. Конфигурации линтера в репозитории нет.
- `backend/requirements.txt` не описывает реальное окружение: `pypdf==5.1.0`
  в файле, установлено 6.16.1 (набор тестов зелёный именно на 6.16.1);
  `clickhouse-connect` без версии (установлено 1.7.1).
- Установлены: fastapi 0.115.6, starlette 0.41.3, python-multipart 0.0.20,
  pillow 12.3.0, pydantic 2.10.4, SQLAlchemy 2.0.36, uvicorn 0.34.0,
  openai 1.59.6, anthropic 0.42.0, httpx 0.28.1, pytest 9.1.1, pytest-asyncio 1.4.0,
  langfuse 5.1.0, fastembed 0.8.0, pip-audit 2.10.1. Ruff не установлен.
- ADR-009 (2026-11-11) упоминает находки pip-audit по starlette,
  python-multipart, pypdf, pillow. Текущее состояние нужно замерить заново.
- В git отслеживается `.zcode/plans/plan-sess_e15cbf4a-….md` — 81 строка, план
  рабочей сессии агента («Док v2»), попавший в репозиторий.

Делается четырьмя независимыми коммитами; любой можно пропустить.

### E1a. Ruff (минимальный набор правил)

**Файлы.** `backend/requirements-dev.txt` (создать), `backend/ruff.toml` (создать),
`.github/workflows/tests.yml` (изменить), плюс файлы с правками по находкам
(перечислить в отчёте).

1. `backend/.venv/bin/python -m pip install ruff`; зафиксировать точную версию:
   `pip freeze | grep -i ruff` → `ruff==<версия>` в `requirements-dev.txt`
   (в этот же файл — `pip-audit==2.10.1`).
2. `backend/ruff.toml`:
   ```toml
   target-version = "py313"
   line-length = 120
   exclude = ["bench_results", "data", ".venv"]

   [lint]
   # Minimum that catches real defects without restyling the codebase:
   # syntax errors, undefined names, unused imports, unused locals.
   select = ["E9", "F63", "F7", "F82", "F401", "F841"]
   ```
3. `cd backend && .venv/bin/python -m ruff check app scripts tests`. Если находок
   больше 30 — эскалация (владелец решает, сокращать ли набор правил).
4. Чинить только заведомо безопасное: `F401` — через
   `ruff check app scripts tests --select F401 --fix`, **не** трогая `__init__.py`
   с реэкспортами (`# noqa: F401` там стоит специально); `F841` — вручную и
   только если удаление неиспользуемой переменной не меняет поведение.
   `E9/F63/F7/F82` — всегда чинить (это настоящие дефекты) и сообщить в отчёте.
5. CI, шаг после установки зависимостей в `tests.yml`:
   ```yaml
   - run: pip install -r requirements-dev.txt
   - run: ruff check app scripts tests
   ```
6. Полный набор тестов после правок — без падений.

**Коммит.** `CI: ruff with a minimal rule set (syntax, undefined, unused)`.

### E1b. pip-audit и выравнивание pins

**Файлы.** `backend/requirements.txt`, `.github/workflows/tests.yml`, при
необходимости `backend/app/**` (только если тесты требуют адаптации — тогда эскалация).

1. Выровнять pins с тем, что установлено и протестировано:
   `pypdf==6.16.1`, `clickhouse-connect==1.7.1`.
2. `cd backend && .venv/bin/pip-audit -r requirements.txt` — вывод целиком в отчёт.
3. Для каждого advisory — поднять пакет до **минимальной** версии, где оно
   исправлено, в пределах той же мажорной версии. После каждого подъёма —
   полный набор тестов. Один подъём = один шаг отчёта (было → стало → тесты).
4. Если исправление требует мажорного подъёма или тесты падают по неочевидной
   причине — вернуть этот пакет и эскалировать.
5. CI, отдельная job в `tests.yml` (неблокирующая, но видимая):
   ```yaml
   pip-audit:
     runs-on: ubuntu-latest
     continue-on-error: true
     steps:
       - uses: actions/checkout@v4
       - uses: actions/setup-python@v5
         with:
           python-version: "3.13"
       - run: pip install pip-audit==2.10.1
       - run: pip-audit -r backend/requirements.txt
   ```

**Коммит.** `Deps: align pins with the tested environment; fix audit findings`
(в теле — вывод pip-audit до и после).

### E1c. Docker build в CI

**Файл.** `.github/workflows/tests.yml`.

```yaml
  docker:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - run: docker build -t ai-data-pilot:ci .
```

Локально проверить нечем (Docker нет). Если job упадёт — это находка, а не
повод править `Dockerfile` вслепую: собрать лог и эскалировать.
После зелёного запуска — убрать из README оговорку о неверифицированной сборке,
если она там есть (найти grep по `docker`/`Docker`).

**Коммит.** `CI: build the Docker image on every push`.

### E1d. Убрать план рабочей сессии из репозитория  ·  решение владельца

Только после явного «да» владельца: `git rm --cached .zcode/plans/<файл>` и
`.zcode/` в `.gitignore`. Файл остаётся на диске.

**Коммит.** `Chore: untrack agent session plans`.

---

## E2. README.ru — перевод технического README  ·  `[F]` · M

**Ценность.** RU-версия — устаревшее HF-демо; EN заголовок прямо говорит, что
они не синхронизированы. Русскоязычный рекрутер читает первой именно её.

**Факты (чтением, `252d851`).** `README.md` (EN, канонический, с HF-front matter)
и `README.ru.md` (старое демо-издание). `docs/AI_HANDOFF.md`: «README.ru not
synchronized (intentional)».

**Файлы (и только они).**
- `README.ru.md` — переписать
- `README.md` — убрать оговорку о несинхронизированности (2 места: шапка и, если есть, стек)
- `backend/tests/test_docs_sync.py` — создать

**Что сделать.**
1. Прочитать `README.md` целиком. Написать `README.ru.md` как точный перевод
   технического README: та же структура, те же таблицы, те же ссылки, те же числа
   и версии. Без новых заявлений и без «улучшений». Если в `README.ru.md` есть
   ценное, чего нет в EN (например, инструкция демо на русском), — перенести это
   в конец как отдельный раздел и сказать об этом в отчёте.
2. В `README.md`: заменить фразу про несинхронизированность на
   «English | Русский — оба описывают одно и то же состояние».
3. Постоянный заслон — `backend/tests/test_docs_sync.py`: один тест, который
   читает оба файла, отбрасывает YAML-front matter, извлекает все числовые токены
   регуляркой `\d+(?:[.,]\d+)?%?` и сравнивает их мультимножества (`collections.Counter`).
   Расхождение → тест красный со списком чисел, которые есть только в одном файле.

**Критерии готовности.** `pytest tests/test_docs_sync.py -q` → passed; владелец
и архитектор выборочно сверяют 3 абзаца по смыслу; в `git status --short` — три файла.

**Не делать.** Не менять EN README, кроме оговорки. Не переводить другие документы.

**Коммит.** `Docs: Russian README is now a translation of the technical README`.

---

## E3. Сверка всех документов с фактическим состоянием  ·  `[F+S]` · M

**Предусловие.** Все выполнявшиеся шаги слиты; эксперименты Фазы D, которые
делались, записаны.

**Правило.** Ни одно число не набирается по памяти. Число тестов — из команды;
метрика — из артефакта (путь рядом); дата — из `git log`.

```bash
cd backend && .venv/bin/python -m pytest --collect-only -q 2>/dev/null | tail -1
```

| Документ | Что сверить |
|---|---|
| `README.md` (+ `README.ru.md`, если сделан E2) | число тестов; блоки «Security & reliability contracts», «Key decisions», «What's not verified»; ссылки на новые ADR и на пост-мортем (A6); каждое «not implemented» ещё правда? Пункт «Self-correction» согласован с A2b и, если D1 выполнен, — с его разделом |
| `ARCHITECTURE.md` | компоненты (usage, streaming, rate limit, history, audit API — что реально сделано); request flow (события `token`); failure boundaries; Known limits |
| `docs/AI_HANDOFF.md` | §1 (масштаб, число тестов), §2 (новые модули), §3 (новые строки таблицы — только с артефактами), §4 (история: что сделано после P1.4), §5 (закрытые пробелы убрать, новые пределы добавить; две фразы устарели после Фазы A/C: «does not cover … scenario/feedback CRUD» — запуск сценария аудируется с A1; «no read API» — с C1), §7 (процедура доказательства регрессии), §9 (команды) |
| `docs/ARCHITECTURE_AUDIT.md` | строки G6, G7; ссылка на пост-мортем (A6) |
| `docs/EVALUATION.md` | §1: «pytest (215)» → фактическое; новые харнессы в таблице; §2: метрики самокоррекции и цикла — как они определены теперь (оговорка A2b на месте) |
| `docs/EVALUATION_AUDIT.md` | разделы 9 и 10 (A2, A2b) согласованы с остальными документами; §3 «Недостаточная выборка или методика» — туда же отсылка к §10 |
| `docs/BENCHMARK_RESULTS.md` | разделы, добавленные Фазой D; §7 — статус воспроизводимости; §1 и §1b — оговорки A2b не затёрты при добавлении новых разделов |
| `docs/TRADEOFFS.md` | §1 — после D4; новые развилки, если решения приняты (подсказка последнего шага, rate limiting) |
| `docs/SAAS_ARCHITECTURE.md` | абзац «Статус строки P0» |
| `docs/DEMO.md` | добавить шаги: запуск сценария, `curl /api/audit`, токенный streaming; **прогнать демо вручную** (7 минут) и записать дату проверки |
| `docs/AI_HANDOFF.md`, `scripts/build_context.py` | в списки добавить новые модули (`app/llm/usage.py`, `app/ratelimit.py`, `app/api/routes/audit.py`, `history.py` …) |
| `backend/BENCHMARK.md`, `backend/EVALUATION.md` | это старые копии рядом с каноническими `docs/*`; если противоречат — первая строка «Устарело: см. docs/…» (удалять — только решение владельца) |

**Критерии готовности.** Каждое число в изменённых абзацах прослеживается до
команды или артефакта (архитектор проверяет выборочно 10 чисел). Ссылки
открываются. Полный набор зелёный; `test_docs_sync` зелёный.

**Коммит.** `Docs: sync README, architecture and handoff with the actual state`.

---

## E4. Итоговое ревью архитектора  ·  `[S]`

Только GLM-5.4, с полным доступом к репозиторию. Ответ на один вопрос:
«что теперь заявлено и чем каждое заявление доказано?»

```text
Ты — архитектор ai-data-pilot. Финальное ревью (docs/plan/E-hygiene.md, E4).
1. Прогони полный набор; зафиксируй число.
2. Прочитай README.md сверху вниз. Для каждого заявления назови доказательство:
   тест (имя), артефакт (путь), CI-джоба — или пометь «не доказано».
3. Прочитай docs/AI_HANDOFF.md как человек, который впервые видит проект:
   что непонятно, что устарело, что выглядит хвастовством без цифр.
4. Выдай список правок: обязательные (заявление без доказательства) и желательные.
5. Внеси обязательные правки сам, перечисли их. Не коммитить.
```

Результат — чистое дерево, в котором каждое заявление README можно проверить
одной командой. Дальше — только Stage 8 (GPU), когда появится железо.
