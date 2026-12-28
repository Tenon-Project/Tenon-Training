"""training-core 调度器子包 V3 沙箱边界回归（原 training-scheduler，2026-12 并入 training-core）。"""
from src.tests.plugin_modules import plugin_paths_for

from pathlib import Path

import yaml

from src.apps.plugin.core.sandbox import PluginSandbox
from src.apps.plugin.permissions import get_manifest_permission_names


PLUGIN_ROOT = plugin_paths_for(__file__).root


def test_v3_scheduler_backend_passes_sandbox_scan():
    """调度器后端源码通过插件沙箱静态扫描，不产生任何告警。"""
    manifest = yaml.safe_load((PLUGIN_ROOT / "plugin.yaml").read_text(encoding="utf-8"))

    warnings = PluginSandbox().validate_plugin_code(
        str(PLUGIN_ROOT),
        get_manifest_permission_names(manifest),
    )

    assert warnings == []
