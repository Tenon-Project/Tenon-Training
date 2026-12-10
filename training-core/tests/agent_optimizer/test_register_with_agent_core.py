"""训练 Agent 工具模块的注册契约（宿主系统服务模式）。

历史：本文件原先测的是独立 optimizer 插件在 on_enable 里调用 agent-core
插件的 register_operation_module。agent-core 已删除，正确通道是宿主的声明式
系统服务 `agent_tools`（`self.ctx.agent_tools.register/unregister`）；
2026-12 优化器并入 training-core 后，注册者与模块 ID 都是 training-core。

现在要守的契约：
- manifest 声明 `system_services.agent_tools` 的两个 operation，否则调用被拒
- 不再依赖 agent-core，也不再声明它的 plugin.api 权限
- `build_module_spec()` 产出 SDK 冻结声明，宿主可直接消费
- 生命周期只经 `ctx.agent_tools`，不走插件间 API
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import yaml

from backend.agent_optimizer.operations import ALL_SPECS, build_module_spec


PLUGIN_ROOT = Path(__file__).resolve().parents[2]
MANIFEST_PATH = PLUGIN_ROOT / "plugin.yaml"


@pytest.fixture(scope="module")
def manifest() -> dict:
    """读取合并后的插件清单。"""
    return yaml.safe_load(MANIFEST_PATH.read_text(encoding="utf-8"))


class TestManifestDeclaresAgentToolsService:
    """工具模块的注册必须经声明式系统服务授权。"""

    def test_system_services_declares_agent_tools(self, manifest):
        services = manifest.get("system_services") or {}
        operations = services.get("agent_tools")
        assert isinstance(operations, list) and operations
        names = {item["operation"] for item in operations}
        assert names == {"module.register", "module.unregister"}

    def test_every_grant_has_purpose(self, manifest):
        """系统服务授权必须写明用途（契约层强制，缺了加载就失败）。"""
        for operation in (manifest.get("system_services") or {}).get("agent_tools") or []:
            purpose = operation.get("purpose")
            assert isinstance(purpose, dict) and purpose
            assert all(str(value).strip() for value in purpose.values())

    def test_no_agent_core_dependency(self, manifest):
        dep_ids = {item["id"] for item in manifest.get("dependencies") or []}
        assert "agent-core" not in dep_ids

    def test_no_agent_core_plugin_permissions(self, manifest):
        names = {item["permission"] for item in manifest.get("permissions") or []}
        leaked = {name for name in names if "agent-core" in name}
        assert leaked == set(), f"仍声明了已删除插件的权限: {sorted(leaked)}"

    def test_no_retired_plugin_api_grants(self, manifest):
        """并入后进程内直调，不再需要自调 plugin.api 授权。"""
        names = {item["permission"] for item in manifest.get("permissions") or []}
        leaked = {
            name for name in names
            if name.startswith("plugin.api:training-core.")
            or name.startswith("plugin.api:training-agent-optimizer.")
        }
        assert leaked == set(), f"仍声明了自调 plugin.api 授权: {sorted(leaked)}"

    def test_invoke_operation_hook_still_declared(self, manifest):
        """执行经 Hook 回插件，Hook 声明不能丢。"""
        names = {item["permission"] for item in manifest.get("permissions") or []}
        assert "plugin.hook" in names


class TestModuleSpecShape:
    """`build_module_spec()` 的产出必须是宿主能直接消费的结构。"""

    def test_spec_has_required_fields(self):
        spec = build_module_spec()
        assert spec.module_id == "training-core"
        assert spec.display_name
        assert spec.operations

    def test_every_operation_is_consumable(self):
        """每个操作都要有 operation_id 与合法风险等级，否则宿主会跳过它。"""
        allowed_risk = {"read", "write", "danger", "system"}
        for operation in build_module_spec().operations:
            assert operation.operation_id, operation
            assert operation.risk_level in allowed_risk, operation
            assert isinstance(operation.parameters_schema, dict), operation

    def test_all_specs_are_registered(self):
        """没有「声明了但没进模块」的死条目。"""
        declared = {operation["operation_id"] for operation in ALL_SPECS}
        exported = {operation.operation_id for operation in build_module_spec().operations}
        assert exported == declared


class TestLifecycleUsesSystemService:
    """生命周期只经 ctx.agent_tools，不再走插件间 API。"""

    def test_on_enable_registers_tool_module(self):
        from backend import TrainingCore

        registered: list[object] = []

        class _AgentTools:
            def register(self, declaration):
                registered.append(declaration)
                return declaration

            def unregister(self, module_id):
                return True

        class _Ctx:
            agent_tools = _AgentTools()

        plugin = SimpleNamespace(
            plugin_id="training-core",
            ctx=_Ctx(),
            call_plugin_api=_forbidden("不得再调用插件间 API"),
        )

        TrainingCore.on_enable(plugin)

        assert len(registered) == 1
        assert registered[0].module_id == "training-core"

    def test_on_disable_unregisters_tool_module(self):
        from backend import TrainingCore

        unregistered: list[str] = []

        class _AgentTools:
            def register(self, declaration):
                return declaration

            def unregister(self, module_id):
                unregistered.append(module_id)
                return True

        class _Ctx:
            agent_tools = _AgentTools()

        plugin = SimpleNamespace(
            plugin_id="training-core",
            ctx=_Ctx(),
            call_plugin_api=_forbidden("不得再调用插件间 API"),
            _clear_publishers=_noop,
        )

        with patch.object(TrainingCore, "_clear_publishers", _noop):
            TrainingCore.on_disable(plugin)

        assert unregistered == ["training-core"]


def _noop(*_args, **_kwargs):
    """忽略调用的桩。"""
    return None


def _forbidden(message: str):
    """返回一个一旦被调用就让测试失败的桩。"""

    def fail(*_args, **_kwargs):
        raise AssertionError(message)

    return fail
