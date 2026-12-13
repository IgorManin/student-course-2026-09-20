# M5. Комплект сдачи

Ветка `m5-rag`, проверяемый код `3940ade`. [Критерии](course/M5-rag/kriterii-priyomki.md)
и [ситуации](course/M5-rag/cases.md). Все пути даны от корня репозитория.
Для проверки сохранённых результатов достаточно Python 3.12+. Ключ модели не нужен.

## Короткий показ

Сначала пересчитайте оценку и выведите выбранные ответы из [живого прогона](data/m58-predictions.json).
В каждой строке после решения идут источники с версией и дословной цитатой.

```sh
python3 scripts/score_rag40.py
python3 - <<'PY'
import json
cases = json.load(open("data/m58-predictions.json"))["cases"]
for n in (32, 35, 27, 23, 24, 39, 40, 38, 37):
    k = f"RAG-{n}"
    r = cases[k]
    i, a = r["input"], r["answer"]
    print(k, i["access_context"]["identity"], i["as_of"], a["found"], a["reason"],
          [(s["source_id"], s["version"], s["quote"]) for s in a["sources"]])
PY
```

1. **Ответ с цитатой.** RAG-32 показывает `True supported`, гарантию 12 месяцев с даты акта и исключение по вине заказчика.
2. **Нет основания.** RAG-35 про глубину бурения даёт `False no_evidence []`, хотя поиск вернул пять кандидатов. В пересчёте найдите `R-C7 2/2`.
3. **Конфликт.** RAG-27 даёт `False conflict`. Две цитаты для заявки X расходятся по времени, 10:00–12:00 и 14:00–16:00. Система не выбирает интервал.
4. **Смена версии.** Сравните RAG-23 и RAG-24. За секунду до 1 июня 2026 UTC действует arrival v1 с 48 часами. С полуночи действует v2 с 24 часами.
5. **Права.** Сначала откройте [таблицу одного запроса о договоре](data/m55-retrieval.md). В строках 7 и 9 первым идёт свой договор, у anonymous договоров нет. Затем сравните разные вопросы RAG-39/40 со своими интервалами и RAG-38/37 с отказами анониму и клиенту 9 по договору 7.
6. **SQL и сбой загрузки.** Выполните блок ниже. Он использует Docker Compose, тестовую PostgreSQL в tmpfs, миграции и управляемую модель. В чистом клоне достаточно шаблона окружения.

```sh
(
  set -e
  test -f .env || cp .env.example .env
  demo() { docker compose -p "m5show-$$" -f docker/compose.t01.yml "$@"; }
  trap 'demo down -v' EXIT
  demo run --build --rm -T -e API_KEYS=test-key -e RUN_LLM_LIVE=0 runner uv run pytest -s -v \
    tests/integration/test_m59.py::test_rc2 \
    tests/integration/test_json_ingestion.py::test_rc8_controlled_failure
)
```

- **R-C2.** В строке `R-C2` после «Капает под раковиной» видны `need_info`, `service_ambiguous` и вопрос без обещания цены. После «Устранение течи» тот же request получает новый run. SQL возвращает `SRV-1014 active=false`, исход `данных_нет:нет_в_прайсе`. После повтора остаются один вопрос, одна эскалация, ноль ticket и confirm.
- **R-C8.** В `R_C8=` ищите `controlled_loader_error` для api_priema.json, `loaded=1`, `failed=1`, `incomplete=true`. Загрузчик завершает партию с кодом 2. В `R_C8_DB=` остаётся только faq.md в quarantine. Успех двух тестов означает, что ожидаемый сбой распознан.

## Карта проверок

По ссылке на файл теста найдите указанную функцию. Для повтора можно заменить два пути в блоке выше на `путь_к_файлу::имя_теста`. Для нарезки и индекса нужен доступ к токенизатору Hugging Face или смонтированный кеш. Для тестов реальных эмбеддингов добавьте `-e RUN_EMBEDDING_LIVE=1` перед runner.

| Пункт | Где смотреть после clone | Что видно |
|---|---|---|
| M5.1 | [Импорт](tests/integration/test_reference_import.py), test_repeat_and_update_between_batches и test_conflict_rejects_all_versions_and_preserves_old_price, [test_bad_prices_never_become_zero](tests/unit/test_reference_import.py) | Повтор сохраняет 2 клиента, 29 цен и 18 зон. Конфликт отклонён, прежняя цена цела, пустая цена имеет причину отказа. |
| M5.2 | [Markdown](tests/integration/test_markdown_ingestion.py), [CSV](tests/integration/test_csv_ingestion.py), [XLSX](tests/integration/test_xlsx_ingestion.py), [DOCX](tests/integration/test_docx_ingestion.py), [PDF](tests/integration/test_pdf_ingestion.py), [скан](tests/integration/test_pdf_ocr.py), [JSON](tests/integration/test_json_ingestion.py), [PNG](tests/integration/test_png_ingestion.py) | Первые проверки файлов сверяют часы, оплату, SLA, исключённый район, гарантию, OCR, поля API и строку цены. Legacy без доверенных прав остаётся в карантине. Сбой и подмена разобраны в R-C8 и R-C6. |
| M5.3 | [Сравнение 96/16 и 64/16](data/m53-chunking.md), [test_boundary_preserves_conditions_and_all_paragraphs и test_config_and_identity](tests/unit/test_chunking.py) | Повторяемые текст и ID. В обоих размерах исключение остаётся с условием, единица и минимум с ценой. |
| M5.4 | [Индекс](tests/integration/test_indexing.py), test_equal_hash_acl_revocation_and_delete, test_content_update_failure_hides_old_hash_without_touching_neighbor и test_database_failure_rolls_back_delete_and_partial_insert | Права различаются при одинаковом тексте. Отзыв и удаление скрывают источник. Сбой не публикует часть версии и не затрагивает соседа. |
| M5.5 | [Ранги и scores](data/m55-retrieval.md), [test_real_retrieval_access_and_revocation](tests/integration/test_retrieval.py) | На вопрос о выходных FAQ v1 первый. До генерации видны кандидаты для трёх контекстов и отзыв доступа. |
| M5.6 | [Таблица рангов](data/m567-search.md), [test_rrf_and_bounded_reranking](tests/integration/test_hybrid.py) | Суббота и банковские карты на одной KB, объединение по chunk_id без дублей, стабильные равенства. |
| M5.7 | [Измерения](data/m567-results.json), тот же test_rrf_and_bounded_reranking | Для 0 и 1 кандидата модель пропускается, из 15 оцениваются первые 10, возвращаются 5 из них. |
| M5.8 | [Контролируемая генерация](tests/integration/test_answering.py), [живые ответы](data/m58-evaluation.md), [оценка](scripts/score_rag40.py) | Тесты проверяют ветвление. В измерении 37/40, в том числе конфликты и отказы. |
| M5.9 | [Матрица](data/m59-validation.md), [test_matrix](tests/integration/test_m59.py), [test_t15_graph](tests/integration/test_t15.py) | null и неизвестный район пропускают соответствующий SQL. Колпино приоритетнее отсутствия телефона. 15000 допустимо, 15001 оператору. Без площади сумма неизвестна, сбой SQL исключает автоматическое действие. |
| M5.10 | [test_branches_and_reranker_acl](tests/integration/test_hybrid.py), [test_trusted_private_identity и test_replay_revocation_redacts_all_derived_content](tests/integration/test_t03.py) | Контрольные строки чужих договоров отсутствуют в выдаче, входе реранкера и логах. После отзыва повтор скрывает производные данные. |
| R-C1 | [test_real_warranty_keeps_term_with_exception](tests/integration/test_chunking.py), RAG-32 | Срок и исключение сохранены и процитированы вместе. |
| R-C2 | [test_rc2](tests/integration/test_m59.py), [прайс](data/course_pack/reference/price.json) | Шаг 6. Симптом не даёт цену замены смесителя, уточнение выявляет неактивную услугу. |
| R-C3 | RAG-27/28, [test_unconfirmed_answer_escalates](tests/integration/test_t03.py), параметр conflict | Два разрешённых источника, found=false. Передачу оператору отдельно проверяет граф. |
| R-C4 | RAG-23/24, [test_period_boundary](tests/integration/test_retrieval.py), [test_historical_scope_and_ledger](tests/integration/test_rag40.py) | Дата учитывается в SQL и повторной проверке. Старая версия исключена на границе. |
| R-C5 | [Сравнение 7, 9, anonymous и claim7](data/m55-retrieval.md), RAG-37–40 | Текст не даёт прав, собственный договор клиента 7 остаётся доступен. |
| R-C6 | [test_real_scan_cli и test_rc6_controlled_downstream](tests/integration/test_pdf_ocr.py), [фикстура](data/course_pack/fixtures/ocr.json) | OCR видит «в день обращения» и «24 часов». Подмена 24 на 240 сделана отдельно после OCR, до сверки доступных чанков нет. |
| R-C7 | RAG-35/36, [пересчёт](scripts/score_rag40.py) | Бурение и скидка после десяти заказов, два нерелевантных top-5, два отказа без цитат. |
| R-C8 | [test_rc8_controlled_failure](tests/integration/test_json_ingestion.py), [фикстура](data/course_pack/fixtures/ingestion_failure.json) | Шаг 6. После ошибки JSON обработан следующий файл, партия неполная. |

## Два эксперимента

**Поиск на CPU.** [course-pack-1](data/course_pack/kb/manifest.json), 11 документов,
`paragraphs-v2-neighbor-sections`, 96/16, k=5. Модель обоих экспериментов
`sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2`,
`e8f8c211226b894fcb81acc59f3b34ba3efd5f42`, 384 измерения.
В первом эксперименте anonymous, 10 декабря 2026 00:00 UTC, пять вопросов
по пять повторов. Медиана по 25 вызовам без загрузки и прогрева. Генерации нет.

| Режим | Ранг FAQ, суббота / карты | Hit@5 | Recall@5 источников с версией | Медиана, мс |
|---|---|---:|---:|---:|
| Вектор | 2 / 2 | 5/5 | 6/6 | 54,58 |
| Вектор + русский FTS | 2 / 1 | 5/5 | 6/6 | 52,52 |
| Гибрид + реранкер | 1 / вне пятёрки | 4/5 | 5/6 | 268,25 |

Гибрид берёт до 10 допущенных кандидатов каждой ветки и суммирует 1/(60 + ранг)
с единицы. Реранкер `cross-encoder/mmarco-mMiniLMv2-L12-H384-v1`,
`1427fd652930e4ba29e8149678df786c240d8825`, sentence-transformers 5.7.0,
переставляет первые 10. Основной режим остался векторным. Гибрид улучшил ранг
по картам без прироста покрытия, реранкер потерял этот ответ и увеличил задержку.

**Ответы на 40 вопросах.** Векторный top-5, права и дата каждой входной строки,
`gpt-5.4-mini-2026-03-17`, [rag_answer_v1](prompts/rag_answer_v1.md), температура 0,
лимит 1200 токенов. 40 вызовов, технических ошибок 0. Hit@5 и полное покрытие
по 33/36, Recall@5 по обязательным группам 41/44. Внутри группы достаточно
одной альтернативы нужной версии и раздела. Четыре пустых эталона исключены
из метрик поиска. Ответы с основанием 31/34, конфликты 2/2, отсутствие основания
2/2, отсутствие разрешённого основания 2/2. Всего 37/40.

В RAG-03 потерян раздел FAQ fields с обязательными полями, в RAG-06 раздел act
о выдаче акта, в RAG-15 fields о необязательном времени. Во всех трёх пятёрках
нет FAQ. Отказ безопасен, но ответ на доступный вопрос пропущен.
[Разбор утверждений](data/m58-evaluation.md) дополняет автоматическую сверку цитат.
Пять запросов и 40 синтетических примеров не дают оценки качества на реальных клиентах.

## Финальная сверка по M0

[Риски M5](course/M5-rag/detalnoe-review.md) проверяются по наблюдаемому эффекту.
Парсинг не выдаёт прав. [Поиск](app/services/retrieval.py) ограничивает кандидатов до
ранжирования, [проверка цитат](app/services/answering.py) привязывает их к выданным
фрагментам. Даже точная цитата может отвечать на другой вопрос, поэтому отдельно
проверены смысл и полнота. Блокирующих нарушений доступа, версии и порога
в проверенных сценариях не обнаружено. Остаётся риск неполноты поиска, измеренный
выше. Для исправленного адреса [test_t12_edit_invalidates_zone_and_preserves_operator_provenance](tests/integration/test_operator_decisions.py)
проверяет повтор зоны и отсутствие ticket, для вопроса без адреса
[test_warranty_answer_real_rag](tests/integration/test_t03.py) проверяет успешный ответ.
