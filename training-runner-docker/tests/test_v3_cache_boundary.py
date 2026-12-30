"""Docker Runner 的声明式缓存边界回归。"""
from __future__ import annotations

from pathlib import Path

import yaml


PLUGIN_ROOT = Path(__file__).resolve().parents[1]


def _manifest() -> dict:
    """读取插件清单。

    Returns:
        dict: plugin.yaml 解析后的字典。
    """
    return yaml.safe_load((PLUGIN_ROOT / "plugin.yaml").read_text(encoding="utf-8"))


def test_manifest_declares_only_bounded_v3_cache_namespaces():
    """清单只声明有界缓存命名空间，且不再保留 cache_keys 与缓存读写权限。"""
    manifest = _manifest()

    assert manifest["api_version"] == 2
    assert manifest["sdk_version"] == "^3.0"
    assert "cache_keys" not in manifest
    assert not {"cache.read", "cache.write"} & {
        item["permission"] for item in manifest["permissions"]
    }
    assert manifest["cache_namespaces"] == [
        {
            "name": "dispatch_state",
            "operations": ["get", "set", "add", "delete"],
            "key_fields": [
                {"name": "dispatch_id", "type": "str", "max_length": 64},
            ],
            "default_ttl_seconds": 604800,
            "max_ttl_seconds": 604800,
            "max_value_bytes": 16384,
            "loss_tolerance": "recoverable",
            "recovery": "reprobe_from_node",
            "sensitive": False,
        },
        {
            "name": "prep_state",
            "operations": ["get", "set", "delete"],
            "key_fields": [{"name": "handle_id", "type": "str", "max_length": 128}],
            "default_ttl_seconds": 3600,
            "max_ttl_seconds": 3600,
            "max_value_bytes": 262144,
            "loss_tolerance": "recoverable",
            "recovery": "recompute_on_dispatch",
            "sensitive": False,
        },
        {
            "name": "exec_state",
            "operations": ["get", "set", "delete"],
            "key_fields": [{"name": "handle_id", "type": "str", "max_length": 128}],
            "default_ttl_seconds": 604800,
            "max_ttl_seconds": 604800,
            "max_value_bytes": 262144,
            "loss_tolerance": "recoverable",
            "recovery": "reprobe_from_node",
            "sensitive": False,
        },
        {
            "name": "log_offset",
            "operations": ["get", "set", "delete"],
            "key_fields": [
                {"name": "handle_id", "type": "str", "max_length": 128},
                {"name": "stream", "type": "enum", "enum_values": ["stdout", "stderr"]},
            ],
            "default_ttl_seconds": 604800,
            "max_ttl_seconds": 604800,
            "max_value_bytes": 64,
            "loss_tolerance": "acceptable",
            "recovery": "rescan_from_start",
            "sensitive": False,
        },
        {
            "name": "schedule_demand",
            "operations": ["get", "set", "delete"],
            "key_fields": [{"name": "scope", "type": "enum", "enum_values": ["wake", "idle"]}],
            "default_ttl_seconds": 5,
            "max_ttl_seconds": 86400,
            "max_value_bytes": 512,
            "loss_tolerance": "acceptable",
            "recovery": "force_authoritative_monitor_scan",
            "sensitive": False,
        },
        {
            "name": "active_execs",
            "operations": ["get", "set", "delete"],
            "key_fields": [
                {"name": "scope", "type": "enum", "enum_values": ["active"]},
            ],
            "default_ttl_seconds": 604800,
            "max_ttl_seconds": 604800,
            "max_value_bytes": 262144,
            "loss_tolerance": "recoverable",
            "recovery": "rebuild_from_exec_keys",
            "sensitive": False,
        },
    ]


def test_runner_cache_service_cannot_construct_or_access_physical_keys():
    """缓存服务源码不得出现物理键前缀或直接引用 SDK 缓存后端。"""
    source = (PLUGIN_ROOT / "backend/services/state_cache.py").read_text(encoding="utf-8")
    monitor_source = (PLUGIN_ROOT / "backend/services/monitor.py").read_text(encoding="utf-8")

    forbidden = (
        "from src.plugin_sdk.cache import",
        "_cache_backend",
        "PREP_KEY_PREFIX",
        "EXEC_KEY_PREFIX",
        "LOG_OFFSET_KEY_PREFIX",
        "ACTIVE_EXECS_KEY",
        "runner-docker:",
    )
    for marker in forbidden:
        assert marker not in source
        assert marker not in monitor_source
