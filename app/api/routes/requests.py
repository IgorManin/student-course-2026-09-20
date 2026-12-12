"""Ручки приёма и чтения обращения (M1.4, M1.7, M1.8).

Роуты только валидируют вход схемой и делегируют в сервис — ни доступа к БД,
ни бизнес-логики, ни try/except по месту.
"""

from __future__ import annotations

import hashlib
from typing import Annotated

from fastapi import APIRouter, Depends, Header, Response, status

from app.api.deps import IntakeServiceDep, ReadServiceDep
from app.core.security import Operator, require_api_key, require_operator
from app.schemas.request import RequestCreate, RequestOut

router = APIRouter(tags=["requests"])


@router.post(
    "/requests",
    response_model=RequestOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_api_key)],
)
async def create_request(
    payload: RequestCreate,
    service: IntakeServiceDep,
    response: Response,
    x_conversation_id: Annotated[str | None, Header(min_length=1, max_length=128)] = None,
    x_api_key: Annotated[str, Header()] = "",
) -> RequestOut:
    # Only the authenticated channel adapter may set this header; it must strip
    # end-user supplied values. A dialogue is not a private-KB identity.
    thread = None
    if x_conversation_id:
        thread = (
            "adapter:"
            + hashlib.sha256(
                f"{x_api_key}:{payload.channel.value}:{x_conversation_id}".encode()
            ).hexdigest()
        )
    result = await service.accept(payload, trusted_thread=thread)
    response.status_code = status.HTTP_201_CREATED if result.is_new else status.HTTP_200_OK
    return RequestOut.model_validate(result.request).model_copy(
        update={"event_id": result.event_id}
    )


@router.get(
    "/requests/{request_id}",
    response_model=RequestOut,
)
async def get_request(
    request_id: str,
    service: ReadServiceDep,
    operator: Annotated[Operator, Depends(require_operator)],
) -> RequestOut:
    operator.authorize(request_id)
    obj = await service.get(request_id)
    return RequestOut.model_validate(obj)
