import threading

from hy_memory.config import TimeWindowConfig
from hy_memory.utils.time_window import TimeWindowManager


def test_stop_interrupts_rolling_check_interval(monkeypatch):
    monkeypatch.setenv("MEMORY_ROLLING_DELETE", "true")
    config = TimeWindowConfig(rolling_check_interval=3600)
    manager = TimeWindowManager(config)
    checked = threading.Event()
    monkeypatch.setattr(manager, "_check_and_delete", checked.set)

    for _ in range(2):
        checked.clear()
        manager.start()
        worker = manager._thread
        try:
            assert checked.wait(timeout=2)
        finally:
            manager.stop()
        assert not worker.is_alive()
