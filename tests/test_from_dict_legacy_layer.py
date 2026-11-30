"""旧层名 payload 经 MemoryNode.from_dict 后必须仍落在同一个语义层。

MemoryLayer 为 v2 → v3 重编号保留了别名（l6_identity = l4_identity 等），
`MemoryLayer.from_string` 负责把旧编号映射到新编号。payload 解码路径
（vector_store_base._payload_to_node、图节点回读、clone 快照）也会拿到旧编号，
必须走同一套兼容规则，否则老数据会被静默降级成 L1 RAW。
"""

import pytest

from hy_memory.data.vector_store_base import VectorStoreBase
from hy_memory.models.memory import MemoryLayer, MemoryNode


LEGACY_LAYERS = [
    # v2 → v3 重编号
    ("l6_identity", MemoryLayer.L4_IDENTITY),
    ("l4_knowledge", MemoryLayer.L5_KNOWLEDGE),
    ("l5_schema", MemoryLayer.L6_SCHEMA),
    # v1 → v2
    ("l4_5_schema", MemoryLayer.L6_SCHEMA),
    ("l5_identity", MemoryLayer.L4_IDENTITY),
    ("l6_intention", MemoryLayer.L7_INTENTION),
    # v1 命名
    ("profile", MemoryLayer.L4_IDENTITY),
    ("dialogue", MemoryLayer.L2_FACT),
    ("summary", MemoryLayer.L3_SUMMARY),
    ("knowledge", MemoryLayer.L5_KNOWLEDGE),
    ("raw", MemoryLayer.L1_RAW),
]


@pytest.mark.parametrize("legacy,expected", LEGACY_LAYERS)
def test_from_dict_maps_legacy_layer_to_its_new_number(legacy, expected):
    node = MemoryNode.from_dict({"content": "c", "layer": legacy})

    assert node.layer is expected, (
        f"{legacy!r} 经 from_dict 变成了 {node.layer.value!r}，"
        f"应为 {expected.value!r}"
    )


@pytest.mark.parametrize("legacy,expected", LEGACY_LAYERS)
def test_payload_decode_keeps_legacy_layer(legacy, expected):
    """存储层 payload 解码走的是同一条 from_dict 路径。"""
    node = VectorStoreBase._payload_to_node({"node_id": "n1", "content": "c", "layer": legacy})

    assert node.layer is expected


def test_from_dict_keeps_current_layer_after_roundtrip():
    node = MemoryNode.from_dict({"content": "c", "layer": MemoryLayer.L6_SCHEMA})
    assert node.layer is MemoryLayer.L6_SCHEMA


def test_from_dict_still_rejects_an_unknown_layer():
    node = MemoryNode.from_dict({"content": "c", "layer": "not_a_layer"})
    assert node.layer is MemoryLayer.L1_RAW
