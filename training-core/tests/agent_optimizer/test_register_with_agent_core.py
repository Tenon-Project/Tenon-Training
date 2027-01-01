"""训练 Agent 工具的清单、加载与权限目录。"""

from __future__ import annotations
from src.tests.plugin_modules import plugin_paths_for

from pathlib import Path

import pytest
import yaml

from backend.agent_optimizer.operations import ALL_SPECS, build_module_spec


PLUGIN_ROOT = plugin_paths_for(__file__).root
MANIFEST_PATH = PLUGIN_ROOT / "plugin.yaml"


@pytest.fixture(scope="module")
def manifest() -> dict:
    """读取合并后的插件清单。"""
    return yaml.safe_load(MANIFEST_PATH.read_text(encoding="utf-8"))


class TestManifestDeclaresAgentToolsService:
    """工具模块的注册必须经声明式系统服务授权。"""

    def test_system_services_declares_agent_tools(self, manifest):
        """验证系统服务声明中 agent_tools 仅授权 module.register。"""
        services = manifest.get("system_services") or {}
        operations = services.get("agent_tools")
        assert isinstance(operations, list) and operations
        names = {item["operation"] for item in operations}
        assert names == {"module.register"}

    def test_manifest_selects_provider_and_hook(self, manifest):
        """验证清单正确选择 provider 与 Hook 组合。"""
        assert manifest["agent_tools"] == [{
            "module_id": "training-core",
            "hook_name": "invoke_operation",
            "provider": "build_agent_tool_module",
        }]

    def test_every_grant_has_purpose(self, manifest):
        """系统服务授权必须写明用途（契约层强制，缺了加载就失败）。"""
        for operation in (manifest.get("system_services") or {}).get("agent_tools") or []:
            purpose = operation.get("purpose")
            assert isinstance(purpose, dict) and purpose
            assert all(str(value).strip() for value in purpose.values())

    def test_no_agent_core_dependency(self, manifest):
        """验证清单不再依赖已删除的 agent-core 插件。"""
        dep_ids = {item["id"] for item in manifest.get("dependencies") or []}
        assert "agent-core" not in dep_ids

    def test_no_agent_core_plugin_permissions(self, manifest):
        """验证清单不再声明已删除插件的权限。"""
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
        """验证模块声明包含 module_id、显示名与非空操作列表。"""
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


@pytest.mark.django_db(transaction=True)
def test_restore_agent_catalog_keeps_loaded_runtime(ensure_training_core_runtime, monkeypatch):
    """验证目录数据丢失后可重建且不触发插件重载。"""
    from src.apps.agent.models import AgentOperationModule
    from src.apps.plugin.core.manager import plugin_manager

    from training_core_manifest_utils import effective_manifest

    plugin = plugin_manager.registry.get_plugin("training-core")
    modules = AgentOperationModule.objects.filter(module_id="training-core")
    original = modules.get()
    modules.delete()
    monkeypatch.setattr(plugin_manager, "load_plugin", lambda *args, **kwargs: pytest.fail("unexpected reload"))
    ensure_training_core_runtime(effective_manifest())
    ensure_training_core_runtime(effective_manifest())
    assert plugin_manager.registry.get_plugin("training-core") is plugin
    restored = modules.get()
    assert restored.source_plugin_id == original.source_plugin_id
    assert restored.operations == original.operations


@pytest.mark.django_db(transaction=True)
def test_loader_registers_tools_and_catalog_applies_grants():
    """验证加载器注册工具且目录按权限授权过滤工具集。"""
    from uuid import uuid4

    from src.apps.agent.models import AgentOperationModule
    from src.apps.agent.services.tool_catalog import available_tools
    from src.apps.agent.tools.base import ToolContext
    from src.apps.auth.service import invalidate
    from src.apps.permission_manager.models import UserPermissionNode
    from src.apps.permission_manager.services import PermissionSeedService
    from src.apps.plugin.core.database import PluginModelRegistry
    from src.apps.user_manager.models import User

    stored = AgentOperationModule.objects.get(module_id="training-core")
    assert stored.source_plugin_id == "training-core"
    assert len(stored.operations) == 24

    PermissionSeedService().sync_tables(apply_default_groups=False)
    observer = User.objects.create(userName="training-observer", passwordSalt="observer-salt")
    UserPermissionNode.objects.create(user=observer, node="agent.use")
    UserPermissionNode.objects.create(user=observer, node="plugin.training-core.training.agent.observe")
    invalidate(observer.pk)
    tools = {tool.name: tool for tool in available_tools(observer, "full_access")}
    assert {"training.list_jobs", "training.list_experiments", "training.get_budget"} <= tools.keys()
    assert "training.adjust_job_priority" not in tools

    project_model = PluginModelRegistry.get("training-core", "Project")
    member_model = PluginModelRegistry.get("training-core", "ProjectMember")
    project = project_model.objects.create(
        id=uuid4(), name="训练项目", owner_user_id=observer.pk,
        budget_source_user_id=observer.pk, created_by_id=observer.pk,
    )
    member_model.objects.create(project_id=project.pk, user_id=observer.pk, role="owner")
    context = ToolContext(user=observer, user_id=observer.pk, username=observer.userName)
    datasets = tools["training.list_datasets"].handler
    versions = tools["training.list_dataset_versions"].handler
    assert datasets({"project_id": str(project.pk)}, context)["datasets"] == []
    foreign = project_model.objects.create(
        id=uuid4(), name="其他项目", owner_user_id=observer.pk + 1,
        budget_source_user_id=observer.pk + 1, created_by_id=observer.pk + 1,
    )
    assert datasets({"project_id": str(foreign.pk)}, context)["outcome"] == "failed"
    assert versions({"project_id": str(project.pk), "dataset_id": str(uuid4())}, context)["outcome"] == "failed"
    experiments = tools["training.list_experiments"].handler
    assert experiments({"project_id": str(project.pk)}, context)["experiments"] == []
    assert experiments({"project_id": str(uuid4())}, context)["outcome"] == "failed"

    UserPermissionNode.objects.create(user=observer, node="plugin.training-core.training.scheduler.admin")
    invalidate(observer.pk)
    names = {tool.name for tool in available_tools(observer, "full_access")}
    assert "training.adjust_job_priority" in names
