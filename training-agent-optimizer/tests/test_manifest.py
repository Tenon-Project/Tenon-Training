import os
import warnings
import pytest

from src.apps.plugin.core.loader import PluginLoader
from src.plugin_sdk.hook_registry import HookDefinitions, HookRegistry


PLUGIN_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MANIFEST_PATH = os.path.join(PLUGIN_DIR, "plugin.yaml")


@pytest.fixture
def manifest():
    loader = PluginLoader()
    raw = loader.load_manifest(PLUGIN_DIR)
    plugin_class = loader._find_plugin_class(
        "training-agent-optimizer",
        os.path.join(PLUGIN_DIR, "backend"),
        raw,
        sandbox_disabled=True,
        permissions=None,
    )
    hook_defs = getattr(plugin_class, "_hook_definitions", HookDefinitions())
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        return HookRegistry.merge_with_yaml(hook_defs, raw, "training-agent-optimizer")


class TestManifestLoads:
    def test_manifest_loads(self, manifest):
        assert manifest is not None
        assert isinstance(manifest, dict)

    def test_manifest_has_required_fields(self, manifest):
        assert manifest["id"] == "training-agent-optimizer"
        assert manifest["name"] == "Training Agent Optimizer"
        assert manifest["version"] == "0.1.0"
        assert "dependencies" in manifest
        assert "permissions" in manifest
        assert "permission_items" in manifest
        assert manifest["api_version"] == 2
        assert manifest["sdk_version"] == "^4.0"


class TestManifestDependencies:
    def test_dependencies_correct(self, manifest):
        deps = manifest["dependencies"]
        dep_ids = {d["id"] for d in deps}
        assert "training-core" in dep_ids
        assert "agent-core" not in dep_ids
        assert "approval-core" not in dep_ids

    def test_agent_tools_uses_system_service(self, manifest):
        """工具模块经声明式系统服务 `agent_tools` 注册，不依赖任何插件。"""
        services = manifest.get("system_services") or {}
        assert "agent_tools" in services

    def test_training_core_is_required(self, manifest):
        deps = manifest["dependencies"]
        training_core = next(d for d in deps if d["id"] == "training-core")
        assert training_core.get("optional") is not True

    def test_approval_core_is_platform_capability(self, manifest):
        deps = manifest["dependencies"]
        dep_ids = {d["id"] for d in deps}
        assert "approval-core" not in dep_ids

    def test_auto_enable_is_false(self, manifest):
        assert manifest.get("auto_enable") is False


class TestManifestPermissions:
    def test_all_permissions_known(self, manifest):
        permissions = manifest["permissions"]
        permission_names = {p["permission"] for p in permissions}
        expected = {
            "plugin.telemetry.read",
            "plugin.api",
            "plugin.hook",
            "plugin.api:training-core.training.project.list",
            "plugin.api:training-core.training.project.get",
            "plugin.api:training-core.training.project.delete",
            "plugin.api:training-core.training.experiment.list",
            "plugin.api:training-core.training.experiment.delete",
            "plugin.api:training-core.training.dataset.delete",
            "plugin.api:training-core.training.envpreset.modify",
            "plugin.api:training-core.training.envpreset.delete",
            "plugin.api:training-core.training.job.list",
            "plugin.api:training-core.training.job.get",
            "plugin.api:training-core.training.job.submit",
            "plugin.api:training-core.training.job.cancel",
            "plugin.api:training-core.training.job.metrics",
            "plugin.api:training-core.training.job.gpu_series",
            "plugin.api:training-core.training.budget.snapshot",
            "audit.define",
            "audit.write",
            "permission.define",
            "event.subscribe",
            "command.execute_node",
            "plugin.artifact.upload",
            "plugin.scheduler.register",
            "plugin.scheduler.manage",
            "worker.handler",
            "worker.enqueue",
            "plugin.guard.kind",
        }
        assert permission_names == expected

    def test_tensorboard_cursor_uses_declared_cache_namespace(self, manifest):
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

    def test_permission_items_present(self, manifest):
        items = manifest["permission_items"]
        perm_codes = {item["permission"] for item in items}
        assert "training.agent.observe" in perm_codes
        assert "training.agent.suggest" in perm_codes
        assert "training.agent.iterate" in perm_codes


class TestManifestHooks:
    def test_invoke_operation_hook_declared(self, manifest):
        hooks = manifest["plugin_hooks"]
        hook_names = {h["name"] for h in hooks}
        assert "invoke_operation" in hook_names

    def test_invoke_operation_handler_correct(self, manifest):
        hooks = manifest["plugin_hooks"]
        invoke_hook = next(h for h in hooks if h["name"] == "invoke_operation")
        assert callable(invoke_hook["handler"])


class TestManifestAuditAndEvents:
    def test_audit_actions_present(self, manifest):
        actions = manifest["audit_actions"]
        action_names = {a["action"] for a in actions}
        assert "training.agent.tool_invoked" in action_names
        assert "training.agent.unauthorized_attempt" in action_names
        assert "training.agent.suggestion_proposed" in action_names
        assert "training.agent.budget_check_failed" in action_names

    def test_events_publishes_present(self, manifest):
        events = manifest["events"]
        published = {e["name"] for e in events}
        assert "training.agent.suggestion_proposed" in published
        assert "training.agent.unauthorized_attempt" in published
        assert "training.agent.budget_exhausted" in published


class TestPhase1aOperationConstants:
    def test_phase1a_operation_constants_present(self):
        from backend.definitions import (
            PHASE_1A_READONLY_OPERATIONS,
        )
        assert len(PHASE_1A_READONLY_OPERATIONS) == 7
        assert "training.list_projects" in PHASE_1A_READONLY_OPERATIONS
        assert "training.list_jobs" in PHASE_1A_READONLY_OPERATIONS
        assert "training.get_budget" in PHASE_1A_READONLY_OPERATIONS

    def test_phase1b_write_operations_listed(self):
        from backend.definitions import (
            PHASE_1B_WRITE_OPERATIONS,
        )
        assert len(PHASE_1B_WRITE_OPERATIONS) == 2
        assert "training.submit_job" in PHASE_1B_WRITE_OPERATIONS
        assert "training.kill_job" in PHASE_1B_WRITE_OPERATIONS

    def test_phase4_write_operations_registered(self):
        from backend.definitions import PHASE_4_WRITE_OPERATIONS
        from backend.operations import get_spec

        assert len(PHASE_4_WRITE_OPERATIONS) == 5
        for operation_id in PHASE_4_WRITE_OPERATIONS:
            assert get_spec(operation_id) is not None

class TestInvokeOperationRouting:
    def test_phase1b_submit_job_not_refused(self):
        from backend.hooks import invoke_operation
        from unittest.mock import patch, MagicMock

        with patch("backend.hooks.get_plugin") as mock_get_plugin, \
             patch("backend.adapters.training_write.execute_write_operation") as mock_write:
            mock_get_plugin.return_value = MagicMock()
            mock_write.return_value = {"success": True, "job": {"id": 1}}
            result = invoke_operation({"operation_id": "training.submit_job", "args": {}})
            assert result["success"] is True

    def test_missing_operation_id_returns_error(self):
        from backend.hooks import invoke_operation

        result = invoke_operation({})
        assert result["success"] is False
        assert result["error"] == "missing_operation_id"
