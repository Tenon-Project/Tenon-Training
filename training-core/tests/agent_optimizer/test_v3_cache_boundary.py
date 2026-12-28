"""TensorBoard 扫描的 SDK 缓存边界。"""

from __future__ import annotations
from src.tests.plugin_modules import plugin_paths_for

from pathlib import Path

import yaml


PLUGIN_ROOT = plugin_paths_for(__file__).root


def test_manifest_no_longer_declares_optimizer_tensorboard_namespace() -> None:
    """验证清单不再声明优化器时代的 tensorboard_scan 缓存命名空间。"""
    manifest = yaml.safe_load((PLUGIN_ROOT / "plugin.yaml").read_text(encoding="utf-8"))

    assert manifest["api_version"] == 2
    assert manifest["sdk_version"] == "^4.0"
    assert "cache_keys" not in manifest
    assert "tensorboard_scan" not in {
        item["name"] for item in manifest["cache_namespaces"]
    }


def test_core_tensorboard_scan_has_no_redis_escape_hatch() -> None:
    """验证 TensorBoard 扫描服务源码不含绕过 SDK 的 Redis 直访。"""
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
