# -*- coding: utf-8 -*-
"""Chat search results must expose ``session_id`` alongside ``user_id`` and ``agent_id``.

``MemoryNode`` carries three isolation keys (``user_id``, ``agent_id``,
``session_id``). ``get()``, ``list_memories()``, and raw-layer search already
return ``session_id``, but ``BaseReadPipeline.read()`` and
``HyMemoryClient._public_search_views()`` dropped it from standard chat search
items.
"""

import pytest

from hy_memory.client import HyMemoryClient
from hy_memory.config import MemoryConfig
from hy_memory.models.memory import MemoryLayer, MemoryNode, MemoryStatus
from hy_memory.pipelines.base import ReadRequest
from hy_memory.pipelines.reader_base import BaseReadPipeline


class _StubEmbedService:
    async def embed(self, text: str, use_cache: bool = True):
        return [1.0, 0.0, 0.0, 0.0]

    async def embed_with_meta(self, text: str, use_cache: bool = True):
        return [1.0, 0.0, 0.0, 0.0], {}


class _StubVectorStore:
    def __init__(self, nodes):
        self._nodes = list(nodes)
        self._client = True

    async def initialize(self):
        return None

    async def search(self, *args, layers=None, **kwargs):
        allowed = set(layers) if layers else None
        out = []
        for node in self._nodes:
            if allowed is not None and node.layer not in allowed:
                continue
            out.append({"node_id": node.node_id, "node": node, "score": 0.92})
        return out

    async def keyword_search(self, *args, **kwargs):
        return []

    async def list_by_user(self, *args, **kwargs):
        return []

    async def get_by_ids(self, ids):
        by_id = {n.node_id: n for n in self._nodes}
        return [by_id[i] for i in ids if i in by_id]


def test_public_search_views_preserves_session_id():
    memories = [
        {
            "memory_id": "m1",
            "content": "Uses pnpm",
            "layer": "l2_fact",
            "score": 0.9,
            "user_id": "u1",
            "agent_id": "proj-1",
            "session_id": "sess-42",
        },
        {
            "memory_id": "m2",
            "content": "No session",
            "layer": "l2_fact",
            "score": 0.8,
            "user_id": "u1",
            "agent_id": "proj-1",
            "session_id": None,
        },
    ]

    public_items, _ = HyMemoryClient._public_search_views(
        memories,
        wanted_layers=None,
        lite_mode=False,
    )

    assert public_items[0]["session_id"] == "sess-42"
    assert public_items[1]["session_id"] == ""


@pytest.mark.asyncio
async def test_base_reader_and_public_views_carry_session_id():
    node = MemoryNode(
        node_id="mem-session-1",
        user_id="u1",
        agent_id="project:alpha",
        session_id="sess-99",
        layer=MemoryLayer.L2_FACT,
        content="Prefer running pytest with -q",
        status=MemoryStatus.ACTIVE,
        is_latest=True,
    )
    cfg = MemoryConfig()
    cfg.graph_store.enable = False
    cfg.recall.strength_enabled = False
    reader = BaseReadPipeline(
        config=cfg,
        embed_service=_StubEmbedService(),
        vector_store=_StubVectorStore([node]),
    )

    response = await reader.read(
        ReadRequest(
            query="pytest flags",
            user_ids=["u1"],
            agent_ids=["project:alpha"],
            limit=5,
            min_score=0.0,
            schema_limit=0,
            intention_limit=0,
        )
    )

    assert response.success is True
    assert len(response.memories) == 1
    assert response.memories[0]["session_id"] == "sess-99"

    public_items, _ = HyMemoryClient._public_search_views(
        response.memories,
        wanted_layers=None,
        lite_mode=False,
    )
    assert public_items[0]["user_id"] == "u1"
    assert public_items[0]["agent_id"] == "project:alpha"
    assert public_items[0]["session_id"] == "sess-99"
