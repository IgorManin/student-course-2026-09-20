"""M5.9. Only application-verified facts and observations may authorize a request."""

from collections.abc import Mapping
from decimal import Decimal
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import KBDocument
from app.services.t01_components import CLARIFIABLE_UNITS
from app.services.workflow_routing import decide_route

# Reviewed public rule. A different edition requires reviewing its meaning again.
ROUTING_HASH = "8cca96720b370f6834ca0d2000b4f0fcddb2abfcfba2fbd68536ee5d21451040"
LIMIT = (
    "Автоматическое действие допустимо при подтверждённой сумме не выше 15000 рублей "
    "и остальных успешных проверках. Сумма 15001 рублей передаётся оператору."
)


async def regulation(
    session: AsyncSession, permissions: frozenset[str], *, lock: bool = False
) -> dict[str, Any]:
    if "search_knowledge" not in permissions:
        return {}
    # Exact lookup of the applicable public rule, never a private contract or free-form instruction.
    now = func.clock_timestamp()
    stmt = select(KBDocument).where(
        KBDocument.source_id == "routing",
        KBDocument.status == "published",
        KBDocument.access_scope == "all",
        KBDocument.valid_from <= now,
        or_(KBDocument.valid_to.is_(None), KBDocument.valid_to > now),
    )
    docs = list(await session.scalars(stmt.with_for_update() if lock else stmt))
    if len(docs) != 1:
        return {}
    doc = docs[0]
    if doc.version != "1" or doc.content_hash != ROUTING_HASH or LIMIT not in (doc.text or ""):
        return {}
    return {
        "source": "routing",
        "version": doc.version,
        "section": "limit",
        "hash": doc.content_hash,
        "reviewed": True,
    }


def validate(request: Mapping[str, Any]) -> dict[str, Any]:
    facts = request["facts"]
    raw = request["checks"]
    policy = request["policy"]
    checks = {}

    def add(name: str, value: str, reason: str, refs: list[dict[str, Any]]) -> None:
        checks[name] = {"value": value, "reason": reason, "sources": refs}

    service = facts.get("service_code")
    ambiguous = facts.get("service_ambiguous")
    provenance = facts.get("operator_provenance", {}).get("service_code")
    origin = provenance or {
        "message_id": facts.get("field_message_ids", {}).get(
            "service", facts.get("origin_message_id")
        ),
        "quote": facts.get("service_quote"),
    }
    if service:
        origin = {**origin, "service_code": service, "canonical": facts.get("service")}
    add(
        "service",
        "yes" if service else "unknown",
        "catalog_match" if service else "service_ambiguous" if ambiguous else "missing_service",
        [origin] if service or ambiguous else [],
    )
    for name, key in (("zone", "check_zone"), ("price", "check_price")):
        check = raw.get(key, {})
        status = check.get("status")
        if status == "ok":
            active = check["data"]["active"]
            value, reason = ("yes", "active") if active else ("no", "inactive")
        elif status == "not_found" and name == "price" and service:
            value, reason = "no", "not_in_price"
        else:
            value, reason = "unknown", check.get("reason") or status or "not_checked"
        add(name, value, reason, check.get("source_refs", []))
    price = raw.get("check_price", {})
    data = price.get("data", {})
    amount = data.get("amount") if checks["price"]["value"] == "yes" else None
    if amount is None:
        value, reason = (
            "unknown",
            "quantity_unknown"
            if "объём" in request["clarification_reasons"]
            and data.get("active")
            and data.get("unit") in CLARIFIABLE_UNITS
            else "amount_unconfirmed",
        )
    elif Decimal(amount) > 15000:
        value, reason = "no", "above_limit"
    else:
        value, reason = "yes", "within_limit"
    add(
        "amount",
        value,
        reason,
        price.get("source_refs", [])
        + ([facts["quantity_evidence"]] if facts.get("quantity_evidence") else []),
    )
    client = request.get("client_lookup") or raw.get("lookup_client", {})
    status = client.get("status", "not_checked")
    add(
        "client",
        {"ok": "yes", "not_found": "no"}.get(status, "unknown"),
        status,
        [{"table": "clients", "candidate_ids": client.get("data", {}).get("client_ids", [])}]
        if status in ("ok", "not_found", "ambiguous")
        else [],
    )
    add(
        "regulation",
        "yes" if policy.get("reviewed") else "unknown",
        "reviewed" if policy else "unverified",
        [policy] if policy else [],
    )
    reasons = list(request["clarification_reasons"])
    if "объём" in reasons and (data.get("unit") not in CLARIFIABLE_UNITS or not data.get("active")):
        reasons.remove("объём")
    route = decide_route(
        request["classification"],
        raw,
        missing=request["missing"],
        clarification_reasons=reasons,
        round_count=request["round_count"],
        guardrail_reason=request.get("guardrail_reason"),
        regulation_confirmed=checks["regulation"]["value"] == "yes",
    )
    return {
        "route": route,
        "outcome": route["validation_outcome"],
        "reason": route["validation_reason"],
        "checks": checks,
        "sources": [ref for c in checks.values() for ref in c["sources"]],
        "clarification_reasons": [
            {"район": "district_unknown", "объём": "quantity_unknown"}.get(x, x) for x in reasons
        ],
    }
