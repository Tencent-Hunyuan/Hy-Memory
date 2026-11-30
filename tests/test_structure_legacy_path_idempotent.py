"""topic_assignments 的层级归一化必须是幂等的。

写侧（extractor → strip_series_from_assignments）会把 normalize 的结果再喂回
normalize 一次。未声明 node_types 的旧路径由 normalize 自己补成
Topic → Facet → Facet…，这份占位序列不满足"严格递增"校验，第二遍就会被整条
丢掉 —— 于是 LLM 省略 node_types 的三层及以上路径在入库前静默消失。
"""

from hy_memory.structure import (
    normalize_hierarchy_node_types,
    normalize_topic_assignments,
    strip_series_from_assignments,
)


def _assign(path):
    return [{"subject": "S", "role": "subject", "path": list(path)}]


def test_untyped_three_level_path_survives_strip_series():
    """三层未声明类型的路径不能被 strip_series 吞掉。"""
    result = strip_series_from_assignments(_assign(["work", "project-a", "weekly"]))

    assert [a["path"] for a in result] == [["work", "project-a", "weekly"]]
    assert result[0]["node_types"] == normalize_hierarchy_node_types([], 3)


def test_untyped_four_level_path_survives_strip_series():
    result = strip_series_from_assignments(
        _assign(["work", "project-a", "weekly", "2026-w48"])
    )

    assert [a["path"] for a in result] == [
        ["work", "project-a", "weekly", "2026-w48"]
    ]


def test_normalize_is_idempotent_for_every_depth():
    for depth in (1, 2, 3, 4):
        path = ["a", "b", "c", "d"][:depth]
        once = normalize_topic_assignments(_assign(path))
        twice = normalize_topic_assignments(once)
        assert once == twice, f"depth={depth}: {once} → {twice}"


def test_an_authored_sequence_that_reverses_is_still_rejected():
    """作者显式给出的类型序列仍然要过严格递增校验。"""
    value = [
        {
            "subject": "S",
            "path": ["a", "b"],
            "node_types": ["facet", "topic"],
        }
    ]
    assert normalize_topic_assignments(value) == []


def test_two_level_legacy_path_is_unchanged():
    result = strip_series_from_assignments(_assign(["work", "project-a"]))
    assert result == [
        {
            "subject": "S",
            "role": "subject",
            "path": ["work", "project-a"],
            "node_types": ["topic", "facet"],
        }
    ]
