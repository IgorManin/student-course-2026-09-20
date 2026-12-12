"""Single OpenAI Chat Completions adapter. HTTP transport has no automatic retries."""

from __future__ import annotations

import asyncio
import time
from typing import Any

import httpx
from pydantic import BaseModel, SecretStr

from app.core.llm.base import LLMError, LLMResult, tool_function


class OpenAIClient:
    def __init__(
        self,
        *,
        model: str,
        api_key: SecretStr,
        base_url: str,
        timeout: float,
        max_tokens: int,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.model = model
        self.timeout = timeout
        self.max_tokens = max_tokens
        self.http = httpx.AsyncClient(
            base_url=base_url.rstrip("/") + "/",
            timeout=timeout,
            transport=transport,
            headers={"Authorization": f"Bearer {api_key.get_secret_value()}"},
            follow_redirects=False,
        )

    async def aclose(self) -> None:
        await self.http.aclose()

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
    ) -> LLMResult:
        chosen = model or self.model
        # Structured extraction and read-only tool selection are separate modes.
        if stream or (tools is not None and (not tools or schema is not None)):
            raise LLMError("unsupported", attempted=False, model=chosen)
        payload: dict[str, Any] = {
            "model": chosen,
            "messages": messages,
            "temperature": temperature,
            "max_completion_tokens": max_tokens if max_tokens is not None else self.max_tokens,
        }
        if schema is not None:
            payload["response_format"] = {
                "type": "json_schema",
                "json_schema": {
                    "name": schema.__name__,
                    "strict": True,
                    "schema": schema.model_json_schema(),
                },
            }
        if tools is not None:
            payload["tools"] = tools
            payload["parallel_tool_calls"] = False
        started = time.monotonic()
        result: LLMResult | None = None
        try:
            async with asyncio.timeout(timeout or self.timeout):
                response = await self.http.post(
                    "chat/completions", json=payload, timeout=timeout or self.timeout
                )
            if response.status_code in (401, 403):
                raise LLMError("auth", model=chosen)
            if response.is_error:
                if response.status_code == 400:
                    try:
                        code = response.json().get("error", {}).get("code")
                    except (ValueError, AttributeError):
                        code = None
                    if code == "context_length_exceeded":
                        raise LLMError("context_limit", model=chosen)
                raise LLMError("provider_error", model=chosen)
            raw = response.json()
            usage = raw.get("usage") or {}
            result = LLMResult(
                model=raw.get("model") or chosen,
                tokens_in=usage.get("prompt_tokens"),
                tokens_out=usage.get("completion_tokens"),
                latency_ms=round((time.monotonic() - started) * 1000),
                raw=raw,
            )
            choice = raw["choices"][0]
            if choice.get("finish_reason") == "tool_calls" and tools is not None:
                calls = choice["message"].get("tool_calls")
                if not isinstance(calls, list) or not calls:
                    raise ValueError("missing_tool_calls")
                for proposal in calls:
                    tool_function(proposal)
                result.tool_calls = calls
                return result
            if choice.get("finish_reason") != "stop" or choice["message"].get("refusal"):
                raise LLMError("invalid_output", result=result, model=chosen)
            content = choice["message"]["content"]
            if not isinstance(content, str):
                raise ValueError("missing_content")
            if schema is not None:
                result.structured = schema.model_validate_json(content).model_dump()
            else:
                result.text = content
            return result
        except (httpx.TimeoutException, TimeoutError):
            raise LLMError("timeout", model=chosen) from None
        except httpx.HTTPError:
            raise LLMError("provider_error", model=chosen) from None
        except (ValueError, KeyError, TypeError, IndexError, AttributeError):
            raise LLMError("invalid_output", result=result, model=chosen) from None
