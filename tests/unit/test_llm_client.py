import json

import httpx
import pytest
from pydantic import SecretStr

from app.core.llm.base import LLMError
from app.core.llm.openai import OpenAIClient
from app.services.answering import EvidenceDecision


def adapter(handler):
    return OpenAIClient(
        model="test-model",
        api_key=SecretStr("test-key"),
        base_url="https://provider.test/v1",
        timeout=1,
        max_tokens=50,
        transport=httpx.MockTransport(handler),
    )


def body(content, usage=True):
    result = {
        "model": "test-model",
        "choices": [{"finish_reason": "stop", "message": {"content": content}}],
    }
    if usage:
        result["usage"] = {"prompt_tokens": 100, "completion_tokens": 20}
    return result


async def test_schema_mode_and_usage():
    requests = []

    def respond(request):
        requests.append(json.loads(request.content))
        return httpx.Response(200, json=body('{"decision":"no_evidence","evidence":[]}'))

    client = adapter(respond)
    try:
        result = await client.complete(
            [{"role": "user", "content": "question"}], schema=EvidenceDecision
        )
        assert result.text is None and result.tool_calls == []
        assert result.structured == {"decision": "no_evidence", "evidence": []}
        assert (result.tokens_in, result.tokens_out) == (100, 20)
        assert requests[0]["response_format"]["json_schema"]["strict"] is True
        assert requests[0]["max_completion_tokens"] == 50
        assert len(requests) == 1
    finally:
        await client.aclose()


@pytest.mark.parametrize("content", ["not json", '{"decision":"supported"}'])
async def test_invalid_output_preserves_usage(content):
    client = adapter(lambda request: httpx.Response(200, json=body(content)))
    try:
        with pytest.raises(LLMError) as failure:
            await client.complete([], schema=EvidenceDecision)
        assert failure.value.reason == "invalid_output"
        assert failure.value.result.tokens_in == 100
        assert failure.value.result.raw
    finally:
        await client.aclose()


@pytest.mark.parametrize(
    "code,reason", [(401, "auth"), (429, "provider_error"), (500, "provider_error")]
)
async def test_provider_errors_no_retry(code, reason):
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(code, json={"error": {"message": "private upstream diagnostic"}})

    client = adapter(respond)
    try:
        with pytest.raises(LLMError) as failure:
            await client.complete([])
        assert str(failure.value) == reason
        assert failure.value.attempted
        assert len(requests) == 1
    finally:
        await client.aclose()


async def test_timeout_and_unsupported():
    requests = []

    def respond(request):
        requests.append(request)
        raise httpx.ReadTimeout("private diagnostic")

    client = adapter(respond)
    try:
        for options in ({"stream": True}, {"tools": []}, {"tools": [], "schema": EvidenceDecision}):
            with pytest.raises(LLMError) as failure:
                await client.complete([], **options)
            assert failure.value.reason == "unsupported" and not failure.value.attempted
        assert requests == []
        with pytest.raises(LLMError, match="timeout"):
            await client.complete([])
        assert len(requests) == 1
    finally:
        await client.aclose()


async def test_text_mode_without_usage():
    client = adapter(lambda request: httpx.Response(200, json=body("Hello", usage=False)))
    try:
        result = await client.complete([])
        assert result.text == "Hello" and result.structured is None and result.tokens_in is None
    finally:
        await client.aclose()


@pytest.mark.parametrize("raw", [[], None, {"usage": []}, {"choices": [None]}])
async def test_malformed_provider_envelope(raw):
    client = adapter(lambda request: httpx.Response(200, json=raw))
    try:
        with pytest.raises(LLMError, match="invalid_output"):
            await client.complete([], schema=EvidenceDecision)
    finally:
        await client.aclose()


async def test_context_limit_is_typed():
    client = adapter(
        lambda request: httpx.Response(
            400, json={"error": {"code": "context_length_exceeded", "message": "private"}}
        )
    )
    try:
        with pytest.raises(LLMError, match="context_limit"):
            await client.complete([])
    finally:
        await client.aclose()


async def test_tool_call_transport():
    seen = []
    calls = [
        {
            "id": "call1",
            "type": "function",
            "function": {"name": "check_zone", "arguments": '{"district":"Приморский"}'},
        }
    ]

    def respond(request):
        seen.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "model": "test-model",
                "choices": [
                    {
                        "finish_reason": "tool_calls",
                        "message": {"content": None, "tool_calls": calls},
                    }
                ],
            },
        )

    client = adapter(respond)
    try:
        tools = [{"type": "function", "function": {"name": "check_zone"}}]
        result = await client.complete([{"role": "user", "content": "check"}], tools=tools)
        assert result.tool_calls == calls and result.text is None
        assert seen[0]["tools"] == tools and seen[0]["parallel_tool_calls"] is False
        assert "response_format" not in seen[0]
    finally:
        await client.aclose()


@pytest.mark.parametrize(
    "call",
    [
        None,
        {"function": None},
        {},
        {"function": []},
        {"function": {"arguments": "{}"}},
        {"function": {"name": "check_zone", "arguments": {}}},
        {"function": {"name": "check_zone", "arguments": "{"}},
        {"function": {"name": "check_zone", "arguments": "[]"}},
    ],
)
async def test_malformed_tool_transport_preserves_usage(call):
    raw = body(None)
    raw["choices"][0]["finish_reason"] = "tool_calls"
    raw["choices"][0]["message"]["tool_calls"] = [call]
    client = adapter(lambda request: httpx.Response(200, json=raw))
    try:
        with pytest.raises(LLMError, match="invalid_output") as failure:
            await client.complete([], tools=[{"type": "function"}])
        assert failure.value.result.tokens_in == 100
        assert failure.value.result.tokens_out == 20
    finally:
        await client.aclose()
