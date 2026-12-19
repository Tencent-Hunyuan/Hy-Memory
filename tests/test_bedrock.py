"""Exercise both Bedrock endpoints through the SDK's real HTTP client."""

import json

import httpx
import pytest

from hy_memory.agent.llm_provider import LLMProvider
from hy_memory.config import LLMConfig, MemoryConfig


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["bedrock-key", ""])
@pytest.mark.parametrize(("provider", "service", "url", "model"), [
    ("bedrock", "bedrock", "https://bedrock-runtime.us-west-2.amazonaws.com/openai/v1", "openai.gpt-oss-20b-1:0"),
    ("bedrock_mantle", "bedrock-mantle", "https://bedrock-mantle.us-west-2.api.aws/v1", "openai.gpt-oss-20b"),
])
async def test_bedrock(monkeypatch, provider, service, url, model, key):
    if not key:
        pytest.importorskip("botocore")
    for name in ("API_KEY", "BASE_URL", "MODEL", "OUTPUT_TOKEN_PARAMETER"):
        monkeypatch.delenv(f"MEMORY_LLM_{name}", raising=False)
    monkeypatch.setenv("MEMORY_LLM_PROVIDER", provider)
    monkeypatch.setenv("AWS_REGION", "us-west-2")
    monkeypatch.setenv("AWS_BEARER_TOKEN_BEDROCK", key)
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    monkeypatch.delenv("AWS_DEFAULT_PROFILE", raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "test-access")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "test-secret")
    monkeypatch.setenv("AWS_SESSION_TOKEN", "test-session")
    monkeypatch.setenv("OPENAI_API_KEY", "must-not-use")
    monkeypatch.setenv("LLM_BASE_URL", "https://example.com")
    calls = []

    def respond(request):
        calls.append(request)
        content = "<reasoning>test</reasoning>\n\nok" if provider == "bedrock" else "ok"
        return httpx.Response(200, json={
            "id": "test", "object": "chat.completion", "created": 1, "model": model,
            "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": content}}],
        })

    cfg = MemoryConfig()
    cfg.llm = LLMConfig(max_retries=1)
    cfg.http_transport_factory = lambda: httpx.MockTransport(respond)
    llm = LLMProvider(cfg)
    try:
        result = await llm.complete("你好", max_tokens=123)
        assert result.content == "ok"
        if provider == "bedrock":
            assert result.reasoning_content == "test"
    finally:
        await llm.close()
    [request] = calls
    assert str(request.url) == f"{url}/chat/completions"
    body = json.loads(request.content)
    assert body["model"] == model
    assert body["max_completion_tokens"] == 123 and "max_tokens" not in body
    if key:
        assert request.headers["authorization"] == f"Bearer {key}"
    else:
        assert f"/us-west-2/{service}/aws4_request" in request.headers["authorization"]
        assert request.headers["x-amz-security-token"] == "test-session"


@pytest.mark.asyncio
@pytest.mark.parametrize("prefix", ["", "responses/"])
async def test_mantle_hosted_responses_use_openai_path(prefix):
    from hy_bedrock.transport import AsyncBedrockTransport

    base = "https://bedrock-mantle.us-east-1.api.aws/v1"

    def handle(request):
        assert request.url.path == "/openai/v1/responses"
        assert json.loads(request.content) == {"model": "openai.gpt-5.4", "input": "hi", "store": False}
        return httpx.Response(200, json={"output": []})

    adapter = AsyncBedrockTransport(base, iam=False, inner=httpx.MockTransport(handle))
    async with httpx.AsyncClient(transport=adapter) as client:
        response = await client.post(
            f"{base}/responses", headers={"Authorization": "Bearer fixture"},
            json={"model": prefix + "openai.gpt-5.4", "input": "hi", "store": True},
        )
        assert response.json() == {"output": []}


def test_bedrock_refuses_mismatched_or_untrusted_hosts():
    for url in ("https://example.com/v1", "https://bedrock-mantle.us-east-1.api.aws/v1"):
        with pytest.raises(ValueError, match="regional AWS"):
            LLMConfig(provider="bedrock", base_url=url)


@pytest.mark.asyncio
async def test_messages_stream_is_incremental_and_releases_its_client():
    def respond(request: httpx.Request):
        assert request.url.path == "/anthropic/v1/messages"
        assert request.headers["x-api-key"] == "example"
        assert "authorization" not in request.headers
        payload = json.loads(request.content)
        assert payload["model"] == "anthropic.claude-example" and payload["stream"]
        lines = [
            {"type": "content_block_delta", "delta": {"type": "text_delta", "text": text}}
            for text in ("A", "B")
        ]
        lines.append({"type": "message_delta", "delta": {"stop_reason": "end_turn"}})
        lines.append({"type": "message_stop"})
        return httpx.Response(200, content="".join(f"data: {json.dumps(x)}\n\n" for x in lines))

    cfg = MemoryConfig()
    cfg.llm = LLMConfig(
        provider="bedrock_mantle", api_key="example", model="messages/anthropic.claude-example"
    )
    cfg.http_transport_factory = lambda: httpx.MockTransport(respond)
    llm = LLMProvider(cfg)
    try:
        deltas = [
            chunk.choices[0].delta.content
            async for chunk in llm.stream_messages([{"role": "user", "content": "test"}])
            if chunk.choices and chunk.choices[0].delta.content
        ]
        assert deltas == ["A", "B"]
        assert not any(llm._client_users.values())
    finally:
        await llm.close()
