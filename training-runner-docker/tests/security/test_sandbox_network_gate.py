"""本插件按生效权限加载并注册网络预检接口的守护测试。

验证 Docker Runner 以沙箱模式加载、gang 网络预检 plugin_api 完成注册，
且无可信调度委托的调用被拒绝（对应安全矩阵 plugin_runtime.static_sandbox_scan）。
"""
from src.tests.plugin_modules import plugin_paths_for

from pathlib import Path

import pytest

from src.apps.plugin.core.sandbox import PluginExecutionError

PLUGIN_ROOT = plugin_paths_for(__file__).root

pytestmark = pytest.mark.security


@pytest.mark.django_db(transaction=True)
def test_docker_runner_loads_and_registers_sandboxed_network_hook():
    """验证 Docker Runner 在沙箱模式下加载并注册网络预检接口，无可信委托的调用被拒绝。"""
    from src.apps.plugin.core.loader import PluginLoader
    from src.apps.plugin.core.registry import PluginRegistry
    from src.apps.plugin.models import Plugin
    from src.apps.plugin.permissions import get_effective_permission_names, get_manifest_approval_ids

    plugin_id = PLUGIN_ROOT.name
    directory = str(PLUGIN_ROOT)
    loader = PluginLoader()
    manifest = loader.load_manifest(directory)
    approvals = get_manifest_approval_ids(manifest)
    registry = PluginRegistry()
    api_name = "training.runner.gang.network.prepare"
    Plugin.objects.update_or_create(
        name=plugin_id,
        defaults={"directory_name": plugin_id, "version": manifest["version"], "status": "enabled"},
    )

    loader.load_plugin(
        directory,
        permissions_override=get_effective_permission_names(manifest, approvals),
        approved_capability_ids=approvals,
    )
    try:
        assert registry.get_context(plugin_id).sandbox_disabled is False
        assert registry.get_plugin_api(plugin_id, api_name) is not None
        with pytest.raises(PluginExecutionError, match="可信的调度委托") as rejected:
            registry.call_plugin_api("system", plugin_id, api_name, {})
        assert isinstance(rejected.value.__cause__, PermissionError)
    finally:
        loader.unload_plugin(plugin_id)
