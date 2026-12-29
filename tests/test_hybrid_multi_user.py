"""Multi-user hybrid recall with local Qdrant and deterministic sparse vectors."""

from pathlib import Path

import pytest

from hy_memory.config import MemoryConfig, VectorStoreConfig
from hy_memory.data.vector_store_qdrant import QdrantVectorStore
from hy_memory.models.memory import MemoryLayer, MemoryNode
from hy_memory.pipelines._retrieval import bm25_fastembed
from hy_memory.pipelines.base import ReadRequest
from hy_memory.pipelines.reader_hybrid import HybridReadPipeline


@pytest.mark.asyncio
@pytest.mark.parametrize("episode", [False, True], ids=["fact", "session_episode"])
async def test_hybrid_keyword_recall_uses_all_requested_users(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, episode: bool,
) -> None:
    pytest.importorskip("qdrant_client")
    monkeypatch.setattr(bm25_fastembed, "is_available", lambda: True)
    monkeypatch.setattr(
        bm25_fastembed, "encode_doc",
        lambda text: ([1], [2.0 if "target" in text else 4.0]),
    )
    monkeypatch.setattr(bm25_fastembed, "encode_query", lambda text: ([1], [1.0]))

    config = MemoryConfig()
    config.vector_store = VectorStoreConfig(
        provider="qdrant", host="", persist_directory=str(tmp_path), embedding_dims=2,
    )
    config.recall.session_episode_context_enabled = episode
    config.recall.session_episode_limit = 1
    store = QdrantVectorStore(config)
    await store.initialize()
    try:
        # The opposite dense vector makes every hit keyword-only. Out-of-scope
        # documents score higher, so filtering after the episode limit loses the hit.
        await store.upsert_batch([
            MemoryNode(
                node_id=node_id, user_id=user, agent_id=agent, source=source,
                layer=MemoryLayer.L3_SUMMARY if episode else MemoryLayer.L2_FACT,
                custom={"summary_kind": "session_episode"} if episode else {},
                content=f"orchard {node_id}", embedding=[-1.0, 0.0],
            )
            for node_id, user, agent, source in [
                ("target", "u2", "a1", "editor"),
                ("other-user", "u3", "a1", "editor"),
                ("other-agent", "u2", "a2", "editor"),
                ("other-source", "u2", "a1", "shell"),
            ]
        ])
        reader = HybridReadPipeline(config, vector_store=store)
        await reader.initialize()
        for scope in (
            {"user_ids": ["u1", "u2"]},
            {"user_ids": ["u2", "u1"]},
            {"user_id": "u2"},
            {"user_ids": ["u2"], "user_id": "u3"},
        ):
            result = await reader.read(ReadRequest(
                query="orchard", query_embedding=[1.0, 0.0], min_score=0.0,
                agent_ids=["a1"], include_sources=["editor"], **scope,
            ))
            assert result.success, result.error_message
            assert [m["memory_id"] for m in result.memories] == ["target"], scope
    finally:
        await store.close()
