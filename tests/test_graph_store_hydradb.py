# -*- coding: utf-8 -*-
"""Offline tests for the HydraDB graph store.

These tests do not start a graph server. They check id mapping, factory/config
wiring, and the Cypher shapes sent through a fake Bolt driver.
"""

from typing import Any, List

import pytest

from hy_memory.config import GraphStoreConfig, MemoryConfig
from hy_memory.data.graph_store import create_graph_store, graph_data_may_exist
from hy_memory.data.graph_store_hydradb import (
    HydraDBGraphStore,
    HydraDBIdCollisionError,
    hydra_node_id,
    hydra_rel_id,
)
from hy_memory.models.memory import MemoryLayer, MemoryNode, MemoryStatus


class _FakeResult:
    def __init__(self, rows):
        self._rows = list(rows or [])

    def data(self):
        return list(self._rows)

    def consume(self):
        return None


class _FakeSession:
    def __init__(self, driver):
        self._driver = driver

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def run(self, query, params=None):
        params = dict(params or {})
        self._driver.calls.append((query, params))
        handler = self._driver.handler
        rows = handler(query, params) if handler else []
        return _FakeResult(rows)


class _FakeDriver:
    def __init__(self, handler=None):
        self.calls: List[Any] = []
        self.handler = handler
        self.closed = False
        self.verified = False

    def session(self, database=None):
        self.database = database
        return _FakeSession(self)

    def verify_connectivity(self):
        self.verified = True

    def close(self):
        self.closed = True


def _store(handler=None) -> HydraDBGraphStore:
    cfg = MemoryConfig()
    cfg.graph_store = GraphStoreConfig(
        provider="hydradb",
        url="bolt://127.0.0.1:7687",
        username="hydradb",
        password="local-development-token-32-bytes",
        database="default",
    )
    store = HydraDBGraphStore(cfg)
    store._driver = _FakeDriver(handler)
    return store


def _node(nid="n1", content="hello"):
    return MemoryNode(
        node_id=nid,
        user_id="u1",
        agent_id="a1",
        session_id="s1",
        layer=MemoryLayer.L2_FACT,
        content=content,
        status=MemoryStatus.ACTIVE,
    )


def test_hydra_node_id_is_deterministic_and_non_negative():
    a = hydra_node_id("Memory", "abc")
    b = hydra_node_id("Memory", "abc")
    c = hydra_node_id("Topic", "abc")
    assert a == b
    assert a >= 0
    assert a < 2 ** 63
    assert a != c


def test_hydra_rel_id_includes_relation_type():
    src = hydra_node_id("Memory", "a")
    dst = hydra_node_id("Memory", "b")
    causes = hydra_rel_id("RELATED_TO", src, dst, "causes")
    co = hydra_rel_id("RELATED_TO", src, dst, "co_occurs")
    reverse = hydra_rel_id("RELATED_TO", dst, src, "causes")
    assert causes != co
    assert causes != reverse
    assert causes >= 0


@pytest.mark.asyncio
async def test_collision_on_write_raises_instead_of_overwrite():
    victim_id = hydra_node_id("Memory", "n1")

    def handler(query, params):
        if "WHERE n.id IN $ids" in query and "n.node_id AS key" in query:
            return [{"id": victim_id, "key": "someone-else"}]
        return []

    store = _store(handler)
    with pytest.raises(HydraDBIdCollisionError):
        await store.upsert_memory_node(_node("n1"))


@pytest.mark.asyncio
async def test_upsert_uses_unwind_merge_and_drops_nulls():
    store = _store(lambda q, p: [])
    node = _node("n1")
    node.valid_until = None
    node.last_accessed_at = None
    await store.upsert_memory_node(node)

    queries = [q for q, _ in store._driver.calls]
    assert any(
        "UNWIND $rows AS row MERGE (n {id: row.id}) SET n:Memory" in q
        for q in queries
    )
    assert not any("ON CREATE" in q or "ON MATCH" in q for q in queries)
    assert not any("CREATE INDEX" in q or "CREATE CONSTRAINT" in q for q in queries)
    for _query, params in store._driver.calls:
        _assert_no_nulls(params)


@pytest.mark.asyncio
async def test_related_to_writes_both_directions_with_rel_ids():
    store = _store(lambda q, p: [])
    ok = await store.add_edge("a", "b", "RELATED_TO", {"relation_type": "causes", "weight": 0.7})
    assert ok is True
    rel_writes = [
        (q, p) for q, p in store._driver.calls
        if "MERGE (a)-[r:RELATED_TO {id: row.rid}]->(b)" in q
    ]
    assert rel_writes, "RELATED_TO writes must MERGE by relationship id"
    rows = []
    for _q, params in rel_writes:
        rows.extend(params.get("rows") or [])
    pairs = {(row["src"], row["dst"], row["relation_type"]) for row in rows}
    src = hydra_node_id("Memory", "a")
    dst = hydra_node_id("Memory", "b")
    assert (src, dst, "causes") in pairs
    assert (dst, src, "causes") in pairs
    assert all("rid" in row and row["rid"] >= 0 for row in rows)


@pytest.mark.asyncio
async def test_initialize_sends_no_schema_ddl(monkeypatch):
    captured = {}

    class _GraphDatabase:
        @staticmethod
        def driver(url, auth=None, **kwargs):
            captured["url"] = url
            captured["auth"] = auth
            return _FakeDriver()

    fake_neo4j = type("neo4j", (), {"GraphDatabase": _GraphDatabase})
    monkeypatch.setitem(__import__("sys").modules, "neo4j", fake_neo4j)

    cfg = MemoryConfig()
    cfg.graph_store = GraphStoreConfig(
        provider="hydradb",
        url="bolt://127.0.0.1:7687",
        username="hydradb",
        password="local-development-token-32-bytes",
        database="default",
    )
    store = HydraDBGraphStore(cfg)
    await store.initialize()
    queries = [q for q, _ in store._driver.calls]
    assert queries == []
    assert store._driver.verified is True
    await store.close()
    assert store._driver is None


def test_factory_and_may_exist_include_hydradb():
    cfg = MemoryConfig()
    cfg.graph_store = GraphStoreConfig(
        provider="hydradb",
        url="bolt://127.0.0.1:7687",
        username="hydradb",
        password="local-development-token-32-bytes",
        database="default",
    )
    store = create_graph_store(cfg)
    assert isinstance(store, HydraDBGraphStore)
    assert graph_data_may_exist(cfg) is True


def test_unknown_provider_error_lists_hydradb():
    cfg = MemoryConfig()
    cfg.graph_store.provider = "not-a-backend"
    with pytest.raises(ValueError, match="hydradb"):
        create_graph_store(cfg)
    with pytest.raises(ValueError, match="hydradb"):
        graph_data_may_exist(cfg)


def test_hydradb_env_defaults(monkeypatch):
    monkeypatch.setenv("MEMORY_GRAPH_PROVIDER", "hydradb")
    monkeypatch.delenv("HYDRADB_URL", raising=False)
    monkeypatch.delenv("HYDRADB_USERNAME", raising=False)
    monkeypatch.setenv("HYDRADB_PASSWORD", "local-development-token-32-bytes")
    monkeypatch.delenv("HYDRADB_DATABASE", raising=False)
    cfg = GraphStoreConfig()
    assert cfg.provider == "hydradb"
    assert cfg.url == "bolt://localhost:7687"
    assert cfg.username == "hydradb"
    assert cfg.password == "local-development-token-32-bytes"
    assert cfg.database == "default"


def test_password_is_redacted_from_error_text():
    store = _store()
    redacted = store._redact("auth failed for local-development-token-32-bytes")
    assert "local-development-token-32-bytes" not in redacted
    assert "***" in redacted


def _assert_no_nulls(value):
    if value is None:
        raise AssertionError("HydraDB parameters must not contain null")
    if isinstance(value, dict):
        for item in value.values():
            _assert_no_nulls(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _assert_no_nulls(item)
