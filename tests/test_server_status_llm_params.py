# -*- coding: utf-8 -*-
"""GET /api/v1/status must honor LLM output_token_parameter, extra_headers, and extra_body.

Gateways for newer reasoning models reject ``max_tokens`` in favor of
``max_completion_tokens`` (configured via ``output_token_parameter``) or require
custom headers/body fields. ``_handle_healthz()`` hardcoded ``max_tokens=1`` and
dropped ``extra_headers`` / ``extra_body``, reporting 503 degraded even when
``LLMProvider`` was configured properly.
"""

import json
import threading
from http.server import ThreadingHTTPServer
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import openai
import pytest

from hy_memory import server


class _FakeVectorStore:
    _collection_name = "test_collection"

    async def get_stats(self):
        return {"points_count": 3}


class _FakeEmbedService:
    async def embed(self, text: str):
        return [0.1, 0.2, 0.3, 0.4]


def _make_client(llm_cfg):
    return SimpleNamespace(
        _config=SimpleNamespace(
            vector_store=SimpleNamespace(provider="chroma"),
            llm=llm_cfg,
        ),
        _vector_store=_FakeVectorStore(),
        _embed_service=_FakeEmbedService(),
    )


def _call_get(url: str):
    req = Request(url, method="GET")
    try:
        with urlopen(req) as resp:
            return resp.status, json.loads(resp.read())
    except HTTPError as err:
        return err.code, json.loads(err.read())


@pytest.fixture
def serve_status(monkeypatch):
    def _start(llm_cfg, capture_calls, reject_max_tokens=False):
        client = _make_client(llm_cfg)
        monkeypatch.setattr(server, "_get_client", lambda: client)

        class _FakeCompletions:
            def create(self, **kwargs):
                capture_calls.append(kwargs)
                if reject_max_tokens and "max_tokens" in kwargs:
                    raise RuntimeError("Error code: 400 - Unsupported parameter: 'max_tokens'")
                return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="ok"))])

        class _FakeOpenAI:
            def __init__(self, **init_kwargs):
                self.init_kwargs = init_kwargs
                self.chat = SimpleNamespace(completions=_FakeCompletions())

        monkeypatch.setattr(openai, "OpenAI", _FakeOpenAI)

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.MemoryHTTPHandler)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        return httpd, f"http://127.0.0.1:{httpd.server_address[1]}"

    return _start


def test_status_uses_max_completion_tokens_when_configured(serve_status):
    calls = []
    llm_cfg = SimpleNamespace(
        api_key="test-key",
        base_url="https://example.test/v1",
        model="o3-mini",
        output_token_parameter="max_completion_tokens",
        extra_headers=None,
        extra_body=None,
    )
    httpd, base = serve_status(llm_cfg, calls, reject_max_tokens=True)
    try:
        status, body = _call_get(f"{base}/api/v1/status")
    finally:
        httpd.shutdown()
        httpd.server_close()

    assert status == 200
    assert body["status"] == "ok"
    assert body["llm"] == "ok"
    assert len(calls) == 1
    assert calls[0]["max_completion_tokens"] == 1
    assert "max_tokens" not in calls[0]


def test_status_forwards_extra_headers_and_extra_body(serve_status):
    calls = []
    llm_cfg = SimpleNamespace(
        api_key="test-key",
        base_url="https://example.test/v1",
        model="deepseek-chat",
        output_token_parameter="max_tokens",
        extra_headers={"X-Tenant": "acme"},
        extra_body={"reasoning_effort": "none"},
    )
    httpd, base = serve_status(llm_cfg, calls)
    try:
        status, body = _call_get(f"{base}/api/v1/status")
    finally:
        httpd.shutdown()
        httpd.server_close()

    assert status == 200
    assert body["llm"] == "ok"
    assert calls[0]["max_tokens"] == 1
    assert calls[0]["extra_headers"] == {"X-Tenant": "acme"}
    assert calls[0]["extra_body"] == {"reasoning_effort": "none"}


def test_status_defaults_to_max_tokens_without_extra_fields(serve_status):
    calls = []
    llm_cfg = SimpleNamespace(
        api_key="test-key",
        base_url="",
        model="gpt-4.1-mini",
    )
    httpd, base = serve_status(llm_cfg, calls)
    try:
        status, body = _call_get(f"{base}/api/v1/status")
    finally:
        httpd.shutdown()
        httpd.server_close()

    assert status == 200
    assert body["llm"] == "ok"
    assert calls[0]["max_tokens"] == 1
    assert "max_completion_tokens" not in calls[0]
    assert "extra_headers" not in calls[0]
    assert "extra_body" not in calls[0]
