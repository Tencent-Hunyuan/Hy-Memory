"""source 过滤器的入参允许是单个字符串，不能把它按字符拆开。

`normalize_source_filters` / `source_allowed` / `merge_sources` 的形参类型是
`Iterable[str]`，而 `str` 本身就是合法的 `Iterable[str]`：调用方把单个 source
（例如 JSON 里的 ``{"include_sources": "web"}``）直接传进来时，旧实现会把它拆成
``w`` / ``e`` / ``b`` 三个"source"，白名单因此永不命中，整次召回被静默清空。
"""

from hy_memory.utils.source_filter import (
    merge_sources,
    normalize_source_filters,
    source_allowed,
)


def test_a_bare_string_include_is_one_source():
    include, exclude = normalize_source_filters("web")

    assert include == ["web"]
    assert exclude == ["mixed"]


def test_a_bare_string_exclude_is_one_source():
    include, exclude = normalize_source_filters(None, "web")

    assert include == []
    assert "web" in exclude


def test_include_allows_the_named_source():
    assert source_allowed("web", include_sources="web") is True


def test_include_still_blocks_other_sources():
    assert source_allowed("mobile", include_sources="web") is False


def test_exclude_blocks_the_named_source():
    assert source_allowed("web", exclude_sources="web") is False
    assert source_allowed("mobile", exclude_sources="web") is True


def test_a_list_still_behaves_the_same():
    include, _ = normalize_source_filters(["web", "Web"])

    assert include == ["web"]


def test_merge_sources_of_one_string_is_that_source():
    assert merge_sources("web") == "web"


def test_merge_sources_of_several_values_is_mixed():
    assert merge_sources(["web", "mobile"]) == "mixed"
