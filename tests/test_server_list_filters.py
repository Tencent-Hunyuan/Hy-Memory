# -*- coding: utf-8 -*-
"""POST /api/v1/list must forward scene and filter arguments to HyMemoryClient.list_memories.

``GET/PUT/DELETE /api/v1/memories/:id`` already accept working/coding namespace
arguments, and ``HyMemoryClient.list_memories()`` supports ``scene``,
``workspace_id``, ``branch``, ``user_ids``, ``agent_ids``, ``session_ids``,
``include_sources``, ``exclude_sources``, ``layers``, ``statuses``, and
``with_evolution``. ``_handle_list()`` only forwarded five keys and silently
dropped the rest.
"""

import inspect
import json
import threading
from http.server import ThreadingHTTPServer
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

from hy_memory import server
from hy_memory.client import HyMemoryClient


class _Client:
    def __init__(self):
        self.calls = []

    def list_memories(self, **kwargs):
        self.calls.append(kwargs)
        return {"memories": [], "total": 0}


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


def _post_list(base: str, payload: dict):
    req = Request(
        f"{base}/api/v1/list",
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    try:
        with urlopen(req) as resp:
            return resp.status, json.loads(resp.read())
    except HTTPError as err:
        return err.code, json.loads(err.read())


def test_list_forwards_scene_and_filter_parameters(running):
    client, base = running
    payload = {
        "user_ids": ["u1"],
        "agent_ids": ["proj-1"],
        "session_ids": ["sess-1"],
        "scene": "all",
        "workspace_id": "repo-1",
        "branch": "main",
        "layers": ["l2_fact", "l4_identity"],
        "statuses": ["active"],
        "include_sources": ["chat"],
        "exclude_sources": ["imported"],
        "with_evolution": True,
        "limit": 20,
        "offset": 10,
        "order": "asc",
    }

    status, _ = _post_list(base, payload)

    assert status == 200
    assert client.calls == [payload]


def test_list_preserves_legacy_payload_when_optional_filters_omitted(running):
    client, base = running
    payload = {"user_id": "u1", "agent_id": "a1", "limit": 50, "offset": 0, "order": "desc"}

    status, _ = _post_list(base, payload)

    assert status == 200
    assert client.calls == [payload]


def test_list_route_covers_all_client_list_memories_parameters(running):
    client, base = running
    client_params = {
        name
        for name in inspect.signature(HyMemoryClient.list_memories).parameters
        if name != "self"
    }
    payload = {name: f"v-{name}" for name in client_params}

    status, _ = _post_list(base, payload)

    assert status == 200
    assert set(client.calls[0].keys()) == client_params
