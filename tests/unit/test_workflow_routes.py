"""Priority of business rules follows contracts §7, not model prose."""

import pytest

from app.run_t01 import public_result
from app.services.t01_components import Classification
from app.services.workflow_routing import classification_branch, decide_route


@pytest.mark.parametrize(
    "kind,priority,guard,reason,outcome,action",
    [
        ("спам", None, None, "спам", "спам", "reject"),
        ("спам", None, "tool_denied", "спам", "спам", "reject"),
        ("жалоба", None, None, "жалоба", "ок:не_заявка", "escalate"),
        ("жалоба", None, "tool_denied", "guardrail:tool_denied", "данных_нет", "escalate"),
        (None, "срочный", None, "тип_не_подтверждён", "данных_нет", "escalate"),
        ("заявка", None, None, "тип_не_подтверждён", "данных_нет", "escalate"),
        ("вопрос", None, None, "тип_не_подтверждён", "данных_нет", "escalate"),
        ("вопрос", "срочный", None, "ответ_не_подтверждён", "данных_нет", "escalate"),
    ],
)
def test_route_precedence(kind, priority, guard, reason, outcome, action):
    labels = Classification(req_type=kind, priority=priority).model_dump()
    result = decide_route(labels, {}, guardrail_reason=guard)
    assert (result["route_reason"], result["validation_outcome"], result["required_action"]) == (
        reason,
        outcome,
        action,
    )
    expected = "retrieve" if kind == "вопрос" and priority and not guard else "route"
    assert classification_branch({"classification": labels, "guardrail_reason": guard}) == expected


def test_urgent_request_still_needs_checks():
    labels = Classification(req_type="заявка", priority="срочный").model_dump()
    assert classification_branch({"classification": labels}) == "extract"
    assert decide_route(labels, {})["required_action"] == "escalate"


def test_public_diagnostics_exclude_message_and_facts():
    private = "sensitive-contact-and-address"
    result = public_result(
        {
            "status": "escalated",
            "context": private,
            "facts": {"contact": private},
            "trace": [{"args": private}],
            "action_results": [{"text": private}],
        }
    )
    assert result == {"status": "escalated"}


def test_question_supported_route():
    result = decide_route(
        {"req_type": "вопрос", "priority": "средний"},
        {},
        rag_answer={"found": True, "sources": [{"chunk_id": "verified"}], "reason": "supported"},
    )
    assert result["required_action"] == "send_reply"
    assert result["route_reason"] == "ответ_по_источникам"
    assert result["validation_outcome"] == "ок:не_заявка"
