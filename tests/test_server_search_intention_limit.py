"""POST /api/v1/search forwards `intention_limit` to the client.

The SDK's `search()` takes `intention_limit` to enable the L7 intention
recall, and the docs list it, but the HTTP route only forwarded a fixed set
of keys. An HTTP deployment therefore always searched with the default
`0`, and `memories.proactive` stayed empty.
"""

import json
import threading
from http.server import ThreadingHTTPServer
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

from hy_memory import server


class _Client:
    def __init__(self):
        self.calls = []

    def search(self, query, **kwargs):
        self.calls.append((query, kwargs))
        return {
            "schema": 0,
            "proactive": [],
            "normal": [],
            "intention_limit": kwargs.get("intention_limit"),
        }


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
    try:
        with urlopen(request) as response:
            return response.status, json.loads(response.read())
    except HTTPError as error:
        return error.code, json.loads(error.read())


def test_search_forwards_intention_limit(running):
    client, base = running

    status, body = _post(
        f"{base}/api/v1/search",
        {"user_id": "uid", "query": "what next", "limit": 10, "intention_limit": 3},
    )

    assert status == 200
    assert client.calls == [
        (
            "what next",
            {"user_ids": ["uid"], "limit": 10, "intention_limit": 3},
        )
    ]
    assert body["intention_limit"] == 3


def test_search_keeps_the_default_intention_limit_when_it_is_omitted(running):
    client, base = running

    status, body = _post(f"{base}/api/v1/search", {"user_id": "uid", "query": "what next"})

    assert status == 200
    assert client.calls == [("what next", {"user_ids": ["uid"]})]
    assert body["intention_limit"] is None
