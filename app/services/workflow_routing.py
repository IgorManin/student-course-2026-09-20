"""Code-owned routes for requests, clarification and knowledge questions."""

from typing import Any, Literal, TypedDict

from app.services.dialogue import MAX_CLARIFY_ROUNDS
from app.services.t01_components import CLARIFIABLE_UNITS, decide


class Route(TypedDict):
    route_decision: str
    route_reason: str
    validation_outcome: str
    validation_reason: str
    required_action: Literal[
        "create_ticket", "send_reply", "clarify", "reject", "escalate", "schedule_slot"
    ]


def decide_route(
    classification: dict[str, Any],
    checks: dict[str, Any],
    *,
    guardrail_reason: str | None = None,
    classification_error: str | None = None,
    rag_answer: dict[str, Any] | None = None,
    rag_error: str | None = None,
    missing: list[str] | None = None,
    round_count: int = 0,
    clarification_reasons: list[str] | None = None,
    silence_expired: bool = False,
    regulation_confirmed: bool = True,
) -> Route:
    # Volume is client-resolvable only after a usable unit price was obtained (§9).
    price = checks.get("check_price", {})
    clarification_reasons = [
        r
        for r in (clarification_reasons or [])
        if r != "объём"
        or (price.get("status") == "ok" and price.get("data", {}).get("unit") in CLARIFIABLE_UNITS)
    ]
    kind = classification.get("req_type")
    action: Literal[
        "create_ticket", "send_reply", "clarify", "reject", "escalate", "schedule_slot"
    ] = "escalate"
    decision, reason, outcome = "эскалация", "тип_не_подтверждён", "данных_нет"
    diagnostic = classification_error
    if kind == "спам":
        decision, reason, outcome, action = "reject", "спам", "спам", "reject"
    elif guardrail_reason:
        reason = "guardrail:" + guardrail_reason
    elif kind == "жалоба":
        reason, outcome = "жалоба", "ок:не_заявка"
    elif kind is None or classification.get("priority") is None:
        pass
    elif kind == "вопрос":
        reason = "ответ_не_подтверждён"
        diagnostic = rag_error or (rag_answer or {}).get("reason", "no_evidence")
        if not rag_error and rag_answer and rag_answer.get("found") and rag_answer.get("sources"):
            decision, reason, outcome, action = (
                "авто",
                "ответ_по_источникам",
                "ок:не_заявка",
                "send_reply",
            )
            diagnostic = "supported"
    elif kind == "заявка":
        reason = decide(checks)
        if reason == "вне_зоны":
            outcome = "правило_не_выполнено:вне_зоны"
        elif reason == "нет_в_прайсе":
            outcome = "данных_нет:нет_в_прайсе"
        elif reason == "сумма_выше_порога":
            outcome = "ок:сумма_выше_порога"
        elif missing or clarification_reasons:
            outcome = "need_info"
            if silence_expired:
                reason = "молчание"
            elif round_count >= MAX_CLARIFY_ROUNDS:
                reason = "лимит_кругов"
            else:
                decision, action = "уточнение", "clarify"
                reason = (
                    "нет_поля:" + missing[0]
                    if missing
                    else "уточнить:" + (clarification_reasons or [])[0]
                )
        elif reason == "ок" and not regulation_confirmed:
            reason = "проверка_недоступна:регламент"
        elif reason == "ок":
            decision, outcome, action = "авто", "ок", "create_ticket"
        else:
            unavailable = next(
                (
                    label
                    for name, label in (("check_zone", "зона"), ("check_price", "прайс"))
                    if checks.get(name, {}).get("status") != "ok"
                ),
                "сумма",
            )
            reason = "проверка_недоступна:" + unavailable
    if reason in ("вне_зоны", "нет_в_прайсе", "сумма_выше_порога") and (
        missing or clarification_reasons
    ):
        diagnostic = ";".join(
            [
                reason,
                *("нет_поля:" + field for field in (missing or [])),
                *("уточнить:" + item for item in clarification_reasons),
            ]
        )
    return Route(
        route_decision=decision,
        route_reason=reason,
        validation_outcome=outcome,
        validation_reason=diagnostic or reason,
        required_action=action,
    )


def classification_branch(state: dict[str, Any]) -> Literal["extract", "retrieve", "route"]:
    labels = state.get("classification", {})
    if (
        labels.get("req_type") in ("заявка", "вопрос")
        and labels.get("priority") is not None
        and not state.get("guardrail_reason")
        and not state.get("classification_error")
    ):
        return "extract" if labels["req_type"] == "заявка" else "retrieve"
    return "route"
