"""T05 through POST intake, real SQL/LangGraph, with only LLM/embeddings controlled."""

import asyncio
import json
import sys

import pytest
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from sqlalchemy import func, select

from app.core.config import get_settings
from app.core.llm.base import LLMResult
from app.db.session import dispose_engine, get_sessionmaker
from app.models import Action, Escalation, Event, LLMCall, Message, Request, Ticket
from app.run_t01 import submit
from app.services import retrieval
from app.services.dialogue import QUESTION
from tests.integration.test_indexing import FakeEmbedder
from tests.integration.test_t01 import FACTS
from tests.integration.test_t01 import seed as seed_sql
from tests.integration.test_t03 import seed as seed_kb

FIRST = "Замените смеситель. Телефон +7 921 000-11-22. Один смеситель"
ADDRESS = "Адрес: ул. Учебная 10, Приморский район"
SWITCH = "Лучше скажите, какая гарантия?"


class DialogueModel:
    def __init__(self):
        self.classification_inputs = []

    async def complete(self, messages, *, schema=None, tools=None, **kwargs):
        common = {"model": "deterministic-t05", "latency_ms": 0, "tokens_in": 10, "tokens_out": 10}
        content = messages[-1]["content"]
        if schema and schema.__name__ == "Classification":
            self.classification_inputs.append(content)
            newest = (
                json.loads(content)["history"][-1]["text"] if content.startswith("{") else content
            )
            return LLMResult(
                structured={
                    "req_type": "вопрос" if newest == SWITCH else "заявка",
                    "priority": "средний",
                },
                **common,
            )
        if schema and schema.__name__ == "Facts":
            return LLMResult(
                structured={
                    **FACTS,
                    "address": "ул. Учебная 10" if ADDRESS in content else None,
                    "district": "Приморский" if ADDRESS in content else None,
                },
                **common,
            )
        if schema:
            assert schema.__name__ == "EvidenceDecision"
            chunks = json.loads(content)["chunks"]
            return LLMResult(
                structured={
                    "decision": "supported",
                    "evidence": [
                        {
                            "chunk_id": chunks[0]["chunk_id"],
                            "quote": "Гарантия на выполненные работы — 12 месяцев с даты акта.",
                        }
                    ],
                },
                **common,
            )
        facts = json.loads(messages[0]["content"].split("Факты: ")[1])
        observed = {
            json.loads(m["content"])["proposed_tool"] for m in messages if m["role"] == "assistant"
        }
        name = next(
            (
                t["function"]["name"]
                for t in tools
                if t["function"]["name"] in ("check_zone", "check_price")
                and t["function"]["name"] not in observed
            ),
            None,
        )
        if name is None:
            return LLMResult(text="Проверки завершены.", **common)
        args = (
            {"district": facts["district"]}
            if name == "check_zone"
            else {"service_code": facts["service_code"], "quantity": facts["quantity"]}
        )
        return LLMResult(
            tool_calls=[
                {
                    "id": str(len(messages)),
                    "type": "function",
                    "function": {"name": name, "arguments": json.dumps(args)},
                }
            ],
            **common,
        )


async def counters():
    async with get_sessionmaker()() as session:
        result = {
            model.__tablename__: await session.scalar(select(func.count()).select_from(model))
            for model in (Request, Event, LLMCall, Message, Action, Ticket, Escalation)
        }
        for kind in ("clarify", "confirm", "reply"):
            result[kind] = await session.scalar(
                select(func.count()).select_from(Message).where(Message.kind == kind)
            )
        return result


async def restarted_submit(content, message_id, conversation):
    # A new interpreter has no engine, model or graph state from e1.
    script = """
import asyncio, json, sys
from tests.integration.test_t05 import DialogueModel
from tests.integration.test_indexing import FakeEmbedder
from app.services import retrieval
from app.run_t01 import submit
from app.db.session import dispose_engine
retrieval.get_embedder = FakeEmbedder
async def main():
    model = DialogueModel()
    result = await submit(sys.argv[1], sys.argv[2], conversation_id=sys.argv[3],
                          client=model, t01_policy=True)
    print(json.dumps({"result": result, "classification_inputs": model.classification_inputs},
                     ensure_ascii=False))
    await dispose_engine()
asyncio.run(main())
"""
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        script,
        content,
        message_id,
        conversation,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await process.communicate()
    assert process.returncode == 0, stderr.decode()
    return json.loads(stdout)


@pytest.mark.parametrize("branch", ["address", "question_supported", "question_empty"])
async def test_t05_restart_new_intent_and_duplicate(session, monkeypatch, branch):
    await seed_sql()
    monkeypatch.setattr(retrieval, "get_embedder", FakeEmbedder)
    if branch == "question_supported":
        await seed_kb(session, monkeypatch)
    model = DialogueModel()
    first = await submit(FIRST, "e1", client=model, t01_policy=True, conversation_id="t05")
    assert first["status"] == "need_info" and first["round_count"] == 1
    assert first["missing"] == ["address", "district"]
    assert "check_zone" not in first["checks"]
    assert first["checks"]["check_price"]["data"]["amount"] == "2500.00"
    before = await counters()
    assert before["clarify"] == 1 and before["tickets"] == before["confirm"] == 0
    async with get_sessionmaker()() as reader:
        request = await reader.get(Request, first["request_id"])
        assert request.round_count == 1 and request.last_question_at is not None
        history = list(await reader.scalars(select(Message).order_by(Message.seq)))
        assert [m.text for m in history] == [FIRST, QUESTION]
    dsn = get_settings().database_url.replace("postgresql+asyncpg://", "postgresql://")
    async with AsyncPostgresSaver.from_conn_string(dsn) as saver:
        checkpoint = await saver.aget_tuple({"configurable": {"thread_id": first["request_id"]}})
        assert checkpoint.checkpoint["channel_values"]["status"] == "need_info"
    await dispose_engine()
    # Replaying e1 in another process neither resumes the graph nor asks q2.
    replay = await restarted_submit(FIRST, "e1", "t05")
    assert replay["result"] == first and replay["classification_inputs"] == []
    assert await counters() == before
    content = ADDRESS if branch == "address" else SWITCH
    resumed = await restarted_submit(content, "e2", "t05")
    result = resumed["result"]
    assert result["request_id"] == first["request_id"]
    assert result["event_id"] != first["event_id"] and result["run_id"] != first["run_id"]
    assert result["round_count"] == 1
    classification_text = resumed["classification_inputs"][0]
    assert json.loads(classification_text) == {
        "history": [
            {"role": "client", "text": FIRST},
            {"role": "agent", "text": QUESTION},
            {"role": "client", "text": content},
        ]
    }
    for value in (FIRST, QUESTION, content):
        assert classification_text.count(value) == 1
    after = await counters()
    assert after["requests"] == 1 and after["workflow_events"] == 2 and after["clarify"] == 1
    if branch == "address":
        assert result["status"] == "done" and result["facts"]["facts_version"] == 2
        assert result["facts"]["address"] == "ул. Учебная 10"
        assert result["facts"]["field_message_ids"]["address"] == result["message_id"]
        assert result["checks"]["check_zone"]["data"]["district"] == "приморский"
        assert {t["name"] for t in result["trace"] if "name" in t} == {"check_zone", "check_price"}
        assert (
            after["tickets"] == after["confirm"] == 1
            and after["reply"] == after["escalations"] == 0
        )
    else:
        assert after["tickets"] == after["confirm"] == 0
        assert result["status"] == ("done" if branch == "question_supported" else "escalated")
        assert after["reply"] == int(branch == "question_supported")
        assert after["escalations"] == int(branch == "question_empty")
        assert "extract" not in result["steps"] and "checks" not in result["steps"]
    duplicates = await asyncio.gather(
        *(
            submit(content, "e2", conversation_id="t05", client=DialogueModel(), t01_policy=True)
            for _ in range(3)
        )
    )
    assert all(value == result for value in duplicates)
    assert await counters() == after
    print(
        "T05="
        + json.dumps(
            {
                "branch": branch,
                "e1_steps": first["steps"],
                "e2_steps": result["steps"],
                "classification_text": classification_text,
                "before_duplicate": after,
                "after_duplicate": await counters(),
            },
            ensure_ascii=False,
        )
    )


async def test_clarify_commit_before_checkpoint_recovers_once(session, monkeypatch):
    await seed_sql()
    original = AsyncPostgresSaver.aput

    async def crash(saver, config, checkpoint, metadata, versions):
        if checkpoint["channel_values"].get("status") == "need_info":
            raise RuntimeError("crash_after_question_commit")
        return await original(saver, config, checkpoint, metadata, versions)

    model = DialogueModel()
    with monkeypatch.context() as patch:
        patch.setattr(AsyncPostgresSaver, "aput", crash)
        with pytest.raises(RuntimeError, match="crash_after_question_commit"):
            await submit(FIRST, "e1-crash", client=model, t01_policy=True, conversation_id="crash")
    before = await counters()
    assert before["clarify"] == 1
    async with get_sessionmaker()() as reader:
        assert (await reader.scalars(select(Event))).one().result is None
        original_action = (await reader.scalars(select(Action))).one().id
        assert (await reader.scalars(select(Request))).one().round_count == 1
    result = await restarted_submit(FIRST, "e1-crash", "crash")
    assert result["result"]["status"] == "need_info"
    assert result["result"]["action_ids"] == [str(original_action)]
    assert result["classification_inputs"] == []
    assert await counters() == before


async def test_trusted_dialogues_do_not_merge_anonymous_requests(session):
    await seed_sql()
    a = await submit(
        FIRST, "shared-id", client=DialogueModel(), t01_policy=True, conversation_id="a"
    )
    b = await submit(
        FIRST, "shared-id", client=DialogueModel(), t01_policy=True, conversation_id="b"
    )
    assert a["request_id"] != b["request_id"]
    assert (await counters())["clarify"] == 2
    c = await submit(FIRST, "anonymous-1", client=DialogueModel(), t01_policy=True)
    d = await submit(FIRST, "anonymous-2", client=DialogueModel(), t01_policy=True)
    assert c["request_id"] != d["request_id"]


async def test_context_limit_does_not_classify_truncated_input(session):
    await seed_sql()
    first = await submit(
        FIRST, "e1", client=DialogueModel(), t01_policy=True, conversation_id="limit"
    )
    model = DialogueModel()
    result = await submit("а" * 20000, "e2", client=model, t01_policy=True, conversation_id="limit")
    assert result["request_id"] == first["request_id"]
    assert result["status"] == "escalated" and "context_limit" in result["route_reason"]
    assert not model.classification_inputs and result["call_ids"] == []
    assert (await counters())["clarify"] == 1


async def test_concurrent_first_delivery_of_e2_has_one_run(session):
    await seed_sql()
    await submit(FIRST, "e1", client=DialogueModel(), t01_policy=True, conversation_id="race")
    results = await asyncio.gather(
        *(
            submit(ADDRESS, "e2", client=DialogueModel(), t01_policy=True, conversation_id="race")
            for _ in range(3)
        )
    )
    assert results[0] == results[1] == results[2]
    count = await counters()
    assert count["workflow_events"] == 2 and count["llm_calls"] == 9
    assert count["clarify"] == count["confirm"] == count["tickets"] == 1
    assert count["actions"] == 3


async def test_terminal_pause_checkpoint_recovers_failed_finalization(session):
    from sqlalchemy import text
    from sqlalchemy.exc import DBAPIError

    await seed_sql()
    async with get_sessionmaker()() as writer, writer.begin():
        await writer.execute(
            text(
                "CREATE FUNCTION fail_pause_finish() RETURNS trigger LANGUAGE plpgsql AS $$ "
                "BEGIN IF NEW.status='need_info' THEN RAISE EXCEPTION 'pause_finish_failure'; "
                "END IF; RETURN NEW; END $$"
            )
        )
        await writer.execute(
            text(
                "CREATE TRIGGER fail_pause_finish BEFORE UPDATE ON requests "
                "FOR EACH ROW EXECUTE FUNCTION fail_pause_finish()"
            )
        )
    try:
        with pytest.raises(DBAPIError):
            await submit(
                FIRST, "e1", client=DialogueModel(), t01_policy=True, conversation_id="finish"
            )
        before = await counters()
        assert before["clarify"] == 1
        async with get_sessionmaker()() as reader:
            assert (await reader.scalars(select(Event))).one().result is None
    finally:
        async with get_sessionmaker()() as writer, writer.begin():
            await writer.execute(text("DROP TRIGGER fail_pause_finish ON requests"))
            await writer.execute(text("DROP FUNCTION fail_pause_finish()"))
    result = await restarted_submit(FIRST, "e1", "finish")
    assert result["result"]["status"] == "need_info" and result["classification_inputs"] == []
    assert await counters() == before
