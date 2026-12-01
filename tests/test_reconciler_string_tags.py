"""reconcile 的 ADD 路径：标量 tags 不得被拆成单字符标签。

抽取结果的 `tags` 直接来自模型 JSON（`writer` 侧只做 `item.get("tags") or []`），
模型偶尔把它写成标量字符串。无候选时 reconcile 走「全部 ADD」，那里用
`list(meta.get("tags") or [])` 构造 ReconcileOp，于是 `"travel"` 变成
`['t', 'r', 'a', 'v', 'e', 'l']` 六个单字符标签，随后写进节点并进 tag 索引。

同文件解析 op 的地方本来就有 `if not isinstance(raw_tags, list): raw_tags =
[raw_tags]` 的保护，ADD 路径漏了。
"""

import asyncio

from hy_memory.agent.reconciler import MemoryReconciler
from hy_memory.config import MemoryConfig


def run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


class _EmptyStore:
    """没有任何候选：reconcile 直接走全部 ADD。"""

    async def search(self, **kwargs):
        return []

    async def keyword_search(self, **kwargs):
        return []

    async def get_by_ids(self, ids, **kwargs):
        return []

    async def get_embeddings(self, ids, **kwargs):
        return {}


class _Embed:
    async def embed_batch(self, texts, **kwargs):
        return [[0.1] * 8 for _ in texts]

    async def embed(self, text, **kwargs):
        return [0.1] * 8


def _ops(tags):
    rec = MemoryReconciler(MemoryConfig())
    rec._enable_search_query = False
    res = run(rec.reconcile(
        new_memories=["用户常去日本旅行"],
        user_id="u1",
        agent_id="default_agent",
        vector_store=_EmptyStore(),
        embed_service=_Embed(),
        new_memories_with_meta=[{"content": "用户常去日本旅行", "tags": tags}],
    ))
    assert res.success is True
    return res.ops


class TestAddOpTags:
    def test_string_tag_stays_one_tag(self):
        ops = _ops("travel")
        assert len(ops) == 1
        assert ops[0].tags == ["travel"], "标量 tags 被按字符拆开了"

    def test_list_tags_unchanged(self):
        ops = _ops(["travel", "japan"])
        assert ops[0].tags == ["travel", "japan"]

    def test_missing_tags(self):
        ops = _ops(None)
        assert ops[0].tags == []

    def test_empty_string_tag(self):
        ops = _ops("")
        assert ops[0].tags == []

    def test_tuple_tags_kept_as_list(self):
        ops = _ops(("travel", "japan"))
        assert ops[0].tags == ["travel", "japan"]
