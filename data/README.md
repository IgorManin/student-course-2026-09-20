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
| `fixtures/legacy_formats/` | Изолированные материалы загрузчиков M5.2 | Markdown/FAQ CSV/XLSX/DOCX/PDF/JSON/PNG можно загрузить в quarantine; OCR требует сверки |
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

## M5.2 — текстовая загрузка Markdown, FAQ CSV, XLSX, DOCX и PDF

После миграции `0003` загрузчик сохраняет извлечённый текст и упорядоченные разделы
в `kb_documents.text/sections`. Раздел содержит `heading`, `level`, `text` и связан
с source_id/version документа. Поле `section` из 0002 оставлено для совместимости;
для целого документа оно NULL. `kb_chunks` не заполняется: нарезка — M5.3.

Поддерживаются ATX-заголовки (`#`–`######`) учебного пакета и fenced code blocks:
заголовок внутри кода не начинает новый раздел. Повторяющиеся заголовки не теряются.
Содержимое абзацев и Markdown-разметка внутри них сохраняются; это не HTML-renderer
и не полный CommonMark-парсер. Заголовки Setext и OCR — вне этого этапа.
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

XLSX читается openpyxl из уже проверенных исходных байтов, с `read_only=True`,
`data_only=False`, `keep_links=False`; открытая книга закрывается и при ошибке.
Одна книга даёт один документ. Листы обходятся в порядке книги, первая строка
каждого листа задаёт заголовки столбцов. Каждая непустая строка данных становится
отдельным разделом: `heading="<имя листа> — строка <номер Excel>"`, `level=1`.
В `text` раздела пары `заголовок: значение` соединены одиночными переводами строк.
Имена листов, заголовки и значения берутся из книги; пустая ячейка сохраняет
позицию и пустое значение, ноль и литерал `-` не теряются. Пустые строки данных
пропускаются без перенумерации физических строк. Хвостовые пустые заголовки
игнорируются, но непустое значение без заголовка, пустой заголовок внутри таблицы
или повтор заголовка дают ошибку. Пустая таблица не создаёт документ.

Формулы отклоняются с `xlsx_formula: sheet=<лист>; cell=<координата>`;
ошибки ячеек Excel — с `xlsx_cell_error`. Формулы не вычисляются и кешированные
результаты не используются. Ошибки открытия и чтения книги дают `xlsx_parse_error`.
Любая ошибка отклоняет весь файл, включая ранее прочитанные строки.
Текст документа собирается из разделов по тому же контракту M5.3, что и CSV.
Четыре пары одной строки остаются одним блоком; `section_refs` сохраняет ссылку
на конкретную строку даже при объединении соседних разделов в один чанк.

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
dc build app # Установить зависимости из текущего uv.lock, включая парсеры документов.
run_source uv run alembic upgrade head
run_source uv run python -m app.ingest \
  --manifest data/course_pack/kb/manifest.json --file faq-1.md
run_source uv run python -m app.ingest \
  --manifest data/course_pack/fixtures/legacy_formats_manifest.json \
  --file legacy_formats/faq.md
run_source uv run python -m app.ingest \
  --manifest data/course_pack/fixtures/legacy_formats_manifest.json \
  --file legacy_formats/faq.csv
run_source uv run python -m app.ingest \
  --manifest data/course_pack/fixtures/legacy_formats_manifest.json \
  --file legacy_formats/reglament_SLA.xlsx
run_source uv run python -m app.ingest \
  --manifest data/course_pack/fixtures/legacy_formats_manifest.json \
  --file legacy_formats/zony_i_pravila.docx
run_source uv run python -m app.ingest \
  --manifest data/course_pack/fixtures/legacy_formats_manifest.json \
  --file legacy_formats/garantia_usloviya.pdf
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

### Проверка XLSX в отдельном PostgreSQL

Зависимость добавлена через `uv add --no-sync 'openpyxl>=3.1,<4'`; в lock-файле
openpyxl 3.1.5 и et-xmlfile 2.0.0. Перед запуском пересоберите образ: штатный
Dockerfile устанавливает зависимости командой `uv sync --locked`.
Следующие команды используют отдельный PostgreSQL без постоянного тома;
существующие `intake` и `intake_test` не используются тестовыми фикстурами.
Нужны сеть Compose, образ PostgreSQL и локальный кеш M4, как в CSV-проверке выше.

```bash
docker build -f docker/Dockerfile -t student-xlsx-check:local .
docker run -d --name student-xlsx-test-db \
  --network student-course-2026-09-20_default --tmpfs /var/lib/postgresql/data \
  -e POSTGRES_USER=intake -e POSTGRES_PASSWORD=intake -e POSTGRES_DB=intake_test \
  student-course-2026-09-20-postgres:latest

run_xlsx() {
  docker run --rm --network student-course-2026-09-20_default -i \
    -v "$PWD:/workspace:ro" -w /workspace \
    -v /tmp/student-course-m53-hf:/hf -e HF_HOME=/hf -e HF_HUB_OFFLINE=1 \
    -e DATABASE_URL=postgresql+asyncpg://intake:intake@student-xlsx-test-db:5432/intake_test \
    -e REDIS_URL=redis://redis:6379/1 -e API_KEYS=test-key \
    -e JWT_SECRET=test-secret-test-secret-test-secret-32 \
    -e DB_POOL_SIZE=5 -e DB_MAX_OVERFLOW=10 \
    -e UV_PROJECT_ENVIRONMENT=/app/.venv -e UV_NO_SYNC=1 \
    -e PYTHONDONTWRITEBYTECODE=1 -e PYTEST_ADDOPTS='-p no:cacheprovider' \
    -e RUFF_CACHE_DIR=/tmp/ruff -e MYPY_CACHE_DIR=/tmp/mypy \
    -e LLM_API_KEY=review-placeholder -e LLM_MODEL=review-model \
    -e LLM_BASE_URL=https://provider.invalid/v1 \
    -e RUN_LLM_LIVE=0 -e RUN_EMBEDDING_LIVE=1 student-xlsx-check:local "$@"
}
run_xlsx uv run pytest tests/unit/test_xlsx_ingestion.py \
  tests/integration/test_xlsx_ingestion.py tests/unit/test_csv_ingestion.py \
  tests/integration/test_csv_ingestion.py tests/unit/test_markdown_ingestion.py \
  tests/integration/test_markdown_ingestion.py -s
run_xlsx make test
run_xlsx make lint
run_xlsx make typecheck
git diff --check
docker rm -f student-xlsx-test-db
```

Профильный тест загружает настоящую книгу через `python -m app.ingest` дважды,
проверяет одну запись с прежним ID, quarantine, NULL scope/версию/даты и отсутствие
записей `kb_chunks`. Печатает прочитанный из PostgreSQL `XLSX_NORMAL` и фактический
`XLSX_REF` из штатного `chunk_document`. Проверяет ссылки на все четыре строки.
Смешанная партия с верным SHA-256 читает корректную строку 2, затем отклоняет
формулу B3: `loaded=1`, `failed=1`, `incomplete=true`, CLI exit 2. Частичного
документа нет; следующий файл сохранён. Отдельно проверяется нечитаемый XLSX.

Фактический результат: профильные проверки **64 passed**; `make test` —
**201 passed, 1 skipped** (платный LLM-тест); `make lint`, `make typecheck`
(47 файлов) и `git diff --check` прошли. В PostgreSQL раздел строки 2:

```json
{"heading":"SLA — строка 2","level":1,"text":"Тип заявки: Обычная\nРеакция: 1 час\nВыезд: 24 часа\nЭскалация при: сумма>15000"}
```

Штатная нарезка дала ссылку
`{"section":"SLA — строка 2","section_index":0,"page":null,"start_char":0,"end_char":92}`.
Все четыре пары содержатся в этом диапазоне целиком. Проверенные текст и хеш
реальной книги сохраняются; повтор CLI сохраняет тот же ID и одну запись.
Контрольные суммы data-only дампов существующих `intake` и `intake_test` до/после
совпали (случайные маркеры `\restrict`/`\unrestrict` исключены из сравнения).
Временный контейнер удалён. Схема БД, алгоритм M5.3 и учебные исходники не менялись.

### DOCX: основное тело, абзацы и простые таблицы

`python-docx` читает уже проверенные байты через `Document(BytesIO(raw))`.
`iter_inner_content()` сохраняет порядок абзацев и таблиц. Один файл даёт один
документ; у настоящего `zony_i_pravila.docx` семь sections: заглавие стиля `Title`
с `level=1` и пустым text, три абзаца и три строки данных таблицы с `level=2`.
Заглавие входит в нумерацию абзацев. Таблицы нумеруются отдельно, их первая строка
задаёт названия колонок и входит в нумерацию строк. Пустые абзацы и строки данных
пропускаются без перенумерации остальных. Структурные heading — `Абзац 3` и
`Таблица 1 — строка 4`; номер страницы неизвестен. Исходные текст и заглавие
не пересказываются. Ячейки сопоставляются по позиции, пустая ячейка не сдвигает
следующие значения. Текст документа собирается по общему контракту sections.

Объём этого шага — основное тело и прямоугольные таблицы без объединений.
Вложенные/объединённые таблицы и строки с пропущенными крайними колонками
отклоняются как `docx_unsupported_table`; пустые или повторяющиеся заголовки
отклоняются явно. Колонтитулы, примечания, исправления Word и текстовые поля
не входят в контракт извлечения. OCR — отдельный этап.
Ошибки открытия пакета, XML и чтения блоков дают `docx_parse_error`.
Результат не сохраняется до завершения разбора всего документа.

### Проверка DOCX в отдельном PostgreSQL

Зависимость добавлена через `uv add --no-sync 'python-docx>=1.2,<2'`;
lock фиксирует python-docx 1.2.0 и lxml 6.2.1. Сборка использует штатный
`uv sync --locked`. Нужны сеть Compose, образ PostgreSQL и локальный кеш M4,
как для XLSX выше. БД ниже находится в отдельном временном контейнере.

```bash
docker build -f docker/Dockerfile -t student-docx-check:local .
docker run -d --name student-docx-test-db \
  --network student-course-2026-09-20_default --tmpfs /var/lib/postgresql/data \
  -e POSTGRES_USER=intake -e POSTGRES_PASSWORD=intake -e POSTGRES_DB=intake_test \
  student-course-2026-09-20-postgres:latest

run_docx() {
  docker run --rm --network student-course-2026-09-20_default -i \
    -v "$PWD:/workspace:ro" -w /workspace \
    -v /tmp/student-course-m53-hf:/hf -e HF_HOME=/hf -e HF_HUB_OFFLINE=1 \
    -e DATABASE_URL=postgresql+asyncpg://intake:intake@student-docx-test-db:5432/intake_test \
    -e REDIS_URL=redis://redis:6379/1 -e API_KEYS=test-key \
    -e JWT_SECRET=test-secret-test-secret-test-secret-32 \
    -e DB_POOL_SIZE=5 -e DB_MAX_OVERFLOW=10 \
    -e UV_PROJECT_ENVIRONMENT=/app/.venv -e UV_NO_SYNC=1 \
    -e PYTHONDONTWRITEBYTECODE=1 -e PYTEST_ADDOPTS='-p no:cacheprovider' \
    -e RUFF_CACHE_DIR=/tmp/ruff -e MYPY_CACHE_DIR=/tmp/mypy \
    -e LLM_API_KEY=review-placeholder -e LLM_MODEL=review-model \
    -e LLM_BASE_URL=https://provider.invalid/v1 \
    -e RUN_LLM_LIVE=0 -e RUN_EMBEDDING_LIVE=1 student-docx-check:local "$@"
}
run_docx uv run pytest tests/unit/test_docx_ingestion.py \
  tests/integration/test_docx_ingestion.py tests/unit/test_markdown_ingestion.py \
  tests/integration/test_markdown_ingestion.py tests/unit/test_csv_ingestion.py \
  tests/integration/test_csv_ingestion.py tests/unit/test_xlsx_ingestion.py \
  tests/integration/test_xlsx_ingestion.py -s
run_docx make test
run_docx make lint
run_docx make typecheck
git diff --check
docker rm -f student-docx-test-db
```

Тест настоящего файла дважды вызывает штатный CLI и читает запись PostgreSQL:
quarantine, admitted=false, NULL scope/версия/даты, прежний ID, одна запись и
отсутствие `kb_chunks`. Затем `chunk_document` получает сохранённые text/sections.
Тест печатает `DOCX_SECTION` и `DOCX_REF` для абзаца с Колпино и планового ТО;
проверяет полный текст по фактическим границам ссылок, без фиксированных смещений.
Смешанная партия использует DOCX с испорченным `word/document.xml` и верным SHA-256,
затем корректный DOCX: ожидаются `docx_parse_error`, отсутствие частичной записи,
`loaded=1`, `failed=1`, `incomplete=true`, CLI exit 2.

Фактические контрольные sections, прочитанные из PostgreSQL:

```json
{"heading":"Абзац 3","level":2,"text":"Пригороды не обслуживаются: Пушкин, Колпино, Кронштадт, Петергоф, Сестрорецк, Всеволожск."}
{"heading":"Таблица 1 — строка 4","level":2,"text":"Тип: Плановое ТО\nСрок: по записи"}
```

Штатная M5.3 вернула ссылки:

```json
{"section":"Зоны обслуживания и правила выезда / Абзац 3","section_index":2,"page":null,"start_char":0,"end_char":133}
{"section":"Зоны обслуживания и правила выезда / Таблица 1 — строка 4","section_index":6,"page":null,"start_char":179,"end_char":268}
```

Это наблюдённые границы для текущей конфигурации, не фиксированные условия теста.
В каждом диапазоне соответствующий контрольный текст содержится целиком.

Проверки в контейнере с обновлённым lock-файлом: профильный набор **75 passed**;
`make test` — **212 passed, 1 skipped** (платный LLM-тест). `make lint`,
`make typecheck` (47 файлов) и `git diff --check` прошли. Data-only дампы
существующих `intake` и `intake_test` до/после совпали после исключения случайных
маркеров `\restrict`/`\unrestrict`. Временный PostgreSQL удалён.
Схема БД, алгоритм M5.3 и учебные исходники не менялись.

### PDF с текстовым слоем

`extract_pdf` получает исходные байты после общей проверки SHA-256 и читает их
через `PdfReader(BytesIO(raw), strict=True)`. Один файл — один документ, страницы
обходятся по порядку. У каждой страницы собственный section с
`heading="Страница N"`, `level=1`, `page=N`; физическая нумерация начинается с 1.
Заголовок документа остаётся внутри текста страницы. Удаляются только завершающие
CR/LF извлечения, внутренние переводы строк и формулировки сохраняются.
Текст документа собирается из sections по общему контракту M5.3.

**В режиме `--pdf-ocr off` даже одна страница без извлекаемого текста отклоняет весь PDF**,
включая намеренно пустую страницу. Пустое или пробельное извлечение возвращает
`pdf_no_text: page=N`. Ошибка открытия, обхода страниц или чтения содержимого —
`pdf_parse_error`; файл без страниц тоже отклоняется как `pdf_parse_error`.
Ни заголовок `Страница N`, ни отсутствие исключения при открытии не считаются
успешным извлечением. Сохранение выполняется только после чтения всех страниц.
Следующий файл партии обрабатывается обычным путём, ошибки дают CLI exit 2.
Настоящий `reglament_vyezda_SCAN.pdf` открывается, но возвращает пустой текст:
`pdf_no_text: page=1`. OCR автоматически не запускается.

`garantia_usloviya.pdf` даёт один section: заголовок «Условия гарантии» и четыре
предложения, включая срок 12 месяцев с даты акта и полное исключение по вине клиента.
Штатная M5.3 сохраняет `page=1` в `section_refs`. Если неделимый абзац превышает
окно M5.3, нарезка возвращает `atomic_block_exceeds_window`, а не обрезает текст.
Этот шаг не меняет алгоритм нарезки длинных страниц.

### Проверка PDF в отдельном PostgreSQL

Зависимость добавлена через `uv add --no-sync 'pypdf>=6.21,<7'`; lock фиксирует
pypdf 6.21.4. Сборка использует штатный `uv sync --locked`. Нужны сеть Compose,
образ PostgreSQL и локальный кеш M4, как в проверках выше. БД ниже находится
в отдельном временном контейнере; существующие intake/intake_test не очищаются.

```bash
docker build -f docker/Dockerfile -t student-pdf-check:local .
docker run -d --name student-pdf-test-db \
  --network student-course-2026-09-20_default --tmpfs /var/lib/postgresql/data \
  -e POSTGRES_USER=intake -e POSTGRES_PASSWORD=intake -e POSTGRES_DB=intake_test \
  student-course-2026-09-20-postgres:latest

run_pdf() {
  docker run --rm --network student-course-2026-09-20_default -i \
    -v "$PWD:/workspace:ro" -w /workspace \
    -v /tmp/student-course-m53-hf:/hf -e HF_HOME=/hf -e HF_HUB_OFFLINE=1 \
    -e DATABASE_URL=postgresql+asyncpg://intake:intake@student-pdf-test-db:5432/intake_test \
    -e REDIS_URL=redis://redis:6379/1 -e API_KEYS=test-key \
    -e JWT_SECRET=test-secret-test-secret-test-secret-32 \
    -e DB_POOL_SIZE=5 -e DB_MAX_OVERFLOW=10 \
    -e UV_PROJECT_ENVIRONMENT=/app/.venv -e UV_NO_SYNC=1 \
    -e PYTHONDONTWRITEBYTECODE=1 -e PYTEST_ADDOPTS='-p no:cacheprovider' \
    -e RUFF_CACHE_DIR=/tmp/ruff -e MYPY_CACHE_DIR=/tmp/mypy \
    -e LLM_API_KEY=review-placeholder -e LLM_MODEL=review-model \
    -e LLM_BASE_URL=https://provider.invalid/v1 \
    -e RUN_LLM_LIVE=0 -e RUN_EMBEDDING_LIVE=1 student-pdf-check:local "$@"
}
run_pdf uv run pytest tests/unit/test_pdf_ingestion.py \
  tests/integration/test_pdf_ingestion.py tests/unit/test_markdown_ingestion.py \
  tests/integration/test_markdown_ingestion.py tests/unit/test_csv_ingestion.py \
  tests/integration/test_csv_ingestion.py tests/unit/test_xlsx_ingestion.py \
  tests/integration/test_xlsx_ingestion.py tests/unit/test_docx_ingestion.py \
  tests/integration/test_docx_ingestion.py -s
run_pdf make test
run_pdf make lint
run_pdf make typecheck
git diff --check
docker rm -f student-pdf-test-db
```

Тест настоящего PDF дважды вызывает CLI, читает запись PostgreSQL и проверяет
один документ с прежним ID, quarantine, admitted=false, NULL scope/версию/даты,
отсутствие `kb_chunks`. Через `metadata_from_document` передаёт сохранённые
text/sections штатной M5.3 и печатает `PDF_QUOTE` и `PDF_REF`. Проверяет всю страницу
по фактическим границам ссылки, не фиксируя смещения, токены или число чанков.
Смешанные партии отдельно проверяют скан, пустую вторую страницу после читаемой
первой и повреждённый PDF с верным хешем. Следующий корректный файл сохраняется;
частичного документа нет. Неверный хеш повреждённого файла отклоняется до парсера.

Фактическая ссылка из проверки сохранённого документа:

```json
{"section":"Страница 1","section_index":0,"page":1,"start_char":0,"end_char":257}
```

Срез по этим границам:

```text
Страница 1

Условия гарантии
Гарантия на выполненные работы — 12 месяцев с даты акта.
Гарантия не распространяется на повреждения по вине клиента.
Для гарантийного случая необходим номер заявки и акт.
Срок рассмотрения обращения по гарантии — 3 рабочих дня.
```

В режиме `--pdf-ocr off` реальный скан даёт `pdf_no_text: page=1`, PDF с пустой второй страницей —
`pdf_no_text: page=2`, повреждённый PDF — `pdf_parse_error`. В каждой смешанной
партии с верными хешами следующий файл сохранён: `loaded=1`, `failed=1`,
`incomplete=true`, CLI exit 2. При неверном хеше — `content_hash_mismatch`.

Проверки в контейнере с обновлённым lock-файлом: профильный набор **93 passed**;
`make test` — **230 passed, 1 skipped** (платный LLM-тест). `make lint`,
`make typecheck` (47 файлов) и `git diff --check` прошли. Data-only дампы
существующих `intake` и `intake_test` до/после совпали после исключения случайных
маркеров `\restrict`/`\unrestrict`. Временный PostgreSQL удалён.
Схема БД, алгоритм M5.3 и учебные исходники не менялись.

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

### PDF OCR и R-C6

`--pdf-ocr off|tesseract` по умолчанию выключен. Проверка SHA-256 исходных
байтов предшествует PDF и OCR. Текстовые страницы обрабатываются прежним путём;
пустой слой при `off` даёт `pdf_no_text: page=N`. При `tesseract` конкретная
физическая страница рендерится Poppler при 300 DPI из тех же проверенных байтов,
затем распознаётся `tesseract page.png stdout -l rus --psm 3`.
Временный каталог удаляется при успехе и ошибке. Каждый процесс ограничен 60 секундами.
Пустой OCR даёт `ocr_no_text: page=N`, тайм-аут — `ocr_timeout: page=N`,
ошибка процесса/доступа — `ocr_process_error: page=N`. Намеренно пустая страница
также отклоняет весь файл. Ошибка поздней страницы не сохраняет частичный документ;
следующий файл обрабатывается, партия получает `incomplete=true`, CLI — exit 2.

В `sections` OCR-страницы сохраняются `extraction_method=ocr`, `ocr_engine`,
`ocr_engine_version`, `ocr_language=rus`, `render_dpi=300`,
`quality_review_required=true`, исходный физический `page` (с 1).
Внутренние переносы сохраняются; удаляются только завершающие CR/LF.
Даже при разрешающем manifest весь документ остаётся `quarantine`, `admitted=false`,
с причиной `ocr_quality_review_required`. `manifest_status` хранится отдельно.
Повтор и наличие scope не подтверждают качество. Индексация отклоняет такой документ
до нарезки и embeddings. При обновлении существующей записи триггер ACL переводит
старые чанки в quarantine, и retrieval их не выдаёт. При ошибке обновления прежний
проверенный текст сохраняется, доверенный отзыв прав применяется как раньше.
Ручное подтверждение OCR, PNG и JSON не входят в этот шаг.

Реальный прогон: Tesseract 5.3.0, Poppler/pdftoppm 22.12.0, `rus`, `--psm 3`,
300 DPI. Сырой stdout (в конце также завершающий перевод строки):

```text
РЕГЛАМЕНТ ВЫЕЗДА МАСТЕРА

Мастер выезжает в течение 24 часов.
Срочные заявки — в день обращения.
При отсутствии клиента выезд переносится.

Оплата после выполнения работ.
```

«24 часов» и «Срочные заявки — в день обращения.» совпали с изображением,
включая длинное тире. Абзацные разрывы выше — результат Tesseract.
Это не результат controlled_downstream: в R-C6 отдельно подаётся точный
`corrupted_text` из `fixtures/ocr.json`. При published/all и действующей дате
проверяется весь путь ingestion → запрет индексации (0 вызовов embeddings) →
retrieval без кандидатов → `found=false, sources=[], reason=no_evidence`.
В отдельном состоянии БД текстовый PDF с `clean_text` проходит тот же путь и
возвращает цитату с источником. Дополнительно проверяется обновление ранее
опубликованной записи непроверенным OCR и исчезновение её старых чанков из поиска.

Воспроизведение из корня проекта (Docker network и кэш модели — как в M5.3 выше).
Создаётся отдельный PostgreSQL без постоянного тома; существующие intake/intake_test
не используются. Dockerfile ставит `poppler-utils`, `tesseract-ocr`,
`tesseract-ocr-rus`; новых Python-зависимостей нет, сборка выполняет `uv sync --locked`.

```bash
docker build -f docker/Dockerfile -t student-ocr-check:local .
docker run -d --name student-ocr-test-db \
  --network student-course-2026-09-20_default --tmpfs /var/lib/postgresql/data \
  -e POSTGRES_USER=intake -e POSTGRES_PASSWORD=intake -e POSTGRES_DB=intake_test \
  student-course-2026-09-20-postgres:latest
until docker exec student-ocr-test-db pg_isready -U intake -d intake_test; do sleep 1; done

run_ocr() {
  docker run --rm --network student-course-2026-09-20_default -i \
    -v "$PWD:/workspace:ro" -w /workspace \
    -v /tmp/student-course-m53-hf:/hf -e HF_HOME=/hf -e HF_HUB_OFFLINE=1 \
    -e DATABASE_URL=postgresql+asyncpg://intake:intake@student-ocr-test-db:5432/intake_test \
    -e REDIS_URL=redis://redis:6379/1 -e API_KEYS=test-key \
    -e JWT_SECRET=test-secret-test-secret-test-secret-32 \
    -e APP_ENV=local -e JWT_TTL_MIN=60 -e LOG_LEVEL=WARNING \
    -e DB_POOL_SIZE=5 -e DB_MAX_OVERFLOW=10 \
    -e UV_PROJECT_ENVIRONMENT=/app/.venv -e UV_NO_SYNC=1 \
    -e PYTHONDONTWRITEBYTECODE=1 -e PYTEST_ADDOPTS='-p no:cacheprovider' \
    -e RUFF_CACHE_DIR=/tmp/ruff -e MYPY_CACHE_DIR=/tmp/mypy \
    -e LLM_API_KEY=review-placeholder -e LLM_MODEL=review-model \
    -e LLM_BASE_URL=https://provider.invalid/v1 \
    -e RUN_LLM_LIVE=0 -e RUN_EMBEDDING_LIVE=1 student-ocr-check:local "$@"
}
run_ocr uv run pytest tests/unit/test_pdf_ocr.py tests/integration/test_pdf_ocr.py -s
run_ocr make test
run_ocr make lint
run_ocr make typecheck
git diff --check

# Тестовая фикстура удаляет схему; восстановить перед ручным CLI-прогоном.
run_ocr uv run alembic upgrade head
run_ocr python -m app.ingest \
  --manifest data/course_pack/fixtures/legacy_formats_manifest.json \
  --file legacy_formats/reglament_vyezda_SCAN.pdf --pdf-ocr tesseract
run_ocr tesseract --version
run_ocr pdftoppm -v
# Независимый сырой OCR без импорта: временные файлы исчезают с контейнером.
run_ocr sh -c 'pdftoppm -f 1 -l 1 -singlefile -r 300 -png \
  data/course_pack/fixtures/legacy_formats/reglament_vyezda_SCAN.pdf /tmp/page && \
  tesseract /tmp/page.png stdout -l rus --psm 3'
# Удалять только созданный для этого прогона контейнер.
docker rm -f student-ocr-test-db
```

Нарезка M5.3 сохраняет прежний предел: слишком длинный неделимый абзац отклоняется,
а не обрезается. Номера страниц и фактические границы section_refs проверяются
на сохранённом смешанном PDF прямым вызовом chunk_document без публикации OCR.

Проверка шага: профильные OCR-тесты — 14 passed; OCR вместе с регрессиями
Markdown/CSV/XLSX/DOCX/PDF и индекса — 118 passed. Полный `make test` —
244 passed, 1 skipped (live LLM), 2 warnings из существующих тестов embeddings/JWT.
`make lint`, `make typecheck` (48 файлов) и `git diff --check` прошли.
Образ собран с `uv sync --locked`. После проверки временный PostgreSQL удалён;
для повторения команд его нужно создать заново по инструкции выше.


### JSON-документы KB и R-C8

`app.ingest` принимает `.json` как документ базы знаний. Проверка SHA-256 исходных
байтов выполняется до `extract_json`. Поддерживается непустой объект верхнего уровня:
каждый ключ в исходном порядке даёт section (`heading` — ключ, `level=1`, `text` —
JSON-представление значения с `ensure_ascii=False`). Страница неизвестна. Массивы,
типы значений и вложенные пары сохраняются; значения полей API в парсере не зашиты.
Числовые токены сохраняются в исходной записи без преобразования в float, в том числе
в массивах и вложенных объектах: `1e-400`, `9007199254740993.0`, `1e400` остаются
JSON-числами без кавычек. Строка `"1e-400"` остаётся строкой с кавычками.
Сохраняются также знак нуля, регистр экспоненты и завершающие нули числового токена.
Регрессии независимо сравнивают исходную и сохранённую структуры через Decimal.
Полный текст собирается по контракту M5.3: heading и text через перевод строки,
разделы через пустую строку. Пустой heading не добавляет отдельный перевод строки.

Причины отказа:
- `json_parse_error` — ошибки декодирования/синтаксиса, явные NaN/Infinity,
  непредставимый Unicode; корректные числа с большой экспонентой допускаются;
- `json_nonempty_object_required` — пустой объект или другой корневой тип;
- `json_duplicate_key` — повторный ключ, включая вложенные объекты;
- `json_invalid_text` — NUL в заголовке, непригодный для текстового поля PostgreSQL.

Эти правила локальны для KB-парсера. JSON-манифест по-прежнему читается `read_manifest`,
SQL-справочники — через `app.seed`/`reference_import`, HTTP API не меняется.
Новые Python- или системные зависимости не нужны.

Настоящий `legacy_formats/api_priema.json` сохраняется одним документом с разделами
endpoint, method, required, optional, auth, errors, note. Хеш исходных байтов:
`5c0fa360708f05f5d08c043a26bc55fb5dca6245f60ecb17e7a154a4f3c6a767`.
Статус quarantine, admitted=false; scope, версия и даты неизвестны (NULL).
Повтор сохраняет прежний ID и одну запись; импорт не создаёт kb_chunks.
Это описание API в KB, а не изменение действующего контракта API M1.

Проверка M5.3 читает сохранённый документ из PostgreSQL. В одном чанке находятся
endpoint `/requests`, method `POST` и весь required. Срезы фактических section_refs:

```text
required

["service", "address", "phone"]
```

```text
errors

{"422": "missing required", "401": "no key"}
```

Optional остаётся отдельным разделом с `["preferred_time", "comment"]`.
Тесты используют возвращённые границы ссылок; число токенов, смещения и число чанков
не фиксируют. Ограничение M5.3 на слишком длинное неделимое значение сохраняется.

R-C8 проверяется отдельно по `fixtures/ingestion_failure.json`. В пустой тестовой БД
партия содержит сначала указанный в fixture корректный api_priema.json с верным хешем,
потом legacy_formats/faq.md из того же manifest. Только в тесте обёртка extract_json
вызывает настоящий парсер на точных исходных байтах, затем поднимает IngestionError
с причиной из fixture; проверяется ровно один вызов. Вызывается app.ingest.run
внутри pytest, проверяются stdout и возвращённый код. Специальной ветки для учебного
имени файла в рабочем загрузчике нет.

Результат R-C8: JSON — controlled_loader_error, FAQ — loaded/quarantine;
loaded=1, failed=1, incomplete=true, exit 2. В БД только FAQ, без частичного JSON
и без чанков. Обычная синтаксическая ошибка проверяется отдельным CLI-процессом
без подмены на байтах `{"endpoint":` с верным хешем, затем корректном JSON:
json_parse_error, следующий файл загружен, exit 2. При неверном хеше этих же байтов
получается content_hash_mismatch и JSON-парсер не вызывается.

Воспроизведение из корня проекта (сеть Docker и кэш модели — как выше).
Используется отдельный PostgreSQL без постоянного тома; существующие intake/intake_test
не очищаются. Тестовые фикстуры требуют имя БД intake_test именно внутри временного
контейнера. После завершения контейнер удаляется, перед повтором создаётся заново.

```bash
docker build -f docker/Dockerfile -t student-json-check:local .
docker run -d --name student-json-test-db \
  --network student-course-2026-09-20_default --tmpfs /var/lib/postgresql/data \
  -e POSTGRES_USER=intake -e POSTGRES_PASSWORD=intake -e POSTGRES_DB=intake_test \
  student-course-2026-09-20-postgres:latest
until docker exec student-json-test-db pg_isready -U intake -d intake_test; do sleep 1; done

run_json() {
  docker run --rm --network student-course-2026-09-20_default -i \
    -v "$PWD:/workspace:ro" -w /workspace \
    -v /tmp/student-course-m53-hf:/hf -e HF_HOME=/hf -e HF_HUB_OFFLINE=1 \
    -e DATABASE_URL=postgresql+asyncpg://intake:intake@student-json-test-db:5432/intake_test \
    -e REDIS_URL=redis://redis:6379/1 -e API_KEYS=test-key \
    -e JWT_SECRET=test-secret-test-secret-test-secret-32 \
    -e APP_ENV=local -e JWT_TTL_MIN=60 -e LOG_LEVEL=WARNING \
    -e DB_POOL_SIZE=5 -e DB_MAX_OVERFLOW=10 \
    -e UV_PROJECT_ENVIRONMENT=/app/.venv -e UV_NO_SYNC=1 \
    -e PYTHONDONTWRITEBYTECODE=1 -e PYTEST_ADDOPTS='-p no:cacheprovider' \
    -e RUFF_CACHE_DIR=/tmp/ruff -e MYPY_CACHE_DIR=/tmp/mypy \
    -e LLM_API_KEY=review-placeholder -e LLM_MODEL=review-model \
    -e LLM_BASE_URL=https://provider.invalid/v1 \
    -e RUN_LLM_LIVE=0 -e RUN_EMBEDDING_LIVE=1 student-json-check:local "$@"
}

run_json uv run pytest tests/unit/test_json_ingestion.py tests/integration/test_json_ingestion.py -s
run_json make test
run_json make lint
run_json make typecheck
git diff --check

# После тестов схема удалена фикстурой; восстановить перед ручным CLI.
run_json uv run alembic upgrade head
run_json python -m app.ingest \
  --manifest data/course_pack/fixtures/legacy_formats_manifest.json \
  --file legacy_formats/api_priema.json
# Повторить ту же команду для проверки ID.
docker exec student-json-test-db psql -U intake -d intake_test \
  -c 'SELECT id,status,access_scope,version,valid_from,valid_to,sections FROM kb_documents;'
docker rm -f student-json-test-db
```

После исправления P2: профильные JSON/M5.3/R-C8 — 32 passed; полный `make test` —
276 passed, 1 skipped (live LLM), 2 предупреждения существующих тестов embeddings/JWT.
`make lint`, `make typecheck` (48 файлов) и `git diff --check` прошли.
Отдельный CLI-прогон и повтор дали один документ с прежним ID, семью разделами и
нулём чанков. Временный PostgreSQL после проверок удалён.


### PNG с двухколоночной таблицей

`.png` загружается штатным `app.ingest` после проверки SHA-256 исходных байтов.
PNG передаётся непосредственно Tesseract (`-l rus --psm 3 tsv`), без PDF-рендеринга.
`--pdf-ocr` по-прежнему управляет только PDF; PNG распознаётся независимо от него.
Переиспользуются ограниченный по времени запуск процесса (60 секунд), получение
версии движка и очистка временного каталога. Новых зависимостей нет.

Контракт этого шага: одна строка заглавия, строка двух заголовков колонок, затем
строки «услуга — числовая цена». Слова группируются по составному TSV-идентификатору
(page/block/paragraph/line), строки сортируются по вертикальным координатам,
слова — по горизонтальным. Наибольший однозначный промежуток в заголовке разделяет названия колонок.
Ячейка цены определяется по левым границам слов возле ценового заголовка; допуск
масштабируется по высоте его символов. Границы слов проверяются внутри той же строки.
Середина промежутка между заголовками не используется для разрезания названия услуги:
длинное слово слева остаётся целым. Число внутри области услуги не становится ценой
только потому, что оно последнее. Вторжение слова в область пустой цены и неоднозначная
вертикальная привязка отклоняются, а не исправляются догадкой.
Пересечения строк/слов, неоднозначное разделение, цена без услуги или нечисловая
непустая цена дают `png_table_structure_error`. Многострочные ячейки, несколько
таблиц и произвольная компоновка не входят в этот контракт.
Названия услуг, цены, число строк и фиксированные координаты не зашиты в парсер.
SQL-прайс не используется и не изменяется.

Цена берётся только из той же строки TSV, что и услуга. Если её нет, сохраняются
`missing_price=true` и текст `[не распознано]`; reason отчёта содержит
`ocr_missing_price: rows=N,...`. Это успешно сохранённый непроверенный документ,
поэтому само отсутствие ячейки не делает партию incomplete. Неоднозначная геометрия
отклоняет файл целиком; следующий файл партии загружается, CLI возвращает 2.
Пустой OCR даёт `ocr_no_text: image=png`, тайм-аут — `ocr_timeout: image=png`,
ошибка процесса — `ocr_process_error: image=png`. Неверная PNG-сигнатура даёт
`png_parse_error`; повреждённое содержимое с PNG-сигнатурой выявляет Tesseract.
Неверный manifest-хеш отклоняется раньше любого OCR.

Сохраняется один документ: section заглавия/колонок (level=1), затем section каждой
услуги (level=2). `table_row` учитывает строку заголовков как 1, строки данных идут
с 2. Сохраняются сырой текст и заголовки, OCR-движок, фактическая версия, язык, PSM,
координаты строк и `quality_review_required=true`. Для PNG нет page и render_dpi.
Автоматический импорт не ставит отметки о ручной сверке. Даже published/scope=all
не снимает quarantine и admitted=false; прежний барьер индексатора срабатывает
до chunk_document и embeddings. При ingestion kb_chunks не создаются.

Реальный tarify_tablica.png, Tesseract 5.3.0: заглавие «Тарифы (выдержка)»,
12 услуг и все цены распознаны правильно. Заголовок **«Цена ₽» распознан как
«Цена Р»** — это расхождение сохраняется, не исправляется автоматически.
Контрольные пары: «Замена смесителя» → 2500; «Устранение течи» → 1800.
Срезы фактических section_refs из сохранённого документа содержат название и
цену вместе. Число чанков и числовые смещения в тесте не фиксируются.

Отдельный controlled-тест удаляет только слово 2500 из реального TSV. Получается
«Замена смесителя — [не распознано]», «Устранение течи — 1800»; остальные пары
не меняются. Это искусственная проверка привязки, не ошибка реального Tesseract.
Проверяются также изменённые названия/цены/число строк и масштаб координат.

Воспроизведение из корня проекта (сеть и кэш M5.3 — как выше). Создавать только
отдельный временный PostgreSQL: тестовые фикстуры очищают его intake_test.

```bash
docker build -f docker/Dockerfile -t student-png-check:local .
docker run -d --name student-png-test-db \
  --network student-course-2026-09-20_default --tmpfs /var/lib/postgresql/data \
  -e POSTGRES_USER=intake -e POSTGRES_PASSWORD=intake -e POSTGRES_DB=intake_test \
  student-course-2026-09-20-postgres:latest
until docker exec student-png-test-db pg_isready -U intake -d intake_test; do sleep 1; done

run_png() {
  docker run --rm --network student-course-2026-09-20_default -i \
    -v "$PWD:/workspace:ro" -w /workspace \
    -v /tmp/student-course-m53-hf:/hf -e HF_HOME=/hf -e HF_HUB_OFFLINE=1 \
    -e DATABASE_URL=postgresql+asyncpg://intake:intake@student-png-test-db:5432/intake_test \
    -e REDIS_URL=redis://redis:6379/1 -e API_KEYS=test-key \
    -e JWT_SECRET=test-secret-test-secret-test-secret-32 \
    -e APP_ENV=local -e JWT_TTL_MIN=60 -e LOG_LEVEL=WARNING \
    -e DB_POOL_SIZE=5 -e DB_MAX_OVERFLOW=10 \
    -e UV_PROJECT_ENVIRONMENT=/app/.venv -e UV_NO_SYNC=1 \
    -e PYTHONDONTWRITEBYTECODE=1 -e PYTEST_ADDOPTS='-p no:cacheprovider' \
    -e RUFF_CACHE_DIR=/tmp/ruff -e MYPY_CACHE_DIR=/tmp/mypy \
    -e LLM_API_KEY=review-placeholder -e LLM_MODEL=review-model \
    -e LLM_BASE_URL=https://provider.invalid/v1 \
    -e RUN_LLM_LIVE=0 -e RUN_EMBEDDING_LIVE=1 student-png-check:local "$@"
}

run_png uv run pytest tests/unit/test_png_ingestion.py tests/integration/test_png_ingestion.py \
  tests/unit/test_pdf_ocr.py tests/integration/test_pdf_ocr.py -s
run_png make test
run_png make lint
run_png make typecheck
git diff --check
# Фикстура тестов удаляет схему: восстановить перед ручным CLI.
run_png uv run alembic upgrade head
run_png python -m app.ingest \
  --manifest data/course_pack/fixtures/legacy_formats_manifest.json \
  --file legacy_formats/tarify_tablica.png
# Повторить ту же команду для проверки ID.
run_png tesseract data/course_pack/fixtures/legacy_formats/tarify_tablica.png stdout -l rus --psm 3 tsv
docker exec student-png-test-db psql -U intake -d intake_test \
  -c 'SELECT id,status,access_scope,jsonb_array_length(sections) FROM kb_documents;'
docker rm -f student-png-test-db
```

После исправления P2 длинных названий: профильные PNG-тесты — 23 passed;
полный `make test` — 299 passed, 1 skipped,
2 предупреждения существующих тестов embeddings/JWT. `make lint`, `make typecheck`
(49 файлов), контейнерная сборка и `git diff --check` прошли. Отдельный CLI-прогон
и повтор сохранили один ID, 13 sections (заглавие/колонки и 12 строк), ноль чанков.
Временный PostgreSQL после проверки удалён; перед воспроизведением создать его заново.
