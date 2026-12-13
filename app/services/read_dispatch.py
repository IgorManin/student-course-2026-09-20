"""One application-owned boundary for read proposals, independent of transport."""

import asyncio
import json
from collections.abc import Awaitable, Callable
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.models import Client
from app.services import retrieval
from app.services.t01_components import PriceArgs, ZoneArgs, read_check


class ContactArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    contact: str = Field(min_length=1, max_length=100)


class SearchArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    query: str = Field(min_length=1, max_length=2000)
    k: int = Field(ge=1, le=5)


ANONYMOUS_ACCESS = retrieval.AccessContext()

SCHEMAS: dict[str, type[BaseModel]] = {
    "check_zone": ZoneArgs,
    "check_price": PriceArgs,
    "lookup_client": ContactArgs,
    "search_knowledge": SearchArgs,
}
PERMISSIONS = {
    "check_zone": "read_zone",
    "check_price": "read_price",
    "lookup_client": "lookup_client",
    "search_knowledge": "search_knowledge",
}
TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": name,
            "description": name,
            "parameters": schema.model_json_schema(),
            "strict": True,
        },
    }
    for name, schema in SCHEMAS.items()
]


class Envelope(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    status: Literal["ok", "not_found", "ambiguous", "denied", "unavailable", "invalid_args"]
    data: dict[str, Any]
    source_refs: list[dict[str, Any]]
    reason: str | None


class ZoneData(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    district: str
    active: bool
    source_version: str | None


class PriceData(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    active: bool
    service_code: str
    source_version: str | None
    price: str = Field(pattern=r"^[0-9]+(?:\.[0-9]+)?$")
    unit: str | None
    quantity: int | None = Field(gt=0)
    amount: str | None = Field(pattern=r"^[0-9]+(?:\.[0-9]+)?$")


class ClientData(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    client_ids: list[int] = Field(max_length=100)


class KnowledgeData(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    chunks: list[retrieval.Candidate] = Field(max_length=5)


def outcome(status: str, reason: str) -> dict[str, Any]:
    return {"status": status, "data": {}, "source_refs": [], "reason": reason}


def normalize_result(name: str, value: Any) -> dict[str, Any]:
    if len(json.dumps(value, ensure_ascii=False).encode("utf-8")) > 65536:
        raise ValueError("tool_result_too_large")
    result = Envelope.model_validate(value).model_dump()
    if result["status"] in ("ok", "ambiguous"):
        models: dict[str, type[BaseModel]] = {
            "check_zone": ZoneData,
            "check_price": PriceData,
            "lookup_client": ClientData,
            "search_knowledge": KnowledgeData,
        }
        models[name].model_validate(result["data"])
    return result


def validate_proposal(
    name: str, args: dict[str, Any], facts: dict[str, Any], permissions: frozenset[str]
) -> dict[str, Any]:
    if name not in SCHEMAS or PERMISSIONS[name] not in permissions:
        raise PermissionError("tool_denied")
    checked = SCHEMAS[name].model_validate(args).model_dump()
    if any(isinstance(v, str) and not v.strip() for v in checked.values()):
        raise ValueError("invalid_schema")
    expected = {
        "check_zone": {"district": facts.get("district")},
        "check_price": {
            "service_code": facts.get("service_code"),
            "quantity": facts.get("quantity"),
        },
        "lookup_client": {"contact": facts.get("contact")},
    }
    if name in expected and checked != expected[name]:
        raise ValueError("tool_arguments_mismatch")
    # Query is data; scope/kb identity can only come from the trusted AccessContext.
    return checked


async def dispatch_read(
    session: AsyncSession,
    name: str,
    args: dict[str, Any],
    *,
    facts: dict[str, Any],
    permissions: frozenset[str],
    access_context: retrieval.AccessContext = ANONYMOUS_ACCESS,
    zone_transport: Literal["direct", "mcp"] | None = None,
    reader: Callable[..., Awaitable[dict[str, Any]]] = read_check,
) -> dict[str, Any]:
    try:
        checked = validate_proposal(name, args, facts, permissions)
    except PermissionError:
        return outcome("denied", "tool_denied")
    except (ValueError, ValidationError):
        return outcome("invalid_args", "tool_arguments_invalid")
    try:
        async with asyncio.timeout(get_settings().read_tool_timeout):
            if name == "check_zone" and (zone_transport or get_settings().zone_transport) == "mcp":
                from app.services.zone_mcp_client import call_zone

                result = await call_zone(checked, permissions=permissions)
            elif name in ("check_zone", "check_price"):
                result = await reader(session, name, checked)
            elif name == "lookup_client":
                ids = list(
                    await session.scalars(
                        select(Client.client_id).where(Client.phone == checked["contact"])
                    )
                )
                result = {
                    "status": "ambiguous" if len(ids) > 1 else "ok" if ids else "not_found",
                    "data": {"client_ids": ids},
                    "source_refs": [],
                    "reason": "multiple_matches" if len(ids) > 1 else None,
                }
            else:
                chunks = await retrieval.retrieve(
                    checked["query"], checked["k"], access_context=access_context
                )
                result = {
                    "status": "ok" if chunks else "not_found",
                    "data": {"chunks": [c.model_dump(mode="json") for c in chunks]},
                    "source_refs": [],
                    "reason": None if chunks else "no_evidence",
                }
            return normalize_result(name, result)
    except (TimeoutError, SQLAlchemyError, retrieval.RetrievalError):
        return outcome("unavailable", "read_unavailable")
    except (ValueError, TypeError):
        return outcome("unavailable", "invalid_tool_result")
