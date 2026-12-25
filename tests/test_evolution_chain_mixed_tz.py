# -*- coding: utf-8 -*-
"""
演化链排序必须能处理「aware 与 naive 混在一条链上」。

`memory_at` 不只一处来源：HTTP 接口用 `datetime.fromisoformat` 解析请求里的
时间串（带 Z 的 ISO 串在 3.11+ 得到 aware datetime），而 `__post_init__` 填的
`gmt_created` 是本机 naive 时间。同一条链上既有带时区的节点、又有只靠
`gmt_created` 定时的节点时，直接比较两种 datetime 会抛
`TypeError: can't compare offset-naive and offset-aware datetimes`；调用方
（reconciler 的批量链回溯）把异常吞掉后整批降级成「每个命中自成一链」，
演化链去重随之失效。本文件把这条边界锁死。
"""

import asyncio
from datetime import datetime, timedelta, timezone

from hy_memory.models.memory import MemoryNode, MemoryStatus
from hy_memory.pipelines._retrieval.evolution import (
    _order_chain,
    trace_full_chains,
)


def run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def _node(node_id, *, memory_at=None, gmt_created=None, is_latest=False,
          supersedes=None, superseded_by=None):
    node = MemoryNode(
        node_id=node_id,
        content=f"content of {node_id}",
        memory_at=memory_at,
        is_latest=is_latest,
        status=MemoryStatus.ACTIVE,
        user_id="u1",
        supersedes=list(supersedes or []),
        superseded_by=list(superseded_by or []),
    )
    if gmt_created is not None:
        node.gmt_created = gmt_created
        node.valid_from = gmt_created
    return node


def test_order_chain_mixes_an_aware_memory_at_with_a_naive_gmt_created():
    head = _node("head", is_latest=True, gmt_created=datetime(2026, 2, 1, 9, 0))
    aware = _node(
        "aware",
        memory_at=datetime(2026, 1, 1, 9, 0, tzinfo=timezone.utc),
    )
    naive = _node("naive", memory_at=datetime(2026, 3, 1, 9, 0))

    ordered = _order_chain([aware, naive, head])

    # 链头永远在 [0]；其余按时间倒序，两种 datetime 混排也不抛 TypeError
    assert [n.node_id for n in ordered] == ["head", "naive", "aware"]


def test_order_chain_keeps_the_missing_time_last():
    newer = _node(
        "newer",
        memory_at=datetime(2026, 6, 1, 9, 0, tzinfo=timezone.utc),
        is_latest=True,
    )
    older = _node(
        "older",
        memory_at=datetime(2026, 1, 1, 9, 0, tzinfo=timezone.utc) - timedelta(days=1),
    )
    undated = MemoryNode(
        node_id="undated",
        content="content of undated",
        status=MemoryStatus.ACTIVE,
        user_id="u1",
    )
    undated.gmt_created = None
    undated.valid_from = None

    ordered = _order_chain([older, undated, newer])

    # 没有任何时间的节点仍排在最后（原来 datetime.min 兜底的次序）
    assert [n.node_id for n in ordered] == ["newer", "older", "undated"]


def test_trace_full_chains_survives_mixed_timestamps():
    head = _node("head", is_latest=True, gmt_created=datetime(2026, 2, 1, 9, 0),
                 supersedes=["body"])
    body = _node(
        "body",
        memory_at=datetime(2026, 1, 1, 9, 0, tzinfo=timezone.utc),
        supersedes=["ancestor"],
        superseded_by=["head"],
    )
    ancestor = _node("ancestor", gmt_created=datetime(2025, 6, 1, 9, 0),
                     superseded_by=["body"])

    class _Store:
        async def get_by_ids(self, ids):
            known = {"head": head, "body": body, "ancestor": ancestor}
            return [known[i] for i in ids if i in known]

    chains = run(trace_full_chains(_Store(), [body]))

    assert [n.node_id for n in chains["body"]] == ["head", "body", "ancestor"]
