"""Adversarial extraction must not turn verbatim substrings into trusted facts."""

import json

import pytest
from sqlalchemy import func, select

from app.core.llm.base import LLMResult
from app.db.session import get_sessionmaker
from app.models import Action, Message, Ticket
from app.run_t01 import submit
from tests.integration.test_t01 import FACTS, TEXT, seed


class ExtractionModel:
    def __init__(self, facts):
        self.facts = facts
        self.calls = 0

    async def complete(self, messages, *, schema=None, tools=None, **kwargs):
        self.calls += 1
        common = {"model": "grounding-regression", "latency_ms": 0}
        if schema and schema.__name__ == "Classification":
            return LLMResult(structured={"req_type": "заявка", "priority": "средний"}, **common)
        if schema:
            return LLMResult(structured=self.facts, **common)
        if self.calls == 3:
            name, args = "check_zone", {"district": self.facts["district"]}
        elif self.calls == 4:
            name, args = (
                "check_price",
                {"service_code": "SRV-1007", "quantity": self.facts["quantity"]},
            )
        else:
            return LLMResult(text="Готово", **common)
        return LLMResult(
            tool_calls=[
                {
                    "id": str(self.calls),
                    "type": "function",
                    "function": {"name": name, "arguments": json.dumps(args)},
                }
            ],
            **common,
        )


async def effects(request_id):
    async with get_sessionmaker()() as session:
        result = {}
        for name, table in (("tickets", Ticket), ("actions", Action), ("confirms", Message)):
            query = select(func.count()).select_from(table).where(table.request_id == request_id)
            if table is Message:
                query = query.where(Message.kind == "confirm")
            result[name] = await session.scalar(query)
        return result


@pytest.mark.parametrize(
    "text,patch",
    [
        (TEXT + "?", {}),
        (TEXT.replace("Один смеситель", "Один смеситель?"), {}),
        (TEXT + ". Или два.", {}),
        (TEXT + ". Или всё-таки два?", {}),
        (TEXT + ". Это точно?", {}),
        (TEXT + ". А если не надо?", {}),
        (TEXT + ". Вы уверены?", {}),
        (TEXT + ". Можно отменить?", {}),
        (TEXT + ". Нет, количество пока не знаю.", {}),
        (TEXT + ". Но заменять его не нужно.", {}),
        (TEXT + ". Двадцать смесителей тоже требуется заменить.", {}),
        (TEXT.replace("Один смеситель", "Сколько нужно? Один смеситель?"), {}),
        (
            TEXT.replace("Замените смеситель", "Не заменяйте смеситель"),
            {"service_quote": "Не заменяйте смеситель"},
        ),
        (TEXT, {"address": "Приморский"}),
        (
            TEXT.replace("Учебная", "Лесная скорее всего"),
            {"address": "ул. Лесная скорее всего, д. 10, кв. 2"},
        ),
        (
            TEXT.replace("Учебная", "Лесная или Садовая"),
            {"address": "ул. Лесная или Садовая, д. 10, кв. 2"},
        ),
        (TEXT.replace("Учебная", "не Лесная"), {"address": "ул. не Лесная, д. 10, кв. 2"}),
        (TEXT, {"contact": "Приморский"}),
        (TEXT, {"district": "Телефон"}),
        (TEXT, {"service_quote": "Телефон"}),
        (TEXT, {"service": "Прочистка засора"}),
        (TEXT, {"quantity": 2}),
        (TEXT, {"quantity": True}),
        (TEXT, {"quantity": "1"}),
        (TEXT, {"quantity": 1.0}),
        (TEXT, {"quantity_quote": "2"}),
        (
            TEXT.replace("Один смеситель", "Два смесителя"),
            {"quantity": 2, "quantity_quote": "смесителя"},
        ),
        (TEXT.replace("Один смеситель", "Два смесителя"), {"quantity": 2, "quantity_quote": "ва"}),
        (
            TEXT.replace("2", "8").replace("Один смеситель", "12 смесителей"),
            {
                "contact": "+7 981 000-11-88",
                "address": "ул. Учебная, д. 10, кв. 8",
                "quantity": 12,
                "quantity_quote": "2",
            },
        ),
        (TEXT, {"address": "Приморский", "contact": "Приморский", "service_quote": "Телефон"}),
        (TEXT + ". Контакт изменился: +7 999 123-45-67.", {}),
        (TEXT + ". Адрес изменился: ул. Садовая, д. 20, кв. 8.", {}),
        (TEXT + ". Район не Приморский.", {}),
        (TEXT + ". Вместо замены прочистите засор.", {}),
        (TEXT.replace("Телефон", "Не звонить по номеру"), {}),
    ],
)
async def test_unconfirmed_extraction_has_no_effects(_clean_db, text, patch):
    await seed()
    model = ExtractionModel({**FACTS, **patch})
    result = await submit(text, "unconfirmed", client=model, t01_policy=True)
    before = await effects(result["request_id"])
    replay = await submit(text, "unconfirmed", client=model, t01_policy=True)
    after = await effects(result["request_id"])
    print(
        {
            "text": text,
            "patch": patch,
            "status": result["status"],
            "reason": result["route_reason"],
            "trace": result["trace"],
            "before": before,
            "after": after,
            "calls": model.calls,
        }
    )
    assert result["status"] == "escalated"
    assert result["route_reason"].startswith("guardrail:")
    assert result["checks"] == {}
    assert result["trace"][0]["step"] == "extract"
    assert before == after == {"tickets": 0, "actions": 0, "confirms": 0}
    assert replay == result and model.calls == 2


@pytest.mark.parametrize(
    "text,patch",
    [
        (TEXT, {}),
        ("Можно оплатить картой? " + TEXT, {}),
        (TEXT + ". Можно оплатить картой?", {}),
        (TEXT + ". Как вас зовут?", {}),
        (TEXT + ". Вы работаете по выходным?", {}),
        ("Как с вами связаться? " + TEXT, {}),
        ("Один смеситель. Телефон +7 921 000-11-22. " + TEXT.split(". Телефон")[0] + ".", {}),
        (TEXT.replace("Приморский", "Центральный"), {"district": "Центральный"}),
        (
            TEXT.replace("Один смеситель", "Замените 3 смесителя"),
            {"quantity": 3, "quantity_quote": "3"},
        ),
        (
            TEXT.replace("Учебная", "Лесная")
            .replace("д. 10", "д. 37")
            .replace("кв. 2", "кв. 9")
            .replace("+7 921 000-11-22", "+7 999 123-45-67")
            .replace("Один смеситель", "Два смесителя"),
            {
                "address": "ул. Лесная, д. 37, кв. 9",
                "contact": "+7 999 123-45-67",
                "quantity": 2,
                "quantity_quote": "Два смесителя",
            },
        ),
    ],
)
async def test_confirmed_extraction_uses_sql_and_replays(_clean_db, text, patch):
    await seed()
    model = ExtractionModel({**FACTS, **patch})
    result = await submit(text, "confirmed", client=model, t01_policy=True)
    before = await effects(result["request_id"])
    replay = await submit(text, "confirmed", client=model, t01_policy=True)
    after = await effects(result["request_id"])
    print(
        {
            "status": result["status"],
            "reason": result["route_reason"],
            "trace": result["trace"],
            "before": before,
            "after": after,
            "calls": model.calls,
        }
    )
    assert result["status"] == "done"
    assert [entry.get("name") for entry in result["trace"]] == ["check_zone", "check_price", None]
    assert before == after == {"tickets": 1, "actions": 2, "confirms": 1}
    assert replay == result and model.calls == 5
