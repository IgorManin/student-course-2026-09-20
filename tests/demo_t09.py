"""Two-process T09 demonstration on a disposable intake_test database only."""

import argparse
import asyncio
import json
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.engine import make_url

from app.core.config import get_settings
from app.db.session import dispose_engine, get_sessionmaker
from app.models import Action, Event, LLMCall, Message, Request, Ticket
from app.redis_client import close_redis
from app.run_t01 import submit
from tests.integration.test_t01 import TEXT, Model, seed


class DemoCrash(RuntimeError):
    pass


class ResumeModel(Model):
    async def complete(self, *args, **kwargs):
        raise AssertionError("Recovery must not invoke the LLM")


async def inspect(message_id: str) -> dict[str, Any]:
    async with get_sessionmaker()() as session:
        event = await session.scalar(select(Event).where(Event.idem_key == f"form:{message_id}"))
        if event is None:
            raise ValueError("demo_event_missing")
        request = await session.get(Request, event.request_id)
        assert request is not None
        actions = list(
            await session.scalars(
                select(Action).where(Action.request_id == request.id).order_by(Action.action_type)
            )
        )
        return {
            "request_id": request.id,
            "event_id": str(event.id),
            "run_id": str(event.run_id),
            "status": request.status,
            "event_completed": event.result is not None,
            "actions": [
                {
                    "action_id": str(a.id),
                    "kind": a.action_type,
                    "status": a.status,
                    "intent": a.logical_intent,
                    "result": {k: v for k, v in (a.result or {}).items() if k.endswith("_id")},
                }
                for a in actions
            ],
            "tickets": await session.scalar(
                select(func.count()).select_from(Ticket).where(Ticket.request_id == request.id)
            ),
            "confirms": await session.scalar(
                select(func.count())
                .select_from(Message)
                .where(
                    Message.request_id == request.id,
                    Message.direction == "out",
                    Message.kind == "confirm",
                )
            ),
            "llm_calls": await session.scalar(
                select(func.count()).select_from(LLMCall).where(LLMCall.run_id == event.run_id)
            ),
        }


async def run(args):
    if make_url(get_settings().database_url).database != "intake_test":
        raise RuntimeError("Demo requires disposable intake_test")
    try:
        if not args.resume:
            await seed()

        async def hook(point):
            print(
                json.dumps({"phase": point, **await inspect(args.message_id)}, ensure_ascii=False),
                flush=True,
            )
            if point == args.fail_after:
                raise DemoCrash(point)

        if args.resume:
            print(
                json.dumps(
                    {"phase": "before_recovery", **await inspect(args.message_id)},
                    ensure_ascii=False,
                ),
                flush=True,
            )
        try:
            await submit(
                TEXT,
                args.message_id,
                client=ResumeModel() if args.resume else Model(),
                t01_policy=True,
                fault_hook=None if args.resume else hook,
            )
        except DemoCrash:
            print(
                json.dumps(
                    {"phase": "crashed", **await inspect(args.message_id)}, ensure_ascii=False
                ),
                flush=True,
            )
            return 75  # Intentional process termination, not a business escalation.
        print(
            json.dumps(
                {"phase": "recovered", **await inspect(args.message_id)}, ensure_ascii=False
            ),
            flush=True,
        )
        return 0
    finally:
        await dispose_engine()
        await close_redis()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--message-id", default="mentor-t09")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--fail-after", choices=["after_ticket_commit", "after_confirm_commit"])
    mode.add_argument("--resume", action="store_true")
    return asyncio.run(run(parser.parse_args()))


if __name__ == "__main__":
    raise SystemExit(main())
