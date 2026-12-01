"""tag_index 清理：计数失败（-1 哨兵）不得被当成"没有引用"。

背景：`count_memories_with_tag` 的契约是「0 = 确实没有记忆再引用该 tag，
-1 = 计数失败（count 抛错，调用方应跳过清理）」。清理逻辑原先只判断
`remaining > 0`，于是 -1 落进"无引用"分支，把仍被其它记忆共享的 tag
embedding 一起删掉 —— 之后再没有别的路径会重建它，该 tag 的向量召回
永久缺失。
"""

import asyncio
import pytest

from hy_memory.pipelines._retrieval import tag_index


def run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


@pytest.fixture(autouse=True)
def _tag_index_on(monkeypatch):
    monkeypatch.setattr(tag_index.config, "TAG_INDEX_WRITE_ENABLED", True)


class _Store:
    def __init__(self, remaining):
        self.remaining = remaining
        self.deleted = []

    async def count_memories_with_tag(self, user_id, tag, isolation_key=""):
        return self.remaining

    async def delete_tag_embedding(self, user_id, tag):
        self.deleted.append(tag)
        return True


class _NotImplementedStore(_Store):
    async def count_memories_with_tag(self, user_id, tag, isolation_key=""):
        raise NotImplementedError


class TestCountFailureSkipsDelete:
    def test_count_failure_keeps_tag_embedding(self):
        store = _Store(-1)
        removed = run(tag_index.cleanup_tags_on_delete(store, "u1", ["travel"]))
        assert store.deleted == [], "计数失败时不得删除共享的 tag embedding"
        assert removed == 0

    def test_count_failure_keeps_every_tag(self):
        store = _Store(-1)
        removed = run(tag_index.cleanup_tags_on_delete(store, "u1", ["travel", "food"]))
        assert store.deleted == []
        assert removed == 0

    def test_not_implemented_backend_still_skips(self):
        store = _NotImplementedStore(-1)
        removed = run(tag_index.cleanup_tags_on_delete(store, "u1", ["travel"]))
        assert store.deleted == []
        assert removed == 0


class TestDeleteOnlyWhenUnreferenced:
    def test_zero_references_deletes(self):
        store = _Store(0)
        removed = run(tag_index.cleanup_tags_on_delete(store, "u1", ["travel"]))
        assert store.deleted == ["travel"]
        assert removed == 1

    def test_positive_references_keeps(self):
        store = _Store(3)
        removed = run(tag_index.cleanup_tags_on_delete(store, "u1", ["travel"]))
        assert store.deleted == []
        assert removed == 0

    def test_mixed_tags_delete_only_unreferenced(self):
        class _PerTag(_Store):
            async def count_memories_with_tag(self, user_id, tag, isolation_key=""):
                return {"travel": 0, "food": 2}[tag]

        store = _PerTag(None)
        removed = run(tag_index.cleanup_tags_on_delete(store, "u1", ["travel", "food"]))
        assert store.deleted == ["travel"]
        assert removed == 1
