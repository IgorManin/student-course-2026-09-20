"""T17: actual graph/SQL effects, independent transactions and process recovery."""

import asyncio
import json
import os
import sys
from uuid import UUID

import pytest
from sqlalchemy import func, select, text

from app.db.session import dispose_engine, get_sessionmaker
from app.models import Action, Escalation, Event, Message, Request, Slot, Ticket
from app.run_t01 import submit
from app.services.scheduling import import_slots, schedule_slot
from tests.integration.test_t01 import FACTS, TEXT, seed
from tests.integration.test_t15 import Model

BOOKING = TEXT + ". Выбираю слот slot-1."


async def prepare():
    await seed()
    async with get_sessionmaker()() as session, session.begin():
        await import_slots(session)


async def deliver(message="initial", *, slot="slot-1", conversation="t17", fault_hook=None):
    return await submit(
        TEXT + f". Выбираю слот {slot}.",
        message,
        client=Model({**FACTS, "preferred_time": slot}),
        t01_policy=True,
        conversation_id=conversation,
        fault_hook=fault_hook,
    )


async def snapshot():
    async with get_sessionmaker()() as session:
        tickets = list(await session.scalars(select(Ticket).order_by(Ticket.request_id)))
        actions = list(
            await session.scalars(select(Action).where(Action.action_type == "schedule_slot"))
        )
        return {
            "tickets": [
                {
                    "id": str(t.id),
                    "request_id": t.request_id,
                    "slot": t.slot,
                    "master_id": t.master_id,
                    "preferred_time": t.fields.get("preferred_time"),
                }
                for t in tickets
            ],
            "actions": [
                {
                    "id": str(a.id),
                    "run_id": str(a.run_id),
                    "key": a.idem_key,
                    "args": a.args,
                    "status": a.status,
                    "result": a.result,
                    "error": a.error,
                }
                for a in actions
            ],
            "confirms": await session.scalar(
                select(func.count()).select_from(Message).where(Message.kind == "confirm")
            ),
            "questions": await session.scalar(
                select(func.count()).select_from(Message).where(Message.kind == "clarify")
            ),
            "escalations": list(await session.scalars(select(Escalation.reason))),
        }


@pytest.mark.parametrize("move_text", ["Выбираю слот slot-2.", "Перенесите на слот slot-2."])
async def test_t17_booking_duplicate_and_reschedule(session, move_text):
    await prepare()
    first = await deliver()
    before = await snapshot()
    assert first["status"] == "done" and before["confirms"] == 1
    assert len(before["tickets"]) == len(before["actions"]) == 1
    ticket, action = before["tickets"][0], before["actions"][0]
    assert ticket["slot"] == "slot-1" and ticket["master_id"] == "master-1"
    assert action["status"] == "done" and action["key"] == ticket["id"] + ":schedule_slot"
    assert action["result"]["slot"] == "slot-1" and action["result"]["master_id"] == "master-1"
    assert await deliver() == first
    # New delivery ID, same logical operation: reuse the action across runs too.
    repeated = await submit(
        "Выбираю слот slot-1.",
        "repeat",
        client=Model(FACTS),
        t01_policy=True,
        conversation_id="t17",
    )
    assert repeated["request_id"] != first["request_id"] and repeated["status"] == "done"
    assert repeated["action_ids"] == [action["id"]]
    assert repeated["action_results"][0]["result"] == action["result"]
    assert await snapshot() == before
    moved = await submit(
        "Выбираю слот slot-2.", "move", client=Model(FACTS), t01_policy=True, conversation_id="t17"
    )
    after = await snapshot()
    assert moved["request_id"] != first["request_id"] and moved["status"] == "escalated"
    assert "slot_reschedule_requested" in moved["route_reason"]
    assert after == {**before, "escalations": [moved["route_reason"]]}
    async with get_sessionmaker()() as reader:
        assert (await reader.get(Request, first["request_id"])).status == "done"
        assert (await reader.get(Event, UUID(moved["event_id"]))).related_ticket_id == UUID(
            ticket["id"]
        )
    print("T17 repeat/move=" + json.dumps(after, ensure_ascii=False))


async def process_run(mode):
    async def crash(point):
        if point == "after_slot_commit":
            os._exit(17)

    class NoModel:
        async def complete(self, *args, **kwargs):
            raise AssertionError("recovery must reuse the saved checkpoint")

    try:
        result = await submit(
            BOOKING,
            "process",
            conversation_id="process",
            t01_policy=True,
            client=Model({**FACTS, "preferred_time": "slot-1"}) if mode == "crash" else NoModel(),
            fault_hook=crash if mode == "crash" else None,
        )
        print(json.dumps(result, ensure_ascii=False))
    finally:
        await dispose_engine()


async def child(mode):
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        "import asyncio,sys; from tests.integration.test_t17 import process_run; "
        "asyncio.run(process_run(sys.argv[1]))",
        mode,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await process.communicate()
    assert process.returncode == (17 if mode == "crash" else 0), stderr.decode()
    return json.loads(stdout) if stdout else None


async def test_t17_recovery_in_new_process(session):
    await prepare()
    await child("crash")
    before = await snapshot()
    assert before["tickets"][0]["slot"] == "slot-1" and before["actions"][0]["status"] == "done"
    assert before["confirms"] == 0
    async with get_sessionmaker()() as reader:
        event = await reader.scalar(select(Event))
        event_id, run_id = str(event.id), str(event.run_id)
        assert event.result is None
        assert (await reader.get(Request, event.request_id)).status == "in_progress"
    result = await child("recover")
    assert (
        result["status"] == "done" and result["event_id"] == event_id and result["run_id"] == run_id
    )
    after = await snapshot()
    assert after == {**before, "confirms": 1}
    print("T17 recovery=" + json.dumps({"before": before, "after": after}, ensure_ascii=False))


async def test_t17_two_tickets_race(session, monkeypatch):
    from app.services import t01_workflow

    await prepare()
    barrier = asyncio.Barrier(2)
    transactions = []

    async def competing(*args, **kwargs):
        transactions.append(await kwargs["session"].scalar(text("SELECT txid_current()")))
        await barrier.wait()
        return await schedule_slot(*args, **kwargs)

    monkeypatch.setattr(t01_workflow, "schedule_slot", competing)
    results = await asyncio.gather(deliver("a", conversation="a"), deliver("b", conversation="b"))
    assert len(set(transactions)) == 2
    assert sorted(r["status"] for r in results) == ["done", "escalated"]
    saved = await snapshot()
    assert len(saved["tickets"]) == 2 and sum(t["slot"] == "slot-1" for t in saved["tickets"]) == 1
    assert sorted(a["status"] for a in saved["actions"]) == ["done", "failed"]
    assert saved["confirms"] == 1 and saved["escalations"] == ["guardrail:slot_unavailable"]
    assert all(t["master_id"] == ("master-1" if t["slot"] else None) for t in saved["tickets"])
    print("T17 race=" + json.dumps(saved, ensure_ascii=False))


@pytest.mark.parametrize(
    "case,reason",
    [
        ("unavailable", "slot_unavailable"),
        ("unknown", "slot_unknown"),
        ("mismatch", "slot_service_mismatch"),
    ],
)
async def test_t17_refusal_preserves_original_ticket(session, case, reason):
    await prepare()
    async with get_sessionmaker()() as writer, writer.begin():
        slot = await writer.get(Slot, "slot-1")
        if case == "unavailable":
            slot.available = False
        elif case == "mismatch":
            slot.service_code = "another-service"
    result = await deliver(slot="slot-404" if case == "unknown" else "slot-1")
    saved = await snapshot()
    assert result["status"] == "escalated" and result["route_reason"] == "guardrail:" + reason
    assert saved["escalations"] == [result["route_reason"]]
    assert len(saved["tickets"]) == 1 and saved["tickets"][0]["slot"] is None
    assert saved["tickets"][0]["master_id"] is None
    assert saved["actions"][0]["status"] == "failed" and saved["actions"][0]["error"] == reason
    assert saved["confirms"] == saved["questions"] == 0


@pytest.mark.parametrize("wish", [None, "Завтра", "model_only"])
async def test_t17_optional_time_and_untrusted_selection(session, wish):
    await prepare()
    content = TEXT + (". Завтра." if wish == "Завтра" else "")
    preference = "slot-1" if wish == "model_only" else wish
    result = await submit(
        content, "optional", client=Model({**FACTS, "preferred_time": preference}), t01_policy=True
    )
    saved = await snapshot()
    assert saved["questions"] == 0 and saved["actions"] == []
    if wish == "model_only":
        assert result["status"] == "escalated" and saved["tickets"] == [] and saved["confirms"] == 0
    else:
        assert result["status"] == "done" and saved["confirms"] == 1
        assert saved["tickets"][0]["slot"] is None and saved["tickets"][0]["preferred_time"] == wish
        async with get_sessionmaker()() as reader:
            assert "Время выезда не назначено" in await reader.scalar(
                select(Message.text).where(Message.kind == "confirm")
            )


async def test_t17_before_commit_rolls_back_both_booking_and_journal(session):
    await prepare()

    async def crash(point):
        if point == "before_slot_commit":
            raise RuntimeError("crash_before_commit")

    with pytest.raises(RuntimeError, match="crash_before_commit"):
        await deliver(fault_hook=crash)
    before = await snapshot()
    assert len(before["tickets"]) == 1 and before["tickets"][0]["slot"] is None
    assert before["actions"] == [] and before["confirms"] == 0
    assert (await deliver())["status"] == "done"
    after = await snapshot()
    assert len(after["tickets"]) == len(after["actions"]) == after["confirms"] == 1
    assert after["tickets"][0]["slot"] == "slot-1"


async def test_t17_book_existing_ticket_without_second_ticket(session):
    await prepare()
    first = await submit(
        TEXT, "plain", client=Model(FACTS), t01_policy=True, conversation_id="later"
    )
    before = await snapshot()
    result = await submit(
        "Выбираю слот slot-1.",
        "later",
        client=Model(FACTS),
        t01_policy=True,
        conversation_id="later",
    )
    after = await snapshot()
    assert result["request_id"] != first["request_id"] and result["status"] == "done"
    assert len(after["tickets"]) == 1 and after["tickets"][0]["id"] == before["tickets"][0]["id"]
    assert after["tickets"][0]["slot"] == "slot-1" and after["confirms"] == 2
    repeated = await submit(
        "Выбираю слот slot-1.",
        "repeat-later",
        client=Model(FACTS),
        t01_policy=True,
        conversation_id="later",
    )
    assert repeated["status"] == "done" and await snapshot() == after


async def test_t17_original_choice_survives_contact_clarification(session):
    await prepare()
    first = await submit(
        BOOKING.replace("Телефон +7 921 000-11-22. ", ""),
        "first",
        client=Model({**FACTS, "contact": None, "preferred_time": "slot-1"}),
        t01_policy=True,
        conversation_id="clarify",
    )
    assert first["status"] == "need_info"
    result = await submit(
        "Телефон +7 921 000-11-22.",
        "second",
        client=Model({**FACTS, "preferred_time": "slot-1"}),
        t01_policy=True,
        conversation_id="clarify",
    )
    saved = await snapshot()
    assert result["status"] == "done" and result["request_id"] == first["request_id"]
    assert saved["tickets"][0]["slot"] == "slot-1"
    assert saved["actions"][0]["result"]["message_id"] == first["message_id"]
    assert saved["confirms"] == saved["questions"] == 1
