"""Regression tests: explicit config constructor arguments must not be overwritten by __post_init__."""

from hy_memory.config import (
    APIConfig,
    ExtractorConfig,
    MemoryConfig,
    RecallConfig,
    TimeWindowConfig,
)
from hy_memory.core.scorer import MemoryScorer


def test_recall_config_preserves_explicit_args_over_defaults_and_env(monkeypatch):
    monkeypatch.setenv("MEMORY_RECALL_DEFAULT_LIMIT", "50")
    monkeypatch.setenv("MEMORY_RECALL_MAX_LIMIT", "500")
    monkeypatch.setenv("MEMORY_RECALL_SEMANTIC_WEIGHT", "0.9")
    monkeypatch.setenv("MEMORY_RECALL_RECENCY_WEIGHT", "0.05")
    monkeypatch.setenv("MEMORY_RECALL_IMPORTANCE_WEIGHT", "0.03")
    monkeypatch.setenv("MEMORY_RECALL_ACCESS_WEIGHT", "0.02")
    monkeypatch.setenv("MEMORY_RECALL_DECAY_DAYS", "60")
    monkeypatch.setenv("MEMORY_RECALL_STRENGTH_ENABLED", "false")
    monkeypatch.setenv("MEMORY_RECALL_STRENGTH_TAU", "365.0")
    monkeypatch.setenv("MEMORY_RECALL_ACCESS_TRACKING", "true")
    monkeypatch.setenv("MEMORY_ENTITY_STORE_ENABLED", "false")

    cfg = RecallConfig(
        default_limit=25,
        max_limit=200,
        semantic_weight=0.0,
        recency_weight=0.2,
        importance_weight=0.5,
        access_weight=0.3,
        recency_decay_days=7,
        strength_enabled=True,
        strength_tau=90.0,
        access_tracking_enabled=False,
        entity_store_enabled=True,
    )

    assert cfg.default_limit == 25
    assert cfg.max_limit == 200
    assert cfg.semantic_weight == 0.0
    assert cfg.recency_weight == 0.2
    assert cfg.importance_weight == 0.5
    assert cfg.access_weight == 0.3
    assert cfg.recency_decay_days == 7
    assert cfg.strength_enabled is True
    assert cfg.strength_tau == 90.0
    assert cfg.access_tracking_enabled is False
    assert cfg.entity_store_enabled is True

    scorer = MemoryScorer(config=cfg)
    assert scorer.config.semantic_weight == 0.0
    assert scorer.config.recency_decay_days == 7


def test_time_window_config_preserves_explicit_args(monkeypatch):
    monkeypatch.setenv("MEMORY_ROLLING_DELETE", "false")
    monkeypatch.setenv("MEMORY_ROLLING_WINDOW_DAYS", "180")

    cfg = TimeWindowConfig(
        enable_rolling_delete=True,
        rolling_window_days=14,
    )

    assert cfg.enable_rolling_delete is True
    assert cfg.rolling_window_days == 14


def test_extractor_config_preserves_explicit_args(monkeypatch):
    monkeypatch.setenv("MEMORY_AUTO_ROUTING", "true")
    monkeypatch.setenv("MEMORY_AUTO_EXTRACT", "false")
    monkeypatch.setenv("MEMORY_MIN_CONTENT_LENGTH", "42")

    cfg = ExtractorConfig(
        enable_auto_routing=False,
        enable_auto_extract=True,
        min_content_length=0,
    )

    assert cfg.enable_auto_routing is False
    assert cfg.enable_auto_extract is True
    assert cfg.min_content_length == 0


def test_api_config_preserves_explicit_args(monkeypatch):
    monkeypatch.setenv("MEMORY_API_HOST", "10.0.0.1")
    monkeypatch.setenv("MEMORY_API_PORT", "9999")
    monkeypatch.setenv("MEMORY_API_PREFIX", "/env")
    monkeypatch.setenv("MEMORY_API_AUTH", "false")
    monkeypatch.setenv("MEMORY_API_KEYS", "env-k1, env-k2")

    cfg = APIConfig(
        host="127.0.0.1",
        port=8080,
        prefix="/custom",
        enable_auth=True,
        api_keys=["explicit-key"],
    )

    assert cfg.host == "127.0.0.1"
    assert cfg.port == 8080
    assert cfg.prefix == "/custom"
    assert cfg.enable_auth is True
    assert cfg.api_keys == ["explicit-key"]

    empty_keys_cfg = APIConfig(api_keys=[])
    assert empty_keys_cfg.api_keys == []


def test_memory_config_preserves_explicit_args(monkeypatch):
    monkeypatch.setenv("MEMORY_ENABLE_AGENT", "false")
    monkeypatch.setenv("MEMORY_DEBUG", "false")
    monkeypatch.setenv("MEMORY_METRICS", "true")

    cfg = MemoryConfig(
        enable_agent=True,
        debug=True,
        metrics_enabled=False,
    )

    assert cfg.enable_agent is True
    assert cfg.debug is True
    assert cfg.metrics_enabled is False


def test_explicit_args_preserved_when_env_unset(monkeypatch):
    for key in (
        "MEMORY_RECALL_DEFAULT_LIMIT",
        "MEMORY_RECALL_STRENGTH_ENABLED",
        "MEMORY_ENTITY_STORE_ENABLED",
        "MEMORY_ROLLING_DELETE",
        "MEMORY_AUTO_EXTRACT",
        "MEMORY_API_PORT",
        "MEMORY_DEBUG",
    ):
        monkeypatch.delenv(key, raising=False)

    cfg = MemoryConfig(
        debug=True,
        recall=RecallConfig(
            default_limit=25,
            strength_enabled=True,
            entity_store_enabled=True,
        ),
        time_window=TimeWindowConfig(enable_rolling_delete=True),
        extractor=ExtractorConfig(enable_auto_extract=True),
        api=APIConfig(port=9090),
    )

    assert cfg.debug is True
    assert cfg.recall.default_limit == 25
    assert cfg.recall.strength_enabled is True
    assert cfg.recall.entity_store_enabled is True
    assert cfg.time_window.enable_rolling_delete is True
    assert cfg.extractor.enable_auto_extract is True
    assert cfg.api.port == 9090


def test_config_omitted_args_fall_back_to_env_and_defaults(monkeypatch):
    for key in (
        "MEMORY_RECALL_DEFAULT_LIMIT",
        "MEMORY_RECALL_MAX_LIMIT",
        "MEMORY_RECALL_SEMANTIC_WEIGHT",
        "MEMORY_RECALL_RECENCY_WEIGHT",
        "MEMORY_RECALL_IMPORTANCE_WEIGHT",
        "MEMORY_RECALL_ACCESS_WEIGHT",
        "MEMORY_RECALL_DECAY_DAYS",
        "MEMORY_RECALL_STRENGTH_ENABLED",
        "MEMORY_RECALL_STRENGTH_TAU",
        "MEMORY_RECALL_ACCESS_TRACKING",
        "MEMORY_ENTITY_STORE_ENABLED",
        "MEMORY_ROLLING_DELETE",
        "MEMORY_ROLLING_WINDOW_DAYS",
        "MEMORY_AUTO_ROUTING",
        "MEMORY_AUTO_EXTRACT",
        "MEMORY_MIN_CONTENT_LENGTH",
        "MEMORY_API_HOST",
        "MEMORY_API_PORT",
        "MEMORY_API_PREFIX",
        "MEMORY_API_AUTH",
        "MEMORY_API_KEYS",
        "MEMORY_ENABLE_AGENT",
        "MEMORY_DEBUG",
        "MEMORY_METRICS",
    ):
        monkeypatch.delenv(key, raising=False)

    cfg = MemoryConfig()
    assert cfg.recall.default_limit == 10
    assert cfg.recall.max_limit == 100
    assert cfg.recall.semantic_weight == 0.5
    assert cfg.recall.strength_enabled is False
    assert cfg.recall.access_tracking_enabled is True
    assert cfg.recall.entity_store_enabled is False
    assert cfg.time_window.enable_rolling_delete is False
    assert cfg.time_window.rolling_window_days == 90
    assert cfg.extractor.enable_auto_routing is True
    assert cfg.extractor.enable_auto_extract is False
    assert cfg.extractor.min_content_length == 10
    assert cfg.api.host == "0.0.0.0"
    assert cfg.api.port == 8000
    assert cfg.api.prefix == "/api/v1/memory"
    assert cfg.api.enable_auth is False
    assert cfg.api.api_keys == []
    assert cfg.enable_agent is False
    assert cfg.debug is False
    assert cfg.metrics_enabled is True

    monkeypatch.setenv("MEMORY_RECALL_DEFAULT_LIMIT", "33")
    monkeypatch.setenv("MEMORY_RECALL_STRENGTH_ENABLED", "true")
    monkeypatch.setenv("MEMORY_ROLLING_DELETE", "true")
    monkeypatch.setenv("MEMORY_AUTO_EXTRACT", "true")
    monkeypatch.setenv("MEMORY_API_PORT", "9123")
    monkeypatch.setenv("MEMORY_API_KEYS", "k1, k2")
    monkeypatch.setenv("MEMORY_DEBUG", "true")

    env_cfg = MemoryConfig()
    assert env_cfg.recall.default_limit == 33
    assert env_cfg.recall.strength_enabled is True
    assert env_cfg.time_window.enable_rolling_delete is True
    assert env_cfg.extractor.enable_auto_extract is True
    assert env_cfg.api.port == 9123
    assert env_cfg.api.api_keys == ["k1", "k2"]
    assert env_cfg.debug is True
