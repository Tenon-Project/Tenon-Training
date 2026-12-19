"""TensorBoard 扫描的 SDK 缓存边界。"""

from __future__ import annotations
from src.tests.plugin_modules import plugin_paths_for

from pathlib import Path

import yaml


PLUGIN_ROOT = plugin_paths_for(__file__).root


def test_manifest_no_longer_declares_optimizer_tensorboard_namespace() -> None:
    manifest = yaml.safe_load((PLUGIN_ROOT / "plugin.yaml").read_text(encoding="utf-8"))

    assert manifest["api_version"] == 2
    assert manifest["sdk_version"] == "^4.0"
    assert "cache_keys" not in manifest
    assert "tensorboard_scan" not in {
        item["name"] for item in manifest["cache_namespaces"]
    }


def test_core_tensorboard_scan_has_no_redis_escape_hatch() -> None:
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
