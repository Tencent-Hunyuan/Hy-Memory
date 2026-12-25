"""The HTTP search route forwards the L7 intention budget.

``HyMemoryClient.search()`` accepts ``intention_limit`` (0 disables the L7
intention recall path). The HTTP route forwarded a fixed key list that did not
include it, so a deployment that reaches the SDK through
``POST /api/v1/search`` could never enable the intention layer.
"""

import json
import threading
from http.server import ThreadingHTTPServer
from urllib.request import Request, urlopen

import pytest

from hy_memory import server


class _Client:
    def __init__(self):
        self.calls = []

    def search(self, query, **kwargs):
        self.calls.append((query, kwargs))
        return {"memories": []}


@pytest.fixture
def running(monkeypatch):
    client = _Client()
    monkeypatch.setattr(server, "_get_client", lambda: client)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.MemoryHTTPHandler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield client, f"http://127.0.0.1:{httpd.server_address[1]}"
    finally:
        httpd.shutdown()
        httpd.server_close()


def _post(url, body):
    request = Request(
        url,
        data=json.dumps(body).encode(),
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    with urlopen(request) as response:
        return response.status, json.loads(response.read())


def test_intention_limit_reaches_the_client(running):
    client, base = running

    status, _ = _post(
        f"{base}/api/v1/search",
        {"query": "q", "user_id": "u1", "intention_limit": 5},
    )

    assert status == 200
    assert client.calls == [("q", {"user_ids": ["u1"], "intention_limit": 5})]


def test_intention_limit_zero_is_forwarded_explicitly(running):
    client, base = running

    _post(f"{base}/api/v1/search", {"query": "q", "user_ids": ["u1"], "intention_limit": 0})

    assert client.calls == [("q", {"user_ids": ["u1"], "intention_limit": 0})]


def test_search_without_intention_limit_is_unchanged(running):
    client, base = running

    _post(f"{base}/api/v1/search", {"query": "q", "user_ids": ["u1"], "limit": 3})

    assert client.calls == [("q", {"user_ids": ["u1"], "limit": 3})]
