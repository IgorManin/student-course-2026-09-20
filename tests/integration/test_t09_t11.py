"""Real commit boundaries and shared outbound executor; deterministic LLM only."""

import asyncio
import json

import pytest
from sqlalchemy import func, select

from app.db.session import get_sessionmaker
from app.models import Action, Event, LLMCall, Message, Request, Ticket
from app.run_t01 import submit
from app.services.actions import execute_outbound, reserve_action
from tests.integration.test_t01 import TEXT, Model, seed


async def snapshot(request_id=None):
    async with get_sessionmaker()() as session:
        event = (await session.scalars(select(Event))).one()
        req = await session.get(Request, event.request_id)
        actions = list(await session.scalars(select(Action).order_by(Action.action_type)))
        return {
            "request_id": req.id,
            "event_id": str(event.id),
            "run_id": str(event.run_id),
            "status": req.status,
            "event_completed": event.result is not None,
            "actions": [
                {
                    "id": str(a.id),
                    "type": a.action_type,
                    "status": a.status,
                    "result": a.result,
                    "args": a.args,
                }
                for a in actions
            ],
            "tickets": await session.scalar(select(func.count()).select_from(Ticket)),
            "confirms": await session.scalar(
                select(func.count())
                .select_from(Message)
                .where(Message.kind == "confirm", Message.direction == "out")
            ),
            "calls": await session.scalar(select(func.count()).select_from(LLMCall)),
        }


@pytest.mark.parametrize(
    "boundary,confirms", [("after_ticket_commit", 0), ("after_confirm_commit", 1)]
)
async def test_t09_exact_commit_boundary_and_recovery(_clean_db, boundary, confirms):
    await seed()
    model = Model()
    phases = []

    async def crash(point):
        phases.append({"phase": point, **await snapshot()})
        if point == boundary:
            raise RuntimeError("controlled_process_crash")

    with pytest.raises(RuntimeError, match="controlled_process_crash"):
        await submit(TEXT, "t09", client=model, t01_policy=True, fault_hook=crash)
    before, broken = phases[0], await snapshot()
    assert before["tickets"] == before["confirms"] == 0
    assert before["status"] == "in_progress" and before["actions"] == []
    assert broken["tickets"] == 1 and broken["confirms"] == confirms
    assert broken["status"] == "in_progress" and not broken["event_completed"]
    assert [a["status"] for a in broken["actions"]] == ["done" if confirms else "pending", "done"]
    result = await submit(TEXT, "t09", client=model, t01_policy=True)
    recovered = await snapshot()
    assert recovered["tickets"] == recovered["confirms"] == 1
    assert recovered["status"] == "done" and recovered["event_completed"]
    assert all(a["status"] == "done" for a in recovered["actions"])
    assert {a["id"] for a in broken["actions"]} == set(result["action_ids"])
    assert [a["id"] for a in broken["actions"]] == [a["id"] for a in recovered["actions"]]
    assert broken["event_id"] == recovered["event_id"] == result["event_id"]
    assert broken["run_id"] == recovered["run_id"] == result["run_id"]
    assert broken["calls"] == recovered["calls"] == len(model.calls) == 5
    assert await submit(TEXT, "t09", client=model, t01_policy=True) == result
    print(
        "T09="
        + json.dumps(
            {"boundary": boundary, "before": before, "crashed": broken, "recovered": recovered},
            ensure_ascii=False,
        )
    )


async def prepare_pending():
    await seed()

    async def stop(point):
        if point == "after_ticket_commit":
            raise RuntimeError("pending_confirm")

    with pytest.raises(RuntimeError, match="pending_confirm"):
        await submit(TEXT, "t11", client=Model(), t01_policy=True, fault_hook=stop)
    async with get_sessionmaker()() as session:
        return (await session.scalars(select(Action).where(Action.action_type == "confirm"))).one()


async def verify_fixture(session):
    # Trusted server fixture: two distinct informational messages are authorized
    # within the still-open run, not arbitrary messages after a terminal event.
    assert await session.scalar(select(func.count()).select_from(Ticket)) == 1


async def execute(action, intent, args):
    async with get_sessionmaker()() as session, session.begin():
        saved = await execute_outbound(
            session,
            request_id=action.request_id,
            run_id=action.run_id,
            kind="reply",
            intent=intent,
            args=args,
            permissions=frozenset({"send_outbound"}),
            verify=verify_fixture,
        )
        return str(saved.id), dict(saved.result)


async def test_t11_repeat_and_distinct_logical_message(_clean_db):
    action = await prepare_pending()
    first = await execute(action, "fixture:notice:1", {"text": "Первое разрешённое сообщение"})
    copies = await asyncio.gather(
        *(
            execute(action, "fixture:notice:1", {"text": "Первое разрешённое сообщение"})
            for _ in range(3)
        )
    )
    assert all(copy == first for copy in copies)
    second = await execute(action, "fixture:notice:2", {"text": "Второе разрешённое сообщение"})
    assert second[0] != first[0]
    assert (
        await execute(action, "fixture:notice:2", {"text": "Второе разрешённое сообщение"})
        == second
    )
    async with get_sessionmaker()() as session:
        messages = list(await session.scalars(select(Message).where(Message.kind == "reply")))
        assert len(messages) == 2 and len({m.idem_key for m in messages}) == 2
        assert {str(m.id) for m in messages} == {first[1]["message_id"], second[1]["message_id"]}
    print("T11=" + json.dumps({"first": first, "retry": copies[0], "second": second}))


async def test_t11_changed_pending_args_conflict_without_mutation(_clean_db):
    action = await prepare_pending()
    args = {"text": "Исходное разрешённое сообщение"}
    async with get_sessionmaker()() as session, session.begin():
        pending = await reserve_action(
            session,
            request_id=action.request_id,
            run_id=action.run_id,
            kind="reply",
            intent="fixture:pending",
            args=args,
        )
        original_id, digest = pending.id, pending.fingerprint
    with pytest.raises(ValueError, match=r"^action_conflict$"):
        await execute(action, "fixture:pending", {"text": "Подменённое сообщение"})
    async with get_sessionmaker()() as session:
        unchanged = await session.get(Action, original_id)
        assert unchanged.args == args and unchanged.fingerprint == digest
        assert unchanged.status == "pending" and unchanged.result is None
        assert (
            await session.scalar(
                select(func.count()).select_from(Message).where(Message.direction == "out")
            )
            == 0
        )
    print(
        "T11_CONFLICT="
        + json.dumps(
            {
                "action_id": str(original_id),
                "status": "pending",
                "error": "action_conflict",
                "outgoing": 0,
            }
        )
    )


@pytest.mark.parametrize(
    "boundary,confirms", [("after_ticket_commit", 0), ("after_confirm_commit", 1)]
)
async def test_t09_two_independent_processes(_clean_db, boundary, confirms):
    import sys

    async def process(*args):
        child = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "tests.demo_t09",
            "--message-id",
            "process-t09",
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(child.communicate(), timeout=60)
        return (
            child.returncode,
            [json.loads(line) for line in stdout.decode().splitlines()],
            stderr.decode(),
        )

    code, phases, error = await process("--fail-after", boundary)
    assert code == 75, error
    broken = phases[-1]
    assert broken["tickets"] == 1 and broken["confirms"] == confirms
    assert broken["status"] == "in_progress"
    code, resumed, error = await process("--resume")
    assert code == 0, error
    final = resumed[-1]
    assert final["status"] == "done" and final["tickets"] == final["confirms"] == 1
    assert final["event_id"] == broken["event_id"] and final["run_id"] == broken["run_id"]
    assert [a["action_id"] for a in final["actions"]] == [a["action_id"] for a in broken["actions"]]
    assert final["llm_calls"] == broken["llm_calls"] == 5
    print("T09_PROCESSES=" + json.dumps({"boundary": boundary, "phases": phases + resumed}))


@pytest.mark.parametrize("deny", ["permission", "evidence"])
async def test_t09_pending_confirm_revalidates_current_authority(_clean_db, deny):
    from sqlalchemy import update

    from app.models import Price
    from app.services.t01_workflow import run_event

    action = await prepare_pending()
    if deny == "evidence":
        async with get_sessionmaker()() as session, session.begin():
            await session.execute(
                update(Price).where(Price.code == "SRV-1007").values(active=False)
            )
    result = await run_event(
        action.request_id,
        client=Model(),
        t01_policy=True,
        permissions=frozenset() if deny == "permission" else frozenset({"send_outbound"}),
    )
    assert result["status"] == "escalated"
    current = await snapshot()
    assert current["tickets"] == 1 and current["confirms"] == 0 and current["calls"] == 5
    assert current["actions"][0]["status"] == "failed"
    assert current["actions"][1]["status"] == "done"
    assert current["actions"][0]["id"] == str(action.id)


async def test_t11_pending_of_completed_event_cannot_send_in_new_run(_clean_db):
    action = await prepare_pending()
    async with get_sessionmaker()() as session, session.begin():
        event = await session.scalar(select(Event).where(Event.run_id == action.run_id))
        event.result = {"status": "need_info"}
        # Request can be in_progress for a newer event; old pending does not gain authority.
    async with get_sessionmaker()() as session, session.begin():
        with pytest.raises(ValueError, match="action_not_allowed"):
            await execute_outbound(
                session,
                request_id=action.request_id,
                run_id=action.run_id,
                kind="confirm",
                intent=action.logical_intent,
                args=action.args,
                permissions=frozenset({"send_outbound"}),
                verify=verify_fixture,
            )
    assert (await snapshot())["confirms"] == 0
