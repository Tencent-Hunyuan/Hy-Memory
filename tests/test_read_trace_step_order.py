"""Inspector 读取旧版和新版步骤时应使用同一时间轴。"""

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from hy_memory import inspector
from hy_memory.config import MemoryConfig
from hy_memory.data.cache_sqlite import SqliteCache


def _ms(minute):
    return int(datetime(2026, 2, 3, 10, minute).timestamp() * 1000)


@pytest.mark.asyncio
async def test_read_trace_interleaves_legacy_steps(tmp_path):
    cfg = MemoryConfig.from_dict({
        "cache": {"backend": "sqlite", "db_path": str(tmp_path / "trace.db")},
    })
    cache = SqliteCache(cfg)
    await cache.initialize()
    try:
        for step, minute in [
            ("READ_SUMMARY", 7), ("READ_RECALL_VEC", 6), ("READ_REQUEST", 5),
        ]:
            assert await cache.store_pipeline_log(
                "req", "user", "agent", step, "", "", event_at_ms=_ms(minute),
            )
        # 旧表补列后 event_at_ms 默认为 0。新写入接口会自动填入当前时间。
        with cache._conn:
            cache._conn.execute(
                "UPDATE pipeline_logs_v2 SET event_at_ms = 0, created_at = ? WHERE step = ?",
                ("2026-02-03 10:06:00", "READ_RECALL_VEC"),
            )
        client = SimpleNamespace(
            _cache=cache, _loop_thread=SimpleNamespace(_loop=asyncio.get_running_loop()),
        )
        trace = await inspector.MemoryInspector(client).async_get_read_trace("req")
        assert [row["step"] for row in trace["steps"]] == [
            "READ_REQUEST", "READ_RECALL_VEC", "READ_SUMMARY",
        ]
    finally:
        await cache.close()


def test_missing_or_invalid_times_sort_last_in_input_order():
    rows = [
        {"event_at_ms": 0, "created_at": "not-a-date"},
        {"event_at_ms": _ms(5), "created_at": None},
        {"event_at_ms": 0, "created_at": None},
        {"created_at": "2026-02-03T10:05:00"},
        {"event_at_ms": "invalid", "created_at": "2026-02-03T10:04:00"},
    ]
    assert sorted(rows, key=inspector._log_time_key) == [
        rows[4], rows[1], rows[3], rows[0], rows[2],
    ]


@pytest.mark.parametrize("value", [
    datetime(2026, 2, 3, 10, 6, tzinfo=timezone.utc),
    "2026-02-03T10:06:00Z",
    "2026-02-03T11:06:00+01:00",
])
def test_legacy_times_use_their_own_timezone(value):
    utc_ms = int(datetime(2026, 2, 3, 10, 6, tzinfo=timezone.utc).timestamp() * 1000)
    before = {"event_at_ms": utc_ms - 1}
    after = {"event_at_ms": utc_ms + 1}
    legacy = {"created_at": value}
    assert sorted([after, legacy, before], key=inspector._log_time_key) == [
        before, legacy, after,
    ]
