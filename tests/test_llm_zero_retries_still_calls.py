"""`max_retries=0` 应表示"不重试"，而不是"一次请求都不发"。

`MEMORY_LLM_MAX_RETRIES` 与 `LLMConfig.max_retries` 的语义都是**重试次数**
（config.py 注释即「最大重试次数」，config 里对总耗时的估算也是
`timeout × (max_retries+1)`）。把它直接当循环上界时，配成 0 会让 `complete()` /
`complete_messages()` 连一次 HTTP 请求都不发，直接抛：

    LLM call failed after 0 attempt(s) (configured max=0) ... last error: NoneType: None

即"关掉重试"反而关掉了整个 LLM 调用。
"""

import asyncio

import pytest

from hy_memory.agent.llm_provider import LLMProvider, LLMResponse, LLMRetryError
from hy_memory.config import MemoryConfig


def run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def _provider(max_retries: int) -> LLMProvider:
    return LLMProvider(MemoryConfig.from_dict({"llm": {
        "model": "stub-model",
        "api_key": "sk-test",
        "max_retries": max_retries,
        "retry_delay": 0.0,
    }}))


class _Counter:
    """统计真实发出的请求次数，并按脚本返回/抛错。"""

    def __init__(self, fail: bool = True):
        self.calls = 0
        self.fail = fail

    async def __call__(self, *args, **kwargs):
        self.calls += 1
        if self.fail:
            # 可重试错误（连接类），用来观察重试次数
            raise ConnectionError("connection reset by peer")
        return LLMResponse(content="ok", tokens_used=1, prompt_tokens=1, completion_tokens=1)


class TestZeroRetriesStillCalls:
    def test_complete_makes_one_request(self):
        provider = _provider(0)
        counter = _Counter(fail=False)
        provider._chat_completions = counter

        resp = run(provider.complete("hi"))

        assert counter.calls == 1, "max_retries=0 只是不重试，仍要发一次请求"
        assert resp.content == "ok"

    def test_complete_reports_one_attempt_on_failure(self):
        provider = _provider(0)
        counter = _Counter(fail=True)
        provider._chat_completions = counter

        with pytest.raises(LLMRetryError) as ei:
            run(provider.complete("hi"))

        assert counter.calls == 1
        assert len(ei.value.attempts) == 1, "错误里应记录这一次真实尝试"
        assert ei.value.attempts[0]["error_type"] == "ConnectionError"
        assert "after 1 attempt(s)" in str(ei.value)

    def test_complete_messages_makes_one_request(self):
        provider = _provider(0)
        counter = _Counter(fail=False)
        provider._chat_completions = counter

        resp = run(provider.complete_messages([{"role": "user", "content": "hi"}]))

        assert counter.calls == 1
        assert resp.content == "ok"


class TestRetryBudgetUnchanged:
    def test_three_retries_means_three_requests(self):
        provider = _provider(3)
        counter = _Counter(fail=True)
        provider._chat_completions = counter

        with pytest.raises(LLMRetryError):
            run(provider.complete("hi"))

        assert counter.calls == 3, "既有语义（max_retries 即请求次数）保持不变"

    def test_single_retry_config(self):
        provider = _provider(1)
        counter = _Counter(fail=False)
        provider._chat_completions = counter

        run(provider.complete("hi"))

        assert counter.calls == 1
