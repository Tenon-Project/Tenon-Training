"""SDK-v3 cache boundary for the training Agent tool module（原 optimizer）。"""

from __future__ import annotations

from pathlib import Path

import yaml


PLUGIN_ROOT = Path(__file__).resolve().parents[2]


def test_optimizer_declares_only_a_typed_tensorboard_scan_namespace() -> None:
    manifest = yaml.safe_load((PLUGIN_ROOT / "plugin.yaml").read_text(encoding="utf-8"))

    assert manifest["api_version"] == 2
    assert manifest["sdk_version"] == "^4.0"
    assert "cache_keys" not in manifest
    # 合并后 core 其它子系统仍使用通用 cache 权限；这里只锁 TensorBoard 扫描
    # 自己的命名空间必须是声明式类型化的（不暴露物理 Redis key）。
    by_name = {item["name"]: item for item in manifest["cache_namespaces"]}
    assert by_name["tensorboard_scan"] == {
        "name": "tensorboard_scan",
        "operations": ["get", "set"],
        "key_fields": [
            {"name": "job_id", "type": "str", "max_length": 128},
            {"name": "node_uuid", "type": "str", "max_length": 128},
        ],
        "default_ttl_seconds": 86_400,
        "max_ttl_seconds": 86_400,
        "max_value_bytes": 128,
        "loss_tolerance": "acceptable",
        "recovery": "rescan_from_start",
        "sensitive": False,
    }


def test_tensorboard_scan_has_no_redis_escape_hatch() -> None:
    source = (PLUGIN_ROOT / "backend" / "agent_optimizer" / "services" / "tensorboard_scan.py").read_text(
        encoding="utf-8"
    )

    for forbidden in (
        "host_get_redis_client",
        "_REDIS_KEY_PREFIX",
        "redis_client.get(",
        "redis_client.setex(",
        "cache_get(",
        "cache_set(",
    ):
        assert forbidden not in source
