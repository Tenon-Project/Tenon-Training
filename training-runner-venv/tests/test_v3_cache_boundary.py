"""Venv Runner 声明式缓存边界回归。"""
from __future__ import annotations

from pathlib import Path

import yaml


PLUGIN_ROOT = Path(__file__).resolve().parents[1]


def _manifest() -> dict:
    """读取插件清单文件。

    Returns:
        解析后的 plugin.yaml 内容字典。
    """
    return yaml.safe_load((PLUGIN_ROOT / "plugin.yaml").read_text(encoding="utf-8"))


def test_manifest_declares_only_bounded_v3_cache_namespaces():
    """验证清单只声明受限的 V3 逻辑缓存命名空间，不暴露物理缓存权限。"""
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
            "name": "node_output",
            "operations": ["get", "set", "delete"],
            "key_fields": [
                {"name": "request_id", "type": "str", "max_length": 128},
                {"name": "stream", "type": "enum", "enum_values": ["stdout", "stderr"]},
            ],
            "default_ttl_seconds": 3600,
            "max_ttl_seconds": 3600,
            "max_value_bytes": 360000,
            "loss_tolerance": "acceptable",
            "recovery": "recollect_from_node_when_available",
            "sensitive": True,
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
            "key_fields": [{"name": "scope", "type": "enum", "enum_values": ["active"]}],
            "default_ttl_seconds": 604800,
            "max_ttl_seconds": 604800,
            "max_value_bytes": 262144,
            "loss_tolerance": "recoverable",
            "recovery": "rebuild_from_exec_keys",
            "sensitive": False,
        },
    ]


def test_runner_cache_services_cannot_construct_or_access_physical_keys():
    """验证缓存服务源码不再直接构造或访问物理缓存键。"""
    sources = [
        (PLUGIN_ROOT / "backend/services/state_cache.py").read_text(encoding="utf-8"),
        (PLUGIN_ROOT / "backend/services/monitor.py").read_text(encoding="utf-8"),
    ]
    forbidden = (
        "from src.plugin_sdk.cache import",
        "_cache_backend",
        "PREP_KEY_PREFIX",
        "EXEC_KEY_PREFIX",
        "LOG_OFFSET_KEY_PREFIX",
        "OUTPUT_KEY_PREFIX",
        "ACTIVE_EXECS_KEY",
    )
    import ast
    for source in sources:
        for marker in forbidden:
            assert marker not in source
        # 能力动作（plugin:training-runner-venv:probe）不是物理缓存键，
        # 这里继续拒绝真正的物理键字面量。
        assert not any(isinstance(node, ast.Constant) and isinstance(node.value, str)
                       and node.value.startswith("runner-venv:") for node in ast.walk(ast.parse(source)))
