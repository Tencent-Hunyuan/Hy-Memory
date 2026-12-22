# -*- coding: utf-8 -*-
"""Session-filtered search must align its default agent_id with add() / writer.

``HyMemoryClient.add()`` and the writer pipeline default ``agent_id`` to
``"default_agent"`` (writing ``{user_id}::default_agent::{session_id}``), whereas
``BaseReadPipeline._build_isolation_params()`` fell back to ``"default"`` when
``session_ids`` was supplied without ``agent_ids``, producing an isolation key
that could never match default-agent writes.
"""

import pytest

from hy_memory.config import MemoryConfig, VectorStoreConfig
from hy_memory.data.vector_store_chroma import ChromaVectorStore
from hy_memory.models.memory import MemoryLayer, MemoryNode, MemoryStatus
from hy_memory.pipelines.base import ReadRequest
from hy_memory.pipelines.reader_base import BaseReadPipeline


class _StubEmbedService:
    async def embed(self, text: str, use_cache: bool = True):
        return [1.0, 0.0, 0.0, 0.0]

    async def embed_with_meta(self, text: str, use_cache: bool = True):
        return [1.0, 0.0, 0.0, 0.0], {}


def test_build_isolation_params_uses_default_agent_for_session_filter():
    cfg = MemoryConfig()
    cfg.graph_store.enable = False
    reader = BaseReadPipeline(config=cfg)

    params = reader._build_isolation_params(
        ReadRequest(query="q", user_ids=["u1"], session_ids=["s1"])
    )
    assert params["isolation_keys"] == ["u1::default_agent::s1"]

    explicit_agents = reader._build_isolation_params(
        ReadRequest(query="q", user_ids=["u1"], agent_ids=["proj-a"], session_ids=["s1"])
    )
    assert explicit_agents["isolation_keys"] == ["u1::proj-a::s1"]

    explicit_single = reader._build_isolation_params(
        ReadRequest(query="q", user_ids=["u1"], agent_id="proj-b", session_ids=["s1"])
    )
    assert explicit_single["isolation_keys"] == ["u1::proj-b::s1"]


@pytest.mark.asyncio
async def test_session_filtered_read_hits_default_agent_chroma_records(tmp_path):
    cfg = MemoryConfig()
    cfg.graph_store.enable = False
    cfg.recall.strength_enabled = False
    cfg.vector_store = VectorStoreConfig(
        provider="chroma",
        persist_directory=str(tmp_path / "chroma"),
        collection_name="test_session_isolation",
        embedding_dims=4,
    )
    store = ChromaVectorStore(cfg)
    await store.initialize()

    node_s1 = MemoryNode(
        node_id="mem-s1",
        user_id="u1",
        agent_id="default_agent",
        session_id="s1",
        layer=MemoryLayer.L2_FACT,
        content="Session s1 uses Vite",
        embedding=[1.0, 0.0, 0.0, 0.0],
        status=MemoryStatus.ACTIVE,
        is_latest=True,
    )
    node_s2 = MemoryNode(
        node_id="mem-s2",
        user_id="u1",
        agent_id="default_agent",
        session_id="s2",
        layer=MemoryLayer.L2_FACT,
        content="Session s2 uses Webpack",
        embedding=[1.0, 0.0, 0.0, 0.0],
        status=MemoryStatus.ACTIVE,
        is_latest=True,
    )
    await store.upsert(node_s1)
    await store.upsert(node_s2)

    reader = BaseReadPipeline(
        config=cfg,
        embed_service=_StubEmbedService(),
        vector_store=store,
    )
    response = await reader.read(
        ReadRequest(
            query="bundler",
            user_ids=["u1"],
            session_ids=["s1"],
            limit=5,
            min_score=0.0,
            schema_limit=0,
            intention_limit=0,
        )
    )

    assert response.success is True
    assert [m["memory_id"] for m in response.memories] == ["mem-s1"]
