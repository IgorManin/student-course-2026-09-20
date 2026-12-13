"""T14 gaps: persisted v8 payloads, real old checkpoints, overlapping processes."""

import asyncio
import copy
import hashlib
import json
import sys
from unittest.mock import AsyncMock
from uuid import UUID

import psycopg
import pytest
from httpx import ASGITransport, AsyncClient
from langgraph.checkpoint.base import empty_checkpoint
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from sqlalchemy import select, text

from app.core.config import get_settings
from app.core.llm.base import LLMResult
from app.core.security import issue_operator_token
from app.db.session import dispose_engine, get_sessionmaker
from app.main import create_app
from app.models import Action, Event, Message, Price, Request, ServiceZone
from app.run_t01 import public_result, submit
from app.services import retrieval, t01_workflow
from app.services.dialogue import clarification_question
from app.services.t01_workflow import STATE_SCHEMA_VERSION, CheckpointError, run_event
from tests.integration.test_indexing import FakeEmbedder
from tests.integration.test_t01 import FACTS, TEXT, seed
from tests.integration.test_t05 import SWITCH, counters
from tests.integration.test_t15 import Model
from tests.integration.test_t17 import BOOKING, prepare

PERMISSIONS = frozenset(
    {
        "read_zone",
        "read_price",
        "lookup_client",
        "search_knowledge",
        "create_ticket",
        "schedule_slot",
        "send_outbound",
    }
)


def dsn():
    return get_settings().database_url.replace("postgresql+asyncpg://", "postgresql://")


def digest(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


def assert_plain(value, secrets, path="root"):
    # Closed type allowlist, not a blacklist of known SDK implementations.
    if type(value) is dict:
        for key, child in value.items():
            assert type(key) is str, f"non-string key at {path}"
            assert_plain(key, secrets, path + ".key")
            assert_plain(child, secrets, path + "." + key)
    elif type(value) in (list, tuple):
        for index, child in enumerate(value):
            assert_plain(child, secrets, f"{path}[{index}]")
    else:
        assert type(value) in (type(None), str, int, float, bool), (
            f"non-data object at {path}: {type(value).__module__}.{type(value).__name__}"
        )
        if isinstance(value, str):
            assert all(secret not in value for secret in secrets), f"secret at {path}"


async def test_t14_round_trip_all_persisted_v8_payloads(session, monkeypatch):
    await prepare()
    api_key = "t14-api-key-never-persist-marker"
    jwt_secret = "t14-jwt-signing-secret-never-persist-marker"
    provider_key = "t14-provider-key-never-persist-marker"
    try:
        with monkeypatch.context() as patch:
            patch.setenv("API_KEYS", api_key)
            patch.setenv("JWT_SECRET", jwt_secret)
            patch.setenv("LLM_API_KEY", provider_key)
            get_settings.cache_clear()
            token = issue_operator_token("t14-jwt-subject-marker")
            secrets = (api_key, jwt_secret, provider_key, token, "t14-jwt-subject-marker")
            model = Model({**FACTS, "contact": None, "preferred_time": "slot-1"})
            async with AsyncClient(
                transport=ASGITransport(app=create_app()), base_url="http://local"
            ) as http:
                response = await http.post(
                    "/requests",
                    headers={
                        "X-API-Key": api_key,
                        "Authorization": "Bearer " + token,
                        "X-Conversation-ID": "roundtrip",
                    },
                    json={
                        "channel": "form",
                        "message_id": "rt-first",
                        "raw_text": BOOKING.replace("Телефон +7 921 000-11-22. ", ""),
                    },
                )
                response.raise_for_status()
            first = await run_event(
                response.json()["id"],
                event_id=UUID(response.json()["event_id"]),
                client=model,
                permissions=PERMISSIONS,
                t01_policy=True,
            )
            assert first["status"] == "need_info"
            config = {"configurable": {"thread_id": first["request_id"]}}
            async with AsyncPostgresSaver.from_conn_string(dsn()) as saver:
                paused = await saver.aget_tuple(config)
            async with AsyncPostgresSaver.from_conn_string(dsn()) as saver:
                reread = await saver.aget_tuple(paused.config)
                assert reread.checkpoint == paused.checkpoint
            result = await submit(
                "Телефон +7 921 000-11-22.",
                "rt-second",
                conversation_id="roundtrip",
                t01_policy=True,
                client=Model({**FACTS, "preferred_time": "slot-1"}),
            )
            async with AsyncPostgresSaver.from_conn_string(dsn()) as saver:
                saved = await saver.aget_tuple(config)
                serializer = saver.serde
            async with AsyncPostgresSaver.from_conn_string(dsn()) as saver:
                loaded = await saver.aget_tuple(saved.config)
                history = [item async for item in saver.alist(config)]
            assert loaded.checkpoint == saved.checkpoint and loaded.metadata == saved.metadata
            assert loaded.config["configurable"]["thread_id"] == result["request_id"]
            state = loaded.checkpoint["channel_values"]
            assert state["state_schema_version"] == STATE_SCHEMA_VERSION == 8
            assert state["status"] == "done" and result["status"] == "done"
            for key in (
                "request_id",
                "event_id",
                "run_id",
                "message_id",
                "facts",
                "checks",
                "policy",
                "action_ids",
                "action_results",
                "client_messages",
                "tool_proposals",
                "tool_calls_count",
                "facts_version",
                "round_count",
            ):
                assert state[key] == result[key]
            assert state["facts_version"] == 2 and state["round_count"] == 1
            assert state["policy"]["reviewed"] and state["policy"]["version"]
            assert state["facts"]["field_message_ids"]["contact"] == result["message_id"]
            assert state["facts"]["field_message_ids"]["address"] == first["message_id"]
            assert state["facts"]["quantity_evidence"]["message_id"] == first["message_id"]
            assert state["facts"]["selected_slot"] == "slot-1"
            assert [m["id"] for m in state["client_messages"]] == [
                first["message_id"],
                result["message_id"],
            ]
            async with get_sessionmaker()() as reader:
                event = await reader.get(Event, UUID(state["event_id"]))
                assert str(event.run_id) == state["run_id"] and event.result == result
                for stored_event in await reader.scalars(
                    select(Event).where(Event.request_id == result["request_id"])
                ):
                    assert_plain(stored_event.result, secrets, "event.result")
                    assert_plain(
                        stored_event.execution_progress, secrets, "event.execution_progress"
                    )
                for item in state["client_messages"]:
                    message = await reader.get(Message, UUID(item["id"]))
                    assert (
                        message.request_id == result["request_id"] and message.text == item["text"]
                    )
                for check, table in (("check_zone", ServiceZone), ("check_price", Price)):
                    refs = state["checks"][check]["source_refs"]
                    assert refs
                    for ref in refs:
                        assert ref["table"] == table.__tablename__
                        source = await reader.get(table, ref["key"])
                        assert ref["version"] == source.version
                        assert ref["hash"] == source.source_hash and ref["row"] == source.source_row
                for item in state["action_results"]:
                    action = await reader.get(Action, UUID(item["action_id"]))
                    assert action.status == "done" and action.result == item["result"]
                request = await reader.get(Request, result["request_id"])
                assert request.last_question_at is not None and request.round_count == 1
                # Inspect every persisted version and pending write, not just visible State keys.
                blob_count = 0
                for table, query in (
                    (
                        "checkpoint_blobs",
                        "SELECT type, blob FROM checkpoint_blobs WHERE thread_id=:id",
                    ),
                    (
                        "checkpoint_writes",
                        "SELECT type, blob FROM checkpoint_writes WHERE thread_id=:id",
                    ),
                ):
                    rows = (
                        await reader.execute(
                            text(query),
                            {"id": result["request_id"]},
                        )
                    ).all()
                    for kind, blob in rows:
                        if blob is not None:
                            raw = bytes(blob)
                            assert all(secret.encode() not in raw for secret in secrets), (
                                "secret in persisted blob"
                            )
                            assert_plain(serializer.loads_typed((kind, raw)), secrets, table)
                        blob_count += 1
                rows = (
                    await reader.execute(
                        text("SELECT checkpoint, metadata FROM checkpoints WHERE thread_id=:id"),
                        {"id": result["request_id"]},
                    )
                ).all()
                for checkpoint, metadata in rows:
                    assert_plain(checkpoint, secrets)
                    assert_plain(metadata, secrets)
            for item in history:
                for payload in (
                    item.config,
                    item.checkpoint,
                    item.metadata,
                    item.parent_config,
                    item.pending_writes,
                ):
                    assert_plain(payload, secrets)
            assert len(history) > 2 and blob_count > 0
            print(
                f"T14 round-trip: schema=8 checkpoints={len(history)} blobs/writes={blob_count}; "
                "provenance intact; plain data; no secret markers"
            )
    finally:
        get_settings.cache_clear()


async def unfinished():
    await seed()

    async def crash(point):
        if point == "after_ticket_commit":
            raise RuntimeError("t14_after_ticket_commit")

    with pytest.raises(RuntimeError, match="t14_after_ticket_commit"):
        await submit(TEXT, "t14-crash", client=Model(FACTS), t01_policy=True, fault_hook=crash)
    async with get_sessionmaker()() as reader:
        event = await reader.scalar(select(Event))
        assert event.result is None
        return event.request_id, str(event.id), str(event.run_id)


@pytest.mark.parametrize("completed", [False, True])
async def test_t14_previous_schema_and_completed_event(session, monkeypatch, completed):
    if completed:
        await seed()
        original = await submit(TEXT, "complete", client=Model(FACTS), t01_policy=True)
        rid, eid = original["request_id"], original["event_id"]
    else:
        rid, eid, _ = await unfinished()
    config = {"configurable": {"thread_id": rid}}
    async with AsyncPostgresSaver.from_conn_string(dsn()) as saver:
        saved = await saver.aget_tuple(config)
        checkpoint = copy.deepcopy(saved.checkpoint)
        checkpoint["id"] = empty_checkpoint()["id"]
        checkpoint["channel_values"]["state_schema_version"] = 7
        version = saver.get_next_version(
            checkpoint["channel_versions"]["state_schema_version"], None
        )
        checkpoint["channel_versions"]["state_schema_version"] = version
        await saver.aput(
            saved.config,
            checkpoint,
            {"source": "update", "step": 99, "parents": {}},
            {"state_schema_version": version},
        )
        old = await saver.aget_tuple(config)
        assert old.checkpoint["channel_values"]["state_schema_version"] == 7
    before = await counters()
    async with get_sessionmaker()() as reader:
        actions_before = [
            (str(a.id), a.status, a.args, a.result)
            for a in await reader.scalars(select(Action).order_by(Action.id))
        ]
        request_status = (await reader.get(Request, rid)).status
        event_result = (await reader.get(Event, UUID(eid))).result
    spies = []
    for name in (
        "dispatch_read",
        "read_check",
        "reserve_action",
        "execute_outbound",
        "schedule_slot",
    ):
        spy = AsyncMock(side_effect=AssertionError("old checkpoint must not execute"))
        monkeypatch.setattr(t01_workflow, name, spy)
        spies.append(spy)
    model = Model(FACTS)
    model.complete = AsyncMock(side_effect=AssertionError("model must not execute"))
    if completed:
        result = await run_event(
            rid, event_id=UUID(eid), client=model, t01_policy=True, permissions=PERMISSIONS
        )
        assert result == original
    else:
        with pytest.raises(CheckpointError, match="checkpoint_schema_mismatch"):
            await run_event(
                rid, event_id=UUID(eid), client=model, t01_policy=True, permissions=PERMISSIONS
            )
    model.complete.assert_not_called()
    for spy in spies:
        spy.assert_not_called()
    assert await counters() == before
    async with get_sessionmaker()() as reader:
        assert [
            (str(a.id), a.status, a.args, a.result)
            for a in await reader.scalars(select(Action).order_by(Action.id))
        ] == actions_before
        assert (await reader.get(Request, rid)).status == request_status
        assert (await reader.get(Event, UUID(eid))).result == event_result
    async with AsyncPostgresSaver.from_conn_string(dsn()) as saver:
        assert (await saver.aget_tuple(config)).checkpoint == old.checkpoint
    print(
        f"T14 schema=7: completed={completed}; "
        + ("saved result" if completed else "rejected before execution")
    )


def emit(value):
    print(json.dumps(value, ensure_ascii=False), flush=True)


async def resume_worker(name, request_id, event_id):
    """Independent interpreter/engine/graph; gates observe, never replace, real locks."""
    execute = psycopg.AsyncConnection.execute
    outbound = t01_workflow.execute_outbound

    async def observe_lock(connection, query, *args, **kwargs):
        if "SELECT pg_advisory_lock(" in str(query):
            emit({"phase": "lock_requested", "worker": name, "pid": connection.info.backend_pid})
        return await execute(connection, query, *args, **kwargs)

    async def observe_outbound(*args, **kwargs):
        if name != "first":
            raise AssertionError("second executor must return the completed event")
        action = await outbound(*args, **kwargs)
        emit(
            {
                "phase": "confirm_written",
                "worker": name,
                "action_id": str(action.id),
                "result_digest": digest(action.result),
            }
        )
        return action

    async def gate(point):
        if point == "before_ticket":
            if name != "first":
                raise AssertionError("second executor must not enter the action node")
            emit({"phase": "recovery_active", "worker": name})
            command = await asyncio.to_thread(sys.stdin.readline)
            if command.strip() != "continue":
                raise AssertionError("missing release")

    class NoModel:
        async def complete(self, *args, **kwargs):
            raise AssertionError("recovery must reuse model results")

    psycopg.AsyncConnection.execute = observe_lock
    t01_workflow.execute_outbound = observe_outbound
    try:
        result = await run_event(
            request_id,
            event_id=UUID(event_id),
            client=NoModel(),
            t01_policy=True,
            permissions=PERMISSIONS,
            fault_hook=gate,
        )
        emit(
            {
                "phase": "result",
                "worker": name,
                "result": public_result(result),
                "digest": digest(result),
            }
        )
    finally:
        psycopg.AsyncConnection.execute = execute
        t01_workflow.execute_outbound = outbound
        await dispose_engine()


async def start_worker(name, rid, eid):
    return await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        "import asyncio,sys; from tests.integration.test_t14 import resume_worker; "
        "asyncio.run(resume_worker(*sys.argv[1:]))",
        name,
        rid,
        eid,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )


async def read_worker(process):
    line = await process.stdout.readline()
    assert line, "worker exited before its synchronization point"
    return json.loads(line)


async def test_t14_two_overlapping_resume_processes(session):
    rid, eid, run_id = await unfinished()
    before = await counters()
    assert before["tickets"] == 1 and before["confirm"] == 0
    async with get_sessionmaker()() as reader:
        actions = list(await reader.scalars(select(Action)))
        original = {
            a.action_type: {"id": str(a.id), "result": a.result, "args": a.args} for a in actions
        }
        assert {a.action_type: a.status for a in actions} == {
            "create_ticket": "done",
            "confirm": "pending",
        }
    processes = []
    try:
        async with asyncio.timeout(45):
            first = await start_worker("first", rid, eid)
            processes.append(first)
            lock1 = await read_worker(first)
            assert lock1["phase"] == "lock_requested"
            assert (await read_worker(first))["phase"] == "recovery_active"
            second = await start_worker("second", rid, eid)
            processes.append(second)
            lock2 = await read_worker(second)
            assert lock2["phase"] == "lock_requested" and lock1["pid"] != lock2["pid"]
            # PostgreSQL itself proves that executor 2 entered while executor 1
            # is suspended inside recovery and holding the real request lock.
            async with get_sessionmaker()() as observer:
                while True:
                    blockers = await observer.scalar(
                        text("SELECT pg_blocking_pids(:pid)"), {"pid": lock2["pid"]}
                    )
                    if lock1["pid"] in blockers:
                        break
                waiting = await observer.scalar(
                    text(
                        "SELECT count(*) FROM pg_locks WHERE pid=:pid "
                        "AND locktype='advisory' AND NOT granted"
                    ),
                    {"pid": lock2["pid"]},
                )
            assert waiting == 1 and first.returncode is None and second.returncode is None
            assert await counters() == before
            first.stdin.write(b"continue\n")
            await first.stdin.drain()
            written = await read_worker(first)
            assert written["phase"] == "confirm_written"
            assert written["action_id"] == original["confirm"]["id"]
            result1, result2 = await read_worker(first), await read_worker(second)
            assert result1["phase"] == result2["phase"] == "result"
            assert result1["result"] == result2["result"] and result1["digest"] == result2["digest"]
            for process in processes:
                _, stderr = await process.communicate()
                assert process.returncode == 0, stderr.decode()
    finally:
        for process in processes:
            if process.returncode is None:
                process.kill()
                await process.communicate()
    result = result1["result"]
    assert result["status"] == "done" and result["event_id"] == eid and result["run_id"] == run_id
    after = await counters()
    assert after == {**before, "confirm": 1, "messages": before["messages"] + 1}
    assert after["workflow_events"] == after["tickets"] == after["confirm"] == 1
    assert after["actions"] == 2 and after["escalations"] == 0
    async with get_sessionmaker()() as reader:
        event = await reader.get(Event, UUID(eid))
        assert event.result is not None and digest(event.result) == result1["digest"]
        assert (await reader.get(Request, rid)).status == "done"
        actions = list(await reader.scalars(select(Action)))
        assert {str(a.id) for a in actions} == set(result["action_ids"])
        for action in actions:
            assert action.status == "done" and action.args == original[action.action_type]["args"]
            if action.action_type == "create_ticket":
                assert action.result == original["create_ticket"]["result"]
            else:
                assert digest(action.result) == written["result_digest"]
                message = await reader.get(Message, UUID(action.result["message_id"]))
                assert message.kind == "confirm" and message.text == action.result["text"]
    print(
        "T14 race="
        + json.dumps(
            {
                "fault": "after_ticket_commit",
                "overlap": "second blocked by first in pg_locks",
                "first": "done; wrote pending confirm",
                "second": "done; returned saved event",
                "same_run_and_action_ids": True,
                "counts": after,
            },
            ensure_ascii=False,
        )
    )


async def test_t14_latest_question_corrections_and_changed_intent(session, monkeypatch):
    await seed()
    monkeypatch.setattr(retrieval, "get_embedder", FakeEmbedder)
    content = TEXT.replace("Замените смеситель", "Нужна помощь").replace(" Один смеситель", "")
    first = await submit(
        content,
        "one",
        client=Model(
            {
                **FACTS,
                "service": None,
                "service_quote": None,
                "quantity": None,
                "quantity_quote": None,
            }
        ),
        t01_policy=True,
        conversation_id="t14-context",
    )
    correction = "Замените смеситель."
    second = await submit(
        correction,
        "two",
        client=Model({**FACTS, "quantity": None, "quantity_quote": None}),
        t01_policy=True,
        conversation_id="t14-context",
    )
    assert first["status"] == second["status"] == "need_info"
    newest = "Поправка: адрес — ул. Садовая, д. 20. " + SWITCH

    class Classifier:
        def __init__(self):
            self.inputs = []

        async def complete(self, messages, *, schema=None, **kwargs):
            assert schema.__name__ == "Classification", "old extraction/action plan must not resume"
            self.inputs.append(messages[-1]["content"])
            return LLMResult(
                structured={"req_type": "вопрос", "priority": "средний"},
                model="t14-intent-switch",
                latency_ms=0,
            )

    model = Classifier()
    result = await submit(
        newest, "three", client=model, t01_policy=True, conversation_id="t14-context"
    )
    assert result["request_id"] == first["request_id"] == second["request_id"]
    assert len({r["event_id"] for r in (first, second, result)}) == 3
    assert len({r["run_id"] for r in (first, second, result)}) == 3
    question = clarification_question("уточнить:объём")
    assert len(model.inputs) == 1
    assert json.loads(model.inputs[0]) == {
        "history": [
            {"role": "client", "text": content},
            {"role": "client", "text": correction},
            {"role": "agent", "text": question},
            {"role": "client", "text": newest},
        ]
    }
    for value in (content, correction, question, newest):
        assert model.inputs[0].count(value) == 1
    assert clarification_question("нет_поля:услуга") not in model.inputs[0]
    assert result["steps"] == ["context", "classify", "retrieve", "answer", "route", "finish"]
    assert result["route_reason"] == "ответ_не_подтверждён"
    count = await counters()
    assert count["tickets"] == count["confirm"] == 0 and count["clarify"] == 2
    async with get_sessionmaker()() as reader:
        for previous in (first, second):
            assert (await reader.get(Event, UUID(previous["event_id"]))).result == previous
    print(
        "T14 context: 3 distinct runs; corrected client history + latest question once; "
        "question branch; tickets=confirms=0"
    )
