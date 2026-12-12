"""Mentor demo: real scoped API calls, temporary SQL, deterministic model boundary."""

import asyncio
import json

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.engine import make_url

from app.core.config import get_settings
from app.core.llm.factory import get_llm_client
from app.db.session import dispose_engine
from app.main import create_app
from app.redis_client import close_redis
from tests.integration.test_operator_decisions import NoLLM, auth, counts, initial


async def main():
    if make_url(get_settings().database_url).database != "intake_test":
        raise RuntimeError("Demo requires a disposable intake_test database")
    try:
        with pytest.MonkeyPatch.context() as patch:
            old = await initial(patch, "check_price")
        app = create_app()
        app.dependency_overrides[get_llm_client] = NoLLM
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://demo") as api:
            path = f"/escalations/{old['escalation_id']}"
            headers = auth(old["request_id"])
            opened = await api.get(path, headers=headers)
            assert opened.status_code == 200, opened.text
            card = opened.json()
            print("GET " + path)
            print(
                json.dumps(
                    {
                        "version": card["version"],
                        "reason": card["reason"],
                        "check_zone": card["state"]["checks"]["check_zone"],
                        "actions": card["actions"],
                    },
                    ensure_ascii=False,
                )
            )
            body = {
                "decision": "edit",
                "expected_version": card["version"],
                "patch": {"address": "Колпино, ул. Новая, д. 1", "district": "Колпино"},
                "reason": "Оператор проверил исправленный адрес",
            }
            edited = await api.post(path + "/resolve", headers=headers, json=body)
            assert edited.status_code == 200, edited.text
            result = edited.json()
            assert result["status"] == "escalated" and result["route_reason"] == "вне_зоны"
            print("POST " + path + "/resolve " + json.dumps(body, ensure_ascii=False))
            print(
                json.dumps(
                    {
                        "status": result["status"],
                        "facts_version": result["facts_version"],
                        "provenance": result["facts"]["operator_provenance"],
                        "check_zone": result["checks"]["check_zone"],
                        "effects": await counts(old["request_id"]),
                    },
                    ensure_ascii=False,
                )
            )
            # Exact retry is idempotent; a different decision from the stale tab conflicts.
            retry = await api.post(path + "/resolve", headers=headers, json=body)
            assert retry.json() == result
            stale = await api.post(
                path + "/resolve",
                headers=headers,
                json={
                    "decision": "confirm",
                    "expected_version": card["version"],
                    "reason": "Подтверждение из старой вкладки",
                },
            )
            assert stale.status_code == 409, stale.text
            print(
                json.dumps(
                    {
                        "identical_retry": retry.status_code,
                        "stale_different_decision": stale.status_code,
                        "error": stale.json(),
                        "effects": await counts(old["request_id"]),
                    },
                    ensure_ascii=False,
                )
            )
    finally:
        await dispose_engine()
        await close_redis()


if __name__ == "__main__":
    asyncio.run(main())
