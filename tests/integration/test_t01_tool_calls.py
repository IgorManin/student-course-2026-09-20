"""Malformed model proposals must finish the event without any local effects."""

import pytest
from sqlalchemy import func, select

from app.core.llm.base import LLMResult
from app.db.session import get_sessionmaker
from app.models import Action, Event, Message, Request, Ticket
from app.run_t01 import submit
from tests.integration.test_t01 import TEXT, Model, seed


@pytest.mark.parametrize(
    "function,reason",
    [
        (None, "invalid_tool_call"),
        ("missing", "invalid_tool_call"),
        ([], "invalid_tool_call"),
        ("check_zone", "invalid_tool_call"),
        ({"arguments": "{}"}, "invalid_tool_call"),
        ({"name": [], "arguments": "{}"}, "invalid_tool_call"),
        ({"name": "check_zone"}, "invalid_tool_arguments"),
        ({"name": "check_zone", "arguments": None}, "invalid_tool_arguments"),
        ({"name": "check_zone", "arguments": {}}, "invalid_tool_arguments"),
        ({"name": "check_zone", "arguments": "{"}, "invalid_tool_arguments"),
        ({"name": "check_zone", "arguments": "[]"}, "invalid_tool_arguments"),
        ({"name": "check_zone", "arguments": '{"district": 1}'}, "invalid_schema"),
        ({"name": "unknown", "arguments": "{}"}, "tool_denied"),
    ],
)
async def test_malformed_tool_call_finishes_event(_clean_db, function, reason):
    class Broken(Model):
        async def complete(self, messages, *, schema=None, tools=None, **kwargs):
            if tools:
                self.calls.append(list(messages))
                proposal = {"id": "broken", "type": "function"}
                if function != "missing":
                    proposal["function"] = function
                return LLMResult(tool_calls=[proposal], model="test", latency_ms=0)
            return await super().complete(messages, schema=schema, tools=tools, **kwargs)

    await seed()
    model = Broken()
    result = await submit(TEXT, "broken-tool", client=model, t01_policy=True)
    async with get_sessionmaker()() as session:
        counts = {
            "tickets": await session.scalar(select(func.count()).select_from(Ticket)),
            "confirms": await session.scalar(
                select(func.count()).select_from(Message).where(Message.kind == "confirm")
            ),
            "actions": await session.scalar(select(func.count()).select_from(Action)),
        }
        event = (await session.scalars(select(Event))).one()
        request = await session.get(Request, result["request_id"])
        assert event.result == result
        assert request.status == "escalated"
    print({"proposal": function, "trace": result["trace"], "effects": counts})
    assert result["status"] == "escalated"
    assert result["route_reason"] == f"guardrail:{reason}"
    assert result["trace"] == [{"step": "checks", "error": reason}]
    assert result["checks"] == {}
    assert counts == {"tickets": 0, "confirms": 0, "actions": 0}
    assert len(model.calls) == 3
    assert await submit(TEXT, "broken-tool", client=model, t01_policy=True) == result
    assert len(model.calls) == 3
