"""Redis and memory should return the same types for string values."""

from unittest.mock import Mock

import pytest

from hy_memory.data.kv_store import KVStore, KVStoreConfig


@pytest.fixture
def redis_store(monkeypatch):
    monkeypatch.setattr(KVStore, "_init_redis", lambda self: None)
    store = KVStore(KVStoreConfig(backend="redis"))
    store._client = Mock()
    return store


@pytest.mark.parametrize("value", ["123", "false", "null", '["x"]', '{"id":1}', '"hello"'])
@pytest.mark.parametrize("ttl", [0, 30])
def test_json_looking_strings_round_trip(redis_store, value, ttl):
    redis_store.set("key", value, ttl=ttl)
    write = redis_store._client.setex if ttl else redis_store._client.set
    redis_store._client.get.return_value = write.call_args.args[-1]
    assert redis_store.get("key") == value


def test_legacy_plain_string_and_structured_json_are_still_readable(redis_store):
    redis_store._client.get.side_effect = ["plain text", '{"id":1}']
    assert redis_store.get("old") == "plain text"
    assert redis_store.get("object") == {"id": 1}
