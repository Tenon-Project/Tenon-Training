"""SDK-v3 cache boundary for the training Agent optimizer."""

from __future__ import annotations

from pathlib import Path

import yaml


PLUGIN_ROOT = Path(__file__).resolve().parents[1]


def test_optimizer_declares_only_a_typed_tensorboard_scan_namespace() -> None:
    manifest = yaml.safe_load((PLUGIN_ROOT / "plugin.yaml").read_text(encoding="utf-8"))

    assert manifest["api_version"] == 2
    assert manifest["sdk_version"] == "^4.0"
    assert "cache_keys" not in manifest
    assert not {
        "cache.read",
        "cache.write",
    } & {item["permission"] for item in manifest["permissions"]}
    assert manifest["cache_namespaces"] == [
        {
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
    ]


def test_tensorboard_scan_has_no_redis_escape_hatch() -> None:
    source = (PLUGIN_ROOT / "backend" / "services" / "tensorboard_scan.py").read_text(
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
