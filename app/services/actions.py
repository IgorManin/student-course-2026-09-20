"""Local action journal. Callers own the transaction; helpers never commit."""

import hashlib
import json
from collections.abc import Awaitable, Callable
from typing import Any, Literal
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Action, Event, Message, Request

EvidenceCheck = Callable[[AsyncSession], Awaitable[None]]
FaultHook = Callable[[str], Awaitable[None]]


def fingerprint(args: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(args, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


async def reserve_action(
    session: AsyncSession,
    *,
    request_id: str,
    run_id: UUID,
    kind: str,
    intent: str,
    args: dict[str, Any],
    idem_key: str | None = None,
) -> Action:
    # Serializes standalone executor callers too, not only the graph's advisory lock.
    req = await session.get(Request, request_id, with_for_update=True)
    if req is None:
        raise ValueError("request_disappeared")
    action = await session.scalar(
        select(Action)
        .where(
            Action.request_id == request_id,
            Action.action_type == kind,
            Action.logical_intent == intent,
        )
        .with_for_update()
    )
    digest = fingerprint(args)
    if action is not None:
        if action.fingerprint != digest or action.args != args or action.run_id != run_id:
            raise ValueError("action_conflict")
        return action
    event = await session.scalar(
        select(Event).where(
            Event.request_id == request_id,
            Event.run_id == run_id,
        )
    )
    if event is None or event.result is not None or req.status != "in_progress":
        raise ValueError("action_not_allowed")
    action = Action(
        id=uuid4(),
        request_id=request_id,
        run_id=run_id,
        action_type=kind,
        logical_intent=intent,
        idem_key=idem_key or f"{request_id}:{kind}:{intent}",
        args=args,
        fingerprint=digest,
        status="pending",
    )
    session.add(action)
    await session.flush()
    return action


async def execute_outbound(
    session: AsyncSession,
    *,
    request_id: str,
    run_id: UUID,
    kind: Literal["confirm", "reply"],
    intent: str,
    args: dict[str, Any],
    permissions: frozenset[str],
    verify: EvidenceCheck,
) -> Action:
    """Execute a code-authorized message; model input must not call this API.

    The caller supplies its current evidence verifier. A completed journal record
    returns before new authorization, because replay does not send anything.
    """
    action = await reserve_action(
        session,
        request_id=request_id,
        run_id=run_id,
        kind=kind,
        intent=intent,
        args=args,
    )
    if action.status == "done":
        if action.result is None:
            raise ValueError("missing_action_result")
        return action
    req = await session.get(Request, request_id)
    event = await session.scalar(
        select(Event).where(Event.request_id == request_id, Event.run_id == run_id)
    )
    if req is None or req.status != "in_progress" or event is None or event.result is not None:
        raise ValueError("action_not_allowed")
    if "send_outbound" not in permissions:
        raise ValueError("action_denied")
    if action.status != "pending":
        raise ValueError("action_not_pending")
    if not isinstance(args.get("text"), str) or not args["text"].strip():
        raise ValueError("invalid_message")
    await verify(session)
    message = Message(
        request_id=request_id,
        direction="out",
        kind=kind,
        idem_key=f"{request_id}:{kind}:{action.id}",
        text=args["text"],
    )
    session.add(message)
    await session.flush()
    action.result = {"message_id": str(message.id), "text": message.text}
    action.status = "done"
    action.error = None
    await session.flush()
    await verify(session)
    return action
