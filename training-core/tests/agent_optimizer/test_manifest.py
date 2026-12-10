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
    def test_manifest_loads(self, manifest):
        assert manifest is not None
        assert isinstance(manifest, dict)

    def test_manifest_has_required_fields(self, manifest):
        assert manifest["id"] == PLUGIN_ID
        assert manifest["api_version"] == 2
        assert manifest["sdk_version"] == "^4.0"
        assert "permissions" in manifest
        assert "permission_items" in manifest

    def test_auto_enable_is_false(self, manifest):
        assert manifest.get("auto_enable") is False


class TestManifestGuardAndServices:
    def test_agent_guard_kinds_declared(self, manifest):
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
        deps = manifest.get("dependencies") or []
        dep_ids = {d["id"] for d in deps if isinstance(d, dict)}
        assert "training-agent-optimizer" not in dep_ids


class TestManifestPermissions:
    def test_agent_permissions_declared(self, manifest):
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

    def test_tensorboard_cursor_uses_declared_cache_namespace(self, manifest):
        namespaces = {item["name"]: item for item in manifest["cache_namespaces"]}
        assert namespaces["tensorboard_scan"] == {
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

    def test_permission_items_present(self, manifest):
        perm_codes = {item["permission"] for item in manifest["permission_items"]}
        assert "training.agent.observe" in perm_codes
        assert "training.agent.suggest" in perm_codes
        assert "training.agent.iterate" in perm_codes


class TestManifestHooks:
    def test_invoke_operation_hook_declared(self, manifest):
        hook_names = {h["name"] for h in manifest["plugin_hooks"]}
        assert "invoke_operation" in hook_names

    def test_invoke_operation_handler_correct(self, manifest):
        invoke_hook = next(h for h in manifest["plugin_hooks"] if h["name"] == "invoke_operation")
        assert callable(invoke_hook["handler"])


class TestManifestAuditAndEvents:
    def test_audit_actions_present(self, manifest):
        action_names = {a["action"] for a in manifest["audit_actions"]}
        assert "training.agent.tool_invoked" in action_names
        assert "training.agent.unauthorized_attempt" in action_names
        assert "training.agent.suggestion_proposed" in action_names
        assert "training.agent.budget_check_failed" in action_names

    def test_events_publishes_present(self, manifest):
        published = {e["name"] for e in manifest["events"]}
        assert "training.agent.suggestion_proposed" in published
        assert "training.agent.unauthorized_attempt" in published
        assert "training.agent.budget_exhausted" in published


class TestOperationConstants:
    def test_readonly_operation_constants_present(self):
        from backend.agent_optimizer.definitions import PHASE_1A_READONLY_OPERATIONS

        assert len(PHASE_1A_READONLY_OPERATIONS) == 10
        assert "training.list_projects" in PHASE_1A_READONLY_OPERATIONS
        assert "training.list_jobs" in PHASE_1A_READONLY_OPERATIONS
        assert "training.get_budget" in PHASE_1A_READONLY_OPERATIONS
        assert "training.list_queue" in PHASE_1A_READONLY_OPERATIONS
        assert "training.list_gpu_pools" in PHASE_1A_READONLY_OPERATIONS
        assert "training.get_gpu_inventory" in PHASE_1A_READONLY_OPERATIONS

    def test_scheduler_write_operations_listed(self):
        from backend.agent_optimizer.definitions import PHASE_5_SCHEDULER_WRITE_OPERATIONS

        assert set(PHASE_5_SCHEDULER_WRITE_OPERATIONS) == {
            "training.requeue_job",
            "training.cancel_job",
            "training.adjust_job_priority",
        }

    def test_phase1b_write_operations_listed(self):
        from backend.agent_optimizer.definitions import PHASE_1B_WRITE_OPERATIONS

        assert len(PHASE_1B_WRITE_OPERATIONS) == 2
        assert "training.submit_job" in PHASE_1B_WRITE_OPERATIONS
        assert "training.kill_job" in PHASE_1B_WRITE_OPERATIONS

    def test_phase4_write_operations_registered(self):
        from backend.agent_optimizer.definitions import PHASE_4_WRITE_OPERATIONS
        from backend.agent_optimizer.operations import get_spec

        assert len(PHASE_4_WRITE_OPERATIONS) == 5
        for operation_id in PHASE_4_WRITE_OPERATIONS:
            assert get_spec(operation_id) is not None


class TestInvokeOperationRouting:
    def test_phase1b_submit_job_not_refused(self):
        from backend.agent_optimizer.hooks import invoke_operation
        from unittest.mock import patch, MagicMock

        with patch("backend.agent_optimizer.hooks.get_plugin") as mock_get_plugin, \
             patch("backend.agent_optimizer.adapters.training_write.execute_write_operation") as mock_write:
            mock_get_plugin.return_value = MagicMock()
            mock_write.return_value = {"success": True, "job": {"id": 1}}
            result = invoke_operation({"operation_id": "training.submit_job", "args": {}})
            assert result["success"] is True

    def test_missing_operation_id_returns_error(self):
        from backend.agent_optimizer.hooks import invoke_operation

        result = invoke_operation({})
        assert result["success"] is False
        assert result["error"] == "missing_operation_id"
