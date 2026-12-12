"""Strict operator commands: scopes, check outcomes and amounts are never editable."""

import re
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator


class FactPatch(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    service_code: str | None = Field(default=None, min_length=1, max_length=100)
    address: str | None = Field(default=None, min_length=1, max_length=500)
    district: str | None = Field(default=None, min_length=1, max_length=150)
    contact: str | None = Field(default=None, min_length=1, max_length=100)
    preferred_time: str | None = Field(default=None, min_length=1, max_length=200)
    quantity: int | None = Field(default=None, gt=0, le=9999)
    req_type: Literal["заявка", "вопрос", "жалоба", "спам"] | None = None
    priority: Literal["низкий", "средний", "высокий", "срочный"] | None = None

    @model_validator(mode="after")
    def explicit_values(self) -> "FactPatch":
        if any(
            getattr(self, name) is None
            for name in self.model_fields_set
            if name != "preferred_time"
        ):
            raise ValueError("patch_value_required")
        for name in self.model_fields_set:
            value = getattr(self, name)
            if isinstance(value, str) and not value.strip():
                raise ValueError("patch_value_required")
        if self.contact is not None and not 7 <= len(re.sub(r"\D", "", self.contact)) <= 15:
            raise ValueError("contact_requires_phone")
        # An edited address cannot retain an inferred district from the old address.
        if "address" in self.model_fields_set and "district" not in self.model_fields_set:
            raise ValueError("address_requires_district")
        return self


class OperatorDecision(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    decision: Literal["confirm", "edit", "reject", "return"]
    expected_version: int = Field(ge=1)
    patch: FactPatch | None = None
    reason: str = Field(min_length=1, max_length=1000)

    @model_validator(mode="after")
    def valid_command(self) -> "OperatorDecision":
        if not self.reason.strip():
            raise ValueError("reason_required")
        has_patch = self.patch is not None and bool(self.patch.model_fields_set)
        if (self.decision == "edit") != has_patch:
            raise ValueError("edit_requires_patch_only")
        return self


class EscalationCard(BaseModel):
    id: UUID
    request_id: str
    version: int
    state_schema_version: int
    status: str
    reason: str
    decision: str | None
    original_text: str
    history: list[dict[str, Any]]
    state: dict[str, Any]
    actions: list[dict[str, Any]]
