"""M6.9/T10/T12/T13/T18 through FastAPI, real graph, SQL and action effects."""

import asyncio
import json
from uuid import UUID

import jwt
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select, update

from app.core.config import get_settings
from app.core.llm.factory import get_llm_client
from app.core.security import issue_operator_token
from app.db.session import get_sessionmaker
from app.main import create_app
from app.models import Action, Escalation, Event, Message, Price, Request, ServiceZone, Ticket
from app.run_t01 import submit
from app.services import t01_workflow
from tests.integration.test_t01 import TEXT, Model, seed


class NoLLM:
    async def complete(self, *args, **kwargs):
        raise AssertionError("Operator SQL revalidation must not need a model")


@pytest.fixture
async def api(_clean_db):
    app = create_app()
    app.dependency_overrides[get_llm_client] = NoLLM
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client


def auth(request_id="*", kb=None):
    return {
        "Authorization": "Bearer "
        + issue_operator_token(request_ids=(request_id,), kb_client_id=kb)
    }


async def initial(monkeypatch, fail="check_zone", *, conversation_id=None):
    await seed()
    original = t01_workflow.read_check

    async def unavailable(session, name, args, **kwargs):
        if name == fail:
            raise TimeoutError("timeout")
        return await original(session, name, args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(t01_workflow, "read_check", unavailable)
        result = await submit(
            TEXT,
            "operator-initial",
            client=Model(),
            t01_policy=True,
            conversation_id=conversation_id,
        )
    assert result["status"] == "escalated"
    return result


async def counts(request_id):
    async with get_sessionmaker()() as session:
        return {
            "decisions": await session.scalar(
                select(func.count())
                .select_from(Escalation)
                .where(
                    Escalation.request_id == request_id, Escalation.operator_decision.is_not(None)
                )
            ),
            "events": await session.scalar(
                select(func.count()).select_from(Event).where(Event.request_id == request_id)
            ),
            "ticket": await session.scalar(
                select(func.count()).select_from(Ticket).where(Ticket.request_id == request_id)
            ),
            "confirm": await session.scalar(
                select(func.count())
                .select_from(Message)
                .where(Message.request_id == request_id, Message.kind == "confirm")
            ),
            "clarify": await session.scalar(
                select(func.count())
                .select_from(Message)
                .where(Message.request_id == request_id, Message.kind == "clarify")
            ),
            "actions": await session.scalar(
                select(func.count()).select_from(Action).where(Action.request_id == request_id)
            ),
        }


async def card(api, result, headers=None):
    response = await api.get(f"/escalations/{result['escalation_id']}", headers=headers or auth())
    assert response.status_code == 200, response.text
    return response.json()


async def decide(api, result, version, decision="confirm", **extra):
    return await api.post(
        f"/escalations/{result['escalation_id']}/resolve",
        headers=auth(),
        json={
            "decision": decision,
            "expected_version": version,
            "reason": "Проверено оператором",
            **extra,
        },
    )


async def test_t10_confirm_rechecks_and_deduplicates(api, monkeypatch):
    old = await initial(monkeypatch)
    opened = await card(api, old)
    assert opened["state"]["facts"]["origin_message_id"]
    results = await asyncio.gather(*(decide(api, old, opened["version"]) for _ in range(3)))
    assert all(r.status_code == 200 for r in results), [r.text for r in results]
    result = results[0].json()
    assert all(r.json() == result for r in results)
    assert result["status"] == "done" and result["checks"]["check_zone"]["data"]["active"]
    assert (await decide(api, old, opened["version"])).json() == result
    actual = await counts(old["request_id"])
    assert actual == {
        "decisions": 1,
        "events": 2,
        "ticket": 1,
        "confirm": 1,
        "clarify": 0,
        "actions": 2,
    }
    print("T10=" + json.dumps({"status": result["status"], **actual}))


async def test_t12_edit_invalidates_zone_and_preserves_operator_provenance(api, monkeypatch):
    old = await initial(monkeypatch, "check_price")
    opened = await card(api, old)
    assert opened["state"]["checks"]["check_zone"]["data"]["active"] is True
    response = await decide(
        api,
        old,
        opened["version"],
        "edit",
        patch={"address": "Колпино, ул. Новая, д. 1", "district": "Колпино"},
    )
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["status"] == "escalated" and result["route_reason"] == "вне_зоны"
    assert result["checks"]["check_zone"]["data"]["active"] is False
    assert result["facts_version"] > old["facts_version"]
    assert result["facts"]["operator_provenance"]["address"]["source"] == "operator"
    assert any(t.get("args") == {"district": "Колпино"} for t in result["trace"])
    assert (await decide(api, old, opened["version"], "confirm")).status_code == 409
    assert (await counts(old["request_id"]))["ticket"] == 0
    print(
        "T12="
        + json.dumps(
            {
                "old_zone": True,
                "new_zone": False,
                "facts_version": result["facts_version"],
                **await counts(old["request_id"]),
            }
        )
    )


async def test_t13_new_message_invalidates_version_and_different_decisions_race(api, monkeypatch):
    from app.models import LLMCall

    old = await initial(monkeypatch, conversation_id="operator-thread")
    opened = await card(api, old)
    before = await counts(old["request_id"])
    async with get_sessionmaker()() as session:
        calls_before = await session.scalar(select(func.count()).select_from(LLMCall))
    reply = await api.post(
        "/requests",
        headers={"X-API-Key": "test-key", "X-Conversation-ID": "operator-thread"},
        json={
            "channel": "form",
            "message_id": "operator-note",
            "raw_text": "Появилось новое уточнение для оператора",
        },
    )
    assert reply.status_code == 200 and reply.json()["id"] == old["request_id"]
    async with get_sessionmaker()() as session:
        assert await session.scalar(select(func.count()).select_from(LLMCall)) == calls_before
    after = await counts(old["request_id"])
    assert after["actions"] == before["actions"] == 0 and after["events"] == 2
    assert (await decide(api, old, opened["version"])).status_code == 409
    current = await card(api, old)
    assert current["version"] > opened["version"]
    outcomes = await asyncio.gather(
        decide(api, old, current["version"], "reject", reason="Отклонить"),
        decide(
            api, old, current["version"], "return", reason="Уточните содержание нового сообщения."
        ),
    )
    assert sorted(r.status_code for r in outcomes) == [200, 409], [r.text for r in outcomes]
    final = await counts(old["request_id"])
    assert final["decisions"] == 1 and final["events"] == 3 and final["ticket"] == 0
    print("T13=" + json.dumps(final))


@pytest.mark.parametrize("block", ["zone", "amount"])
@pytest.mark.parametrize("decision", ["confirm", "return"])
async def test_t18_known_prohibition_cannot_be_overridden(api, monkeypatch, block, decision):
    old = await initial(monkeypatch)
    async with get_sessionmaker()() as session, session.begin():
        if block == "zone":
            await session.execute(
                update(ServiceZone).where(ServiceZone.district == "приморский").values(active=False)
            )
        else:
            await session.execute(update(Price).where(Price.code == "SRV-1007").values(price=15001))
    response = await decide(api, old, (await card(api, old))["version"], decision)
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["status"] == "escalated"
    assert result["route_reason"] == ("вне_зоны" if block == "zone" else "сумма_выше_порога")
    actual = await counts(old["request_id"])
    assert actual["ticket"] == actual["confirm"] == actual["clarify"] == 0


@pytest.mark.parametrize("bad", ["role", "scope", "no_scope", "none"])
async def test_t18_read_and_write_require_role_and_scope(api, monkeypatch, bad):
    old = await initial(monkeypatch)
    if bad == "role":
        token = jwt.encode(
            {"sub": "viewer", "role": "viewer", "request_ids": ["*"], "exp": 9999999999},
            get_settings().jwt_secret,
            algorithm="HS256",
        )
        headers = {"Authorization": f"Bearer {token}"}
    elif bad == "no_scope":
        token = jwt.encode(
            {"sub": "operator", "role": "operator", "exp": 9999999999},
            get_settings().jwt_secret,
            algorithm="HS256",
        )
        headers = {"Authorization": f"Bearer {token}"}
    else:
        headers = auth("REQ-other") if bad == "scope" else {}
    path = f"/escalations/{old['escalation_id']}"
    expected = 401 if bad == "none" else 403
    assert (await api.get(path, headers=headers)).status_code == expected
    assert (
        await api.post(
            path + "/resolve",
            headers=headers,
            json={"decision": "confirm", "expected_version": 1, "reason": "Проверено"},
        )
    ).status_code == expected
    assert (
        await api.get(f"/requests/{old['request_id']}", headers=headers)
    ).status_code == expected
    assert (await counts(old["request_id"]))["decisions"] == 0


async def test_t18_reject_and_targeted_return_for_complaint(api):
    from tests.integration.test_t02_t04 import Classifier

    # The complaint's clarification must not ask for request address/contact.
    old = await submit("Мастер не пришёл", "complaint-return", client=Classifier("жалоба"))
    opened = await card(api, old)
    empty = await decide(api, old, opened["version"], "return", reason="   ")
    assert empty.status_code == 422
    question = "Уточните, когда мастер обещал прийти и что произошло."
    response = await decide(api, old, opened["version"], "return", reason=question)
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "need_info"
    async with get_sessionmaker()() as session:
        message = (await session.scalars(select(Message).where(Message.direction == "out"))).one()
        assert message.kind == "clarify" and message.text == question
    assert (
        await decide(api, old, opened["version"], "return", reason=question)
    ).json() == response.json()
    assert (await counts(old["request_id"]))["clarify"] == 1


async def test_t18_reject_keeps_reason_without_effects(api, monkeypatch):
    old = await initial(monkeypatch)
    response = await decide(api, old, 1, "reject", reason="Обращение отозвано клиентом")
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "rejected"
    async with get_sessionmaker()() as session:
        saved = await session.get(Escalation, UUID(old["escalation_id"]))
        assert saved.operator_reason == "Обращение отозвано клиентом"
    assert (await counts(old["request_id"]))["actions"] == 0


async def test_t18_return_limit_sends_nothing(api, monkeypatch):
    old = await initial(monkeypatch)
    async with get_sessionmaker()() as session, session.begin():
        req = await session.get(Request, old["request_id"])
        req.round_count = 2
    response = await decide(api, old, 1, "return", reason="Уточните пожелание.")
    assert response.status_code == 200, response.text
    assert (
        response.json()["status"] == "escalated"
        and response.json()["route_reason"] == "лимит_кругов"
    )
    assert (await counts(old["request_id"]))["clarify"] == 0


async def test_decision_receipt_survives_failure_before_graph(api, monkeypatch):
    from app.services import operator_decisions

    old = await initial(monkeypatch)

    async def crash(*args, **kwargs):
        raise RuntimeError("crash_after_operator_reservation")

    with monkeypatch.context() as patch:
        patch.setattr(operator_decisions, "run_event", crash)
        with pytest.raises(RuntimeError, match="crash_after_operator_reservation"):
            await decide(api, old, 1)
    assert (await counts(old["request_id"]))["decisions"] == 1
    response = await decide(api, old, 1)
    assert response.status_code == 200 and response.json()["status"] == "done"
    assert (await counts(old["request_id"]))["events"] == 2


async def test_t18_private_kb_filtered_on_card_and_decision_and_replay(api, session, monkeypatch):
    from sqlalchemy import text

    from app.models import KBDocument
    from app.services.retrieval import AccessContext
    from tests.integration.test_t03 import QuestionModel, direct_submit
    from tests.integration.test_t03 import seed as rag_seed

    await rag_seed(session, monkeypatch, "conflict-a-1.md", "conflict-b-1.md")
    async with get_sessionmaker()() as writer, writer.begin():
        await writer.execute(update(KBDocument).values(access_scope="client:7"))
    original = await direct_submit(api, QuestionModel("conflict"), identity=AccessContext(7))
    own = await card(api, original, auth(kb=7))
    assert own["state"]["rag_answer"]["sources"]
    for identity in (None, 9):
        denied = await card(api, original, auth(kb=identity))
        serialized = json.dumps(denied, ensure_ascii=False)
        assert "10:00–12:00" not in serialized and "conflict-a" not in serialized
        assert denied["state"]["result_redacted"]
    async with get_sessionmaker()() as writer, writer.begin():
        await writer.execute(text("UPDATE kb_documents SET status='quarantine', access_scope=NULL"))
    revoked = await card(api, original, auth(kb=7))
    assert "conflict-a" not in json.dumps(revoked)
    resolved = await decide(api, original, own["version"])
    assert resolved.status_code == 200 and resolved.json()["status"] == "escalated"
    assert "conflict-a" not in json.dumps(resolved.json())
    assert (await decide(api, original, own["version"])).json() == resolved.json()


@pytest.mark.parametrize(
    "patch",
    [
        {"quantity": 2},
        {"contact": "+79990000007"},
        {"service_code": "SRV-1007"},
        {"priority": "срочный"},
        {"preferred_time": "завтра"},
        {"req_type": "жалоба"},
    ],
)
async def test_edit_fields_revalidate_without_overwriting_operator_facts(api, monkeypatch, patch):
    old = await initial(monkeypatch)
    response = await decide(api, old, 1, "edit", patch=patch)
    assert response.status_code == 200, response.text
    result = response.json()
    field = next(iter(patch))
    assert field in result["facts"]["operator_provenance"]
    actual = result["classification"] if field in ("priority", "req_type") else result["facts"]
    assert actual[field] == patch[field]
    if field in ("preferred_time", "req_type"):
        assert result["status"] == "escalated" and (await counts(old["request_id"]))["ticket"] == 0
    else:
        assert result["status"] == "done" and result["checks"]["check_zone"]["status"] == "ok"
        assert result["checks"]["check_price"]["status"] == "ok"
        if field == "quantity":
            assert result["checks"]["check_price"]["data"]["amount"] == "5000.00"
        if field == "contact":
            assert "client_candidates" in result["facts"]


@pytest.mark.parametrize(
    "patch",
    [
        {"amount": 0},
        {"quantity": True},
        {"address": "новый"},
        {"contact": " "},
        {"district": " "},
        {"req_type": None},
    ],
)
async def test_invalid_patch_never_reserves_decision(api, monkeypatch, patch):
    old = await initial(monkeypatch)
    response = await decide(api, old, 1, "edit", patch=patch)
    assert response.status_code == 422, response.text
    assert (await counts(old["request_id"]))["decisions"] == 0


@pytest.mark.parametrize("decision", ["confirm", "return"])
async def test_operator_effect_rechecks_after_route(api, monkeypatch, decision):
    old = await initial(monkeypatch)
    original = t01_workflow.read_check
    changed = False

    async def revoke(session, name, args, **kwargs):
        nonlocal changed
        result = await original(session, name, args, **kwargs)
        if name == "check_zone" and not changed:
            changed = True
            async with get_sessionmaker()() as writer, writer.begin():
                await writer.execute(
                    update(ServiceZone)
                    .where(ServiceZone.district == "приморский")
                    .values(active=False)
                )
        return result

    monkeypatch.setattr(t01_workflow, "read_check", revoke)
    response = await decide(api, old, 1, decision)
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "escalated"
    assert (await counts(old["request_id"]))["actions"] == 0


async def test_card_refreshes_decision_after_concurrent_resolve(api, monkeypatch):
    from sqlalchemy.ext.asyncio import AsyncSession

    old = await initial(monkeypatch)
    original = AsyncSession.get
    loaded, release = asyncio.Event(), asyncio.Event()
    first = True

    async def delayed(session, entity, *args, **kwargs):
        nonlocal first
        obj = await original(session, entity, *args, **kwargs)
        if entity is Escalation and first:
            first = False
            loaded.set()
            await release.wait()
        return obj

    with monkeypatch.context() as patch:
        patch.setattr(AsyncSession, "get", delayed)
        reading = asyncio.create_task(card(api, old))
        await asyncio.wait_for(loaded.wait(), 10)
        try:
            response = await decide(api, old, 1, "reject", reason="Отозвано")
            assert response.status_code == 200
        finally:
            release.set()
        refreshed = await reading
    assert refreshed["version"] == 2 and refreshed["status"] == "rejected"
    assert refreshed["decision"] == "reject"


async def test_edit_can_correct_previous_operator_time_constraint(api, monkeypatch):
    old = await initial(monkeypatch)
    first = await decide(api, old, 1, "edit", patch={"preferred_time": "завтра"})
    assert first.json()["status"] == "escalated"
    next_escalation = first.json()
    opened = await card(api, next_escalation)
    second = await decide(
        api, next_escalation, opened["version"], "edit", patch={"preferred_time": None}
    )
    assert second.status_code == 200, second.text
    assert second.json()["status"] == "done" and (await counts(old["request_id"]))["ticket"] == 1


async def test_edit_can_resolve_new_note_guard_but_confirm_cannot(api, monkeypatch):
    old = await initial(monkeypatch, conversation_id="review-notes")
    await api.post(
        "/requests",
        headers={"X-API-Key": "test-key", "X-Conversation-ID": "review-notes"},
        json={
            "channel": "form",
            "message_id": "new-address",
            "raw_text": "Исправьте адрес для оператора",
        },
    )
    first = (await decide(api, old, 2)).json()
    assert first["route_reason"] == "guardrail:operator_review_new_message_required"
    second = (await decide(api, first, 3)).json()
    assert second["status"] == "escalated"
    edited = await decide(
        api, second, 4, "edit", patch={"address": "ул. Другая, д. 2", "district": "Приморский"}
    )
    assert edited.status_code == 200, edited.text
    assert edited.json()["status"] == "done"


async def test_upgrade_backfills_preexisting_history_only_notes(api, monkeypatch):
    from alembic import command
    from sqlalchemy import text

    from tests.conftest import _alembic_config

    old = await initial(monkeypatch, conversation_id="legacy-notes")
    note = await api.post(
        "/requests",
        headers={"X-API-Key": "test-key", "X-Conversation-ID": "legacy-notes"},
        json={"channel": "form", "message_id": "old-note", "raw_text": "Заметка до миграции"},
    )
    assert note.status_code == 200
    await asyncio.to_thread(command.downgrade, _alembic_config(), "0008")
    try:
        async with get_sessionmaker()() as session, session.begin():
            await session.execute(
                text("UPDATE workflow_events SET result=result-'history_only' WHERE ordinal=2")
            )
    finally:
        await asyncio.to_thread(command.upgrade, _alembic_config(), "head")
    async with get_sessionmaker()() as session:
        event = await session.scalar(select(Event).where(Event.ordinal == 2))
        assert event.result["history_only"] is True
    rejected = await decide(api, old, 2, "reject", reason="Обработана старая заметка")
    assert rejected.status_code == 200 and rejected.json()["status"] == "rejected"


async def test_resolved_card_shows_new_facts_checks_and_actions(api, monkeypatch):
    old = await initial(monkeypatch, "check_price")
    edited = await decide(
        api, old, 1, "edit", patch={"address": "Колпино, дом 1", "district": "Колпино"}
    )
    assert edited.status_code == 200
    refreshed = await card(api, old)
    assert refreshed["state"]["facts"]["address"] == "Колпино, дом 1"
    assert refreshed["state"]["checks"]["check_zone"]["data"]["active"] is False


async def test_return_source_change_inside_effect_rolls_back_question(api, monkeypatch):
    from sqlalchemy import text

    old = await initial(monkeypatch)
    async with get_sessionmaker()() as session, session.begin():
        await session.execute(
            text(
                "CREATE FUNCTION revoke_on_operator_question() RETURNS trigger LANGUAGE plpgsql "
                "AS $$ BEGIN IF NEW.kind='clarify' THEN "
                "UPDATE service_zones SET active=false; END IF; RETURN NEW; END $$"
            )
        )
        await session.execute(
            text(
                "CREATE TRIGGER revoke_on_operator_question AFTER INSERT ON messages "
                "FOR EACH ROW EXECUTE FUNCTION revoke_on_operator_question()"
            )
        )
    try:
        result = await decide(api, old, 1, "return", reason="Уточните пожелание.")
        assert result.status_code == 200 and result.json()["status"] == "escalated"
        assert (await counts(old["request_id"]))["clarify"] == 0
        async with get_sessionmaker()() as session:
            req = await session.get(Request, old["request_id"])
            assert req.round_count == 0
    finally:
        async with get_sessionmaker()() as session, session.begin():
            await session.execute(text("DROP TRIGGER revoke_on_operator_question ON messages"))
            await session.execute(text("DROP FUNCTION revoke_on_operator_question()"))


@pytest.mark.parametrize("decision", ["confirm", "edit"])
async def test_operator_zone_revalidation_uses_mcp(api, monkeypatch, decision):
    from app.services import zone_mcp_client

    old = await initial(monkeypatch)
    original = zone_mcp_client.call_zone
    calls = []

    async def observed(args, **kwargs):
        calls.append(args)
        return await original(args, **kwargs)

    monkeypatch.setattr(get_settings(), "zone_transport", "mcp")
    monkeypatch.setattr(zone_mcp_client, "call_zone", observed)
    extra = (
        {"patch": {"address": "Колпино, ул. Новая 1", "district": "Колпино"}}
        if decision == "edit"
        else {}
    )
    response = await decide(api, old, (await card(api, old))["version"], decision, **extra)
    assert response.status_code == 200, response.text
    result = response.json()
    assert calls == [{"district": "Колпино" if decision == "edit" else "Приморский"}]
    assert result["checks"]["check_zone"]["data"]["active"] == (decision == "confirm")
    assert result["status"] == ("done" if decision == "confirm" else "escalated")
    assert (await counts(old["request_id"]))["ticket"] == (1 if decision == "confirm" else 0)
