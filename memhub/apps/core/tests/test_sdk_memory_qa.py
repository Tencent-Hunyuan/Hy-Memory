from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from pydantic import SecretStr

from one_memory.hy_sdk_types import HySdkMemoryRecord
from one_memory.memory_qa import MemoryAnswerError, _StreamingAnswerReader
from one_memory.model_probe import ModelProber
from one_memory.model_profiles import ModelProfileInput, ModelProfileStore
from one_memory.sdk_memory_qa import SdkMemoryAnswerer
from one_memory.secrets import InMemorySecretStore


def record(content: str = "用户偏好本地优先。") -> HySdkMemoryRecord:
    return HySdkMemoryRecord(
        memory_id="memory-1",
        content=content,
        layer="l2_fact",
        status="active",
        is_latest=True,
        user_id="local",
        agent_id="one-memory",
        source="cursor",
        gmt_created=1_790_000_000,
    )


class Client:
    def __init__(self) -> None:
        self.current = record()
        self.searches = 0

    def search(self, *_args, **_kwargs):
        self.searches += 1
        return {
            "scene": "normal",
            "memories": [{"memory_id": "memory-1", "score": 0.9}],
        }

    def get(self, memory_id):
        assert memory_id == "memory-1"
        return self.current.model_dump()


class Handle:
    def __init__(self, client: Client) -> None:
        self.value = client

    async def client(self):
        return self.value


class Profiles:
    @staticmethod
    def active(_secrets):
        return None


def test_bedrock_ask_after_prompted_probe_and_reload(tmp_path):
    db = tmp_path / "test.sqlite3"
    store = ModelProfileStore(db)
    secrets = InMemorySecretStore()
    profile = store.create(
        ModelProfileInput(
            name="Bedrock",
            provider_kind="bedrock",
            model="messages/us.anthropic.claude-example",
            api_key=SecretStr("fixture"),
            embedding_model="test",
            embedding_provider_kind="ollama",
            embedding_base_url="http://127.0.0.1:11434",
        ),
        secrets,
    )
    answer = '```json\n{"citations":["memory-1"],"answer":"本地优先"}\n```'

    def handle(request):
        if request.url.path == "/api/embed":
            return httpx.Response(200, json={"embeddings": [[1.0, 0.0]]})
        assert request.url.path == "/anthropic/v1/messages"
        assert request.headers["x-api-key"] == "fixture"
        payload = json.loads(request.content)
        if "memory_probe" in request.content.decode():
            text = '{"memory_probe":true}'
        else:
            assert '{"citations":[' in payload["system"] and '"answer":' in payload["system"]
            text = answer
        if payload["stream"]:
            events = [
                {"type": "content_block_delta", "delta": {"text": s}}
                for s in (text[:2], text[2:-1], text[-1:])
            ]
            events += [
                {"type": "message_delta", "delta": {"stop_reason": "end_turn"}},
                {"type": "message_stop"},
            ]
            return httpx.Response(
                200, content="".join(f"data: {json.dumps(e)}\n\n" for e in events)
            )
        return httpx.Response(200, json={"content": [{"text": text}], "stop_reason": "end_turn"})

    async def exercise():
        probe = await ModelProber(
            store=store, secrets=secrets, transport=httpx.MockTransport(handle)
        ).probe(profile.profile_id)
        assert probe.capabilities.model_available and not probe.capabilities.structured_output
        store.activate(profile.profile_id, secrets)
        client = SdkMemoryAnswerer(
            client_handle=Handle(Client()),
            profiles=ModelProfileStore(db),
            secrets=secrets,
            transport=httpx.MockTransport(handle),
        )
        regular = await client.answer("偏好是什么？")
        events = [e async for e in client.answer_stream("偏好是什么？")]
        assert regular.mode == events[-1]["mode"] == "generated"
        assert regular.answer == events[-1]["answer"] == "本地优先"
        assert regular.memories[0].memory_id == "memory-1"
        assert "".join(str(e["text"]) for e in events if e["type"] == "delta") == regular.answer

    asyncio.run(exercise())


def test_stream_rejects_extra_data_after_json_fence():
    reader = _StreamingAnswerReader(())
    reader.feed('```json\n{"citations":[],"answer":"none"}\n```trailing')
    with pytest.raises(MemoryAnswerError, match="invalid_model_output"):
        reader.finish()


def test_sdk_ask_uses_native_sdk_memory_without_governance_fields() -> None:
    client = Client()
    answer = asyncio.run(
        SdkMemoryAnswerer(
            client_handle=Handle(client),
            profiles=Profiles(),  # type: ignore[arg-type]
            secrets=object(),  # type: ignore[arg-type]
        ).answer("偏好是什么？")
    )

    assert answer.schema_version == 2
    assert answer.mode == "extractive"
    assert answer.memories[0].memory_id == "memory-1"
    assert answer.memories[0].content == "用户偏好本地优先。"
    body = answer.model_dump()
    assert "revision" not in str(body)
    assert "evidence_ids" not in str(body)
    assert "scopes" not in str(body)


def test_sdk_ask_revalidates_memory_before_returning_extract() -> None:
    client = Client()

    class ChangingProfiles:
        @staticmethod
        def active(_secrets):
            client.current = record("内容已变化")
            return None

    with pytest.raises(MemoryAnswerError, match="memory_answer_context_changed"):
        asyncio.run(
            SdkMemoryAnswerer(
                client_handle=Handle(client),
                profiles=ChangingProfiles(),  # type: ignore[arg-type]
                secrets=object(),  # type: ignore[arg-type]
            ).answer("偏好是什么？")
        )


def test_sdk_ask_propagates_sdk_search_failure_without_legacy_fallback() -> None:
    class Failed(Client):
        def search(self, *_args, **_kwargs):
            raise RuntimeError("sdk unavailable")

    with pytest.raises(RuntimeError, match="sdk unavailable"):
        asyncio.run(
            SdkMemoryAnswerer(
                client_handle=Handle(Failed()),
                profiles=Profiles(),  # type: ignore[arg-type]
                secrets=object(),  # type: ignore[arg-type]
            ).answer("偏好是什么？")
        )
