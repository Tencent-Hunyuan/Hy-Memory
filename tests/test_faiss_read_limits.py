"""A zero result budget must be respected even on a non-empty index."""

import pytest

pytest.importorskip("faiss")

from hy_memory.config import MemoryConfig
from hy_memory.data.vector_store_faiss import FaissVectorStore
from hy_memory.models.memory import MemoryLayer, MemoryNode


@pytest.mark.parametrize("operation", ["search", "list_by_user", "list_by_episode"])
async def test_zero_limit_returns_no_matches(tmp_path, operation):
    config = MemoryConfig.from_dict({
        "vector_store": {
            "provider": "faiss",
            "embedding_dims": 4,
            "persist_directory": str(tmp_path),
        },
    })
    store = FaissVectorStore(config)
    await store.initialize()
    try:
        vector = [1.0, 0.0, 0.0, 0.0]
        await store.upsert(MemoryNode(
            user_id="user", layer=MemoryLayer.L2_FACT, episode_id="ep",
            content="example", embedding=vector,
        ))
        read = getattr(store, operation)
        options = {
            "search": {"query_embedding": vector},
            "list_by_user": {},
            "list_by_episode": {"episode_ids": ["ep"]},
        }[operation]
        assert len(await read(user_id="user", limit=1, **options)) == 1
        assert await read(user_id="user", limit=0, **options) == []
    finally:
        await store.close()
