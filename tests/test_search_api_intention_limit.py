"""POST /api/v1/search forwards the L7 intention limit to the SDK.

The SDK `search()` has taken `intention_limit` since the L7 layer landed, and
`usage.md` lists it next to `schema_limit`. The HTTP handler kept its own
whitelist and never learned the key, so over HTTP the L7 route could only ever
see the default 0 -- which means "off". A deployment that talks to the server
instead of importing the SDK therefore wrote intention memories but could
never read them back.
"""

import json
import threading
from http.server import ThreadingHTTPServer
from urllib.request import Request, urlopen
from urllib.error import HTTPError

import pytest

from hy_memory import server


class _Client:
    def __init__(self):
        self.calls = []

    def search(self, query, **kwargs):
        self.calls.append((query, kwargs))
        return {"memories": {"proactive": [], "normal": []}}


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


def test_intention_limit_reaches_the_sdk(running):
    client, base = running

    status, _ = _post(
        f"{base}/api/v1/search",
        {
            "user_id": "u1",
            "query": "what should I do next",
            "limit": 10,
            "intention_limit": 5,
        },
    )

    assert status == 200
    assert client.calls == [
        (
            "what should I do next",
            {"user_ids": ["u1"], "limit": 10, "intention_limit": 5},
        )
    ]


def test_an_omitted_intention_limit_stays_off(running):
    client, base = running

    _post(f"{base}/api/v1/search", {"user_id": "u1", "query": "q"})

    _, kwargs = client.calls[0]
    assert "intention_limit" not in kwargs
