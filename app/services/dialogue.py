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


def ground_dialogue(
    facts: Facts, inputs: list[dict[str, str]], catalog: list[dict[str, Any]]
) -> dict[str, Any]:
    first = inputs[0]["text"]
    if len(inputs) == 1 and _REQUEST_CLAUSE.search(first):
        return grounded(facts, first, catalog)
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
