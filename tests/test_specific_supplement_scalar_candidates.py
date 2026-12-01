"""specific 补全：单个候选写成标量时不得按字符拆开。

`normalize_clause_selection` 的 `candidates` 期望是列表（模型从一个父条目里挑
第几条精确子句）。模型偶尔会把「一个候选」写成标量：

- `"candidates": "12"` → 字符串被按字符迭代，先拿到 `'1'` → 选中候选 1。
  候选 1 同样是该父条目的原文子句，也过得了后面的 grounded 校验，于是
  **错误子句被当成精确切分结果写库**。
- `"candidates": 12` → `int` 不可迭代，`TypeError` 直接穿出
  `_run_specific_supplement_generation_unlocked`（该处没有 try），整次补全失败。

同一函数对 `raw["selected"]` 已经做了 `isinstance(..., list)` 校验，说明预期
就是"形状不合规就安全退化"，元素内的 `candidates` 漏了这道校验。
"""

from hy_memory.pipelines.specific_supplement import normalize_clause_selection


def _parents(n: int = 12):
    return [{
        "node_id": "p1",
        "content": " ".join(f"clause{i}." for i in range(1, n + 1)),
        "candidates": [f"clause{i}." for i in range(1, n + 1)],
    }]


def _select(candidates):
    return normalize_clause_selection(
        {"selected": [{"parent": 1, "candidates": candidates}]}, _parents()
    )


class TestScalarCandidates:
    def test_string_is_one_candidate_not_a_char_sequence(self):
        assert _select("12") == {"p1": 12}

    def test_integer_is_one_candidate(self):
        assert _select(12) == {"p1": 12}

    def test_float_is_coerced(self):
        assert _select(3.0) == {"p1": 3}

    def test_none_means_no_selection(self):
        assert _select(None) == {}


class TestListCandidatesUnchanged:
    def test_first_valid_entry_wins(self):
        assert _select([2, 3]) == {"p1": 2}

    def test_empty_list(self):
        assert _select([]) == {}

    def test_out_of_range_is_skipped(self):
        assert _select([99]) == {}

    def test_unparsable_entries_are_skipped(self):
        assert _select(["abc", "4"]) == {"p1": 4}
