"""JWT-scoped M6.9 API. Decision receipts survive graph/process failures."""

from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends

from app.core.llm.base import LLMClient
from app.core.llm.factory import get_llm_client
from app.core.security import Operator, require_operator
from app.schemas.operator import EscalationCard, OperatorDecision
from app.services.operator_decisions import get_escalation, resolve_escalation

router = APIRouter(prefix="/escalations", tags=["operator"])
OperatorDep = Annotated[Operator, Depends(require_operator)]


@router.get("/{escalation_id}", response_model=EscalationCard)
async def read_card(escalation_id: UUID, operator: OperatorDep) -> EscalationCard:
    return await get_escalation(escalation_id, operator)


@router.post("/{escalation_id}/resolve")
async def resolve(
    escalation_id: UUID,
    command: OperatorDecision,
    operator: OperatorDep,
    client: Annotated[LLMClient, Depends(get_llm_client)],
) -> dict[str, Any]:
    return await resolve_escalation(escalation_id, command, operator=operator, client=client)
