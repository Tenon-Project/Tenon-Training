"""训练核心 Agent 工具模块的清单契约测试（原 training-agent-optimizer 插件）。

优化器 2026-12 并入 training-core 后，工具模块的声明源是 core 的
``backend/agent_optimizer/hooks.py`` + 合并后的 ``plugin.yaml``。这里通过真实
loader 与 ``HookRegistry.merge_with_yaml`` 校验工具、审批类型、事件、审计与
缓存命名空间仍在合并后的清单里生效。
"""
import os
import warnings

import pytest

from src.apps.plugin.core.loader import PluginLoader
from src.plugin_sdk.hook_registry import HookDefinitions, HookRegistry


# tests/agent_optimizer/ 的上级两级即插件根
PLUGIN_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
PLUGIN_ID = "training-core"


@pytest.fixture(scope="module")
def manifest():
    """通过真实 loader 加载合并后的插件清单并与 Hook 注册表合并。"""
    loader = PluginLoader()
    raw = loader.load_manifest(PLUGIN_DIR)
    plugin_class = loader._find_plugin_class(
        PLUGIN_ID,
        os.path.join(PLUGIN_DIR, "backend"),
        raw,
        sandbox_disabled=True,
        permissions=None,
    )
    hook_defs = getattr(plugin_class, "_hook_definitions", HookDefinitions())
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        return HookRegistry.merge_with_yaml(hook_defs, raw, PLUGIN_ID)


class TestManifestLoads:
    """清单加载与基础字段测试。"""

    def test_manifest_loads(self, manifest):
        """验证合并后的清单可被成功加载为字典。"""
        assert manifest is not None
        assert isinstance(manifest, dict)

    def test_manifest_has_required_fields(self, manifest):
        """验证清单包含必填字段且版本契约正确。"""
        assert manifest["id"] == PLUGIN_ID
        assert manifest["api_version"] == 2
        assert manifest["sdk_version"] == "^4.0"
        assert "permissions" in manifest
        assert "permission_items" in manifest

    def test_auto_enable_is_false(self, manifest):
        """验证清单不自动启用（auto_enable 为 False）。"""
        assert manifest.get("auto_enable") is False


class TestManifestGuardAndServices:
    """清单中 Guard 与系统服务声明测试。"""

    def test_agent_guard_kinds_declared(self, manifest):
        """验证 Agent 写操作对应的 guard kinds 均已声明。"""
        kinds = {entry["id"] for entry in manifest["guard"]["kinds"]}
        assert {
            "submit_job",
            "kill_job",
            "requeue_job",
            "cancel_job",
            "adjust_job_priority",
        }.issubset(kinds)

    def test_agent_tools_uses_system_service(self, manifest):
        """工具模块经声明式系统服务 `agent_tools` 注册，不依赖任何插件。"""
        services = manifest.get("system_services") or {}
        assert "agent_tools" in services

    def test_no_retired_plugin_dependency(self, manifest):
        """验证清单不再依赖已退役的 training-agent-optimizer 插件。"""
        deps = manifest.get("dependencies") or []
        dep_ids = {d["id"] for d in deps if isinstance(d, dict)}
        assert "training-agent-optimizer" not in dep_ids


class TestManifestPermissions:
    """清单权限与调度任务声明测试。"""

    def test_agent_permissions_declared(self, manifest):
        """验证 Agent 工具所需权限均在清单中声明。"""
        permission_names = {p["permission"] for p in manifest["permissions"]}
        expected = {
            "plugin.telemetry.read",
            "plugin.hook",
            "audit.define",
            "audit.write",
            "permission.define",
            "event.subscribe",
            "command.execute_node",
            "plugin.artifact.upload",
            "worker.handler",
            "worker.enqueue",
            "plugin.guard.kind",
        }
        missing = expected - permission_names
        assert not missing, f"manifest missing permissions: {sorted(missing)}"

    def test_tensorboard_scan_has_one_schedule(self, manifest):
        """验证 TensorBoard 扫描仅注册一个调度任务。"""
        tasks = [
            item["task_type"] for item in manifest["scheduler_jobs"]
            if "tensorboard" in item["task_type"] and "scan" in item["task_type"]
        ]
        assert tasks == ["training_core.tensorboard_scan"]

    def test_permission_items_present(self, manifest):
        """验证 Agent 三档观察/建议/迭代权限项均已定义。"""
        perm_codes = {item["permission"] for item in manifest["permission_items"]}
        assert "training.agent.observe" in perm_codes
        assert "training.agent.suggest" in perm_codes
        assert "training.agent.iterate" in perm_codes


class TestManifestHooks:
    """清单 Hook 声明测试。"""

    def test_invoke_operation_hook_declared(self, manifest):
        """验证 invoke_operation Hook 已在清单中声明。"""
        hook_names = {h["name"] for h in manifest["plugin_hooks"]}
        assert "invoke_operation" in hook_names

    def test_invoke_operation_handler_correct(self, manifest):
        """验证 invoke_operation Hook 的处理器可调用。"""
        invoke_hook = next(h for h in manifest["plugin_hooks"] if h["name"] == "invoke_operation")
        assert callable(invoke_hook["handler"])


class TestManifestAuditAndEvents:
    """清单审计动作与事件发布声明测试。"""

    def test_audit_actions_present(self, manifest):
        """验证 Agent 关键审计动作均已注册。"""
        action_names = {a["action"] for a in manifest["audit_actions"]}
        assert "training.agent.tool_invoked" in action_names
        assert "training.agent.unauthorized_attempt" in action_names
        assert "training.agent.suggestion_proposed" in action_names
        assert "training.agent.budget_check_failed" in action_names

    def test_events_publishes_present(self, manifest):
        """验证 Agent 相关事件均已声明可发布。"""
        published = {e["name"] for e in manifest["events"]}
        assert "training.agent.suggestion_proposed" in published
        assert "training.agent.unauthorized_attempt" in published
        assert "training.agent.budget_exhausted" in published


class TestOperationConstants:
    """操作常量清单测试。"""

    def test_readonly_operation_constants_present(self):
        """验证只读操作常量数量与关键成员完整。"""
        from backend.agent_optimizer.definitions import PHASE_1A_READONLY_OPERATIONS

        assert len(PHASE_1A_READONLY_OPERATIONS) == 12
        assert {"training.list_datasets", "training.list_dataset_versions"} <= set(PHASE_1A_READONLY_OPERATIONS)
        assert "training.list_projects" in PHASE_1A_READONLY_OPERATIONS
        assert "training.list_jobs" in PHASE_1A_READONLY_OPERATIONS
        assert "training.get_budget" in PHASE_1A_READONLY_OPERATIONS
        assert "training.list_queue" in PHASE_1A_READONLY_OPERATIONS
        assert "training.list_gpu_pools" in PHASE_1A_READONLY_OPERATIONS
        assert "training.get_gpu_inventory" in PHASE_1A_READONLY_OPERATIONS

    def test_scheduler_write_operations_listed(self):
        """验证调度器写操作清单仅含队列重排/取消/调优先级三项。"""
        from backend.agent_optimizer.definitions import PHASE_5_SCHEDULER_WRITE_OPERATIONS

        assert set(PHASE_5_SCHEDULER_WRITE_OPERATIONS) == {
            "training.requeue_job",
            "training.cancel_job",
            "training.adjust_job_priority",
        }

    def test_phase1b_write_operations_listed(self):
        """验证 Phase 1B 写操作仅含提交与终止作业两项。"""
        from backend.agent_optimizer.definitions import PHASE_1B_WRITE_OPERATIONS

        assert len(PHASE_1B_WRITE_OPERATIONS) == 2
        assert "training.submit_job" in PHASE_1B_WRITE_OPERATIONS
        assert "training.kill_job" in PHASE_1B_WRITE_OPERATIONS

    def test_phase4_write_operations_registered(self):
        """验证 Phase 4 写操作均已在操作规格表注册。"""
        from backend.agent_optimizer.definitions import PHASE_4_WRITE_OPERATIONS
        from backend.agent_optimizer.operations import get_spec

        assert len(PHASE_4_WRITE_OPERATIONS) == 5
        for operation_id in PHASE_4_WRITE_OPERATIONS:
            assert get_spec(operation_id) is not None


class TestInvokeOperationRouting:
    """invoke_operation 路由回归测试。"""

    def test_phase1b_submit_job_not_refused(self):
        """验证提交作业操作不再被拒绝而是成功路由执行。"""
        from backend.agent_optimizer.hooks import invoke_operation
        from unittest.mock import patch, MagicMock

        with patch("backend.agent_optimizer.hooks.get_plugin") as mock_get_plugin, \
             patch("backend.agent_optimizer.adapters.training_write.execute_write_operation") as mock_write:
            mock_get_plugin.return_value = MagicMock()
            mock_write.return_value = {"success": True, "job": {"id": 1}}
            result = invoke_operation({"operation_id": "training.submit_job", "args": {}})
            assert result["success"] is True

    def test_missing_operation_id_returns_error(self):
        """验证缺少 operation_id 时返回明确错误。"""
        from backend.agent_optimizer.hooks import invoke_operation

        result = invoke_operation({})
        assert result["success"] is False
        assert result["error"] == "missing_operation_id"
