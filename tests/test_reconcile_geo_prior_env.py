"""geo intent prior 的取值必须容忍空字符串 env，并尊重显式传入的 0.0。

`MEMORY_HYBRID_V2_GEO_INTENT_PRIOR` 是 reconcile 混合召回里给 GEO 意图候选的
先验分。它有两个入口：调用方配置对象上的 `geo_intent_prior`，以及环境变量。
两者都不该让 `float("")` 之类的东西把整条混合召回打断，也不该把"显式关掉
（0.0）"改成默认值。
"""

import pytest

from hy_memory.models.memory import MemoryNode
from hy_memory.pipelines._retrieval import reconcile_retrieval as rr
from hy_memory.pipelines._retrieval.reconcile_retrieval import (
    ReconcileHybridRetriever,
    ReconcileRetrievalConfig,
)

ENV = "MEMORY_HYBRID_V2_GEO_INTENT_PRIOR"


class _CfgWithPrior(ReconcileRetrievalConfig):
    """调用方自定义配置：带 geo_intent_prior，且可以显式设 0.0。"""

    geo_intent_prior: float = 0.0


def _one_node():
    node = MemoryNode(content="lives in Shanghai", user_id="u1")
    return {node.node_id: node}


async def _call(retriever):
    return await retriever._tag_and_entity_boosts(
        query_text="",  # 无实体 → 走 geo prior 那一支
        nodes_by_id=_one_node(),
        embed_service=None,
        graph_store=None,
        user_id="u1",
        agent_id=None,
    )


@pytest.fixture
def recorded(monkeypatch):
    calls = []

    def fake_apply(query_text, query_ents, nodes, tag_cos, prior=0.6):
        calls.append(prior)
        return dict(tag_cos)

    monkeypatch.setattr(rr, "apply_geo_intent_prior", fake_apply)
    return calls


async def test_empty_env_falls_back_to_the_default(monkeypatch, recorded):
    monkeypatch.setenv(ENV, "")

    tag_cos, entity_boost = await _call(ReconcileHybridRetriever())

    assert tag_cos == {}
    assert entity_boost == {}
    assert recorded == [0.6]


async def test_blank_env_falls_back_to_the_default(monkeypatch, recorded):
    monkeypatch.setenv(ENV, "   ")

    await _call(ReconcileHybridRetriever())

    assert recorded == [0.6]


async def test_non_numeric_env_falls_back_to_the_default(monkeypatch, recorded):
    monkeypatch.setenv(ENV, "auto")

    await _call(ReconcileHybridRetriever())

    assert recorded == [0.6]


async def test_a_valid_env_value_is_used(monkeypatch, recorded):
    monkeypatch.setenv(ENV, "0.25")

    await _call(ReconcileHybridRetriever())

    assert recorded == [0.25]


async def test_an_explicit_zero_prior_stays_disabled(monkeypatch, recorded):
    monkeypatch.delenv(ENV, raising=False)

    await _call(ReconcileHybridRetriever(_CfgWithPrior()))

    # prior=0 表示关闭，不该被环境变量或默认值顶掉
    assert recorded == []
