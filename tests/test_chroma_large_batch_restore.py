"""A user backup may exceed Chroma's per-request batch size."""

import uuid

import pytest

from hy_memory.client import HyMemoryClient
from hy_memory.config import MemoryConfig
from hy_memory.data.vector_store_chroma import ChromaVectorStore
from hy_memory.models.memory import MemoryLayer, MemoryNode


async def _make_store(tmp_path, name):
    config = MemoryConfig.from_dict({"vector_store": {
        "provider": "chroma",
        "collection_name": f"restore_{name}_{uuid.uuid4().hex[:6]}",
        "persist_directory": str(tmp_path / name),
        "embedding_dims": 4,
    }})
    store = ChromaVectorStore(config)
    await store.initialize()
    client = HyMemoryClient.__new__(HyMemoryClient)
    client._config = config
    client._vector_store = store
    return client, store


@pytest.mark.asyncio
async def test_large_user_backup_restores_into_chroma(tmp_path):
    source, source_store = await _make_store(tmp_path, "source")
    target, target_store = await _make_store(tmp_path, "target")
    try:
        max_batch = target_store._client.get_max_batch_size()
        count = max_batch + 1
        nodes = [
            MemoryNode(
                user_id="u1", agent_id="a1", session_id="s1",
                layer=MemoryLayer.L2_FACT, content=f"Memory {i}",
                embedding=[1.0, 0.0, 0.0, 0.0],
            )
            for i in range(count)
        ]
        # Simulate memories accumulated over many normal writes.
        for offset in range(0, count, min(max_batch, 512)):
            await source_store.upsert_batch(nodes[offset:offset + min(max_batch, 512)])

        snapshot = await HyMemoryClient.async_export_user_memories.__wrapped__(
            source, "u1",
        )
        assert snapshot["count"] == count

        result = await HyMemoryClient.async_import_user_memories.__wrapped__(
            target, "u1", snapshot["nodes"],
        )
        assert result["success"] is True, result
        assert result["imported_count"] == count
        restored = await HyMemoryClient.async_export_user_memories.__wrapped__(
            target, "u1",
        )
        assert restored["count"] == count
        assert {node["node_id"]: node["content"] for node in restored["nodes"]} == {
            node["node_id"]: node["content"] for node in snapshot["nodes"]
        }
    finally:
        await source_store.close()
        await target_store.close()

@pytest.mark.asyncio
async def test_later_chunk_failure_rolls_back_an_empty_target_and_allows_retry(
    tmp_path, monkeypatch,
):
    source, source_store = await _make_store(tmp_path, "source")
    target, target_store = await _make_store(tmp_path, "target")
    try:
        nodes = [
            MemoryNode(
                user_id="u1", agent_id="a1", session_id="s1",
                layer=MemoryLayer.L2_FACT, content=f"Memory {i}",
                embedding=[1.0, 0.0, 0.0, 0.0],
            )
            for i in range(3)
        ]
        await source_store.upsert_batch(nodes)
        snapshot = await HyMemoryClient.async_export_user_memories.__wrapped__(
            source, "u1",
        )
        marker = MemoryNode(
            user_id="other", agent_id="a1", session_id="s1",
            layer=MemoryLayer.L2_FACT, content="Unrelated memory",
            embedding=[0.0, 1.0, 0.0, 0.0],
        )
        await target_store.upsert(marker)

        collection_type = type(target_store._collection)
        original_upsert = collection_type.upsert
        counts = []

        def fail_second_chunk(collection, **kwargs):
            if collection is target_store._collection and counts:
                raise RuntimeError("simulated second-chunk failure")
            original_upsert(collection, **kwargs)
            if collection is target_store._collection:
                counts.append(collection.count())

        # Lower the advertised limit only for this failure-path test. The
        # boundary test above uses the real backend limit.
        with monkeypatch.context() as patch:
            patch.setattr(target_store._client, "get_max_batch_size", lambda: 2)
            patch.setattr(collection_type, "upsert", fail_second_chunk)
            result = await HyMemoryClient.async_import_user_memories.__wrapped__(
                target, "u1", snapshot["nodes"],
            )

        assert counts == [3]  # Unrelated marker plus two committed records.
        assert result["success"] is False
        assert result["imported_count"] == 0
        assert "simulated second-chunk failure" in result["error_message"]

        empty = await HyMemoryClient.async_export_user_memories.__wrapped__(
            target, "u1",
        )
        other = await HyMemoryClient.async_export_user_memories.__wrapped__(
            target, "other",
        )
        assert empty["count"] == 0
        assert [node["node_id"] for node in other["nodes"]] == [marker.node_id]

        with monkeypatch.context() as patch:
            patch.setattr(target_store._client, "get_max_batch_size", lambda: 2)
            retried = await HyMemoryClient.async_import_user_memories.__wrapped__(
                target, "u1", snapshot["nodes"],
            )
        assert retried["success"] is True
        assert retried["imported_count"] == 3
        restored = await HyMemoryClient.async_export_user_memories.__wrapped__(
            target, "u1",
        )
        assert {node["node_id"] for node in restored["nodes"]} == {
            node.node_id for node in nodes
        }
    finally:
        await source_store.close()
        await target_store.close()
