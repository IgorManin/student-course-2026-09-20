"""Small M3/M4/M5 adapters for the first full-request path; no precomputed state."""

import re
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Price, ServiceZone
from app.services.reference_import import normalize_district
from app.services.scheduling import ground_time


class Classification(BaseModel):
    model_config = ConfigDict(extra="forbid")
    req_type: Literal["заявка", "вопрос", "жалоба", "спам"] | None
    priority: Literal["низкий", "средний", "высокий", "срочный"] | None


class Facts(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    service: str | None
    service_quote: str | None
    address: str | None
    contact: str | None
    district: str | None
    quantity: int | None
    quantity_quote: str | None
    preferred_time: str | None


class ZoneArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    district: str = Field(min_length=1, max_length=100)


class PriceArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    service_code: str = Field(min_length=1, max_length=100)
    quantity: int | None = Field(gt=0, le=10000)


# Deliberately bounded T01 grammar, not a general Russian quantity parser.
_COUNT_WORDS = {
    "один": 1,
    "два": 2,
    "три": 3,
    "четыре": 4,
    "пять": 5,
    "шесть": 6,
    "семь": 7,
    "восемь": 8,
    "девять": 9,
    "десять": 10,
}
_COUNT_CLAUSE = re.compile(
    r"\s*(?:(?:замените|заменить)\s+)?"
    r"(?P<count>[1-9][0-9]{0,3}|" + "|".join(_COUNT_WORDS) + r")"
    r"\s+(?P<item>смеситель|смесителя|смесителей)\s*",
    re.IGNORECASE,
)


def confirm_quantity(facts: Facts, text: str) -> dict[str, Any]:
    """Require one complete affirmative quantity clause tied to the selected service.

    Support 1..9999 and words one..ten. A quote must cover the whole count token
    and occur only once, inside the affirmative clause. Negation,
    ranges, alternatives and unsupported surrounding text are not interpreted.
    """
    if facts.service != "Замена смесителя" or not facts.quantity_quote:
        raise ValueError("quantity_unconfirmed")
    evidence = []
    for clause in re.finditer(r"(?:[^.!?;\n]|\.(?=[0-9]))+(?P<terminator>[.!?;\n]|$)", text):
        match = _COUNT_CLAUSE.fullmatch(clause.group().removesuffix(clause["terminator"]))
        if match is None:
            continue
        if clause["terminator"] == "?":
            raise ValueError("quantity_question")
        token = match["count"].casefold()
        count = int(token) if token.isascii() and token.isdigit() else _COUNT_WORDS[token]
        # Enforce the noun form, too: an isolated digit in an address is not a unit count.
        ending = (
            "смеситель"
            if count % 10 == 1 and count % 100 != 11
            else "смесителя"
            if count % 10 in (2, 3, 4) and count % 100 not in (12, 13, 14)
            else "смесителей"
        )
        if match["item"].casefold() != ending:
            continue
        evidence.append(
            (
                count,
                clause.start() + match.start("count"),
                clause.start() + match.end("count"),
                clause.start() + match.end("item"),
            )
        )
    if len(evidence) != 1:
        raise ValueError("quantity_unconfirmed")
    count, start, count_end, end = evidence[0]
    # Reject another count-bearing mention, including negation or unsupported context.
    mentions = list(
        re.finditer(
            r"(?<![\w.,+-])(?:[0-9]+|" + "|".join(_COUNT_WORDS) + r")"
            r"\s+смесител(?:ь|я|ей)\b",
            text,
            re.IGNORECASE,
        )
    )
    if len(mentions) != 1 or mentions[0].span() != (start, end):
        raise ValueError("quantity_unconfirmed")
    occurrences = list(re.finditer(re.escape(facts.quantity_quote), text))
    if len(occurrences) != 1 or not (
        occurrences[0].start() == start and count_end <= occurrences[0].end() <= end
    ):
        raise ValueError("quantity_quote_ambiguous")
    if facts.quantity != count:
        raise ValueError("quantity_mismatch")
    return {
        "value": count,
        "text": text[start:end],
        "start_char": start,
        "end_char": end,
        "method": "t01_quantity_clause_v1",
    }


# These are supported field grammars, not a reconstruction of arbitrary prose.
# Full clause boundaries exclude negated, quoted, conditional and corrected fields.
_REQUEST_CLAUSE = re.compile(
    r"(?:^|(?<=[.!?;\n]))\s*"
    r"(?:(?P<service_quote>(?:замените|заменить)\s+смеситель|замена смесителя|"
    r"устранение течи|генеральная уборка)|(?P<symptom>капает под раковиной)|нужна\s+помощь)"
    r"\s+по\s+адресу\s+"
    r"(?P<address>(?:ул\.|улица)\s+(?P<street>[а-яёa-z]+(?:-[а-яёa-z]+)*),\s*"
    r"(?:д\.|дом)\s*[1-9][0-9]*(?:[а-яёa-z]|/[1-9][0-9]*)?,\s*"
    r"(?:кв\.|квартира)\s*[1-9][0-9]*)(?:\s*,\s*"
    r"(?P<district>[а-яёa-z][а-яёa-z -]*?\s+район))?\s*(?=[.!;\n]|$)",
    re.IGNORECASE,
)
# Reserved discourse words cannot be accepted as part of a street/district name.
# This is syntax validation, not an assertion that the address exists in a registry.
_AMBIGUOUS_NAME = re.compile(
    r"\b(?:не|нет|или|либо|и|а|но|вместо|наверное|кажется|возможно|примерно)\b",
    re.IGNORECASE,
)
_CONTACT_CLAUSE = re.compile(
    r"(?:^|(?<=[.!?;\n]))\s*(?:телефон|контактный телефон)\s*:?\s*"
    r"(?P<contact>\+?[0-9][0-9 ()-]{5,23}[0-9])\s*(?=[.!;\n]|$)",
    re.IGNORECASE,
)
# Only independently understood administrative questions are harmless context.
# Do not classify arbitrary questions as irrelevant with a blacklist: a question
# can retract an order, change its quantity, or refer back to an earlier fact.
_INDEPENDENT_QUESTION = re.compile(
    r"\s*(?:"
    r"(?:можно|как)\s+(?:оплатить|платить)(?:\s+(?:картой|наличными))?"
    r"|вы\s+принимаете\s+(?:карты|наличные)"
    r"|как\s+(?:вас\s+зовут|с\s+вами\s+связаться|называется\s+ваша\s+компания)"
    r"|вы\s+работаете(?:\s+(?:по\s+(?:выходным|будням)|"
    r"в\s+(?:понедельник|вторник|среду|четверг|пятницу|субботу|воскресенье)))?"
    r")\s*\?",
    re.IGNORECASE,
)


def grounded(facts: Facts, text: str, catalog: list[dict[str, Any]]) -> dict[str, Any]:
    """Confirm supported field semantics from source spans, independently of LLM labels."""
    text, slot = ground_time(facts.preferred_time, text)
    requests = list(_REQUEST_CLAUSE.finditer(text))
    contacts = list(_CONTACT_CLAUSE.finditer(text))
    if len(requests) != 1 or len(contacts) > 1:
        raise ValueError("facts_not_grounded")
    request = requests[0]
    contact = contacts[0] if contacts else None
    district = request["district"]
    quote = request["service_quote"]
    canonical = None
    if quote:
        phrase = " ".join(quote.casefold().split())
        catalog_name = (
            "замена смесителя" if phrase in {"замените смеситель", "заменить смеситель"} else phrase
        )
        names = [row["name"] for row in catalog if (row["name"] or "").casefold() == catalog_name]
        if len(names) != 1:
            raise ValueError("service_or_quantity_unconfirmed")
        canonical = names[0]
    if (
        _AMBIGUOUS_NAME.search(request["street"])
        or (district and _AMBIGUOUS_NAME.search(district))
        or facts.address != request["address"]
        or facts.contact != (contact["contact"] if contact else None)
        or (contact and not 7 <= len(re.sub(r"\D", "", contact["contact"])) <= 15)
        or facts.district
        not in (
            district,
            re.sub(r"\s+район$", "", district, flags=re.IGNORECASE) if district else None,
        )
        or facts.service_quote != (quote or request["symptom"])
        or facts.service != canonical
    ):
        raise ValueError("facts_not_grounded")
    matches = [r for r in catalog if facts.service is not None and r["name"] == facts.service]
    if facts.service is not None and len(matches) != 1:
        raise ValueError("service_or_quantity_unconfirmed")
    evidence = confirm_quantity(facts, text) if facts.quantity is not None else None
    if facts.quantity is None and facts.quantity_quote is not None:
        raise ValueError("quantity_unconfirmed")
    # Account for the entire source. Ignoring unmatched sentences would silently
    # discard corrections such as "Или два" or "Нет, количество пока не знаю".
    remaining = list(text)
    spans = [request.span()] + ([contact.span()] if contact else [])
    for clause in re.finditer(r"[^.!?;\n]+", text):
        if facts.quantity is not None and _COUNT_CLAUSE.fullmatch(clause.group()):
            spans.append(clause.span())
    for start, end in spans:
        remaining[start:end] = " " * (end - start)
    rest = "".join(remaining)
    for clause in re.finditer(r"[^.!;\n]+", rest):
        value = clause.group().strip()
        if value and not _INDEPENDENT_QUESTION.fullmatch(value):
            raise ValueError("quantity_context_unconfirmed")
    return {
        **facts.model_dump(),
        "service_ambiguous": bool(request["symptom"]),
        "service_code": matches[0]["code"] if matches else None,
        "facts_version": 1,
        "quantity_evidence": evidence,
        "selected_slot": slot,
    }


# Quantity grounding supports a count of individual service units only.
CALCULABLE_UNITS = frozenset({"услуга", "шт", "шт."})
CLARIFIABLE_UNITS = CALCULABLE_UNITS | {"м²"}


async def read_check(
    session: AsyncSession, name: str, args: dict[str, Any], *, lock: bool = False
) -> dict[str, Any]:
    if name == "check_zone":
        stmt = select(ServiceZone).where(
            ServiceZone.district == normalize_district(args["district"]).removesuffix(" район")
        )
        zone = await session.scalar(stmt.with_for_update() if lock else stmt)
        if zone is None:
            return {"status": "not_found", "data": {}, "source_refs": [], "reason": "unknown_key"}
        return {
            "status": "ok",
            "reason": None,
            "data": {
                "district": zone.district,
                "active": zone.active,
                "source_version": zone.version,
            },
            "source_refs": [
                {
                    "table": "service_zones",
                    "key": zone.district,
                    "version": zone.version,
                    "hash": zone.source_hash,
                    "row": zone.source_row,
                }
            ],
        }
    if name != "check_price":
        raise ValueError("tool_denied")
    stmt_price = select(Price).where(Price.code == args["service_code"])
    price = await session.scalar(stmt_price.with_for_update() if lock else stmt_price)
    if price is None:
        return {"status": "not_found", "data": {}, "source_refs": [], "reason": "unknown_key"}
    return {
        "status": "ok",
        "reason": None,
        "data": {
            "active": price.active,
            "service_code": price.code,
            "source_version": price.version,
            "price": str(price.price),
            "unit": price.unit,
            "quantity": args["quantity"],
            "amount": str(price.price * args["quantity"])
            if price.active and args["quantity"] is not None and price.unit in CALCULABLE_UNITS
            else None,
        },
        "source_refs": [
            {
                "table": "price",
                "key": price.code,
                "version": price.version,
                "hash": price.source_hash,
                "row": price.source_row,
            }
        ],
    }


def decide(checks: dict[str, Any]) -> str:
    zone, price = checks.get("check_zone"), checks.get("check_price")
    if zone and zone["status"] == "ok" and not zone["data"]["active"]:
        return "вне_зоны"
    if price and (
        price["status"] == "not_found"
        or (price["status"] == "ok" and not price["data"].get("active"))
    ):
        return "нет_в_прайсе"
    if (
        price
        and price["status"] == "ok"
        and price["data"].get("amount") is not None
        and Decimal(price["data"]["amount"]) > Decimal(15000)
    ):
        return "сумма_выше_порога"
    if not zone or not price or zone["status"] != "ok" or price["status"] != "ok":
        return "проверка_недоступна"
    if price["data"].get("amount") is None:
        return "проверка_недоступна:сумма"
    return "ок"
