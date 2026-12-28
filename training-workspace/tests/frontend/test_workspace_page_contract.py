from __future__ import annotations
from src.tests.plugin_modules import plugin_paths_for

import re
from pathlib import Path


PLUGIN_ROOT = plugin_paths_for(__file__).root
FRONTEND_DIR = PLUGIN_ROOT / "frontend"


def test_workspace_page_is_plugin_owned_and_uses_host_injected_services():
    source = (FRONTEND_DIR / "WorkspaceManager.vue").read_text(encoding="utf-8")
    details = (FRONTEND_DIR / "composables" / "useWorkspaceSessionDetails.ts").read_text(encoding="utf-8")

    assert re.search(r"<template[\s>]", source)
    assert '<script setup lang="ts">' in source
    # 管理员会话管理是系统级跨项目入口，不应再伪造 projectId 页面上下文。
    assert "defineProps<{ projectId: string }>()" not in source
    assert "route.params" not in source
    assert "import axios" not in source
    assert "new WebSocket" not in source
    assert "/api/" not in source
    assert "workspaceEndpoints.adminWorkspaces" in source
    assert "useWorkspaceSessionDetails" in source
    assert "workspaceEndpoints.operations" in details
    assert "import axios" not in details
    assert "new WebSocket" not in details
    assert "/api/" not in details
    assert "training_workspace.manager.title" in source
    assert "function openProjectRepository" not in source
    assert "workspaceEndpoints.scmEntry" not in source
    assert "workspaceEndpoints.ideTicket" not in source
    assert "function openWorkspace" not in source
    assert "createWorkspace" not in source
    assert "extensionJson" not in source
    assert "JSON.parse" not in source
    assert "AI 模型来源" not in source
    assert "scm-gitea" not in source
    assert "window.confirm" not in source
    assert "deleteConfirmDialog" in source
    assert "confirmDeleteWorkspace" in source


def test_workspace_project_selector_owns_the_static_menu_entry_and_project_context():
    source = (FRONTEND_DIR / "WorkspaceProjectSelector.vue").read_text(encoding="utf-8")

    assert "workspaceEndpoints.projects" in source
    assert "WorkspacePrivateEditorEntry" in source
    assert "embedded" in source
    assert "router.push" not in source
    assert "/workspaces" not in source
    assert "/api/" not in source
    assert "import axios" not in source


def test_private_editor_entry_is_the_normal_user_surface_and_hides_runtime_controls():
    source = (FRONTEND_DIR / "WorkspacePrivateEditorEntry.vue").read_text(encoding="utf-8")
    progress = (FRONTEND_DIR / "components" / "EditorOpenProgressDialog.vue").read_text(encoding="utf-8")

    assert "defineProps<{ projectId: string; repositoryId?: string; embedded?: boolean; takeEditorTab?: () => Window | null }>()" in source
    assert "workspaceEndpoints.privateEditor" in source
    assert "workspaceEndpoints.privateEditorTicket" in source
    assert "workspaceEndpoints.start" not in source
    assert "workspaceEndpoints.ideTicket" not in source
    assert "client.get(workspaceEndpoints.privateEditor(props.projectId, stoppingId ? undefined : selectedRepository()), { signal: controller.signal })" in source
    assert "workspaceEndpoints.workspaces(props.projectId)" not in source
    assert "exchangeWorkspaceSession" in source
    assert "创建工作区" not in source
    assert "停止工作区" not in source
    assert "resource_class" not in source
    assert "runtime_template_version_id" not in source
    assert "EditorOpenProgressDialog" in source
    assert "OPEN_TIMEOUT_MS" in source
    assert "operationController.abort()" in source
    assert "notify(" not in source
    assert "error-message" in source
    assert "function cancelOpening" in source
    assert "openingRun++" in source
    assert "AbortController" in source
    assert "onInactive: () => refreshRequestController?.abort()" in source
    assert "function editorErrorMessage" in source
    assert "training_workspace.editor.messages.runtimePoolUnavailable" in source
    assert "client => client.post(workspaceEndpoints.privateEditor(props.projectId), editorRequest(), { signal: operationController.signal }),\n        true," in source
    assert "selectedRepository() ? { repository_id: selectedRepository() } : {}" in source
    assert "training_workspace.editor.progress.title" in progress
    assert "training_workspace.editor.progress.steps.prepare" in progress
    assert "training_workspace.editor.progress.steps.restore" in progress
    assert "training_workspace.editor.progress.steps.load" in progress
    assert "training_workspace.editor.progress.steps.ready" in progress
    assert "training_workspace.editor.progress.steps.prepareMobile" in progress
    assert "training_workspace.editor.progress.steps.restoreMobile" in progress
    assert "training_workspace.editor.progress.steps.loadMobile" in progress
    assert "training_workspace.editor.progress.steps.readyMobile" in progress
    assert "training_workspace.editor.progress.privateTitle" in progress
    assert "training_workspace.common.actions.cancel" in progress
    # M20 的唯一页脚动作居中；活动步骤必须使用主题 on-primary，不能在
    # 深色或自定义主题中固定写白字。
    assert 'editor-open-progress-dialog__actions justify-center' in progress
    assert "editor-open-progress-dialog__actions { display: flex; justify-content: center !important" in progress
    assert "color: rgb(var(--v-theme-on-primary))" in progress
    assert "color: #fff" not in progress


def test_workspace_policy_dialog_keeps_permission_at_route_boundary_and_uses_real_state():
    source = (FRONTEND_DIR / "components" / "WorkspacePolicyDialog.vue").read_text(
        encoding="utf-8"
    )

    assert "training_workspace.policy.title" in source
    assert "training_workspace.manager.adminOnly" not in source
    assert "stateLabel" in source
    assert "idleTimeoutMinutes" in source
    assert "maxRuntimeMinutes" in source


def test_workspace_page_exposes_real_lifecycle_and_git_workspace_actions():
    source = (FRONTEND_DIR / "WorkspaceManager.vue").read_text(encoding="utf-8")

    for action in ("startWorkspace", "stopWorkspace", "deleteWorkspace"):
        assert f"function {action}" in source or f"function {action} " in source
    assert "expected_version:" in source
    assert "operation_id:" in source
    assert "idempotency_key:" in source
    assert "useWorkspacePolling" in source
    assert "setTimeout" not in source
    assert "visibilitychange" not in source
    assert "setInterval" not in source
    assert "function showOperations" in source
    drawer = (FRONTEND_DIR / "components" / "WorkspaceSessionDetailDrawer.vue").read_text(encoding="utf-8")
    assert "WorkspaceSessionDetailDrawer" in source
    assert "operation.error_message" in drawer
    assert "operation.result.job_id" in drawer
    assert "disk_inodes: value.diskInodes" in source
    assert "workspaceEndpoints.ideTicket" not in source
    assert "workspaceEndpoints.scmEntry" not in source
    assert "<v-form" not in source
    assert "createDialog" not in source
    assert "training_workspace.manager.reclaim" in source

    status = (FRONTEND_DIR / "components" / "WorkspaceRuntimeStatus.vue").read_text(
        encoding="utf-8"
    )
    runtime = (FRONTEND_DIR / "types" / "workspaceRuntime.ts").read_text(encoding="utf-8")
    assert "storage_usage_generation: number" in runtime
    assert "storage_freshness" in status
    assert "storage_logical_bytes" in status
    assert "storage_physical_bytes" in status
    assert "storage_inodes" in status
    assert "不会即时返回 ENOSPC" in status


def test_workspace_manager_uses_responsive_detail_drawers_without_exposing_internal_ids():
    source = (FRONTEND_DIR / "WorkspaceManager.vue").read_text(encoding="utf-8")
    policy = (FRONTEND_DIR / "components" / "WorkspacePolicyDialog.vue").read_text(
        encoding="utf-8"
    )

    drawer = (FRONTEND_DIR / "components" / "WorkspaceSessionDetailDrawer.vue").read_text(encoding="utf-8")
    assert "WorkspaceSessionDetailDrawer" in source
    assert "compactMobile ? 'v-bottom-sheet' : 'v-navigation-drawer'" in drawer
    assert "detailDrawer" in source
    assert "location: 'bottom'" in drawer
    assert "location: 'right'" in drawer
    assert "key: 'session_id'" not in source
    assert "workspace-manager__session-id" not in source
    assert "jobAvailable" in drawer
    assert "snapshotAvailable" not in drawer
    assert "snapshot_id" not in drawer
    assert "actor: operation.actor_user_id" not in source
    assert "用户 #{id}" not in source
    assert "owner_user_id })" not in source
    assert "copySessionId" not in policy
    assert "policy-dialog__session-id" not in policy
    assert "用户 #{id}" not in policy
    assert "owner_user_id })" not in policy


def test_session_exchange_never_puts_ticket_in_url_or_browser_storage():
    source = (FRONTEND_DIR / "composables" / "workspaceSession.ts").read_text(
        encoding="utf-8"
    )

    assert "navigationDocument.createElement('form')" in source
    assert "form.method = 'post'" in source
    assert "ticket.name = 'ticket'" in source
    assert "form.submit()" in source
    assert "ws-${workspaceId.replaceAll('-', '')}." in source
    assert "workspaces/${workspaceId}/code-server" in source
    assert "ide.pathname === '/' ? '/_session'" in source
    assert "session_exchange_url" in source
    assert "URLSearchParams" not in source
    assert "fetch(" not in source
    assert "localStorage" not in source
    assert "sessionStorage" not in source
    assert "window.open" not in source


def test_workspace_endpoint_builder_encodes_every_dynamic_segment():
    source = (FRONTEND_DIR / "composables" / "workspaceEndpoints.ts").read_text(
        encoding="utf-8"
    )

    assert "encodeURIComponent" in source
    for endpoint in (
        "runtimePools",
        "runtimeTemplates",
        "scmEntry",
        "privateEditor",
        "workspaces",
        "operations",
        "resize",
        "start",
        "stop",
        "deleteWorkspace",
        "privateEditorTicket",
        "inferenceProviders",
        "inferenceSessions",
        "inferenceUsage",
        "inferenceUserCredentials",
        "extensionSources",
        "extensionPolicies",
    ):
        assert f"{endpoint}:" in source


def test_workspace_ai_governance_is_plugin_owned_and_never_persists_plaintext_keys():
    source = (FRONTEND_DIR / "WorkspaceAiGovernance.vue").read_text(encoding="utf-8")

    assert '<script setup lang="ts">' in source
    assert "useWorkspaceApi" in source
    assert "workspaceEndpoints.inferenceProviders" in source
    assert "workspaceEndpoints.inferenceUserCredentials" in source
    assert "workspaceEndpoints.extensionSources" in source
    assert "type=\"password\"" in source
    assert "byok.value.apiKey = ''" in source
    assert "localStorage" not in source
    assert "sessionStorage" not in source
    assert "import axios" not in source
    assert "new WebSocket" not in source
    assert "/api/" not in source
    assert "v-model=\"source." not in source
    assert "function createSource" not in source
    assert "WorkspaceExtensionPolicyForm" not in source
    assert "workspaceEndpoints.extensionPolicies" not in source
    assert "catalogUnavailable" not in source
    assert "governanceStateLabel" in source
    assert "protocolLabel" in source
    assert "credentialSourceLabel" in source


def test_workspace_ai_governance_form_placeholders_use_i18n_keys():
    provider_form = (
        FRONTEND_DIR / "components" / "WorkspaceAiGovernance" / "WorkspaceProviderForm.vue"
    ).read_text(encoding="utf-8")
    for key in (
        "provider.baseUrlPlaceholder",
        "provider.egressPolicyPlaceholder",
        "provider.modelNamePlaceholder",
    ):
        assert f"training_workspace.governance.{key}" in provider_form
    assert 'placeholder="https://ai-gateway.example.com/v1"' not in provider_form
