"""T15 / contracts §§6–9: rule ordering, unknown causes, strict amount boundary."""

import pytest

from app.services.dialogue import insufficiency
from app.services.workflow_routing import decide_route


def checks(zone=True, price=True, amount="15000", unit="шт"):
    return {
        "check_zone": {"status": "ok", "data": {"active": zone}},
        "check_price": {"status": "ok", "data": {"active": price, "amount": amount, "unit": unit}},
    }


@pytest.mark.parametrize("priority", ["низкий", "средний", "высокий", "срочный"])
@pytest.mark.parametrize(
    "observations,missing,reasons,rounds,silence,reason,action",
    [
        (checks(), [], [], 0, False, "ок", "create_ticket"),
        (checks(amount="15001"), [], [], 0, False, "сумма_выше_порога", "escalate"),
        (checks(zone=False), ["контакт"], [], 0, False, "вне_зоны", "escalate"),
        (checks(price=False), ["контакт"], [], 0, False, "нет_в_прайсе", "escalate"),
        (checks(amount="15001"), ["адрес"], [], 0, False, "сумма_выше_порога", "escalate"),
        (
            {"check_zone": checks()["check_zone"]},
            ["услуга"],
            [],
            0,
            False,
            "нет_поля:услуга",
            "clarify",
        ),
        (checks(), ["контакт"], [], 0, False, "нет_поля:контакт", "clarify"),
        (
            {"check_price": checks()["check_price"]},
            [],
            ["район"],
            0,
            False,
            "уточнить:район",
            "clarify",
        ),
        (
            {"check_price": checks()["check_price"]},
            ["адрес"],
            [],
            0,
            False,
            "нет_поля:адрес",
            "clarify",
        ),
        (checks(amount=None), [], ["объём"], 0, False, "уточнить:объём", "clarify"),
        (checks(amount=None, unit=None), [], [], 0, False, "проверка_недоступна:сумма", "escalate"),
        (
            {"check_zone": checks()["check_zone"], "check_price": {"status": "unavailable"}},
            [],
            [],
            0,
            False,
            "проверка_недоступна:прайс",
            "escalate",
        ),
        (
            {"check_zone": checks()["check_zone"], "check_price": {"status": "not_found"}},
            [],
            [],
            0,
            False,
            "нет_в_прайсе",
            "escalate",
        ),
        (
            {"check_price": checks()["check_price"]},
            [],
            [],
            0,
            False,
            "проверка_недоступна:зона",
            "escalate",
        ),
        (checks(), ["контакт"], [], 2, False, "лимит_кругов", "escalate"),
        (checks(), [], ["район"], 2, False, "лимит_кругов", "escalate"),
        (checks(), ["контакт"], [], 1, True, "молчание", "escalate"),
        (checks(), [], [], 2, True, "ок", "create_ticket"),
    ],
)
def test_t15_matrix(priority, observations, missing, reasons, rounds, silence, reason, action):
    route = decide_route(
        {"req_type": "заявка", "priority": priority},
        observations,
        missing=missing,
        clarification_reasons=reasons,
        round_count=rounds,
        silence_expired=silence,
    )
    assert (route["route_reason"], route["required_action"]) == (reason, action)
    if reason in ("вне_зоны", "нет_в_прайсе", "сумма_выше_порога") and missing:
        assert "нет_поля:" + missing[0] in route["validation_reason"]


def test_missing_contract():
    assert insufficiency({}) == (["услуга", "адрес", "контакт"], [])
    assert insufficiency({"service": "s", "service_code": "s", "address": "a", "contact": "c"}) == (
        [],
        ["район", "объём"],
    )
