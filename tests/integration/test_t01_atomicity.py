"""Each local effect rolls back with its journal; committed tickets survive confirm failure."""

import pytest
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from sqlalchemy import func, select, text

from app.db.session import get_sessionmaker
from app.models import Action, Event, Message, Price, Request, Ticket
from app.run_t01 import submit
from tests.integration.test_t01 import TEXT, Model, seed


@pytest.mark.parametrize("effect_table", ["tickets", "messages"])
async def test_t01_evidence_change_rolls_back_current_effect(_clean_db, effect_table):
    await seed()
    async with get_sessionmaker()() as session, session.begin():
        await session.execute(
            text(
                "CREATE FUNCTION test_t01_change_price() RETURNS trigger LANGUAGE plpgsql "
                "AS $$ BEGIN UPDATE price SET active=false WHERE code='SRV-1007'; "
                "RETURN NEW; END $$"
            )
        )
        # Both values are the static parametrized table names above, not client input.
        await session.execute(
            text(
                f"CREATE TRIGGER test_t01_change_price AFTER INSERT ON {effect_table} "
                "FOR EACH ROW "
                + ("WHEN (NEW.direction = 'out') " if effect_table == "messages" else "")
                + "EXECUTE FUNCTION test_t01_change_price()"
            )
        )
    model = Model()
    try:
        result = await submit(TEXT, "atomicity", client=model, t01_policy=True)
        assert result["status"] == "escalated"
        assert result["route_reason"] == "guardrail:evidence_changed"
        assert result["route_decision"] == "эскалация"
        if effect_table == "tickets":
            assert result["action_ids"] == result["action_results"] == []
        else:
            assert len(result["action_ids"]) == 2
            assert [a["type"] for a in result["action_results"]] == ["create_ticket"]
        assert result["trace"][-1] == {"step": "act", "error": "evidence_changed"}
        assert [entry.get("name") for entry in result["trace"][:3]] == [
            "check_zone",
            "check_price",
            None,
        ]
        async with get_sessionmaker()() as session:
            counts = {
                "tickets": await session.scalar(select(func.count()).select_from(Ticket)),
                "actions": await session.scalar(select(func.count()).select_from(Action)),
                "confirms": await session.scalar(
                    select(func.count()).select_from(Message).where(Message.direction == "out")
                ),
            }
            assert counts == {
                "tickets": int(effect_table == "messages"),
                "actions": 2 if effect_table == "messages" else 0,
                "confirms": 0,
            }
            if effect_table == "messages":
                confirm = await session.scalar(
                    select(Action).where(Action.action_type == "confirm")
                )
                assert confirm.status == "failed" and confirm.error == "evidence_changed"
            req = await session.get(Request, result["request_id"])
            assert req.status == "escalated"
            assert req.validation_outcome == "данных_нет"
            assert req.validation_reason == result["route_reason"]
            assert await session.scalar(select(Price.active).where(Price.code == "SRV-1007"))
            event = (await session.scalars(select(Event))).one()
            assert event.result == result
            print(
                {
                    "changed_after": effect_table,
                    "trace": result["trace"],
                    "effects": counts,
                    "validation": [req.validation_outcome, req.validation_reason],
                }
            )
        calls = len(model.calls)
        assert await submit(TEXT, "atomicity", client=model, t01_policy=True) == result
        assert len(model.calls) == calls
    finally:
        async with get_sessionmaker()() as session, session.begin():
            await session.execute(text(f"DROP TRIGGER test_t01_change_price ON {effect_table}"))
            await session.execute(text("DROP FUNCTION test_t01_change_price()"))


async def test_t01_retry_after_effect_commit_before_checkpoint(_clean_db, monkeypatch):
    await seed()
    model = Model()
    original_put = AsyncPostgresSaver.aput

    async def fail_final_checkpoint(saver, config, checkpoint, metadata, new_versions):
        if checkpoint["channel_values"].get("status") == "done":
            raise RuntimeError("test_crash_after_effect_commit")
        return await original_put(saver, config, checkpoint, metadata, new_versions)

    with monkeypatch.context() as patch:
        patch.setattr(AsyncPostgresSaver, "aput", fail_final_checkpoint)
        with pytest.raises(RuntimeError, match="test_crash_after_effect_commit"):
            await submit(TEXT, "atomic-retry", client=model, t01_policy=True)
    async with get_sessionmaker()() as session:
        assert await session.scalar(select(func.count()).select_from(Ticket)) == 1
        actions_before = (await session.scalars(select(Action).order_by(Action.action_type))).all()
        assert len(actions_before) == 2 and all(a.status == "done" for a in actions_before)
        ids_before = [str(action.id) for action in actions_before]
        event = (await session.scalars(select(Event))).one()
        assert event.result is None
    calls = len(model.calls)
    result = await submit(TEXT, "atomic-retry", client=model, t01_policy=True)
    assert result["status"] == "done"
    assert sorted(result["action_ids"]) == sorted(ids_before)
    assert len(result["action_results"]) == 2
    assert len(model.calls) == calls
    async with get_sessionmaker()() as session:
        assert await session.scalar(select(func.count()).select_from(Ticket)) == 1
        assert await session.scalar(select(func.count()).select_from(Action)) == 2
        assert (
            await session.scalar(
                select(func.count()).select_from(Message).where(Message.direction == "out")
            )
            == 1
        )
    assert await submit(TEXT, "atomic-retry", client=model, t01_policy=True) == result
    assert len(model.calls) == calls
