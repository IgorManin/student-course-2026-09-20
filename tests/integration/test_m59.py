"""M5.9 through API, PostgreSQL, actual graph and journal. Only model responses controlled."""

import json
from uuid import UUID

import pytest
from sqlalchemy import select, update
from sqlalchemy.exc import OperationalError

from app.models import Escalation, Event, KBDocument, Message, Price, Request
from app.run_t01 import submit
from app.services import t01_workflow
from tests.integration.test_indexing import MANIFEST, load
from tests.integration.test_t01 import FACTS, TEXT, seed
from tests.integration.test_t05 import counters
from tests.integration.test_t15 import Model

SYMPTOM = "Капает под раковиной"
LEAK = "Устранение течи"
FIRST = TEXT.replace("Замените смеситель", SYMPTOM).replace(" Один смеситель", "")


class Client(Model):
    async def complete(self, *args, **kwargs):
        result = await super().complete(*args, **kwargs)
        for call in result.tool_calls or []:
            function = call["function"]
            if function["name"] == "check_price":
                fields = json.loads(function["arguments"])
                fields["service_code"] = {
                    LEAK: "SRV-1014",
                    "Генеральная уборка": "SRV-1154",
                    "Замена смесителя": "SRV-1007",
                }[self.facts["service"]]
                function["arguments"] = json.dumps(fields)
        return result


async def test_rc2(session):
    await seed()
    model = Client(
        dict(FACTS, service=None, service_quote=SYMPTOM, quantity=None, quantity_quote=None)
    )
    args = {"client": model, "conversation_id": "m59"}
    first = await submit(FIRST, "symptom", **args)
    assert first["status"] == "need_info" and first["missing"] == []
    assert first["clarification_reasons"] == ["service_ambiguous"]
    assert first["validation"]["checks"]["service"]["value"] == "unknown"
    assert first["validation"]["clarification_reasons"] == ["service_ambiguous"]
    assert first["validation"]["checks"]["zone"]["value"] == "yes"
    assert first["validation"]["checks"]["client"]["value"] == "no"
    assert first["validation"]["checks"]["regulation"]["value"] == "unknown"
    assert "check_price" not in first["checks"]
    question = await session.scalar(select(Message.text).where(Message.kind == "clarify"))
    assert question == "Уточните, какая услуга нужна в связи с протечкой под раковиной."
    before = await counters()
    assert before["tickets"] == before["confirm"] == before["escalations"] == 0
    assert before["clarify"] == 1
    model.facts.update(service=LEAK, service_quote=LEAK)
    second = await submit(LEAK, "leak", **args)
    assert first["request_id"] == second["request_id"] and first["run_id"] != second["run_id"]
    assert len(model.classification_inputs) == 2
    assert [m["text"] for m in json.loads(model.classification_inputs[1])["history"]] == [
        FIRST,
        question,
        LEAK,
    ]
    assert second["status"] == "escalated"
    assert second["facts"]["initial_service_quote"] == SYMPTOM
    assert second["facts"]["field_message_ids"]["service"] == second["message_id"]
    assert second["facts"]["service_code"] == "SRV-1014"
    assert second["checks"]["check_price"]["data"]["active"] is False
    check = second["validation"]["checks"]["price"]
    assert check["value"] == "no"
    price = await session.get(Price, "SRV-1014")
    assert price.name == LEAK and not price.active
    assert check["sources"] == [
        {
            "table": "price",
            "key": price.code,
            "hash": price.source_hash,
            "row": price.source_row,
            "version": price.version,
        }
    ]
    request = await session.get(Request, first["request_id"])
    assert request.validation_outcome == "данных_нет:нет_в_прайсе"
    assert check["sources"][0] in request.validation_sources
    assert (await session.get(Event, UUID(second["event_id"]))).result["validation"] == second[
        "validation"
    ]
    assert await session.scalar(select(Escalation.reason)) == "нет_в_прайсе"
    after = await counters()
    assert await submit(LEAK, "leak", **args) == second
    assert await counters() == after and len(model.classification_inputs) == 2
    assert (
        after["clarify"] == after["escalations"] == 1 and after["tickets"] == after["confirm"] == 0
    )
    print(
        "R-C2",
        first["request_id"],
        first["run_id"],
        first["status"],
        first["clarification_reasons"],
        question,
        second["run_id"],
        second["facts"]["service_code"],
        "active=false",
        second["status"],
        second["validation_outcome"],
        check,
        after,
    )


@pytest.mark.parametrize(
    "case",
    ["published", "missing", "private", "expired", "revoked", "sql", "area", "kolpino", "null"],
)
async def test_matrix(session, case, monkeypatch):
    await seed()
    if case != "missing":
        await load(session, MANIFEST, "routing-1.md")
    if case == "private":
        await session.execute(update(KBDocument).values(access_scope="client:7"))
    if case == "expired":
        await session.execute(update(KBDocument).values(valid_to=KBDocument.valid_from))
    content = TEXT.replace("Замените смеситель", "Замена смесителя")
    facts = dict(FACTS, service_quote="Замена смесителя")
    if case == "area":
        await session.execute(update(Price).where(Price.code == "SRV-1154").values(unit="м²"))
        content = FIRST.replace(SYMPTOM, "Генеральная уборка")
        facts.update(
            service="Генеральная уборка",
            service_quote="Генеральная уборка",
            quantity=None,
            quantity_quote=None,
        )
    if case == "kolpino":
        content = content.replace("Приморский", "Колпино").replace("Телефон +7 921 000-11-22. ", "")
        facts.update(district="Колпино", contact=None)
    if case == "null":
        content = FIRST.replace(SYMPTOM, "Нужна помощь")
        facts.update(service=None, service_quote=None, quantity=None, quantity_quote=None)
    await session.commit()
    if case == "sql":
        original = t01_workflow.read_check

        async def fail(session, name, args, **kwargs):
            if name == "check_price":
                raise OperationalError("read", {}, RuntimeError("offline"))
            return await original(session, name, args, **kwargs)

        monkeypatch.setattr(t01_workflow, "read_check", fail)

    async def revoke(point):
        if point == "before_ticket" and case == "revoked":
            await session.execute(update(KBDocument).values(status="quarantine"))
            await session.commit()

    result = await submit(
        content, case, client=Client(facts), fault_hook=revoke, t01_policy=case == "missing"
    )
    checks = result["validation"]["checks"]
    count = await counters()
    assert count["tickets"] == count["confirm"] == int(case == "published")
    if case in ("missing", "private", "expired"):
        assert checks["regulation"]["value"] == "unknown" and not checks["regulation"]["sources"]
        assert (
            result["route_reason"] == "проверка_недоступна:регламент"
            and result["status"] == "escalated"
        )
    elif case == "published":
        assert checks["regulation"]["value"] == "yes"
        assert (
            checks["regulation"]["sources"][0]["source"] == "routing" and result["status"] == "done"
        )
    elif case == "revoked":
        assert result["route_reason"] == "guardrail:evidence_changed"
    elif case == "kolpino":
        assert result["missing"] == ["контакт"] and result["route_reason"] == "вне_зоны"
        assert count["clarify"] == 0
    elif case == "sql":
        assert (
            checks["price"]["value"] == "unknown"
            and result["route_reason"] == "проверка_недоступна:прайс"
        )
    elif case == "area":
        assert checks["amount"]["value"] == "unknown"
        assert result["validation"]["clarification_reasons"] == ["quantity_unknown"]
        assert (
            await session.scalar(select(Message.text).where(Message.kind == "clarify"))
            == "Укажите площадь в квадратных метрах."
        )
    else:
        assert result["missing"] == ["услуга"] and "check_price" not in result["checks"]


async def test_symptom_cannot_authorize_mixer(session):
    await seed()
    forged = Client(dict(FACTS, service_quote=SYMPTOM, quantity=None, quantity_quote=None))
    result = await submit(FIRST, "forged", client=forged, t01_policy=True)
    assert result["status"] == "escalated" and "check_price" not in result["checks"]
    assert (await counters())["tickets"] == 0


async def test_unit_count_is_not_area(session):
    await seed()
    await session.execute(update(Price).where(Price.code == "SRV-1007").values(unit="м²"))
    await session.commit()
    result = await submit(TEXT, "unit", client=Client(FACTS), t01_policy=True)
    assert result["checks"]["check_price"]["data"]["amount"] is None
    assert result["route_reason"] == "проверка_недоступна:сумма"
    assert (await counters())["tickets"] == 0
