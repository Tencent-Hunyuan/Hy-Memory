"""Regression tests for the in-memory KV store capacity limit."""

from datetime import datetime, timedelta

from hy_memory.data.kv_store import KVStore, KVStoreConfig


def test_capacity_rejects_new_keys_when_all_entries_are_live():
    store = KVStore(KVStoreConfig(backend="memory", max_size=1))

    assert store.set("profile", "original")
    assert not store.set("extra", "rejected")

    assert store.get_stats()["total_keys"] == 1
    assert store.get("profile") == "original"
    assert store.get("extra") is None


def test_capacity_replacement_does_not_consume_a_new_slot():
    store = KVStore(KVStoreConfig(backend="memory", max_size=1))

    assert store.set("profile", {"version": 1})
    assert store.set("profile", {"version": 2})

    assert store.get_stats()["total_keys"] == 1
    assert store.get("profile") == {"version": 2}


def test_capacity_prunes_expired_entries_before_rejecting_a_new_key():
    store = KVStore(KVStoreConfig(backend="memory", max_size=1))
    store.set("expired", "old")
    store._memory_store[store._make_key("expired")].expires_at = (
        datetime.now() - timedelta(seconds=1)
    )

    assert store.set("current", "new")

    assert store.get_stats()["total_keys"] == 1
    assert store.get("expired") is None
    assert store.get("current") == "new"
