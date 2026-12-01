"""Topic 摘要：markdown 围栏的语言标记不得留在摘要正文里。

LLM 会把摘要包成 ```json / ```markdown / ```text。`_generate` 只按反引号切分，
语言标记因此成为摘要的第一行，随 `_store` 写进 L3 节点 content 并参与 embedding，
检索命中时正文里凭空多一个 "json"。
"""

import asyncio
from types import SimpleNamespace

import pytest

from hy_memory.pipelines._graph.topic_summary import _generate


def run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


class _Provider:
    def __init__(self, content: str):
        self.content = content

    async def complete(self, **kwargs):
        return SimpleNamespace(
            content=self.content,
            prompt_tokens=1,
            completion_tokens=1,
            total_tokens=2,
        )


def _summary(content: str) -> str:
    text, _prompt, _tokens = run(_generate(
        llm_provider=_Provider(content),
        topic_name="日语学习",
        memories=["用户开始学日语"],
    ))
    return text


class TestFenceWithLanguageTag:
    @pytest.mark.parametrize("tag", ["json", "markdown", "text", "md"])
    def test_language_tag_is_dropped(self, tag):
        text = _summary(f"```{tag}\n用户在学日语，每天背单词。\n```")
        assert text == "用户在学日语，每天背单词。"
        assert not text.startswith(tag)

    def test_json_payload_keeps_body_only(self):
        text = _summary('```json\n{"summary": "用户在学日语"}\n```')
        assert text == '{"summary": "用户在学日语"}'


class TestFenceWithoutTag:
    def test_plain_fence_still_stripped(self):
        assert _summary("```\n用户在学日语。\n```") == "用户在学日语。"

    def test_quotes_still_stripped(self):
        assert _summary('"用户在学日语。"') == "用户在学日语。"


class TestNotOverStripped:
    def test_plain_text_untouched(self):
        assert _summary("用户在学日语。") == "用户在学日语。"

    def test_multi_line_body_without_fence_kept(self):
        body = "用户在学日语。\n每天背二十个单词。"
        assert _summary(body) == body

    def test_numeric_first_line_is_not_a_language_tag(self):
        """首行是数字（年份/数量）时不能当语言标记删掉。"""
        body = "2024\n用户在学日语。"
        assert _summary(f"```\n{body}\n```") == body
