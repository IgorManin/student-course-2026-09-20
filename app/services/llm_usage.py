"""Persist only accounting metadata, never prompts, source text or raw provider output."""

from __future__ import annotations

from decimal import Decimal
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import get_settings
from app.core.llm.base import LLMResult
from app.db.session import get_sessionmaker
from app.models import LLMCall, Request


def price(result: LLMResult | None) -> Decimal | None:
    if result is None or result.tokens_in is None or result.tokens_out is None:
        return None
    tariff = get_settings().llm_prices.get(result.model, {})
    if not {"input", "output"} <= tariff.keys() or any(v < 0 for v in tariff.values()):
        return None
    usage = result.raw.get("usage") or {}
    cached = (usage.get("prompt_tokens_details") or {}).get("cached_tokens", 0)
    if type(cached) is not int or not 0 <= cached <= result.tokens_in:
        return None
    if cached and "cached_input" not in tariff:
        return None
    return (
        (result.tokens_in - cached) * tariff["input"]
        + result.tokens_out * tariff["output"]
        + cached * tariff.get("cached_input", Decimal(0))
    ) / Decimal(1_000_000)


async def record_llm_call(
    request_id: str | None,
    step: str,
    attempt: int,
    call_id: UUID,
    prompt_version: str,
    result: LLMResult | None,
    error: str | None = None,
    *,
    model: str,
    run_id: UUID | None = None,
    latency_ms: int,
    sessions: async_sessionmaker[AsyncSession] | None = None,
) -> None:
    cost = price(result)
    async with (sessions or get_sessionmaker())() as session, session.begin():
        request = None
        if request_id is not None:
            request = await session.get(Request, request_id, with_for_update=True)
            if request is None:
                raise ValueError("unknown_request_for_accounting")
        await session.execute(
            insert(LLMCall)
            .values(
                id=call_id,
                request_id=request_id,
                step=step,
                run_id=run_id,
                attempt=attempt,
                model=result.model if result else model,
                prompt_version=prompt_version,
                tokens_in=result.tokens_in if result else None,
                tokens_out=result.tokens_out if result else None,
                cost=cost,
                estimated=cost is None,
                latency_ms=result.latency_ms if result else latency_ms,
                error=error
                or (
                    "usage_unavailable"
                    if result and (result.tokens_in is None or result.tokens_out is None)
                    else None
                ),
            )
            .on_conflict_do_nothing(index_elements=["id"])
        )
        if request is not None:
            total = await session.scalar(
                select(func.coalesce(func.sum(LLMCall.cost), 0)).where(
                    LLMCall.request_id == request_id
                )
            )
            request.cost_total = total if total is not None else Decimal(0)
