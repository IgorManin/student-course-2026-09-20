from __future__ import annotations

from typing import Any, Literal, Protocol

from pydantic import BaseModel, Field


class LLMResult(BaseModel):
    text: str | None = None
    structured: dict[str, Any] | None = None
    tool_calls: list[dict[str, Any]] = Field(default_factory=list)
    tokens_in: int | None = Field(default=None, ge=0)
    tokens_out: int | None = Field(default=None, ge=0)
    model: str
    latency_ms: int = Field(ge=0)
    cache_hit: bool | None = None
    raw: dict[str, Any] = Field(default_factory=dict, repr=False)


ErrorReason = Literal[
    "timeout", "provider_error", "auth", "unsupported", "context_limit", "invalid_output"
]


class LLMError(RuntimeError):
    def __init__(
        self,
        reason: ErrorReason,
        *,
        result: LLMResult | None = None,
        attempted: bool = True,
        model: str | None = None,
    ) -> None:
        super().__init__(reason)
        self.reason = reason
        self.result = result
        self.attempted = attempted
        self.model = model


class LLMClient(Protocol):
    async def complete(
        self,
        messages: list[dict[str, str]],
        *,
        schema: type[BaseModel] | None = None,
        tools: list[dict[str, Any]] | None = None,
        temperature: float = 0,
        model: str | None = None,
        max_tokens: int | None = None,
        timeout: float | None = None,  # noqa: ASYNC109 — stable M2 contract
        stream: bool = False,
    ) -> LLMResult: ...
