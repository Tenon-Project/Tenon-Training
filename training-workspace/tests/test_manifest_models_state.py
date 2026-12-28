from __future__ import annotations

from pathlib import Path
import ast
import warnings

import pytest
import yaml


PLUGIN_ROOT = Path(__file__).resolve().parents[1]


def _migration_assignment(path: Path, name: str):
    """从迁移文件解析指定名称的赋值语句"""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        if any(isinstance(target, ast.Name) and target.id == name for target in node.targets):
            return ast.literal_eval(node.value)
    raise AssertionError(f"{path.name} 缺少 {name}")


def _effective_manifest() -> dict:
    """加载有效清单，合并 Hook 定义和 YAML 配置"""
    from src.apps.plugin.core.loader import PluginLoader
    from src.plugin_sdk.hook_registry import HookDefinitions, HookRegistry

    loader = PluginLoader()
    manifest = loader.load_manifest(str(PLUGIN_ROOT))
    plugin_class = loader._find_plugin_class(
        manifest["id"],
        str(PLUGIN_ROOT / "backend"),
        manifest,
        sandbox_disabled=False,
        permissions=None,
    )
    try:
        definitions = plugin_class._hook_definitions
    except AttributeError:
        definitions = HookDefinitions()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        return HookRegistry.merge_with_yaml(definitions, manifest, manifest["id"])


def test_workspace_manifest_loads_have_independent_model_fields():
    """验证工作区清单加载具有独立的模型字段"""
    from workspace_test_manifest import load_test_manifest

    manifest = load_test_manifest()
    fields = manifest["database_models"][0]["fields"]
    expected = set(fields)
    assert expected
    fields.clear()
    assert set(load_test_manifest()["database_models"][0]["fields"]) == expected


def test_manifest_declares_plugin_only_database_and_cross_plugin_boundaries():
    """验证清单声明仅插件数据库和跨插件边界"""
    manifest = yaml.safe_load((PLUGIN_ROOT / "plugin.yaml").read_text(encoding="utf-8"))

    assert manifest["id"] == "training-workspace"
    assert manifest["api_version"] == 2
    assert manifest["sdk_version"] == "^3.0"
    assert manifest["test_placement"] == "plugin_only"
    permissions = {item["permission"] for item in manifest["permissions"]}
    assert {
        "database.read",
        "database.write",
        "plugin.api",
        "plugin.secret.write",
        "api.route",
        "audit.write",
        "notification.send",
        "setting.define",
        "setting.read",
    } <= permissions
    assert manifest["dependencies"] == [
        {"id": "training-core", "version": ">=0.1.0", "optional": False},
    ]
    assert "frontend.page" in permissions
    assert manifest["system_services"]["users"] == [
        {
            "operation": "profile.read",
            "purpose": {
                "zh-CN": "在授权异步执行时复核当前管理员身份",
                "en": "Revalidate current administrator identity for approved asynchronous operations",
            },
        },
        {
            "operation": "summaries.read",
            "purpose": {
                "zh-CN": "为管理员编辑会话运行管理展示会话属主的最小身份摘要",
                "en": "Show minimal owner summaries in administrator editing-session runtime management",
            },
        }
    ]
    assert manifest["scheduler_jobs"] == [
        {
            'id': 'training-workspace-environment', 'schedule': {'interval_seconds': 15},
            'task_type': 'training_workspace.environment', 'payload': {}, 'single_instance': True,
        },
        {
            'id': 'training-workspace-environment-legacy', 'schedule': {'interval_seconds': 30},
            'task_type': 'training_workspace.environment_legacy', 'payload': {}, 'single_instance': True,
        },
        {
            'id': 'training-workspace-environment-preview', 'schedule': {'interval_seconds': 30},
            'task_type': 'training_workspace.environment_preview', 'payload': {}, 'single_instance': True,
        },
        {
            'id': 'training-workspace-runtime-start-cleanup', 'schedule': {'interval_seconds': 60},
            'task_type': 'training_workspace.runtime_start_cleanup', 'payload': {}, 'single_instance': True,
        },
        {
            'id': 'training-workspace-capability-cleanup', 'schedule': {'interval_seconds': 60},
            'task_type': 'training_workspace.capability_cleanup', 'payload': {}, 'single_instance': True,
        },
        {
            'id': 'training-workspace-capability-orphans', 'schedule': {'interval_seconds': 60},
            'task_type': 'training_workspace.capability_orphan_cleanup', 'payload': {}, 'single_instance': True,
        },
        {
            'id': 'training-workspace-scm-membership', 'schedule': {'interval_seconds': 60},
            'task_type': 'training_workspace.scm_membership_reconcile', 'payload': {'page': 1}, 'single_instance': True,
        },
        {
            "id": "training-workspace-maintenance",
            "schedule": {"interval_seconds": 60},
            "task_type": "training_workspace.maintenance",
            "payload": {},
            "single_instance": True,
        },
        {
            "id": "training-workspace-runtime-renewals",
            "schedule": {"interval_seconds": 30},
            "task_type": "training_workspace.runtime_renewal_dispatch",
            "payload": {},
            "single_instance": True,
        },
        {
            "id": "training-workspace-storage-governance",
            "schedule": {"interval_seconds": 60},
            "task_type": "training_workspace.storage_governance",
            "payload": {},
            "single_instance": True,
        },
        {
            "id": "training-workspace-storage-accounting",
            "schedule": {"interval_seconds": 15},
            "task_type": "training_workspace.storage_accounting",
            "payload": {},
            "single_instance": True,
        },
    ]

    from backend.model_definitions import DATABASE_MODELS

    assert manifest["database_models"] == DATABASE_MODELS

    settings = {
        item["key"]: item for item in manifest.get("settings") or []
    }
    assert settings["max_workspaces_per_user"]["default"] == 10
    assert settings["max_running_workspaces_per_user"]["default"] == 1
    assert settings["allow_portable_e2e_http"]["default"] is False

    matrix = {
        item["id"]: item for item in manifest.get("security_matrix") or []
    }
    traffic = matrix["training_workspace.traffic_observability"]
    assert {
        "runtime.event.consume",
        "worker.enqueue",
        "worker.handler",
        "database.read",
        "database.write",
        "audit.write",
        "notification.send",
    } <= set(traffic["required_permissions"])
    coverage = " ".join(traffic["must_cover"])
    assert "IDOR" in coverage
    assert "lease" in coverage
    assert "Django" in coverage
    assert "连接限流" in coverage
    traffic_model = next(item for item in manifest["database_models"] if item["name"] == "WorkspaceTrafficUsage")
    assert traffic_model["fields"]["http_429_count"]["type"] == "int"


def test_routes_use_narrow_permissions_and_models_are_hook_owned():
    """验证路由使用窄权限且模型由 Hook 拥有"""
    manifest = _effective_manifest()
    routes = {
        (item["path"], tuple(item["methods"])): item["required_permission"]
        for item in manifest.get("api_routes") or []
        if item.get("authentication", "user") == "user"
    }
    base = "projects/<uuid:project_id>/workspaces"
    assert routes[("projects", ("GET",))] == "plugin.training-workspace.workspace.write"
    assert routes[
        ("projects/<uuid:project_id>/editor", ("GET",))
    ] == "plugin.training-workspace.workspace.write"
    assert routes[
        ("projects/<uuid:project_id>/editor", ("POST",))
    ] == "plugin.training-workspace.workspace.write"
    assert routes[("admin/environment/draft", ("GET", "PUT"))] == "plugin.training-workspace.workspace.environment.manage"
    assert routes[("admin/environment/changes", ("POST",))] == "plugin.training-workspace.workspace.environment.manage"
    assert routes[("admin/environment/builds/<uuid:build_id>", ("GET",))] == "plugin.training-workspace.workspace.environment.manage"
    assert routes[("admin/environment/builds/<uuid:build_id>/logs", ("GET",))] == "plugin.training-workspace.workspace.environment.manage"
    assert routes[("admin/environment/catalog", ("GET",))] == "plugin.training-workspace.workspace.environment.manage"
    assert not any("runtime-template" in path for path, methods in routes)
    assert routes[(base, ("GET",))] == "plugin.manage"
    assert routes[(base, ("POST",))] == "plugin.manage"
    assert routes[
        (f"{base}/<uuid:workspace_id>/start", ("POST",))
    ] == "plugin.manage"
    assert routes[
        (f"{base}/<uuid:workspace_id>/resize", ("POST",))
    ] == "plugin.manage"
    assert not any(
        str(item.get("path", "")).startswith("inference/broker/")
        for item in manifest.get("api_routes") or []
    )
    assert routes[
        (f"{base}/<uuid:workspace_id>/delete", ("POST",))
    ] == "plugin.manage"
    assert routes[
        (f"{base}/<uuid:workspace_id>/activity", ("POST",))
    ] == "plugin.training-workspace.workspace.write"
    assert routes[
        ("projects/<uuid:project_id>/editor/ide-ticket", ("POST",))
    ] == "plugin.training-workspace.workspace.write"
    assert routes[
        (f"{base}/<uuid:workspace_id>/traffic", ("GET",))
    ] == "plugin.manage"
    assert routes[("inference/providers", ("GET",))] == (
        "plugin.training-workspace.workspace.inference.use"
    )
    assert routes[("inference/providers", ("POST",))] == (
        "plugin.training-workspace.workspace.inference.manage"
    )
    assert routes[("inference/credentials", ("POST",))] == (
        "plugin.training-workspace.workspace.inference.use"
    )
    assert routes[("extensions/policies", ("POST",))] == (
        "plugin.training-workspace.workspace.extension.manage"
    )
    assert routes[("extensions/sources", ("GET",))] == (
        "plugin.training-workspace.workspace.extension.manage"
    )
    assert ("extensions/sources", ("POST",)) not in routes
    assert routes[(f"{base}/<uuid:workspace_id>/extensions", ("POST",))] == (
        "plugin.training-workspace.workspace.extension.install"
    )
    assert not any(path.endswith("/git-credentials") for path, _methods in routes)
    assert {
        item["name"] for item in manifest.get("database_models") or []
    } == {
        "WorkspaceCodeAccessPolicy",
        "WorkspaceEnvHead", "WorkspaceEnvRevision", "WorkspaceEnvTarget", "WorkspaceEnvBuild",
        "WorkspaceEnvAttempt", "WorkspaceEnvPreview", "WorkspaceEnvRequest", "WorkspaceEnvOutbox",
            "Workspace",
            "WorkspaceCapabilityGrant",
            "WorkspaceCredentialGrant",
        "WorkspaceGitBinding",
        "WorkspaceOperation",
        "WorkspaceReservation",
        "WorkspaceStorageUsage",
        "WorkspaceStorageAccountingOutbox",
        "WorkspaceStorageGovernanceTask",
        "WorkspaceUserAdmission",
        "WorkspaceQuotaLock",
        "WorkspaceRuntimeBinding",
        "WorkspaceImageBinding",
        "WorkspaceRecoveryPoint",
        "WorkspaceRuntimeTemplateVersion",
        "WorkspaceTrafficUsage",
        "WorkspaceInferenceProvider",
        "WorkspaceInferenceCredential",
        "WorkspaceInferencePoolMember",
        "WorkspaceInferenceSession",
        "WorkspaceInferenceRun",
        "WorkspaceInferenceReservation",
        "WorkspaceInferenceUsage",
        "WorkspaceExtensionSource",
        "WorkspaceExtensionPolicy",
        "WorkspaceExtensionInstallation",
    }
    pages = {
        item["name"]: item
        for item in manifest.get("frontend") or []
        if item["type"] == "page"
    }
    assert pages["WorkspaceProjectSelector"]["entry"] == "WorkspaceProjectSelector.vue"
    assert pages["WorkspaceProjectSelector"]["route"] == "/plugins/training-workspace"
    assert pages["WorkspaceProjectSelector"]["required_permission"] == (
        "plugin.training-workspace.workspace.write"
    )
    assert pages["WorkspaceManager"]["entry"] == "WorkspaceManager.vue"
    assert pages["WorkspaceManager"]["route"] == (
        "/plugins/training-workspace/sessions"
    )
    assert pages["WorkspaceManager"]["required_permission"] == (
        "plugin.manage"
    )
    assert pages["WorkspaceManager"]["menu_title"] == "工作区管理"
    assert pages["WorkspaceManager"]["menu_title_key"] == "training_workspace.menu.workspaceManagement"
    assert pages["WorkspaceManager"]["menu_section"] == "training"
    assert pages["WorkspaceManager"]["menu_parent"] == "training-core-resources"
    for key in ("menu_title", "menu_title_key", "menu_section", "menu_parent"):
        assert not pages["WorkspaceAiGovernance"].get(key)
    assert {"workspace.project_delete.inspect", "workspace.project_delete.reclaim"} <= {
        item["name"] for item in manifest["plugin_apis"]
    }
    # 入口页面的子组件使用 vue-i18n。运行时加载器只暴露清单中声明的
    # 宿主依赖，遗漏会让裸模块名被解析成插件静态资源并在真实浏览器中 404。
    assert pages["WorkspaceManager"]["frontend_dependencies"] == [
        "vue-i18n",
        "vue-router",
    ]
    assert pages["WorkspaceAiGovernance"]["entry"] == "WorkspaceAiGovernance.vue"
    assert pages["WorkspaceAiGovernance"]["route"] == (
        "/plugins/training-workspace/ai-governance"
    )
    assert pages["WorkspaceAiGovernance"]["required_permission"] == (
        "plugin.training-workspace.workspace.inference.use"
    )
    assert pages["WorkspacePrivateEditorEntry"]["entry"] == "WorkspacePrivateEditorEntry.vue"
    assert pages["WorkspacePrivateEditorEntry"]["route"] == (
        "/plugins/training-workspace/projects/:projectId/editor"
    )
    assert pages["WorkspacePrivateEditorEntry"]["required_permission"] == (
        "plugin.training-workspace.workspace.write"
    )


def test_model_definitions_cover_workspace_control_facts_and_constraints():
    """验证模型定义覆盖工作区控制事实和约束"""
    from backend.model_definitions import DATABASE_MODELS_BY_NAME

    assert set(DATABASE_MODELS_BY_NAME) == {
        "WorkspaceCodeAccessPolicy",
        "WorkspaceEnvHead", "WorkspaceEnvRevision", "WorkspaceEnvTarget", "WorkspaceEnvBuild",
        "WorkspaceEnvAttempt", "WorkspaceEnvPreview", "WorkspaceEnvRequest", "WorkspaceEnvOutbox",
        "Workspace",
        "WorkspaceRuntimeBinding",
        "WorkspaceImageBinding",
        "WorkspaceRecoveryPoint",
        "WorkspaceOperation",
            "WorkspaceReservation",
            "WorkspaceStorageUsage",
            "WorkspaceStorageAccountingOutbox",
            "WorkspaceStorageGovernanceTask",
            "WorkspaceUserAdmission",
            "WorkspaceQuotaLock",
            "WorkspaceGitBinding",
            "WorkspaceCredentialGrant",
            "WorkspaceCapabilityGrant",
            "WorkspaceRuntimeTemplateVersion",
            "WorkspaceTrafficUsage",
            "WorkspaceInferenceProvider",
            "WorkspaceInferenceCredential",
            "WorkspaceInferencePoolMember",
            "WorkspaceInferenceSession",
            "WorkspaceInferenceRun",
            "WorkspaceInferenceReservation",
            "WorkspaceInferenceUsage",
            "WorkspaceExtensionSource",
            "WorkspaceExtensionPolicy",
            "WorkspaceExtensionInstallation",
        }
    workspace = DATABASE_MODELS_BY_NAME["Workspace"]
    assert workspace["fields"]["version"]["type"] == "bigint"
    assert {"fields": ["project_id", "owner_user_id", "state"], "name": "ws_project_owner_state_idx"} in workspace["indexes"]
    assert "suspended" not in workspace["fields"]["state"].get("choices", [])
    assert {
        "last_activity_at",
        "last_started_at",
        "idle_deadline",
        "max_run_deadline",
        "stop_notice_sent_at",
        "dormant_at",
        "storage_logical_bytes",
        "storage_physical_bytes",
        "storage_inodes",
        "storage_usage_generation",
        "storage_measured_at",
        "storage_status",
        "storage_over_limit_since",
        "dirty_state",
        "unsaved_file_count",
        "git_change_count",
        "active_terminal_count",
        "active_task_count",
        "debug_active",
        "runtime_status_at",
        "config_version",
    } <= set(workspace["fields"])

    binding = DATABASE_MODELS_BY_NAME["WorkspaceRuntimeBinding"]
    assert binding["fields"]["workspace_id"]["unique"] is True
    assert {"placement_id", "lease_id", "runtime_operation_id", "sync_version"} <= set(binding["fields"])
    assert "host_id" not in binding["fields"]
    assert "node_uuid" not in binding["fields"]
    assert "fencing_epoch" not in binding["fields"]
    assert "proxy_endpoint" not in binding["fields"]

    template = DATABASE_MODELS_BY_NAME["WorkspaceRuntimeTemplateVersion"]
    assert template["fields"]["image_digest"]["max_length"] == 71
    assert template["fields"]["runtime_defaults_json"]["type"] == "json"
    assert template["fields"]["template_definition_json"]["type"] == "json"
    assert template["fields"]["rollout_state"]["index"] is True
    assert ["name", "version"] in template["unique_together"]

    operation = DATABASE_MODELS_BY_NAME["WorkspaceOperation"]
    assert operation["fields"]["idempotency_key"]["unique"] is True
    reservation = DATABASE_MODELS_BY_NAME["WorkspaceReservation"]
    assert reservation["fields"]["workspace_id"]["unique"] is True
    assert reservation["fields"]["disk_inodes"]["type"] == "bigint"
    usage = DATABASE_MODELS_BY_NAME["WorkspaceStorageUsage"]
    assert ["workspace_id", "generation"] in usage["unique_together"]
    governance = DATABASE_MODELS_BY_NAME["WorkspaceStorageGovernanceTask"]
    assert governance["fields"]["idempotency_key"]["unique"] is True
    accounting_outbox = DATABASE_MODELS_BY_NAME["WorkspaceStorageAccountingOutbox"]
    assert accounting_outbox["fields"]["idempotency_key"]["unique"] is True
    assert accounting_outbox["fields"]["version"] == {
        "type": "bigint",
        "default": 1,
    }
    admission = DATABASE_MODELS_BY_NAME["WorkspaceUserAdmission"]
    assert admission["fields"]["owner_user_id"]["primary_key"] is True
    quota_lock = DATABASE_MODELS_BY_NAME["WorkspaceQuotaLock"]
    assert quota_lock["fields"]["id"] == {"type": "uuid", "primary_key": True}
    assert quota_lock["fields"]["owner_user_id"]["unique"] is True
    git_binding = DATABASE_MODELS_BY_NAME["WorkspaceGitBinding"]
    assert git_binding["fields"]["workspace_id"]["unique"] is True
    assert git_binding["fields"]["provider_kind"]["default"] == "git"

    grant = DATABASE_MODELS_BY_NAME["WorkspaceCredentialGrant"]
    assert grant["fields"]["token_hash"]["unique"] is True
    assert "token" not in grant["fields"]
    assert "access_token" not in grant["fields"]
    assert grant["fields"]["refresh_secret_ref"]["max_length"] == 500

    capability = DATABASE_MODELS_BY_NAME["WorkspaceCapabilityGrant"]
    assert capability["fields"]["token_hash"]["unique"] is True
    assert capability["fields"]["secret_ref"]["max_length"] == 500
    assert capability["fields"]["version"] == {
        "type": "bigint",
        "default": 0,
    }
    assert capability["fields"]["idempotency_key"] == {
        "type": "str",
        "max_length": 160,
        "null": True,
        "unique": True,
    }
    assert "default" not in capability["fields"]["idempotency_key"]
    assert "token" not in capability["fields"]

    traffic = DATABASE_MODELS_BY_NAME["WorkspaceTrafficUsage"]
    assert traffic["fields"]["workspace_id"]["index"] is True
    assert traffic["fields"]["owner_user_id"]["index"] is True
    assert traffic["fields"]["window_started_at"]["index"] is True
    assert "host_id" not in traffic["fields"]
    assert "user_id" not in traffic["fields"]

    credential = DATABASE_MODELS_BY_NAME["WorkspaceInferenceCredential"]
    assert credential["fields"]["secret_ref"]["max_length"] == 500
    assert "secret_ref" not in credential["access"]["readable_fields"]
    provider = DATABASE_MODELS_BY_NAME["WorkspaceInferenceProvider"]
    assert provider["access"]["concurrency"]["version_field"] == "config_revision"
    assert provider["fields"]["models_json"] == {"type": "json", "default": "[]"}
    assert provider["fields"]["pricing_json"] == {"type": "json", "default": "{}"}
    usage = DATABASE_MODELS_BY_NAME["WorkspaceInferenceUsage"]
    assert ["run_id", "attempt"] in usage["unique_together"]
    inference_reservation = DATABASE_MODELS_BY_NAME["WorkspaceInferenceReservation"]
    assert inference_reservation["fields"]["run_id"]["unique"] is True
    assert inference_reservation["access"]["concurrency"]["version_field"] == "version"
    installation = DATABASE_MODELS_BY_NAME["WorkspaceExtensionInstallation"]
    assert ["workspace_id", "extension_id"] in installation["unique_together"]
    assert installation["fields"]["signature_ref"]["max_length"] == 500
    assert installation["access"]["concurrency"]["version_field"] == "version_lock"


def test_workspace_migration_chain_never_switches_to_scm_models_or_drops_workspace_tables():
    """验证工作区迁移链从不切换到 SCM 模型或删除工作区表"""
    from backend.model_definitions import DATABASE_MODELS_BY_NAME

    migration_dir = PLUGIN_ROOT / "backend" / "plugin_migrations"
    workspace_models = {
        item["name"]
        for item in _migration_assignment(
            migration_dir / "0012_auto_20260715_090611.py",
            "PLUGIN_MODEL_STATE",
        )
    }
    current_models = set(DATABASE_MODELS_BY_NAME)
    assert workspace_models < current_models
    assert current_models - workspace_models == {
        "WorkspaceCodeAccessPolicy",
        "WorkspaceEnvHead", "WorkspaceEnvRevision", "WorkspaceEnvTarget", "WorkspaceEnvBuild",
        "WorkspaceEnvAttempt", "WorkspaceEnvPreview", "WorkspaceEnvRequest", "WorkspaceEnvOutbox",
        "WorkspaceQuotaLock",
        "WorkspaceStorageUsage",
        "WorkspaceStorageGovernanceTask",
        "WorkspaceStorageAccountingOutbox",
        "WorkspaceInferenceProvider",
        "WorkspaceInferenceCredential",
        "WorkspaceInferencePoolMember",
        "WorkspaceInferenceSession",
        "WorkspaceInferenceRun",
        "WorkspaceInferenceReservation",
        "WorkspaceInferenceUsage",
        "WorkspaceExtensionSource",
        "WorkspaceExtensionPolicy",
        "WorkspaceExtensionInstallation",
    }

    for migration_path in sorted(migration_dir.glob("00*.py")):
        if migration_path.name < "0013_":
            continue
        state = _migration_assignment(migration_path, "PLUGIN_MODEL_STATE")
        names = {item["name"] for item in state}
        assert workspace_models <= names <= current_models, migration_path.name
        operations = _migration_assignment(migration_path, "OPERATIONS")
        assert not {
            item["operation"] for item in operations
        }.intersection({"delete_model"}), migration_path.name
        assert {
            item["model"]
            for item in operations
            if item["operation"] == "create_model"
        } <= {
            "WorkspaceCodeAccessPolicy",
            "WorkspaceEnvHead", "WorkspaceEnvRevision", "WorkspaceEnvTarget", "WorkspaceEnvBuild",
            "WorkspaceEnvAttempt", "WorkspaceEnvPreview", "WorkspaceEnvRequest", "WorkspaceEnvOutbox",
            "WorkspaceQuotaLock",
            "WorkspaceStorageUsage",
            "WorkspaceStorageGovernanceTask",
            "WorkspaceStorageAccountingOutbox",
            "WorkspaceInferenceProvider",
            "WorkspaceInferenceCredential",
            "WorkspaceInferencePoolMember",
            "WorkspaceInferenceSession",
            "WorkspaceInferenceRun",
            "WorkspaceInferenceReservation",
            "WorkspaceInferenceUsage",
            "WorkspaceExtensionSource",
            "WorkspaceExtensionPolicy",
            "WorkspaceExtensionInstallation",
        }


def test_workspace_and_operation_state_machines_reject_skips_and_terminal_revival():
    """验证工作区和操作状态机拒绝跳过和终态复活"""
    from backend.state import (
        InvalidStateTransition,
        transition_operation,
        transition_workspace,
    )

    assert transition_workspace("pending", "provisioning") == "provisioning"
    assert transition_workspace("provisioning", "stopped") == "stopped"
    assert transition_workspace("stopped", "queued") == "queued"
    assert transition_workspace("queued", "starting") == "starting"
    assert transition_workspace("starting", "running") == "running"
    assert transition_workspace("running", "idle") == "idle"
    assert transition_workspace("idle", "running") == "running"
    assert transition_workspace("idle", "stopping") == "stopping"
    assert transition_workspace("running", "stopping") == "stopping"
    assert transition_workspace("stopping", "stopped") == "stopped"
    assert transition_workspace("stopped", "dormant") == "dormant"
    assert transition_workspace("dormant", "queued") == "queued"
    # stop 请求失败后运行时缺席确认时，维护轮次把 failed 收敛到 stopped
    assert transition_workspace("failed", "stopped") == "stopped"
    assert transition_workspace("failed", "queued") == "queued"
    assert transition_workspace("failed", "stopping") == "stopping"

    with pytest.raises(InvalidStateTransition):
        transition_workspace("stopped", "starting")
    with pytest.raises(InvalidStateTransition):
        transition_workspace("deleted", "starting")
    with pytest.raises(InvalidStateTransition):
        transition_workspace("running", "suspended")
    with pytest.raises(InvalidStateTransition):
        transition_workspace("failed", "running")

    assert transition_operation("pending", "running") == "running"
    assert transition_operation("running", "succeeded") == "succeeded"
    with pytest.raises(InvalidStateTransition):
        transition_operation("succeeded", "running")


def test_workspace_state_export_matches_every_persisted_transition_state():
    """验证工作区状态导出匹配所有持久化转换状态"""
    from backend.state import WORKSPACE_STATES

    assert WORKSPACE_STATES == frozenset({
        "pending",
        "provisioning",
        "stopped",
        "queued",
        "starting",
        "running",
        "idle",
        "stopping",
        "dormant",
        "failed",
        "expired",
        "deleting",
        "deleted",
    })


@pytest.mark.django_db(transaction=True)
def test_registered_models_enforce_workspace_operation_and_reservation_uniqueness(
    workspace_database,
):
    """验证注册模型强制执行工作区操作和预订唯一性"""
    import uuid
    from datetime import datetime, timedelta

    from django.db import IntegrityError

    Workspace = workspace_database["Workspace"]
    Operation = workspace_database["WorkspaceOperation"]
    Reservation = workspace_database["WorkspaceReservation"]
    workspace_id = uuid.uuid4()
    project_id = uuid.uuid4()
    pool_id = uuid.uuid4()
    template_id = uuid.uuid4()
    Workspace.objects.create(
        id=workspace_id,
        project_id=project_id,
        owner_user_id=42,
        name="primary",
        runtime_pool_id=pool_id,
        runtime_template_version_id=template_id,
        resource_class="standard-2c4g",
        volume_ref=f"workspace-volume://{workspace_id}",
    )
    operation = Operation.objects.create(
        workspace_id=workspace_id,
        actor_user_id=42,
        kind="start",
        idempotency_key="workspace-start-test-0001",
        expected_workspace_version=1,
    )
    Reservation.objects.create(
        workspace_id=workspace_id,
        pool_id=pool_id,
        operation_id=operation.id,
        cpu_millicores=2000,
        memory_bytes=4 * 1024**3,
        disk_bytes=20 * 1024**3,
        disk_inodes=200_000,
        expires_at=datetime.now() + timedelta(minutes=5),
    )

    with pytest.raises(IntegrityError):
        Operation.objects.create(
            workspace_id=workspace_id,
            actor_user_id=42,
            kind="start",
            idempotency_key="workspace-start-test-0001",
            expected_workspace_version=1,
        )
    with pytest.raises(IntegrityError):
        Reservation.objects.create(
            workspace_id=workspace_id,
            pool_id=pool_id,
            operation_id=uuid.uuid4(),
            cpu_millicores=1000,
            memory_bytes=2 * 1024**3,
            disk_bytes=10 * 1024**3,
            disk_inodes=100_000,
            expires_at=datetime.now() + timedelta(minutes=5),
        )


def test_environment_settings_registered_in_system_settings_without_duplicate_menu():
    """验证环境设置注册在系统设置中且无重复菜单"""
    manifest = _effective_manifest()
    required = "plugin.training-workspace.workspace.environment.manage"
    entry = manifest["config_entry"]
    assert entry["name"] == "WorkspaceSettings"
    assert entry["entry"] == "WorkspaceSettings.vue"
    assert entry["required_permission"] == "plugin.training-workspace.workspace.inference.use"
    assert entry["title_key"] == "training_workspace.menu.aiGovernance"
    slot = next(item for item in manifest["host_slots"] if item["slot_id"] == "settings.workspace-runtime.environment-images")
    assert slot["required_permissions"] == [required]
    assert slot["component_path"] == "WorkspaceEnvironmentSettings.vue"
    assert "vue-i18n" in entry["frontend_dependencies"]
    assert "vue-router" in entry["frontend_dependencies"]
    assert any(
        p.get("permission") == "frontend.component"
        for p in manifest["permissions"] if isinstance(p, dict)
    )
    pages = [item for item in manifest["frontend"] if item.get("name") == "WorkspaceEnvironmentSettings"]
    assert len(pages) == 1
    page = pages[0]
    assert page["route"] == "/plugins/training-workspace/environment"
    assert page["required_permission"] == required
    assert page["entry"] == "WorkspaceEnvironmentSettings.vue"
    assert not page.get("menu_title") and not page.get("menu_title_key")
    assert not page.get("menu_parent") and not page.get("menu_section")
    manager = next(item for item in manifest["frontend"] if item.get("name") == "WorkspaceManager")
    assert manager["route"] == "/plugins/training-workspace/sessions"
    assert manager["required_permission"] == "plugin.manage"
    assert manager["menu_title"] == "工作区管理"
    assert manager["menu_section"] == "training" and manager["menu_parent"] == "training-core-resources"
