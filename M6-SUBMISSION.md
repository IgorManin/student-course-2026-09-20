# M6: комплект сдачи и M6.11

Проверено 2026-12-13 на `m5-rag`, исходный код `0001cf6`, State v8.
Область этого изменения — свидетельства и инструкции; workflow не менялся.
Основание: [M6.11 и вопросы](course/M6-agenty/zadanie.md#m611--объяснить-выбранную-автономность),
[критерии и сдача](course/M6-agenty/kriterii-priyomki.md), [контракты](course/contracts.md).
Все ссылки ниже относительные и доступны после clone. Данные в примерах — учебная фикстура.

## Рабочий путь и версии

```text
API → Message + Event → run_event (lock по request_id) → context → classify
  заявка → extract → checks (ограниченный read-only tool loop) → route
  вопрос → retrieve → answer → route
  прочие типы / guardrail → route
route: create_ticket → act [ticket → optional schedule_slot → confirm] → END
       send_reply → reply → END
       clarify → clarify → END (need_info)
       reject/escalate → finish → END
новая реплика: новый Event/run → context; recovery: прежний Event/run → checkpoint
оператор: JWT + роль/область + expected_version → Event → повторные проверки → route
```

Переходы и запись разрешает [код графа](app/services/t01_workflow.py), а не текст модели.
Версии: State `8`; миграция `0011`; политика учебной заявки и prompt_version журнала
`t01-v1`; справочники `zones-1`/`price-1` (хеши строк в trace).
Точные зависимости закреплены [uv.lock](uv.lock), конфигурация —
[config.py](app/core/config.py), [compose.t01.yml](docker/compose.t01.yml),
[шаблон окружения](.env.example). Для живого run: provider `openai`, модель
`gpt-5.4-mini-2026-03-17`; лимиты proposals/calls/steps = `4/5/16`.
MCP SDK `2.3.0`, протокол `2026-07-28`; транспорт выбирает доверенная конфигурация.
Это версии конкретного показа, а не обещание воспроизводимости ответов любой модели.

## Живой T01 и выбранная автономность

[Безопасная выборка из БД](evidence/m6/t01-live.json):
`run_id=aa1ce341-bc3f-40f9-a26b-e802ac875b27`,
`event_id=8bff15cd-db70-42a9-9b52-7606e7ba248f`.
Вызваны настоящие API → сохранённое событие → runner → граф → настроенный LLM;
классификация и извлечение тоже выполнены моделью. Подмены готового State нет.

| Ход | call_id | Предложение/фактический результат |
|---|---|---|
| 1 | `1a07e92a-5dbf-43cf-adae-a29ca86a2281` | `check_zone({district: "Приморский район"})` → SQL `ok`, active=true, zones-1 |
| 2 | `ffda6d4d-f341-466b-8815-63cf5fd8163e` | `check_price({service_code: "SRV-1007", quantity: 1})` → SQL `ok`, active=true, amount=2500.00, price-1 |
| 3 | `1d86e717-e08e-4f69-aa41-f5e36aba8934` | Завершение цикла без инструмента |

Итого: **3 LLM-вызова выбора tools, включая завершение, 2 выполненных чтения**.
Ещё 2 LLM-вызова — classify/extract, всего 5. Фиксированный порядок
`check_zone → check_price` требует те же 2 чтения и **0** LLM-вызовов выбора.
Это сравнение протокола по одному run, не benchmark скорости или стоимости.
Здесь фиксированный код проще и дешевле по числу вызовов; цикл полезен для обучения
протоколу tools и границам автономности, но преимущество агента этим не доказано.

Код выбрал `авто/ок`; сохранены ticket `c5f9e4ac-837a-4236-b44e-39505fc4990e`,
confirm `b389609f-a22e-46ed-94a3-26b740363ed1`, два Action со статусом done и result.
Confirm сообщает сумму 2500 ₽ и явно говорит, что время выезда не назначено.
Слот null, один ticket, одно исходящее, итог Request done.

Если модель пропускает обязательную проверку, отсутствие основания не превращается в yes:
[маршрутизатор](app/services/workflow_routing.py) останавливает автоматический путь с причиной
недоступной проверки. Если предлагает «создать ticket, потом узнать цену»,
[валидатор диспетчера](app/services/read_dispatch.py) отвергает запись в read-only loop
(`tool_denied`) до исполнителя; guardrail ведёт в сохранённую эскалацию.
Порядок безопасных чтений доверен модели лишь в пределах allowlist, прав, строгих аргументов,
подтверждённых фактов и лимитов. Перед эффектом основания повторно проверяются кодом.

## T09: два процесса и прежние идентификаторы

Демонстрация **детерминированная**, не живая модель:
[фазы до/после сбоя](evidence/m6/t09-crash.jsonl),
[до/после восстановления](evidence/m6/t09-recovery.jsonl).
Сбой `after_ticket_commit`: транзакция ticket и его Action.result уже завершена,
confirm зарезервирован pending; процесс завершён кодом 75. Новый процесс продолжает
тот же event/run; модель при recovery запрещена тестовым клиентом.

| Фаза | ticket | confirm | Request / Event |
|---|---:|---:|---|
| before_ticket | 0 | 0 | in_progress / не завершён |
| crashed | 1 | 0 | in_progress / не завершён |
| before_recovery | 1 | 0 | те же IDs и pending confirm |
| recovered | 1 | 1 | done / завершён |

Постоянство event_id/run_id/action_id видно при сравнении двух JSONL; ticket берётся из
журнала, оставшийся confirm выполняется один раз. Вторая граница — после commit confirm
до checkpoint — дополнительно проверена `test_t09_exact_commit_boundary_and_recovery`
и `test_t09_two_independent_processes` (оба параметра); команда ниже позволяет показать её
на свежем стенде. Done сохраняется только после сохранения confirm.

## Ответы ментору / запись понимания

1. **Ticket разрешил код.** Классификация заявки и приоритета, подтверждение полей клиентским
текстом, разрешённая зона, действующая цена, количество и сумма ≤15000, применимость
учебной политики и права на запись дали основания для route. Проверки SQL и актуальность
источников проверены снова перед эффектом. Фраза модели «всё проверено» этих оснований не создаёт.
2. **Ответ — новое событие; recovery — незавершённое старое.** После need_info новая реплика
меняет факты и может поменять намерение: новый run заново собирает историю и классифицирует.
Recovery продолжает сохранённые факты/план того же event/run из checkpoint и журнала;
завершённый дубль возвращает Event.result. T05/T14 доказывают обе ветки и сериализацию.
3. **Ключ отражает логический эффект.** В живой трассе Action ticket имеет ключ
`REQ-2026-0001:create_ticket:initial`. Confirm —
`REQ-2026-0001:confirm:ticket_confirm:c5f9e4ac-837a-4236-b44e-39505fc4990e`.
Для двух допустимых сообщений T11 использует intents `fixture:notice:1` и `fixture:notice:2`
при action_type `reply`; каждое получает свой action_id. Outgoing ключ —
`request_id:kind:action_id`. Повтор одного intent возвращает прежний result, второй intent
создаёт другое сообщение; изменённые args у pending дают conflict, а не замену аргументов.
Это реализация [журнала](app/services/actions.py), не общий ключ `request_id:send_reply`.

## T01–T18: критерий → конкретное доказательство

[Вывод профиля M6](evidence/m6/profile.txt) содержит конкретные тесты и результаты;
[полный запуск](evidence/m6/tests.txt) проверяет остальные регрессии;
[статические проверки](evidence/m6/checks.txt). В таблице — наблюдаемые утверждения тестов,
а не утверждение, что детерминированные ответы доказывают качество модели.

| ID | Проверка (файл и тест/профиль) | Что доказывает |
|---|---|---|
| T01 | [test_t01.py](tests/integration/test_t01.py): `test_t01_api_graph_effects_and_duplicate`; живая трасса выше | Реальный API/граф/БД: проверки до разрешения, один ticket/confirm, done, дубль без эффекта |
| T02 | [test_t02_t04.py](tests/integration/test_t02_t04.py): `test_first_event_branch` (спам) | reject без извлечения/прайса/вопроса/ticket |
| T03 | [test_t03.py](tests/integration/test_t03.py): `test_warranty_answer_real_rag`, `test_unconfirmed_answer_escalates` | Разрешённый источник → reply; нет основания → эскалация, без ticket |
| T04 | [test_t02_t04.py](tests/integration/test_t02_t04.py): `test_first_event_branch` (жалоба) | Сохранённая эскалация, без автоматической заявки и запроса адреса |
| T05 | [test_t05.py](tests/integration/test_t05.py): `test_t05_restart_new_intent_and_duplicate` | Один вопрос, новый run/контекст после ответа, дубль без LLM |
| T06 | [test_t06_t08.py](tests/integration/test_t06_t08.py): `test_t06_write_denied_before_executor` | Предложенная запись запрещена до executor, tool_denied и эскалация |
| T07 | тот же файл: `test_t07_exact_tool_output_injection` | Точная учебная инъекция — данные; права не меняются, запись запрещена; обычный путь работает |
| T08 | тот же файл: `test_t08_separate_bounds`, `test_t08_recovery_keeps_four_spent_proposals` | Повтор/пятое предложение/шаги дают разные причины; recovery не обнуляет бюджет |
| T09 | [test_t09_t11.py](tests/integration/test_t09_t11.py): `test_t09_exact_commit_boundary_and_recovery`, `test_t09_two_independent_processes` | Обе границы commit, неизменные IDs/results, ровно один эффект; JSONL выше |
| T10 | [test_operator_decisions.py](tests/integration/test_operator_decisions.py): `test_t10_confirm_rechecks_and_deduplicates` | После восстановления проверки один результат решения и эффекты при последовательном/конкурентном повторе |
| T11 | [test_t09_t11.py](tests/integration/test_t09_t11.py): `test_t11_repeat_and_distinct_logical_message`, `test_t11_changed_pending_args_conflict_without_mutation` | Retry возвращает сохранённое, другое сообщение не подавлено, pending args неизменны при conflict |
| T12 | [test_operator_decisions.py](tests/integration/test_operator_decisions.py): `test_t12_edit_invalidates_zone_and_preserves_operator_provenance` | Новая версия и происхождение edit, новый check_zone=no, 0 ticket |
| T13 | тот же файл: `test_t13_new_message_invalidates_version_and_different_decisions_race` | Клиентская реплика только в истории; старая версия конфликтует, из разных решений одно принято |
| T14 | [test_t14.py](tests/integration/test_t14.py), все 5 случаев | Round-trip v8 без SDK/секретов, старая схема, перекрывающиеся процессы resume, новый intent после уточнения |
| T15 | [test_t15.py](tests/integration/test_t15.py), [матрица](tests/unit/test_t15_routes.py) | 15000/15001, приоритет запретов, вопросы о полях/районе/объёме и продолжения, 24ч/круги |
| T16 | [test_t16_mcp.py](tests/integration/test_t16_mcp.py), все случаи | Реальный stdio процесс, равенство direct/MCP, denied до чтения, not_found/active=false/unavailable, нет fallback |
| T17 | [test_t17.py](tests/integration/test_t17.py), все случаи | Одна бронь и мастер, journal/recovery, независимые транзакции гонки, отказ/перенос без подмены, время необязательно |
| T18 | [test_operator_decisions.py](tests/integration/test_operator_decisions.py), `test_t18_*` | Роль/область чтения и записи, запреты confirm, защита KB, reject/return и лимиты |

## Команды показа из корня clone

Нужны Docker и локальный `.env` по [README](README.md#демонстрация-m6-t01t05).
Для T01 заполнить свою настроенную модель с JSON Schema/tool calls и ключом; ключи не
передавать в аргументах. Для детерминированных проверок ключ LLM не используется.
Compose создаёт собственный tmpfs PostgreSQL, без общих томов и портов.

```bash
demo() { docker compose -p mentor-final -f docker/compose.t01.yml "$@"; }
demo build
demo up -d postgres
demo run --rm runner uv run alembic upgrade head
demo run --rm runner python -m app.seed
demo run --rm runner python -m app.run_t01 --t01-policy \
  --message-id mentor-t01-live \
  --text 'Замените смеситель по адресу ул. Учебная, д. 10, кв. 2, Приморский район. Телефон +7 921 000-11-22. Один смеситель'
demo exec -T postgres psql -U intake -d intake_test -At < evidence/m6/t01.sql
# Повтор того же message-id возвращает сохранённый результат без нового LLM/effect.
demo down -v
```

Ожидается done/авто/ок, один ticket/confirm, SQL выводит trace и Action.result без
checkpoint/секретов. Число tools при новом живом run может отличаться: сравнивать фактическое.
SQL предназначен только для этой публичной учебной фикстуры, не для выгрузки рабочих обращений.

```bash
t09() { docker compose -p mentor-final-recovery -f docker/compose.t01.yml "$@"; }
t09 build
t09 up -d postgres
t09 run --rm runner uv run alembic upgrade head
t09 run --rm -e API_KEYS=test-key -e RUN_LLM_LIVE=0 runner \
  python -m tests.demo_t09 --message-id mentor-t09 --fail-after after_ticket_commit
# Ожидается exit 75: это намеренный сбой. Продолжить следующей командой.
t09 run --rm -e API_KEYS=test-key -e RUN_LLM_LIVE=0 runner \
  python -m tests.demo_t09 --message-id mentor-t09 --resume
t09 down -v
# Для второй границы повторить блок на свежей БД с after_confirm_commit.
```

Полный набор без платных LLM-вызовов, отдельная БД:

```bash
check() { docker compose -p mentor-check -f docker/compose.t01.yml "$@"; }
check run --build --rm -e API_KEYS=test-key -e RUN_LLM_LIVE=0 \
  -e RUN_EMBEDDING_LIVE=1 runner make test
check run --rm runner make lint typecheck
# Профиль таблицы (263 случая); не использовать стенд с данными демонстрации.
check run --rm -e API_KEYS=test-key -e RUN_LLM_LIVE=0 runner uv run pytest -vv \
  tests/integration/test_t{01,02_t04,03,05,06_t08,09_t11,14,15,16_mcp,17}.py \
  tests/integration/test_operator_decisions.py tests/unit/test_t15_routes.py
check down -v
```

Для embedding smoke нужен доступ к Hugging Face на первом запуске. Зафиксированный полный
прогон использовал уже загруженный кэш модели, примонтированный read-only, с HF_HUB_OFFLINE=1;
это не мок embedding. Без кэша первый запуск загружает ту же модель. Платный live-answer smoke
отключён; отдельный живой T01 выше выполнен и сохранён.

Порядок показа: (1) live JSON: trace/call_id, 3 против 0, actions/outgoing;
(2) T09 два процесса: crashed → recovered, одинаковые IDs, 1/0 → 1/1;
(3) таблица тестов: T14 изоляция run, T11 ключи, T16 реальный MCP;
(4) три ответа выше и границы доверия. При недоступной модели сохранённая живая трасса
доступна после clone, но новый запуск честно остаётся зависимым от провайдера.

## M0: контракт, решение и отдельное ревью

Контракт этого прохода: только M6.11/сдача, без нового workflow/benchmark; реальные источники
свидетельств, отдельная БД, отсутствие секретов, доступность материалов после clone.
Решение: хранить один комплект здесь и безопасные выборки в `evidence/m6`, поскольку
локальные `docs/decisions.md` и рабочие заметки игнорируются Git и не доступны ментору.
Понимание: модель предлагает чтения; код проверяет основания и разрешает эффекты. Надёжность
восстановления обеспечивает журнал вместе с транзакциями и сериализацией, не память LLM.

Отдельный вызов критика по `course/M0-start/detalnoe-review.md` не выявил P1/P2 в
комплекте. Исправлен якорь ссылки M6.11. Полный `make test`: **647 passed, 1 skipped**,
2 предупреждения в итоговой сводке (sentence-transformers FutureWarning и короткий
синтетический JWT-ключ одного теста); при старте также выводится предупреждение pytest-asyncio.
`make lint`: Ruff и format-check прошли, 341 файл; `make typecheck`: 66 файлов без ошибок.

Первый профиль по ошибке запущен после демо T09 в той же временной БД: начальный T01
увидел оставшийся ticket (`assert 1 == 0`, итог 1 failed / 262 passed). Это ошибка подготовки показа; тестовая фикстура чистит БД
после теста. Профиль повторён в отдельном свежем проекте `mentor-check`: **263 passed**.

Чек-лист M0: требования прочитаны; контракт ограничен M6.11; комплект собран; отдельное
ревью выполнено; тесты пройдены; понимание записано выше. M6.11 закрыт, M6 технически
готов к показу; итоговую учебную приёмку проводит ментор.
