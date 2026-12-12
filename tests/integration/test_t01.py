"""Only the LLM boundary is replaced: API, context, schemas, SQL tools and graph are real."""

import json
from pathlib import Path

import pytest
from sqlalchemy import func, select

from app.core.llm.base import LLMResult
from app.db.session import get_sessionmaker
from app.models import Action, Event, LLMCall, Message, Request, Ticket
from app.run_t01 import submit
from app.services.reference_import import import_batches, prepare_batch

TEXT = (
    "Замените смеситель по адресу ул. Учебная, д. 10, кв. 2, Приморский район. "
    "Телефон +7 921 000-11-22. Один смеситель"
)
FACTS = {
    "service": "Замена смесителя",
    "service_quote": "Замените смеситель",
    "address": "ул. Учебная, д. 10, кв. 2",
    "contact": "+7 921 000-11-22",
    "district": "Приморский",
    "quantity": 1,
    "quantity_quote": "Один смеситель",
    "preferred_time": None,
}


class Model:
    def __init__(
        self,
        tool="check_price",
        district="Приморский",
        *,
        text=TEXT,
        quantity=1,
        quote="Один смеситель",
    ):
        self.text = text
        self.quantity = quantity
        self.quote = quote
        self.district = district
        self.calls = []
        self.tool = tool

    async def complete(self, messages, *, schema=None, tools=None, **kwargs):
        async with get_sessionmaker()() as session:
            assert await session.scalar(select(func.count()).select_from(Ticket)) == 0
            assert await session.scalar(select(func.count()).select_from(Action)) == 0
        self.calls.append(list(messages))
        common = {"model": "deterministic-t01", "latency_ms": 0, "tokens_in": 10, "tokens_out": 10}
        if schema and schema.__name__ == "Classification":
            assert messages[-1]["content"] == self.text
            return LLMResult(structured={"req_type": "заявка", "priority": "средний"}, **common)
        if schema:
            assert "SRV-1007" in messages[0]["content"]
            return LLMResult(
                structured={
                    **FACTS,
                    "district": self.district,
                    "quantity": self.quantity,
                    "quantity_quote": self.quote,
                },
                **common,
            )
        assert tools and schema is None
        if len(self.calls) == 3:
            name, args = "check_zone", {"district": self.district}
        elif len(self.calls) == 4:
            assert "tool_observation" in messages[-1]["content"]
            assert json.loads(messages[-1]["content"])["tool_observation"]["data"]["active"]
            name, args = self.tool, {"service_code": "SRV-1007", "quantity": self.quantity}
        else:
            assert (
                json.loads(messages[-1]["content"])["tool_observation"]["data"]["amount"]
                == f"{2500 * self.quantity:.2f}"
            )
            return LLMResult(text="Проверки завершены.", **common)
        return LLMResult(
            tool_calls=[
                {
                    "id": str(len(self.calls)),
                    "type": "function",
                    "function": {"name": name, "arguments": json.dumps(args)},
                }
            ],
            **common,
        )


async def seed():
    path = Path("data/course_pack/reference")
    async with get_sessionmaker()() as session, session.begin():
        await import_batches(
            session,
            [
                prepare_batch("price", path / "price.json"),
                prepare_batch("zones", path / "zones.json"),
            ],
        )


@pytest.mark.parametrize("district", ["Приморский", "Приморский район"])
async def test_t01_api_graph_effects_and_duplicate(_clean_db, district):
    await seed()
    model = Model(district=district)
    result = await submit(TEXT, "t01", client=model, t01_policy=True)
    assert result["status"] == "done" and result["route_decision"] == "авто"
    assert result["route_reason"] == "ок"
    assert [t.get("name") for t in result["trace"]] == ["check_zone", "check_price", None]
    assert len(result["call_ids"]) == 5
    assert result["policy"]["reviewed"] and result["policy"]["applicable_restrictions"] == []
    assert await submit(TEXT, "t01", client=model, t01_policy=True) == result
    assert len(model.calls) == 5
    async with get_sessionmaker()() as session:
        for table in (Request, Event, Ticket):
            assert await session.scalar(select(func.count()).select_from(table)) == 1
        ticket = (await session.scalars(select(Ticket))).one()
        assert ticket.fields["service_code"] == "SRV-1007"
        assert ticket.slot is None and ticket.master_id is None
        messages = (await session.scalars(select(Message).where(Message.direction == "out"))).all()
        assert len(messages) == 1 and messages[0].kind == "confirm"
        assert "2500.00" in messages[0].text
        actions = (await session.scalars(select(Action))).all()
        assert len(actions) == 2 and all(a.status == "done" for a in actions)
        calls = (await session.scalars(select(LLMCall))).all()
        assert len(calls) == 5 and all(str(c.run_id) == result["run_id"] for c in calls)


async def test_t01_missing_price_evidence_cannot_create_ticket(_clean_db):
    await seed()
    model = Model(tool="create_ticket")
    result = await submit(TEXT, "denied", client=model, t01_policy=True)
    assert result["status"] == "escalated"
    assert result["route_reason"] == "guardrail:tool_denied"
    async with get_sessionmaker()() as session:
        assert await session.scalar(select(func.count()).select_from(Ticket)) == 0
        assert await session.scalar(select(func.count()).select_from(Action)) == 0


async def test_t01_quantity_mismatch_rejected_before_price(_clean_db):
    await seed()
    model = Model(quantity=2)
    result = await submit(TEXT, "quantity-mismatch", client=model, t01_policy=True)
    async with get_sessionmaker()() as session:
        effects = {}
        for name, table in (("tickets", Ticket), ("actions", Action), ("confirm", Message)):
            query = (
                select(func.count())
                .select_from(table)
                .where(table.request_id == result["request_id"])
            )
            if table is Message:
                query = query.where(Message.kind == "confirm")
            effects[name] = await session.scalar(query)
    print(
        {
            "decision": result["route_decision"],
            "reason": result["route_reason"],
            "checks": result["checks"],
            "effects": effects,
        }
    )
    assert result["route_decision"] != "авто"
    assert result["route_reason"] == "guardrail:quantity_mismatch"
    assert "check_price" not in result["checks"]
    assert effects == {"tickets": 0, "actions": 0, "confirm": 0}
    assert len(model.calls) == 2


@pytest.mark.parametrize(
    "ending,quantity,quote,accepted",
    [
        ("Один смеситель", 1, "Один смеситель", True),
        ("2 смесителя", 2, "2 смесителя", True),
        ("Два смесителя", 2, "Два смесителя", True),
        ("Замените 3 смесителя", 3, "3", True),
        ("2 смесителя", 2, "2", False),  # Same digit in the apartment and phone.
        ("", 2, "2", False),  # Address/phone alone do not describe the service quantity.
        ("Один смеситель", 1, "1", False),  # Digit from the phone, not the written count.
        ("Один смеситель. Два смесителя", 1, "Один смеситель", False),
        ("Не два смесителя", 2, "два смесителя", False),
        ("Один смеситель. Не два смесителя", 1, "Один смеситель", False),
        ("1.5 смесителей", 5, "5 смесителей", False),
        ("Один или два смесителя", 2, "два смесителя", False),
        ("Один смеситель", 1, None, False),
        ("Один смеситель", 1, "Два смесителя", False),
    ],
)
async def test_t01_quantity_grounding_through_api(_clean_db, ending, quantity, quote, accepted):
    await seed()
    text = TEXT.removesuffix("Один смеситель") + ending
    model = Model(text=text, quantity=quantity, quote=quote)
    result = await submit(text, "quantity-context", client=model, t01_policy=True)
    async with get_sessionmaker()() as session:
        tickets = await session.scalar(
            select(func.count())
            .select_from(Ticket)
            .where(Ticket.request_id == result["request_id"])
        )
        confirms = await session.scalar(
            select(func.count())
            .select_from(Message)
            .where(Message.request_id == result["request_id"], Message.kind == "confirm")
        )
        actions = await session.scalar(
            select(func.count())
            .select_from(Action)
            .where(Action.request_id == result["request_id"])
        )
    if accepted:
        assert result["status"] == "done" and result["route_decision"] == "авто"
        assert result["checks"]["check_price"]["data"]["amount"] == f"{2500 * quantity:.2f}"
        evidence = result["facts"]["quantity_evidence"]
        assert text[evidence["start_char"] : evidence["end_char"]] == evidence["text"]
        assert evidence["value"] == quantity
        assert (tickets, confirms, actions) == (1, 1, 2)
    else:
        assert result["status"] == "escalated"
        assert result["route_reason"].startswith("guardrail:quantity_")
        assert result["trace"] == [
            {"step": "extract", "error": result["route_reason"].removeprefix("guardrail:")}
        ]
        assert "check_price" not in result["checks"] and len(model.calls) == 2
        assert (tickets, confirms, actions) == (0, 0, 0)
    print(
        {
            "input_quantity": quantity,
            "quote": quote,
            "status": result["status"],
            "reason": result["route_reason"],
            "tickets": tickets,
            "confirms": confirms,
            "actions": actions,
        }
    )
    # Redelivery must not change effects or invoke the model again, including refusals.
    calls = len(model.calls)
    assert await submit(text, "quantity-context", client=model, t01_policy=True) == result
    assert len(model.calls) == calls
