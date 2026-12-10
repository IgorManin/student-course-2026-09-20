# M5.4 — индекс и обновление документа

## Реальная модель и PostgreSQL

- Модель: sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2.
- Revision: e8f8c211226b894fcb81acc59f3b34ba3efd5f42 — та же, что у токенизатора M5.3.
- CPU, максимум 128 токенов вместе со служебными, normalize_embeddings=True.
- На реальном чанке FAQ получено 384 числа, норма 0.9999999369825117.
- После этого измерения миграция 0004 задаёт vector(384).
- Запросы кодируются через embed_query тем же get_embedder, без другого промпта,
  ревизии или способа нормализации. Поиска и ранжирования ещё нет.

Fingerprint включает имя модели, точную ревизию, нормализацию, окно, устройство
и версии sentence-transformers/transformers/torch/tokenizers. В этом окружении:
`98a84f97303b32eb87463d6361af6a48a7f554af631b5d034afaab6210527b08`.
Смена fingerprint исключает прежнее пространство из доступных результатов и
требует пересчёта, даже если размерность осталась 384. Произвольная смена модели
требует согласовать конфигурацию M4/M5.3 и измерить новую размерность.

В uv.lock зафиксированы sentence-transformers 5.7.0, transformers 5.15.1,
torch 2.15.0+cpu для Linux и pgvector 0.4.2. Linux PyTorch берётся из отдельного
CPU-индекса; CUDA-пакеты не устанавливаются. Версии прежних зависимостей не менялись.
Веса лежат в кеше Hugging Face, не в Git и не в образе приложения.

docker/Dockerfile.postgres собирает pgvector 0.8.1 поверх прежнего postgres:16-alpine.
Compose сохраняет тот же pgdata и PostgreSQL major/libc. Перед заменой контейнера
сохранён pg_dump рабочей intake: /tmp/student-course-m54-intake-before.dump.
Число обращений до и после — 1. Другие проекты и тома не останавливались/не удалялись.
Рабочая intake не использовалась для тестовых миграций и очистки.

Созданные индексы kb_chunks:

| Индекс | Назначение |
|---|---|
| ix_kb_chunks_embedding_hnsw | HNSW, vector_cosine_ops, embedding |
| ix_kb_chunks_search_gin | GIN по вычисляемому search_vector |
| uq_kb_chunks_uid | Уникальность логического SHA-256 ID M5.3 |

Прежние pk_kb_chunks и uq_kb_chunks_doc_index сохранены. search_vector — STORED
to_tsvector('russian'::regconfig, text). Старые строки, их ID и FK сохраняются;
они получают NULL-вектор и не считаются готовым индексом. Откат не удаляет
расширение vector, которое может использоваться другими таблицами.

## Контракт и публикация

```python
await reindex_document(
    document.source_id,
    document.version,
    document.content_hash,
    IndexMetadata.from_document(document),
)
```

Источник истины — запись M5.2. metadata содержит doc_id и ожидаемые права/период;
она не может перезаписать более новые права в БД. Несовпадение даёт явный отказ.
По doc_id сохраняется связь с source_id/version; в чанке сохраняются chunk_uid,
текст, vector, scope/status, config_id, content_hash, embedding_fingerprint,
build_signature и все section_refs M5.3, включая диапазоны нескольких разделов.

1. Под короткой блокировкой документа прочитать его снимок и поколение индекса
   (упорядоченные физические ID строк, включая пустой набор), построить чанки M5.3.
2. При идентичном снимке, конфиге и embedding-пространстве вернуть unchanged.
3. Посчитать все нужные векторы вне транзакции публикации. При изменении только
   метаданных переиспользовать векторы совпадающего текста внутри того же документа
   и fingerprint. Совпадение хеша соседнего источника не объединяет строки/права.
4. Заблокировать документ, сверить снимок и поколение повторно. Если документ
   изменён/удалён — отказ document_changed_during_build. Если другой построитель
   уже опубликовал новые строки — отказ index_changed_during_build. Проверка и
   замена выполняются под одной блокировкой, поэтому устаревшая сборка не заменяет
   результат конкурента. Fingerprint обозначает модель, а не порядок публикаций.
   При совпадении обоих снимков — DELETE старых чанков этого doc_id
   и INSERT всех новых в одной транзакции. Ошибка откатывает и удаление, и вставки.

M5.2 сначала фиксирует метаданные документа. Триггер kb_document_policy_update
немедленно синхронизирует status/access_scope всех его существующих чанков,
включая отзыв при отсутствующем файле. Эта транзакция независима от векторизации:
сбой не может восстановить прежние права.

available_chunks — только SQL-предикат допуска для проверок M5.4, не поиск M5.5.
Он требует published у документа и чанка, разрешённый и согласованный scope,
совпадение content_hash, готовый вектор и нужный embedding_fingerprint.
Период трактуется как [valid_from, valid_to), as_of обязан иметь timezone.
Неизвестный valid_from не угадывается: такая запись пока недоступна.
NULL valid_to означает открытый конец периода. Новейшая версия не выбирается
по имени файла или сортировке номера. При конфликтующих пересекающихся периодах
это правило не придумывает приоритет. Историческая версия может оставаться в БД
для исторического as_of, но не попадает в актуальные результаты.

delete_source удаляет только документы заданного source_id; FK CASCADE удаляет
их чанки. Соседние источники, в том числе с тем же текстом/хешем, сохраняются.

## Фактические проверки

Реальный CLI дважды загрузил arrival-1.md, arrival-2.md, warranty-1.md на intake_test:

| Прогон | Результат | Документов / чанков | Физические ID чанков |
|---|---|---|---|
| 1 | indexed для трёх документов | 3 / 3 | 1, 2, 3 |
| 2 | unchanged для трёх документов | 3 / 3 | 1, 2, 3 |

Логические chunk_uid также совпали. vector_dims у всех строк — 384.
Для as_of=2026-12-10 доступен точный текст источника:

> Плановый выезд — в течение 24 часов после подтверждения заявки.

48 часов отсутствуют в текущем наборе; на 2026-05-31 они доступны, а на границе
2026-06-01 уже исключены. У warranty сохранены три section_refs с диапазонами
[0,82), [84,170), [172,255), а не только ссылка на первый раздел.

Интеграционные тесты проверили реальные строки PostgreSQL:

- Повтор, изменение модельного fingerprint при прежней размерности и отсутствие
  доступных векторов старого пространства для нового fingerprint.
- Два источника с одинаковыми байтами и хешем, разными scope; независимое сужение
  прав, отзыв при отсутствующем файле и удаление одного источника.
- Пересчёт изменённого текста той же версии без изменения соседнего источника.
- Сбой на втором вычислении вектора: новая часть не публикуется, старые строки
  не меняются; после отзыва они остаются недоступны, fallback отсутствует.
- Ошибка SQL на вставке второго чанка после DELETE: все прежние строки восстановлены
  откатом транзакции, частичных новых строк нет.
- Отзыв прав во время вычисления: проверка снимка отклоняет публикацию,
  а уже зафиксированный quarantine не отменяется.
- Две независимые сессии и события без sleep: A ждёт вычисления, B публикует
  другую ревизию, A получает index_changed_during_build. Физические ID, fingerprint
  и доступность строк B сохраняются как при пустом, так и при заполненном индексе.
  До исправления оба варианта падали: A заменяла строки B.
- Удаление источника во время вычисления не позволяет воскресить документ или
  его чанки; соседний источник остаётся без изменений.
- Миграция 0003 → 0004 сохраняет существующий документ и чанк с ID 9000000.
- Сквозной тест использует реальные веса для arrival, warranty и двух одинаковых
  FAQ с разными правами, проверяет повтор, отзыв, удаление и кодирование запроса.

Полный набор с RUN_EMBEDDING_LIVE=1: 112 passed. Lint, форматирование,
typecheck (37 файлов), alembic check и git diff --check прошли.
Предупреждения: прежние pytest-asyncio/JWT и deprecated-название метода получения
размерности в Sentence Transformers. После прогонов intake_test возвращена к base.

## Повтор запуска на Mac через Docker

Из корня проекта; intake_test уже создана на этапе запуска бэкенда:

```bash
docker compose -p student-course-2026-09-20 -f docker/docker-compose.yml build postgres app
docker compose -p student-course-2026-09-20 -f docker/docker-compose.yml up -d --no-deps postgres
mkdir -p /tmp/student-course-m53-hf
run_m54() {
  docker compose -p student-course-2026-09-20 -f docker/docker-compose.yml \
    run --rm --no-deps -T -v "$PWD:/workspace:ro" -w /workspace \
    -v /tmp/student-course-m53-hf:/hf -e HF_HOME=/hf -e HF_HUB_DISABLE_XET=1 \
    -e PYTHONDONTWRITEBYTECODE=1 -e PYTEST_ADDOPTS='-p no:cacheprovider' \
    -e UV_PROJECT_ENVIRONMENT=/app/.venv -e UV_NO_SYNC=1 \
    -e RUFF_CACHE_DIR=/tmp/ruff -e MYPY_CACHE_DIR=/tmp/mypy \
    -e DATABASE_URL=postgresql+asyncpg://intake:intake@postgres:5432/intake_test \
    -e REDIS_URL=redis://redis:6379/1 -e API_KEYS=test-key \
    -e JWT_SECRET=test-secret-test-secret-test-secret-32 app "$@"
}
run_m54 python -c 'from app.services.embeddings import get_embedder; print(len(get_embedder().encode(["Проверка размерности."])[0]))'
run_m54 env RUN_EMBEDDING_LIVE=1 HF_HUB_OFFLINE=1 make test lint typecheck
run_m54 alembic upgrade head
run_m54 alembic check
run_m54 python -m app.index --manifest data/course_pack/kb/manifest.json \
  --file arrival-1.md --file arrival-2.md --file warranty-1.md
# Повтор той же команды должен вернуть unchanged.
git diff --check
```

Без RUN_EMBEDDING_LIVE=1 один тест с реальной моделью пропускается; управляемые
тесты ошибок используют нормализованные тестовые векторы. CLI: exit 0 — все
выбранные файлы обработаны и проиндексированы, exit 2 — неполная партия,
exit 1 — нечитаемый/некорректный manifest. До первой загрузки весов нужен интернет.
Запуск проверок очищает только intake_test. Поиск M5.5 и генерация M5.8 не добавлены.
