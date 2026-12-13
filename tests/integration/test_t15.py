"""T15 through the real graph, SQL tools, journal and persisted outbound messages."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.core.llm.base import LLMResult
from app.db.session import get_sessionmaker
from app.models import Escalation, Event, Message, Price, Request, ServiceZone
from app.run_t01 import submit
from app.services.clarification_timeout import CLARIFY_SILENCE_TIMEOUT, expire_clarification
from tests.integration.test_t01 import FACTS, TEXT, seed
from tests.integration.test_t05 import ADDRESS, FIRST, DialogueModel, counters


class Model:
    def __init__(self, facts):
        self.facts = facts
        self.classification_inputs = []
        self.extraction_inputs = []

    async def complete(self, messages, *, schema=None, tools=None, **kwargs):
        common = {"model": "deterministic-t15", "latency_ms": 0}
        if schema and schema.__name__ == "Classification":
            self.classification_inputs.append(messages[-1]["content"])
            return LLMResult(structured={"req_type": "заявка", "priority": "срочный"}, **common)
        if schema:
            self.extraction_inputs.append(messages[-1]["content"])
            return LLMResult(structured=self.facts, **common)
        observed = {
            json.loads(m["content"])["proposed_tool"] for m in messages if m["role"] == "assistant"
        }
        names = {t["function"]["name"] for t in tools}
        assert ("check_price" in names) == bool(self.facts["service"])
        assert ("check_zone" in names) == bool(self.facts["district"])
        name = next((n for n in ("check_zone", "check_price") if n in names - observed), None)
        if name is None:
            return LLMResult(text="Готово", **common)
        args = (
            {"district": self.facts["district"]}
            if name == "check_zone"
            else {"service_code": "SRV-1007", "quantity": self.facts["quantity"]}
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


@pytest.mark.parametrize(
    "case,reason,question,check_names",
    [
        ("service", "нет_поля:услуга", "Уточните, какая услуга вам нужна.", {"check_zone"}),
        (
            "contact",
            "нет_поля:контакт",
            "Укажите контактный телефон для связи.",
            {"check_zone", "check_price"},
        ),
        ("district", "уточнить:район", "Уточните район указанного адреса.", {"check_price"}),
        (
            "volume",
            "уточнить:объём",
            "Укажите количество смесителей, которые нужно заменить.",
            {"check_zone", "check_price"},
        ),
        ("forbidden", "вне_зоны", None, {"check_zone", "check_price"}),
        ("15000", "ок", None, {"check_zone", "check_price"}),
        ("15001", "сумма_выше_порога", None, {"check_zone", "check_price"}),
        ("unavailable", "проверка_недоступна:прайс", None, {"check_zone", "check_price"}),
        ("specialist", "проверка_недоступна:сумма", None, {"check_zone", "check_price"}),
    ],
)
async def test_t15_graph(session, monkeypatch, case, reason, question, check_names):
    await seed()
    facts, content = dict(FACTS), TEXT
    if case == "service":
        facts.update(service=None, service_quote=None, quantity=None, quantity_quote=None)
        content = TEXT.replace("Замените смеситель", "Нужна помощь").replace(" Один смеситель", "")
    if case in ("contact", "forbidden"):
        facts["contact"] = None
        content = content.replace("Телефон +7 921 000-11-22. ", "")
    if case == "district":
        facts["district"] = None
        content = content.replace(", Приморский район", "")
    if case == "volume":
        facts.update(quantity=None, quantity_quote=None)
        content = content.replace(" Один смеситель", "")
    async with get_sessionmaker()() as writer, writer.begin():
        if case == "service":
            # A null service must not accidentally match an unnamed inactive row.
            writer.add(
                Price(
                    code="UNNAMED",
                    name=None,
                    price=Decimal(0),
                    unit=None,
                    active=False,
                    source="t15",
                    source_row=1,
                    source_hash="0" * 64,
                )
            )
        if case in ("15000", "15001", "specialist"):
            price = await writer.get(Price, "SRV-1007")
            if case == "specialist":
                price.unit = "по оценке специалиста"
            else:
                price.price = Decimal(case)
        if case == "forbidden":
            zone = await writer.get(ServiceZone, "приморский")
            zone.active = False
    if case == "unavailable":
        from app.services import t01_workflow

        original = t01_workflow.read_check

        async def fail_price(session, name, args, **kwargs):
            if name == "check_price":
                raise TimeoutError("offline")
            return await original(session, name, args, **kwargs)

        monkeypatch.setattr(t01_workflow, "read_check", fail_price)
    result = await submit(content, case, client=Model(facts), t01_policy=True)
    assert result["route_reason"] == reason
    assert set(result["checks"]) == check_names
    assert result["status"] == (
        "need_info" if question else "done" if case == "15000" else "escalated"
    )
    count = await counters()
    assert count["tickets"] == count["confirm"] == int(case == "15000")
    assert count["clarify"] == int(question is not None)
    async with get_sessionmaker()() as reader:
        stored = await reader.get(Request, result["request_id"])
        assert stored.status == result["status"] and stored.route_reason == reason
        if question:
            assert (
                await reader.scalar(select(Message.text).where(Message.kind == "clarify"))
                == question
            )
            assert stored.last_question_at is not None
        elif case != "15000":
            assert await reader.scalar(select(Escalation.reason)) == reason
    if case == "service":
        assert result["missing"] == ["услуга"]
    if case == "contact":
        assert result["missing"] == ["контакт"]
    if case == "district":
        assert result["missing"] == [] and result["clarification_reasons"] == ["район"]
    if case == "volume":
        assert result["checks"]["check_price"]["data"]["amount"] is None
    if case in ("15000", "15001"):
        assert result["checks"]["check_price"]["data"]["amount"] == case + ".00"
    print(
        json.dumps(
            {
                "case": case,
                "checks": result["checks"],
                "status": result["status"],
                "reason": reason,
                "question": question,
                "effects": {k: count[k] for k in ("tickets", "confirm", "clarify")},
            },
            ensure_ascii=False,
        )
    )


async def test_t15_round_limit_and_full_answer(session):
    await seed()
    first = await submit(
        FIRST, "r1", client=DialogueModel(), t01_policy=True, conversation_id="rounds"
    )
    async with get_sessionmaker()() as writer, writer.begin():
        request = await writer.get(Request, first["request_id"])
        request.round_count = 2
    # The complete answer is processed before the old round limit.
    result = await submit(
        ADDRESS, "r2", client=DialogueModel(), t01_policy=True, conversation_id="rounds"
    )
    assert result["status"] == "done" and result["route_reason"] == "ок"


async def test_t15_silence_uses_saved_question_time(session):
    await seed()
    result = await submit(
        FIRST, "s1", client=DialogueModel(), t01_policy=True, conversation_id="silence"
    )
    question_at = datetime(2026, 9, 19, 10, tzinfo=UTC)
    async with get_sessionmaker()() as writer, writer.begin():
        request = await writer.get(Request, result["request_id"])
        request.last_question_at = question_at
    before = await counters()
    deadline = question_at + CLARIFY_SILENCE_TIMEOUT
    assert not await expire_clarification(result["request_id"], now=deadline - timedelta(seconds=1))
    expired = await asyncio.gather(
        *(expire_clarification(result["request_id"], now=deadline) for _ in range(2))
    )
    assert sorted(expired) == [False, True]
    assert not await expire_clarification(result["request_id"], now=deadline + timedelta(days=1))
    after = await counters()
    assert after == {**before, "escalations": 1}
    async with get_sessionmaker()() as reader:
        request = await reader.get(Request, result["request_id"])
        assert request.status == "escalated" and request.route_reason == "молчание"
        assert await reader.scalar(select(Escalation.reason)) == "молчание"
        assert await reader.scalar(select(Event.result)) == result


async def test_t15_exhausted_rounds_persist_reason(session):
    from httpx import ASGITransport, AsyncClient

    from app.main import create_app
    from app.services.t01_workflow import run_event

    await seed()
    async with AsyncClient(
        transport=ASGITransport(app=create_app()), base_url="http://local"
    ) as http:
        response = await http.post(
            "/requests",
            headers={"X-API-Key": "test-key"},
            json={"channel": "form", "raw_text": FIRST, "message_id": "exhausted"},
        )
        response.raise_for_status()
    request_id = response.json()["id"]
    async with get_sessionmaker()() as writer, writer.begin():
        request = await writer.get(Request, request_id)
        request.round_count = 2
    result = await run_event(
        request_id,
        client=DialogueModel(),
        t01_policy=True,
        permissions=frozenset({"read_price", "read_zone", "send_outbound"}),
    )
    assert result["status"] == "escalated" and result["route_reason"] == "лимит_кругов"
    count = await counters()
    assert count["tickets"] == count["confirm"] == count["clarify"] == 0
    async with get_sessionmaker()() as reader:
        assert await reader.scalar(select(Escalation.reason)) == "лимит_кругов"


async def test_t15_new_reply_wins_over_old_deadline(session):
    from httpx import ASGITransport, AsyncClient

    from app.main import create_app

    await seed()
    result = await submit(
        FIRST, "n1", client=DialogueModel(), t01_policy=True, conversation_id="new"
    )
    async with get_sessionmaker()() as reader:
        question_at = (await reader.get(Request, result["request_id"])).last_question_at
    async with AsyncClient(
        transport=ASGITransport(app=create_app()), base_url="http://local"
    ) as http:
        response = await http.post(
            "/requests",
            headers={"X-API-Key": "test-key", "X-Conversation-ID": "new"},
            json={"channel": "form", "raw_text": ADDRESS, "message_id": "n2"},
        )
        response.raise_for_status()
    # The reply is durable but its graph has not run yet; an old timer must not win.
    assert not await expire_clarification(
        result["request_id"], now=question_at + CLARIFY_SILENCE_TIMEOUT
    )
    completed = await submit(
        ADDRESS, "n2", client=DialogueModel(), t01_policy=True, conversation_id="new"
    )
    assert completed["status"] == "done" and (await counters())["escalations"] == 0


@pytest.mark.parametrize("field", ["contact", "service", "district", "quantity"])
@pytest.mark.parametrize("tamper", [False, True])
async def test_t15_short_reply_and_duplicate(session, field, tamper):
    from app.models import Ticket

    await seed()
    facts = dict(FACTS)
    content = TEXT
    replies = {
        "contact": "Телефон +7 921 000-11-22.",
        "service": "Замените смеситель. Один смеситель.",
        "district": "Приморский район.",
        "quantity": "Один смеситель.",
    }
    reasons = {
        "contact": "нет_поля:контакт",
        "service": "нет_поля:услуга",
        "district": "уточнить:район",
        "quantity": "уточнить:объём",
    }
    from app.services.dialogue import clarification_question

    if field == "contact":
        content = content.replace("Телефон +7 921 000-11-22. ", "")
        facts["contact"] = None
    elif field == "service":
        content = content.replace("Замените смеситель", "Нужна помощь").replace(
            " Один смеситель", ""
        )
        facts.update(service=None, service_quote=None, quantity=None, quantity_quote=None)
    elif field == "district":
        content = content.replace(", Приморский район", "")
        facts["district"] = None
    else:
        content = content.replace(" Один смеситель", "")
        facts.update(quantity=None, quantity_quote=None)
    first = await submit(
        content, "first", client=Model(facts), t01_policy=True, conversation_id="continuation"
    )
    assert first["status"] == "need_info" and first["route_reason"] == reasons[field]
    async with get_sessionmaker()() as reader:
        assert await reader.scalar(
            select(Message.text).where(Message.kind == "clarify")
        ) == clarification_question(reasons[field])
    final_facts = dict(FACTS)
    if tamper:
        final_facts["contact"] = "+7 999 123-45-67"
    continuation_model = Model(final_facts)
    second = await submit(
        replies[field],
        "second",
        client=continuation_model,
        t01_policy=True,
        conversation_id="continuation",
    )
    assert json.loads(continuation_model.classification_inputs[0])["history"] == [
        {"role": "client", "text": content},
        {"role": "agent", "text": clarification_question(reasons[field])},
        {"role": "client", "text": replies[field]},
    ]
    assert continuation_model.extraction_inputs == [content + "\n" + replies[field]]
    assert second["request_id"] == first["request_id"]
    assert second["status"] == ("escalated" if tamper else "done")
    async with get_sessionmaker()() as reader:
        assert (await reader.get(Request, first["request_id"])).status == second["status"]
        ticket = await reader.scalar(select(Ticket))
        if not tamper:
            assert ticket.fields["contact"] == FACTS["contact"]
            origins = second["facts"]["field_message_ids"]
            for name in ("service", "address", "quantity", "district", "contact"):
                supplied = name == field or (field == "service" and name == "quantity")
                assert origins[name] == (second if supplied else first)["message_id"]
        else:
            assert ticket is None and second["route_reason"].startswith("guardrail:")
    before = await counters()
    assert before["tickets"] == before["confirm"] == int(not tamper)
    assert before["clarify"] == 1 and before["escalations"] == int(tamper)
    replay = await submit(
        replies[field],
        "second",
        client=Model(final_facts),
        t01_policy=True,
        conversation_id="continuation",
    )
    assert replay == second and await counters() == before
    print(
        {
            "continuation": field,
            "tamper": tamper,
            "first": first["status"],
            "second": second["status"],
            "after_replay": before,
        }
    )


async def test_t15_service_then_volume_on_last_round(session):
    await seed()
    content = TEXT.replace("Замените смеситель", "Нужна помощь").replace(" Один смеситель", "")
    initial = {
        **FACTS,
        "service": None,
        "service_quote": None,
        "quantity": None,
        "quantity_quote": None,
    }
    first = await submit(
        content, "one", client=Model(initial), t01_policy=True, conversation_id="two-rounds"
    )
    second = await submit(
        "Замените смеситель.",
        "two",
        client=Model({**FACTS, "quantity": None, "quantity_quote": None}),
        t01_policy=True,
        conversation_id="two-rounds",
    )
    assert second["status"] == "need_info" and second["route_reason"] == "уточнить:объём"
    assert second["round_count"] == 2
    third = await submit(
        "Один смеситель.",
        "three",
        client=Model(FACTS),
        t01_policy=True,
        conversation_id="two-rounds",
    )
    assert third["request_id"] == second["request_id"] == first["request_id"]
    assert third["status"] == "done"
    assert third["facts"]["field_message_ids"]["service"] == second["message_id"]
    assert third["facts"]["field_message_ids"]["quantity"] == third["message_id"]
    count = await counters()
    assert count["tickets"] == count["confirm"] == 1
    assert count["clarify"] == 2 and count["escalations"] == 0
