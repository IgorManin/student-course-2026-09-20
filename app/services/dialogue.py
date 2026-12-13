"""Bounded T05 context and grounding; history remains data, never instructions."""

import json
import re
from typing import Any, TypedDict

from app.models import Message
from app.services.t01_components import (
    _AMBIGUOUS_NAME,
    _CONTACT_CLAUSE,
    _COUNT_CLAUSE,
    _REQUEST_CLAUSE,
    Facts,
    confirm_quantity,
    grounded,
)

QUESTION = "Укажите адрес и район, где нужно заменить смеситель."
MAX_CLARIFY_ROUNDS = 2
MAX_CONTEXT_CHARS = 20000
_SERVICE_ONLY = re.compile(r"\s*(?P<service>Замените смеситель)\s*[.!]\s*", re.IGNORECASE)
_ADDRESS_REPLY = re.compile(
    r"\s*Адрес:\s*(?P<address>ул\.\s*(?P<street>[а-яёa-z-]+)\s+[1-9][0-9]*)"
    r",\s*(?P<district>[а-яёa-z -]+?)\s+район[.!]?\s*",
    re.IGNORECASE,
)


class DialogueContext(TypedDict):
    classification_text: str
    context: str
    client_messages: list[dict[str, str]]


def assemble(messages: list[Message]) -> DialogueContext:
    inputs = [m for m in messages if m.direction == "in"]
    questions = [m for m in messages if m.kind == "clarify"]
    # All client corrections are mandatory; only the latest agent question is
    # needed. Fail closed if these cannot fit, rather than truncate a correction.
    selected = [
        m for m in messages if m.direction == "in" or (questions and m.id == questions[-1].id)
    ]
    classification_text = (
        inputs[0].text
        if len(inputs) == 1
        else json.dumps(
            {
                "history": [
                    {"role": "client" if m.direction == "in" else "agent", "text": m.text}
                    for m in selected
                ]
            },
            ensure_ascii=False,
        )
    )
    if len(classification_text) > MAX_CONTEXT_CHARS:
        raise ValueError("context_limit")
    return {
        "classification_text": classification_text,
        "context": "\n".join(m.text for m in inputs),
        "client_messages": [{"id": str(m.id), "text": m.text} for m in inputs],
    }


_DISTRICT_REPLY = re.compile(r"(?P<district>[а-яёa-z][а-яёa-z -]*?)\s+район", re.IGNORECASE)


def _ground_request_replies(
    facts: Facts, inputs: list[dict[str, str]], catalog: list[dict[str, Any]]
) -> dict[str, Any]:
    """Validate additive replies against their own source, then revalidate the first input.

    Removing reply-supplied fields from the candidate lets the original grounder
    prove they really were absent. Corrections, duplicate fields and unconsumed
    prose fail closed; an LLM cannot replace any fact from the original message.
    """
    original = facts.model_dump()
    supplied: dict[str, str] = {}
    quantity_evidence = None
    for message in inputs[1:]:
        reply = message["text"].strip()
        clause = reply.removesuffix(".").strip()
        contact = _CONTACT_CLAUSE.fullmatch(clause)
        district = _DISTRICT_REPLY.fullmatch(clause)
        service = _SERVICE_ONLY.match(reply)
        fields: list[str]
        if clause.casefold() == "устранение течи":
            if facts.service != "Устранение течи" or facts.service_quote != clause:
                raise ValueError("facts_not_grounded")
            fields = ["service", "service_quote"]
        elif contact:
            if (
                facts.contact != contact["contact"]
                or not 7 <= len(re.sub(r"\D", "", contact["contact"])) <= 15
            ):
                raise ValueError("facts_not_grounded")
            fields = ["contact"]
        elif district:
            if _AMBIGUOUS_NAME.search(district["district"]) or facts.district not in (
                district["district"],
                district["district"] + " район",
            ):
                raise ValueError("facts_not_grounded")
            fields = ["district"]
        elif service or _COUNT_CLAUSE.fullmatch(clause):
            fields = []
            remainder = reply
            if service:
                if facts.service != "Замена смесителя" or facts.service_quote != service["service"]:
                    raise ValueError("facts_not_grounded")
                fields.extend(["service", "service_quote"])
                remainder = reply[service.end() :].strip()
            if remainder:
                if not _COUNT_CLAUSE.fullmatch(remainder.removesuffix(".").strip()):
                    raise ValueError("scope_change")
                quantity_evidence = {**confirm_quantity(facts, reply), "message_id": message["id"]}
                fields.extend(["quantity", "quantity_quote"])
        else:
            raise ValueError("scope_change")
        for field in fields:
            if field in supplied:
                raise ValueError("scope_change")
            supplied[field] = message["id"]
            original[field] = None
    first_request = _REQUEST_CLAUSE.search(inputs[0]["text"])
    if first_request and first_request["symptom"] and "service" in supplied:
        original["service_quote"] = first_request["symptom"]
    base = grounded(Facts.model_validate(original), inputs[0]["text"], catalog)
    matches = [row for row in catalog if facts.service is not None and row["name"] == facts.service]
    if facts.service is not None and len(matches) != 1:
        raise ValueError("service_or_quantity_unconfirmed")
    if quantity_evidence is None and base["quantity_evidence"]:
        quantity_evidence = {**base["quantity_evidence"], "message_id": inputs[0]["id"]}
    return {
        **facts.model_dump(),
        "service_code": matches[0]["code"] if matches else None,
        "facts_version": len(inputs),
        "quantity_evidence": quantity_evidence,
        "selected_slot": base.get("selected_slot"),
        "service_ambiguous": base.get("service_ambiguous", False) and not facts.service,
        "initial_service_quote": base.get("service_quote"),
        "field_message_ids": {
            name: supplied.get(name, inputs[0]["id"])
            for name in ("service", "address", "district", "contact", "quantity")
            if getattr(facts, name) is not None
        },
    }


def ground_dialogue(
    facts: Facts, inputs: list[dict[str, str]], catalog: list[dict[str, Any]]
) -> dict[str, Any]:
    first = inputs[0]["text"]
    if _REQUEST_CLAUSE.search(first):
        return (
            grounded(facts, first, catalog)
            if len(inputs) == 1
            else _ground_request_replies(facts, inputs, catalog)
        )
    service = _SERVICE_ONLY.match(first)
    contacts = list(_CONTACT_CLAUSE.finditer(first))
    if service is None or len(contacts) != 1 or len(inputs) > 2:
        raise ValueError("facts_not_grounded")
    contact = contacts[0]
    if (
        facts.service != "Замена смесителя"
        or facts.service_quote != service["service"]
        or facts.contact != contact["contact"]
        or not 7 <= len(re.sub(r"\D", "", contact["contact"])) <= 15
        or facts.preferred_time is not None
    ):
        raise ValueError("facts_not_grounded")
    evidence = confirm_quantity(facts, first)
    rest = list(first)
    spans = [service.span(), contact.span()]
    spans.extend(
        m.span() for m in re.finditer(r"[^.!?;\n]+", first) if _COUNT_CLAUSE.fullmatch(m.group())
    )
    for start, end in spans:
        rest[start:end] = " " * (end - start)
    if "".join(rest).strip(" .!;\n"):
        raise ValueError("facts_not_grounded")
    address = _ADDRESS_REPLY.fullmatch(inputs[-1]["text"]) if len(inputs) == 2 else None
    if len(inputs) == 2 and address is None:
        raise ValueError("scope_change")
    if address:
        if (
            _AMBIGUOUS_NAME.search(address["street"])
            or _AMBIGUOUS_NAME.search(address["district"])
            or facts.address != address["address"]
            or facts.district not in (address["district"], address["district"] + " район")
        ):
            raise ValueError("facts_not_grounded")
    elif facts.address is not None or facts.district is not None:
        raise ValueError("facts_not_grounded")
    matches = [r for r in catalog if r["name"] == facts.service]
    if len(matches) != 1:
        raise ValueError("service_or_quantity_unconfirmed")
    return {
        **facts.model_dump(),
        "service_code": matches[0]["code"],
        "facts_version": len(inputs),
        "quantity_evidence": evidence,
        "field_message_ids": {
            name: inputs[-1 if name in ("address", "district") and address else 0]["id"]
            for name in ("service", "quantity", "contact", "address", "district")
        },
    }


def insufficiency(facts: dict[str, Any]) -> tuple[list[str], list[str]]:
    missing = [
        label
        for field, label in (("service", "услуга"), ("address", "адрес"), ("contact", "контакт"))
        if not facts.get(field) and not (field == "service" and facts.get("service_ambiguous"))
    ]
    reasons = ["service_ambiguous"] if facts.get("service_ambiguous") else []
    if facts.get("address") and not facts.get("district"):
        reasons.append("район")
    if facts.get("service_code") and facts.get("quantity") is None:
        reasons.append("объём")
    return missing, reasons


def clarification_question(reason: str) -> str:
    return {
        "уточнить:service_ambiguous": (
            "Уточните, какая услуга нужна в связи с протечкой под раковиной."
        ),
        "нет_поля:услуга": "Уточните, какая услуга вам нужна.",
        "нет_поля:адрес": QUESTION,
        "нет_поля:контакт": "Укажите контактный телефон для связи.",
        "уточнить:район": "Уточните район указанного адреса.",
        "уточнить:объём": "Укажите количество смесителей, которые нужно заменить.",
    }[reason]
