# Учебные данные

Единственный набор для M1–M9 — [course_pack](course_pack/README.md).
[Карта по модулям](../course/data-readiness.md) объясняет, какие задачи запускать;
[SCHEMA](SCHEMA.md) — как читать входы и эталоны.

```python
from data.loader import load_course_inputs, load_course_cases

inputs = load_course_inputs("classification", split="dev")
cases = load_course_cases("classification", split="dev")
```

В модель передавайте только разрешённые поля `input`. Эталоны нужны тестам и
самопроверке; `case_id`, `family_id`, `split`, `expected`, `basis` в промпт не входят.
Справочники лежат в `course_pack/reference/`, документы — в `course_pack/kb/`.
Форматы для упражнения ingestion — в `course_pack/fixtures/legacy_formats/`;
они изолированы от действующей базы знаний.

Намеренные конфликты документов, недоступные договоры, испорченные импорты и
security-входы — часть заданий. Manifest, scopes, версии и хеши нужны для
проверки доступа, актуальности и целостности; удалять их нельзя.

## M5.1 — карта источников и импорт

| Источник в `course_pack/` | Назначение | Ключ |
|---|---|---|
| `reference/clients.json` | SQL `clients`: имя, телефон, метаданные клиента | `client_id`; телефон не уникален и не выдаёт прав |
| `reference/price.json` | SQL `price`: код, категория, название, точная цена, единица, active, версия | `code` |
| `reference/zones.json` | SQL `service_zones`: район, active, примечание, версия | нормализованный `district` |
| `kb/*.md` и `kb/manifest.json` | Будущая KB: FAQ, условия, регламенты, договоры; права и сроки из manifest | источник и версия |
| `fixtures/legacy_formats/` | Изолированные материалы загрузчиков M5.2 | Markdown/FAQ CSV можно явно загрузить в quarantine; остальные форматы — следующие шаги |
| `reference/slots.json` | Доступность слотов для M6.8 | вне M5.1 |
| `fixtures/dirty_imports.json`, `expected/`, `scenarios.jsonl` | Только тестовые дефекты и эталоны | не рабочие справочники |

M5.1 создаёт пустые `kb_documents` и `kb_chunks`, но не загружает документы и не
создаёт векторы. У документа неизвестные версия/права остаются NULL, статус по
умолчанию `quarantine`; у чанка источник, версия и права связаны через `doc_id`.
Поля `requests.validation_outcome/reason/sources` nullable: старое обращение не
получает фиктивную успешную проверку. FK для существующего `requests.client_id`
не добавляется: ранее сохранённый ID не обязан уже присутствовать в справочнике.

Команды из корня проекта (Docker Desktop; `uv` на Mac не нужен):

```bash
dc() {
  docker compose -p student-course-2026-09-20 -f docker/docker-compose.yml "$@"
}
run_source() {
  dc run --rm --no-deps -T -v "$PWD:/workspace" -w /workspace \
    -e UV_PROJECT_ENVIRONMENT=/app/.venv -e UV_NO_SYNC=1 app "$@"
}
run_source uv run alembic upgrade head
run_source uv run python -m app.seed
```

Эти команды используют рабочую БД `intake` из Compose; PostgreSQL должен быть
запущен. Для эксперимента на отдельной БД добавьте перед `app` явный
`-e DATABASE_URL=postgresql+asyncpg://intake:intake@postgres:5432/ИМЯ_ТЕСТОВОЙ_БД`.
Тесты с очищающими фикстурами допускают только `intake_test`.
Путь по умолчанию вычисляется от исходников; альтернативная партия:
`python -m app.seed --reference-dir /path/to/reference` (три JSON-файла).

CLI печатает JSON-отчёт после commit. Exit 0 — полная партия (одинаковые дубли
допустимы); exit 2 — валидная часть сохранена, есть отклонённые/конфликтные строки;
exit 1 — ошибка файла/БД, транзакция не опубликована. Отчёт можно сохранить
перенаправлением stdout в отдельный файл **вне каталога исходных справочников**.
`total = loaded + skipped + conflicting`; `loaded` считает уникальные upsert,
а не только новые записи. В issues есть источник, позиция с 1, ключ, причина и
`admitted=false`. В SQL сохраняются источник, позиция и SHA-256 исходного файла.
Исходные файлы импортёр только читает; ничего из них не удаляет и не исправляет.

Политика партии:

- Район: Unicode NFKC, схлопывание пробелов, casefold; без угадывания географии.
- NUL в любом текстовом поле отклоняет строку с причиной `nul_in_<поле>` до SQL;
  символ не удаляется молча, исходные файлы не изменяются.
- Изменение данных между запусками обновляет ту же запись; отсутствующие в новом
  файле ключи не удаляются. Три справочника записываются одной транзакцией.
- Различные нормализованные строки одного ключа внутри файла исключаются все;
  старая запись в БД остаётся прежней. Порядок строк не определяет цену. Если одна
  версия непригодна, весь повторяющийся ключ также требует разбора. Полностью
  одинаковый дубль пропускается с причиной `duplicate_row`.
- Цена — Decimal/NUMERIC(14,2), без округления при импорте. Пустая, отрицательная,
  бесконечная или более точная, чем копейки, цена отклоняется. Явный ноль допустим.
- `active` принимает boolean, 0/1 и строки true/false/0/1. Неактивные услуги
  сохраняются. У сокращённой фикстуры D-4 неизвестные name/unit/category/version
  остаются NULL; активная услуга без name/unit не допускается.
- Категория сохраняется из прайса как метаданные, включая `Учебный контроль` из
  SRV-DEMO-15001; это не результат классификации обращения.
- `access_identity` клиента — метаданные источника, не механизм авторизации.

`data/loader.py` остаётся загрузчиком входов/эталонов для оценки с проверкой
manifest. Сидинг читает только три указанных JSON напрямую: это позволяет
проверять новые партии и обновления без изменения учебного пакета и его эталонов.

## M5.2 — текстовая загрузка Markdown и FAQ CSV

После миграции `0003` загрузчик сохраняет извлечённый текст и упорядоченные разделы
в `kb_documents.text/sections`. Раздел содержит `heading`, `level`, `text` и связан
с source_id/version документа. Поле `section` из 0002 оставлено для совместимости;
для целого документа оно NULL. `kb_chunks` не заполняется: нарезка — M5.3.

Поддерживаются ATX-заголовки (`#`–`######`) учебного пакета и fenced code blocks:
заголовок внутри кода не начинает новый раздел. Повторяющиеся заголовки не теряются.
Содержимое абзацев и Markdown-разметка внутри них сохраняются; это не HTML-renderer
и не полный CommonMark-парсер. Заголовки Setext, XLSX и OCR — вне этого этапа.
Текст берётся только из UTF-8-файла, `manifest.sections` не используется как текст.

FAQ CSV читается стандартным csv.reader, UTF-8 (допустим BOM). Заголовок содержит
ровно question, answer, section, в любом порядке; сопоставление идёт по именам.
Каждая запись даёт отдельный элемент sections с heading=section, level=1 и текстом
«Вопрос: …\nОтвет: …». Порядок и повторяющиеся названия разделов сохраняются.
Текст документа собирается из heading и text через один перевод строки, между
элементами — пустая строка, по контракту M5.3. Один CSV — один KBDocument.
CSV не проходит через Markdown-парсер; SHA-256 проверяется до выбора парсера.

Неправильный заголовок, число полей, пустые обязательные значения, NUL и неверные
кавычки отклоняют весь файл через IngestionError. csv.reader(strict=True) дополнен
проверкой кавычек исходной записи: сам reader допускает кавычки внутри некавыченного
поля. Экранированные двойные кавычки и многострочные поля поддерживаются.
Номер row в причине — номер записи данных с 1, а не физической строки; заголовок
имеет row=0. Текст полей в ошибку не включается. Даже после корректных записей ошибка
не сохраняет частичный документ; следующий файл обрабатывается обычным путём.

Из manifest берутся `source_id`, `version`, `scope`, `status`, `valid_from/to`,
`applies_to`. Хеш проверяется **до** извлечения: SHA-256 исходных байтов, включая
переводы строк. В KB manifest поле называется `content_hash`, в legacy manifest —
`sha256`; формула одинакова. Неизвестные версия и даты остаются NULL.
Для legacy без source_id используется стабильный локатор
`<путь manifest относительно проекта>#<путь файла из manifest>`; вне проекта
путь manifest абсолютный. Имя файла не используется для угадывания версии.

Успешное извлечение и допуск различаются: quarantine остаётся quarantine;
отсутствие scope, хеша или записи в manifest также даёт quarantine.
Сохраняются исходный `manifest_status`, путь manifest и `ingestion_reason`.
`admitted=true` в отчёте означает только допуск по метаданным, не наличие индекса
или разрешение любому клиенту: фильтры scope и периода действия нужны в M5.5/M5.10.
Одинаковый хеш не объединяет разные source_id. Повтор `(source_id, version)`
обновляет ту же запись, включая изменение scope. Для NULL-версии идентичность —
точная пара `(source_id, filename)`: filename сохраняется как нормализованный путь
от корня проекта (вне проекта — абсолютный). Хеш не входит в ключ, поэтому изменение
текста обновляет ту же запись. Переименование файла не угадывается как перенос.
Миграция 0003 сохраняет все прежние документы, ID и связи kb_chunks; индекс этой
пары неуникальный, чтобы не потерять допустимые старые дубли. Если совпало несколько
строк, результат — `ambiguous_document_identity`, ни одна не меняется. Импортёр
сериализует записи одной NULL-идентичности транзакционной advisory-блокировкой;
прямые SQL-записи должны соблюдать тот же протокол или разбирать дубли явно.
Старые версии не удаляются на этом этапе.

Из корня проекта с функцией `run_source`, определённой выше:

```bash
run_source uv run alembic upgrade head
run_source uv run python -m app.ingest \
  --manifest data/course_pack/kb/manifest.json --file faq-1.md
run_source uv run python -m app.ingest \
  --manifest data/course_pack/fixtures/legacy_formats_manifest.json \
  --file legacy_formats/faq.md
run_source uv run python -m app.ingest \
  --manifest data/course_pack/fixtures/legacy_formats_manifest.json \
  --file legacy_formats/faq.csv
```

`--file` можно повторить для партии; пути считаются относительно manifest.
Абсолютные пути и выход за его каталог не допускаются. Каждый успешный документ
фиксируется отдельной транзакцией. Отсутствие файла, неверный хеш, повреждённый
UTF-8, NUL или ошибка БД дают отдельный результат с file/manifest/reason;
остальные источники продолжают обрабатываться. При ошибке файла прежний проверенный
текст, хеш и ID сохраняются; отчёт партии помечается incomplete. Валидные метаданные
из однозначной записи доверенного manifest могут только ограничить прежний допуск:
отозвать его (quarantine/NULL) или сузить all до конкретного клиента. Публикация,
расширение прав, смена клиента и создание документа требуют успешной проверки файла.
В отчёте ошибки `access_restricted` показывает применение ограничения. CLI принимает
manifest от оператора; это доверенная конфигурация, не содержимое пользовательского
обращения. При ошибке самих метаданных или неоднозначной идентичности обновления нет.
При невозможности прочитать manifest партия не запускается.
CLI: exit 0 — все выбранные файлы обработаны (карантин не ошибка парсинга),
exit 2 — партия неполна, exit 1 — ошибка manifest. JSON-отчёт идёт в stdout,
тексты документов в него не включаются. Для проверки текста читайте запись БД.

### Проверка CSV после первого ответа M5.8

Настоящий faq.csv дал 4 раздела: процессы, режим, оплата, процессы. Фактический
элемент sections[2], прочитанный из PostgreSQL:

```json
{"heading":"оплата","level":1,"text":"Вопрос: Принимаете карты?\nОтвет: Да, оплата после работ"}
```

Повтор сохранил тот же document_id и одну строку документа. status=quarantine,
access_scope=NULL, version=NULL, admitted=false. Прямой вызов chunk_document на
тексте и метаданных ORM сохранил вопрос и полный ответ вместе; section_refs с
section_index=2 и section=«оплата» охватывает эту пару. Записей kb_chunks не создано.

Смешанная партия: bad.csv содержит две корректные записи и ошибочную третью;
после него идёт good.csv. У обоих в тестовом manifest верный SHA-256.
Результат: loaded=1, failed=1, incomplete=true; bad.csv получает
csv_invalid_quotes: row=3, good.csv сохранён с четырьмя разделами. В БД только
good.csv, частичного bad.csv нет. Через app.ingest подтверждён exit 2.

Для проверок создан отдельный временный PostgreSQL-контейнер без постоянного тома,
с БД intake_test внутри него. Штатный guard фикстур и сами фикстуры не изменялись.
Существующие intake/intake_test находятся в другом контейнере и не очищаются.
Команды из корня проекта (используют уже собранные образы и локальный кеш M4):

```bash
docker run -d --name student-csv-test-db \
  --network student-course-2026-09-20_default --tmpfs /var/lib/postgresql/data \
  -e POSTGRES_USER=intake -e POSTGRES_PASSWORD=intake -e POSTGRES_DB=intake_test \
  student-course-2026-09-20-postgres:latest

run_csv() {
  docker compose -p student-course-2026-09-20 -f docker/docker-compose.yml \
    run --rm --no-deps -T -v "$PWD:/workspace:ro" -w /workspace \
    -v /tmp/student-course-m53-hf:/hf -e HF_HOME=/hf -e HF_HUB_OFFLINE=1 \
    -e DATABASE_URL=postgresql+asyncpg://intake:intake@student-csv-test-db:5432/intake_test \
    -e REDIS_URL=redis://redis:6379/1 -e API_KEYS=test-key \
    -e JWT_SECRET=test-secret-test-secret-test-secret-32 \
    -e DB_POOL_SIZE=5 -e DB_MAX_OVERFLOW=10 \
    -e UV_PROJECT_ENVIRONMENT=/app/.venv -e UV_NO_SYNC=1 \
    -e PYTHONDONTWRITEBYTECODE=1 -e PYTEST_ADDOPTS='-p no:cacheprovider' \
    -e RUFF_CACHE_DIR=/tmp/ruff -e MYPY_CACHE_DIR=/tmp/mypy \
    -e LLM_API_KEY=review-placeholder -e LLM_MODEL=review-model \
    -e LLM_BASE_URL=https://provider.invalid/v1 \
    -e RUN_LLM_LIVE=0 -e RUN_EMBEDDING_LIVE=1 app "$@"
}
run_csv uv run pytest tests/unit/test_csv_ingestion.py \
  tests/integration/test_csv_ingestion.py tests/unit/test_markdown_ingestion.py \
  tests/integration/test_markdown_ingestion.py -s
run_csv make test
run_csv make lint
run_csv make typecheck
git diff --check
# После окончания проверок удаляется только созданный выше временный контейнер.
docker rm -f student-csv-test-db
```

Профильный набор CSV и регрессии Markdown: **46 passed**. Полный make test:
**183 passed, 1 skipped** (платный LLM-тест). make lint прошёл, включая проверку
форматирования; make typecheck — 47 файлов без ошибок; git diff --check прошёл.
Контрольные суммы полных дампов данных intake и исходной intake_test до и после
совпали; все 6 записей llm_calls сохранены. Временный контейнер удалён.
Миграции, зависимости, учебные исходники и алгоритм M5.3 не менялись.
Платных LLM-вызовов нет. Изменения оставлены локально для отдельного ревью.

## M5.3 — нарезка проверенного текста

`chunk_document(document.text, metadata_from_document(document))` принимает запись
M5.2 и возвращает воспроизводимые чанки с происхождением и правами, без записи
индекса. Конфигурация 96/16, ограничения, сравнение с 64/16, фактические фрагменты
и команды проверок: [отчёт M5.3](m53-chunking.md).

## M5.4 — индекс и обновление документа

`python -m app.index --manifest data/course_pack/kb/manifest.json --file arrival-2.md`
загружает документ через M5.2, нарезает его M5.3 и атомарно заменяет его индекс.
Нужны миграция 0004, PostgreSQL с pgvector и реальные веса модели M4.
Правила допуска, схема публикации, результаты и команды Docker для intake_test:
[отчёт M5.4](m54-indexing.md).

## M5.5 — векторный поиск с правилами доступа

`python -m app.search "Работаете ли вы в выходные?"` возвращает только публичных
кандидатов. Контракт retrieve, доверенные серверные фикстуры, фактические ранги
и проверки доступа: [отчёт M5.5](m55-retrieval.md).

## M5.8 — первый проход ответа по источникам

`python -m app.answer "Работаете в выходные?"` соединяет retrieve и генератор
через клиент M2. Нужны миграция 0005 и локальная конфигурация LLM_*.
Результаты управляемых проверок, статус живого прогона и команды:
[отчёт M5.8](m58-grounded-generation.md).
