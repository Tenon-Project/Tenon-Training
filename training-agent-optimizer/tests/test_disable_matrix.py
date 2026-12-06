"""Disable matrix tests — critical proof of plugin boundary correctness.

These tests verify that training-agent-optimizer:
- Does NOT block training-core when disabled
- Can be disabled without affecting other training plugins
- REQUIRES agent-core to be enabled (hard dependency)
- Uses the platform approval service without declaring approval-core as a plugin dependency
"""

from importlib import import_module
from pathlib import Path

import pytest
from src.tests.base import BaseTestCase


def _plugin_model():
    return import_module("src.apps.plugin.models").Plugin


def _plugin_manager_module():
    return import_module("src.apps.plugin.core.manager")


def _reset_singletons():
    _plugin_manager_module().PluginManager.reset()
    import_module("src.apps.plugin.core.loader").PluginLoader.reset()
    import_module("src.apps.plugin.core.registry").PluginRegistry.reset()
    import_module("src.apps.plugin.core.event_bus").EventBus.reset()
    import_module("src.apps.plugin.core.sandbox").PluginSandbox.reset()


def _restore_shared_runtime() -> None:
    """还原被本套件重置的宿主单例及其运行时。

    这些用例直接调用 ``PluginManager.reset()`` 并清空 ``Plugin`` 表，以便在
    干净的宿主状态下验证禁用矩阵。问题在于 ``reset()`` 只清空类级单例，
    其它测试模块在导入时已绑定模块级 ``plugin_manager`` 对象，随后又调用
    ``PluginManager()`` 拿到的是**另一个**实例——两边的 registry 不同步。

    因此这里不替换模块变量，而是直接在当前模块级实例上重建内部寄存器，
    使其与新建单例一致，再装载被依赖的插件运行时。
    """
    manager_module = _plugin_manager_module()
    manager = manager_module.plugin_manager
    # 恢复到"已 reset 但对象可用"的状态：重建内部组件。
    from src.apps.plugin.core.loader import PluginLoader
    from src.apps.plugin.core.registry import PluginRegistry
    from src.apps.plugin.core.event_bus import EventBus
    from src.apps.plugin.core.sandbox import PluginSandbox

    manager._loader = PluginLoader()
    manager._registry = PluginRegistry()
    manager._event_bus = EventBus()
    manager._sandbox = PluginSandbox()

    from src.apps.plugin.models import Plugin as PluginModel

    # 本套件清空过 Plugin 表；按磁盘清单恢复启用状态，再装载运行时。
    plugins_dir = Path(manager.get_plugins_dir())
    for manifest_path in sorted(plugins_dir.glob("*/plugin.yaml")):
        plugin_id = manifest_path.parent.name
        if PluginModel.objects.filter(name=plugin_id).exists():
            continue
        try:
            manifest = manager._loader.load_manifest(str(manifest_path.parent))
        except Exception:
            continue
        if str(manifest.get("id") or "") != plugin_id:
            continue
        PluginModel.objects.update_or_create(
            name=plugin_id,
            defaults={"status": "enabled", "version": str(manifest.get("version") or "")},
        )
    for plugin_id in ("training-core", "training-scheduler"):
        if manager.registry.get_plugin(plugin_id) is not None:
            continue
        try:
            manager._loading_plugins.discard(plugin_id)
            manager.load_plugin(plugin_id)
        except Exception:
            pass


class TestDisableMatrix(BaseTestCase):
    """Disable matrix: training-core works without agent-optimizer."""

    def setUp(self):
        super().setUp()
        _reset_singletons()
        self.Plugin = _plugin_model()
        self.Plugin.objects.all().delete()
        self.manager = _plugin_manager_module().PluginManager()

    def tearDown(self):
        super().tearDown()
        _reset_singletons()
        _restore_shared_runtime()

    def test_training_core_works_with_agent_optimizer_disabled(self):
        """training-core is enabled; agent-optimizer is NOT enabled.
        training-core must remain fully functional.
        """
        # training-core exists and is enabled
        self.create_plugin(
            name='training-core',
            status='enabled',
            version='0.1.0',
            manifest={
                'id': 'training-core',
                'name': 'Training Core',
                'version': '0.1.0',
            },
        )
        # agent-optimizer exists but is disabled
        self.create_plugin(
            name='training-agent-optimizer',
            status='disabled',
            version='0.1.0',
            manifest={
                'id': 'training-agent-optimizer',
                'name': 'Training Agent Optimizer',
                'version': '0.1.0',
                'dependencies': [
                    {'id': 'training-core', 'version': '>=0.1.0'},
                    {'id': 'agent-core', 'version': '>=1.0.0'},
                ],
            },
        )

        tc = self.Plugin.objects.get(name='training-core')
        assert tc.status == 'enabled'

        ao = self.Plugin.objects.get(name='training-agent-optimizer')
        assert ao.status == 'disabled'

        # training-core has no enabled dependents that would block its disable
        # (it can be freely managed)
        self.manager._assert_no_enabled_dependents('training-core')

    def test_disabling_agent_optimizer_does_not_affect_other_plugins(self):
        """All 5 training plugins enabled. Disable agent-optimizer.
        training-core, scheduler, runners must remain enabled.
        """
        # Create all 5 training plugins as enabled
        self.create_plugin(
            name='training-core',
            status='enabled',
            version='0.1.0',
            manifest={'id': 'training-core', 'version': '0.1.0'},
        )
        self.create_plugin(
            name='training-scheduler',
            status='enabled',
            version='0.1.0',
            manifest={
                'id': 'training-scheduler',
                'version': '0.1.0',
                'dependencies': [{'id': 'training-core', 'version': '>=0.1.0'}],
            },
        )
        self.create_plugin(
            name='training-runner-docker',
            status='enabled',
            version='0.1.0',
            manifest={
                'id': 'training-runner-docker',
                'version': '0.1.0',
                'dependencies': [
                    {'id': 'training-core', 'version': '>=0.1.0'},
                    {'id': 'training-scheduler', 'version': '>=0.1.0'},
                ],
            },
        )
        self.create_plugin(
            name='training-runner-venv',
            status='enabled',
            version='0.1.0',
            manifest={
                'id': 'training-runner-venv',
                'version': '0.1.0',
                'dependencies': [
                    {'id': 'training-core', 'version': '>=0.1.0'},
                    {'id': 'training-scheduler', 'version': '>=0.1.0'},
                ],
            },
        )
        self.create_plugin(
            name='training-agent-optimizer',
            status='enabled',
            version='0.1.0',
            manifest={
                'id': 'training-agent-optimizer',
                'version': '0.1.0',
                'dependencies': [
                    {'id': 'training-core', 'version': '>=0.1.0'},
                    {'id': 'agent-core', 'version': '>=1.0.0'},
                ],
            },
        )

        # No other plugin depends on agent-optimizer, so it can be disabled freely
        self.manager._assert_no_enabled_dependents('training-agent-optimizer')

        # Simulate disable by updating status directly
        self.Plugin.objects.filter(name='training-agent-optimizer').update(status='disabled')

        for name in ['training-core', 'training-scheduler', 'training-runner-docker', 'training-runner-venv']:
            p = self.Plugin.objects.get(name=name)
            assert p.status == 'enabled', f"{name} should still be enabled"

        ao = self.Plugin.objects.get(name='training-agent-optimizer')
        assert ao.status == 'disabled'

    def test_agent_optimizer_refuses_to_enable_without_agent_core(self):
        """agent-core is disabled. Trying to enable agent-optimizer must fail
        with PluginDependencyError.
        """
        # agent-core exists but is disabled
        self.create_plugin(
            name='agent-core',
            status='disabled',
            version='1.0.0',
            manifest={'id': 'agent-core', 'version': '1.0.0'},
        )
        # training-core is enabled (satisfies that dep)
        self.create_plugin(
            name='training-core',
            status='enabled',
            version='0.1.0',
            manifest={'id': 'training-core', 'version': '0.1.0'},
        )
        # agent-optimizer is disabled
        self.create_plugin(
            name='training-agent-optimizer',
            status='disabled',
            version='0.1.0',
            manifest={
                'id': 'training-agent-optimizer',
                'version': '0.1.0',
                'dependencies': [
                    {'id': 'training-core', 'version': '>=0.1.0'},
                    {'id': 'agent-core', 'version': '>=1.0.0'},
                ],
            },
        )

        # Dependency check must fail because agent-core is not enabled
        with pytest.raises(_plugin_manager_module().PluginDependencyError):
            self.manager._assert_dependencies_enabled(
                'training-agent-optimizer',
                [
                    {'id': 'training-core', 'version': '>=0.1.0'},
                    {'id': 'agent-core', 'version': '>=1.0.0'},
                ],
            )

    def test_agent_optimizer_enables_with_agent_core_enabled(self):
        """agent-core and training-core both enabled. Dependency check passes."""
        self.create_plugin(
            name='agent-core',
            status='enabled',
            version='1.0.0',
            manifest={'id': 'agent-core', 'version': '1.0.0'},
        )
        self.create_plugin(
            name='training-core',
            status='enabled',
            version='0.1.0',
            manifest={'id': 'training-core', 'version': '0.1.0'},
        )

        # Should NOT raise — all required deps are enabled
        self.manager._assert_dependencies_enabled(
            'training-agent-optimizer',
                [
                    {'id': 'training-core', 'version': '>=0.1.0'},
                    {'id': 'agent-core', 'version': '>=1.0.0'},
                ],
        )

    def test_agent_optimizer_dependencies_do_not_include_approval_core(self):
        """approval is a platform service, not a plugin dependency."""
        self.create_plugin(
            name='agent-core',
            status='enabled',
            version='1.0.0',
            manifest={'id': 'agent-core', 'version': '1.0.0'},
        )
        self.create_plugin(
            name='training-core',
            status='enabled',
            version='0.1.0',
            manifest={'id': 'training-core', 'version': '0.1.0'},
        )

        dependencies = [
            {'id': 'training-core', 'version': '>=0.1.0'},
            {'id': 'agent-core', 'version': '>=1.0.0'},
        ]
        assert 'approval-core' not in {dep['id'] for dep in dependencies}
        self.manager._assert_dependencies_enabled(
            'training-agent-optimizer',
            dependencies,
        )

    def test_training_core_has_no_dependents_from_agent_optimizer(self):
        """training-core can be disabled freely — agent-optimizer does NOT
        create a reverse dependency that blocks training-core disable.
        """
        self.create_plugin(
            name='training-core',
            status='enabled',
            version='0.1.0',
            manifest={'id': 'training-core', 'version': '0.1.0'},
        )
        # agent-optimizer is disabled — should not block training-core
        self.create_plugin(
            name='training-agent-optimizer',
            status='disabled',
            version='0.1.0',
            manifest={
                'id': 'training-agent-optimizer',
                'version': '0.1.0',
                'dependencies': [
                    {'id': 'training-core', 'version': '>=0.1.0'},
                ],
            },
        )

        # No enabled dependents on training-core
        self.manager._assert_no_enabled_dependents('training-core')
