"""Saved event → shared graph. Only the T01 branch requires its explicit policy."""

from __future__ import annotations

import argparse
import asyncio
import json
from typing import Any
from uuid import UUID

from httpx import ASGITransport, AsyncClient
from psycopg import Error as CheckpointStorageError
from sqlalchemy.exc import SQLAlchemyError

from app.core.config import get_settings
from app.core.llm.base import LLMClient
from app.core.llm.factory import close_llm_client, get_llm_client
from app.db.session import dispose_engine
from app.main import create_app
from app.services.actions import FaultHook
from app.services.t01_workflow import CheckpointError, run_event


async def submit(
    text: str,
    message_id: str,
    *,
    client: LLMClient,
    t01_policy: bool = False,
    conversation_id: str | None = None,
    fault_hook: FaultHook | None = None,
) -> dict[str, Any]:
    async with AsyncClient(
        transport=ASGITransport(app=create_app()), base_url="http://local"
    ) as http:
        response = await http.post(
            "/requests",
            headers={
                "X-API-Key": get_settings().api_keys[0],
                **({"X-Conversation-ID": conversation_id} if conversation_id else {}),
            },
            json={"channel": "form", "raw_text": text, "message_id": message_id},
        )
        response.raise_for_status()
    return await run_event(
        response.json()["id"],
        client=client,
        event_id=UUID(response.json()["event_id"]),
        t01_policy=t01_policy,
        fault_hook=fault_hook,
        permissions=frozenset(
            {
                "read_zone",
                "read_price",
                "lookup_client",
                "search_knowledge",
                "create_ticket",
                "schedule_slot",
                "send_outbound",
            }
        ),
    )


def public_result(result: dict[str, Any]) -> dict[str, Any]:
    """CLI diagnostics exclude input text, facts, tool arguments and outgoing content."""
    return {
        key: result[key]
        for key in (
            "request_id",
            "event_id",
            "run_id",
            "status",
            "route_decision",
            "route_reason",
            "validation_outcome",
            "validation_reason",
            "required_action",
            "steps",
            "call_ids",
            "action_ids",
            "escalation_id",
        )
        if key in result
    }


async def run(args: argparse.Namespace) -> int:
    try:
        result = await submit(
            args.text,
            args.message_id,
            client=get_llm_client(),
            t01_policy=args.t01_policy,
            conversation_id=getattr(args, "conversation_id", None),
        )
        print(json.dumps(public_result(result), ensure_ascii=False, indent=2))
        return 0 if result["status"] in ("done", "rejected") else 2
    except CheckpointError as exc:
        print(json.dumps({"error": str(exc), "status": "not_executed"}))
        return 1
    except (SQLAlchemyError, CheckpointStorageError):
        print(json.dumps({"error": "workflow_storage_error", "status": "not_completed"}))
        return 1
    finally:
        await close_llm_client()
        await dispose_engine()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--text", required=True)
    parser.add_argument("--message-id", required=True)
    parser.add_argument("--conversation-id", help="Stable dialogue ID from trusted channel adapter")
    parser.add_argument(
        "--t01-policy",
        action="store_true",
        help="Reviewed no-extra-restrictions fixture from M6/scenarios, not production",
    )
    return asyncio.run(run(parser.parse_args()))


if __name__ == "__main__":
    raise SystemExit(main())
