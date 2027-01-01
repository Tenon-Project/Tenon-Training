"""training-workspace 插件钩子注册层：集中声明事件订阅、插件 API、HTTP 路由、前端组件与审计动作。"""

from __future__ import annotations

from src.plugin_sdk.hooks import (
    audit_action,
    event,
    frontend_component,
    plugin_api,
    route,
)


@event(name='training.project.member.added')
@event(name='training.project.member.role_changed')
@event(name='training.project.member.removed')
@event(name='training.project.deleted')
def _project_membership_changed(value: object) -> None:
    """将成员变更与项目删除事件转交本插件的同步入口。"""
    from .services.scm_membership import handle_membership_event
    return handle_membership_event(value)


@plugin_api(
    "workspace.settings.runtime_pool_policy.validate",
    description="验证 Workspace Runtime Pool 系统设置候选值",
)
def _validate_runtime_pool_policy_settings(value):
    """验证 Workspace Runtime Pool 系统设置候选值。"""
    from .settings_validation import validate_runtime_pool_policy_settings

    return validate_runtime_pool_policy_settings(value)


@plugin_api("workspace.storage.deletion_receipt", description="核对工作区终态存储回执")
def _storage_deletion_receipt(value):
    """核对工作区终态存储回执。"""
    from .services.terminal_storage import verify_receipt
    return verify_receipt(value)


@plugin_api('workspace.code_repository.capabilities')
def _project_repository_capabilities(payload):
    """查询项目代码仓库能力。"""
    from .services.project_repository_bridge import public_call
    return public_call('capabilities', payload)


@plugin_api('workspace.code_snapshot.source_prepare')
def _managed_snapshot_source_prepare(payload):
    """准备托管代码快照来源（保留源）。"""
    from .services.managed_snapshot_sources import public_call
    return public_call(payload, cleanup_source=False)


@plugin_api('workspace.code_snapshot.source_cleanup')
def _managed_snapshot_source_cleanup(payload):
    """清理托管代码快照来源。"""
    from .services.managed_snapshot_sources import public_call
    return public_call(payload, cleanup_source=True)


@plugin_api('workspace.code_repository.provision')
def _project_repository_provision(payload):
    """为项目开通代码仓库。"""
    from .services.project_repository_bridge import public_call
    return public_call('provision', payload)


@plugin_api('workspace.code_repository.synchronize')
def _project_repository_synchronize(payload):
    """同步项目代码仓库。"""
    from .services.project_repository_bridge import public_call
    return public_call('synchronize', payload)


@plugin_api("workspace.project_delete.inspect")
def _project_delete_inspect(payload):
    """预检项目删除影响范围。"""
    from .services.project_delete import inspect_project
    return inspect_project(payload)


@plugin_api("workspace.project_delete.reclaim")
def _project_delete_reclaim(payload):
    """执行项目删除资源回收。"""
    from .services.project_delete import reclaim_project
    return reclaim_project(payload)


@plugin_api(
    "workspace.quota.snapshot",
    description="返回指定用户在指定项目中的 Runtime、Workspace 并发与持久化卷用量",
)
def _workspace_quota_snapshot(payload):
    """返回指定用户在指定项目中的 Runtime、Workspace 并发与持久化卷用量。

    Args:
        payload: 配额快照请求参数（最终用户与项目标识）。

    Returns:
        配额用量快照。

    Raises:
        PermissionError: 调用方插件不是 training-core 或缺少可信最终用户时抛出。
    """
    from src.plugin_sdk.runtime import get_actor_user_id, get_caller_plugin_id

    if get_caller_plugin_id() != "training-core":
        raise PermissionError("workspace quota snapshot 仅允许 training-core 调用")
    actor_user_id = get_actor_user_id(default=None)
    if type(actor_user_id) is not int or actor_user_id <= 0:
        raise PermissionError("workspace quota snapshot 缺少可信最终用户")
    from .services.quota import quota_snapshot

    return quota_snapshot(payload)


@route(
    path="projects",
    methods=["GET"],
    required_permission="plugin.training-workspace.workspace.write",
)
def _r_projects_list(request, *args, **kwargs):
    """路由入口：项目列表。"""
    from .api.workspaces import list_projects

    return list_projects(request, *args, **kwargs)


@route(path="git-http/auth", methods=["GET"], required_permission="allowAny")
def _r_git_http_auth(request, *args, **kwargs):
    """Git 数据面代理的 bodyless 认证回调。"""
    from .api.git_http import authenticate_git_http

    return authenticate_git_http(request)


@route(path="git-http/redeem", methods=["GET"], required_permission="allowAny")
def _r_git_http_redeem(request, *args, **kwargs):
    from .api.git_http import redeem_git_transit

    return redeem_git_transit(request)


@route(path="git-http/lfs-metadata", methods=["POST"], required_permission="allowAny")
def _r_git_lfs_metadata(request, *args, **kwargs):
    """Nginx 专用小型 LFS batch/verify 控制面入口。"""
    from .api.git_http import git_lfs_metadata

    return git_lfs_metadata(request)


@route(
    path="projects/<uuid:project_id>/runtime-pools",
    methods=["GET"],
    required_permission="plugin.manage",
)
def _r_runtime_pools(request, *args, **kwargs):
    """路由入口：项目 Runtime Pool 列表。"""
    from .api.workspaces import list_pools

    return list_pools(request, *args, **kwargs)


@route(path="me/running-workspaces", methods=["GET"], required_permission="plugin.training-workspace.workspace.write")
def _r_my_running_workspaces(request, *args, **kwargs):
    """路由入口：当前用户运行中的工作区列表。"""
    from .api.workspaces import list_my_running_workspaces
    return list_my_running_workspaces(request, *args, **kwargs)


@route(path="me/projects/<uuid:project_id>/workspaces/<uuid:workspace_id>/stop", methods=["GET"], required_permission="plugin.training-workspace.workspace.write")
def _r_my_workspace_stop_detail(request, *args, **kwargs):
    """路由入口：当前用户的工作区停止详情。"""
    from .api.workspaces import get_my_workspace_stop
    return get_my_workspace_stop(request, *args, **kwargs)


@route(path="me/projects/<uuid:project_id>/workspaces/<uuid:workspace_id>/stop", methods=["POST"], required_permission="plugin.training-workspace.workspace.write")
def _r_my_workspace_stop(request, *args, **kwargs):
    """路由入口：停止当前用户的工作区。"""
    from .api.workspaces import stop_my_workspace
    return stop_my_workspace(request, *args, **kwargs)


@route(
    path="admin/workspaces",
    admission_class="heavy",
    methods=["GET"],
    required_permission="plugin.manage",
)
def _r_admin_workspaces(request, *args, **kwargs):
    """路由入口：管理员工作区列表。"""
    from .api.workspaces import list_admin_workspaces

    return list_admin_workspaces(request, *args, **kwargs)


@route(
    path="admin/workspaces/telemetry",
    methods=["GET"],
    required_permission="plugin.manage",
)
def _r_admin_workspace_telemetry(request, *args, **kwargs):
    """路由入口：管理员工作区遥测列表。"""
    from .api.workspaces import list_admin_workspace_telemetry

    return list_admin_workspace_telemetry(request, *args, **kwargs)


@route(
    path="admin/workspaces/telemetry-stream/ticket",
    methods=["POST"],
    required_permission="plugin.manage",
)
def _r_admin_workspace_telemetry_ticket(request, *args, **kwargs):
    """路由入口：签发管理员遥测流票据。"""
    from .api.workspaces import get_admin_telemetry_stream_ticket

    return get_admin_telemetry_stream_ticket(request, *args, **kwargs)


@route(
    path="admin/environment/changes",
    methods=["POST"],
    required_permission="plugin.training-workspace.workspace.environment.manage",
)
def _r_environment_change(request, *args, **kwargs):
    """路由入口：提交环境变更。"""
    from .api.environment import environment_change

    return environment_change(request)


@route(
    path="admin/environment/draft",
    methods=["GET", "PUT"],
    required_permission="plugin.training-workspace.workspace.environment.manage",
)
def _r_environment_draft(request, *args, **kwargs):
    """路由入口：读取或保存环境草稿。"""
    from .api.environment import environment_draft

    return environment_draft(request)




@route(path="admin/environment/requests/<uuid:request_id>", methods=['GET'], required_permission="plugin.training-workspace.workspace.environment.manage")
def _r_environment_request(request, *args, **kwargs):
    """路由入口：环境请求详情。"""
    from .api.environment import environment_request
    return environment_request(request, *args, **kwargs)


@route(path="admin/environment/builds/<uuid:build_id>/logs", methods=['GET'], required_permission="plugin.training-workspace.workspace.environment.manage")
def _r_environment_build_logs(request, *args, **kwargs):
    """路由入口：环境构建日志。"""
    from .api.environment_build import environment_build_logs
    return environment_build_logs(request, *args, **kwargs)


@route(path="admin/environment/builds/<uuid:build_id>", methods=["GET"], required_permission="plugin.training-workspace.workspace.environment.manage")
def _r_environment_build_detail(request, *args, **kwargs):
    """路由入口：环境构建详情。"""
    from .api.environment_build import environment_build_detail
    return environment_build_detail(request, *args, **kwargs)


@route(path="admin/environment/revisions/<uuid:revision_id>", methods=["GET"], required_permission="plugin.training-workspace.workspace.environment.manage")
def _r_environment_revision(request, *args, **kwargs):
    """路由入口：环境修订详情。"""
    from .api.environment import environment_revision
    return environment_revision(request, *args, **kwargs)


@route(path="admin/environment/reclamation-plan", methods=["GET"], required_permission="plugin.training-workspace.workspace.environment.manage")
def _r_environment_reclamation_plan(request, *args, **kwargs):
    """路由入口：环境回收计划。"""
    from .api.environment import environment_reclamation_plan
    return environment_reclamation_plan(request)


@route(path="admin/environment/catalog", methods=['GET'], required_permission="plugin.training-workspace.workspace.environment.manage")
def _r_environment_catalog(request, *args, **kwargs):
    """路由入口：环境目录。"""
    from .api.environment_build import environment_catalog
    return environment_catalog(request, *args, **kwargs)


@route(path="admin/environment/previews", methods=['GET', 'POST'], required_permission="plugin.training-workspace.workspace.environment.manage")
def _r_previews(request, *args, **kwargs):
    """路由入口：环境预览列表与创建。"""
    from .api.environment_preview import previews
    return previews(request, *args, **kwargs)


@route(path="admin/environment/previews/<uuid:preview_id>", methods=['GET', 'DELETE'], required_permission="plugin.training-workspace.workspace.environment.manage")
def _r_preview(request, *args, **kwargs):
    """路由入口：环境预览详情与删除。"""
    from .api.environment_preview import preview
    return preview(request, *args, **kwargs)


@route(path="admin/environment/previews/<uuid:preview_id>/ticket", methods=['POST'], required_permission="plugin.training-workspace.workspace.environment.manage")
def _r_ticket(request, *args, **kwargs):
    """路由入口：签发环境预览票据。"""
    from .api.environment_preview import ticket
    return ticket(request, *args, **kwargs)


@route(
    path="projects/<uuid:project_id>/workspaces",
    methods=["GET"],
    required_permission="plugin.manage",
)
def _r_workspaces_list(request, *args, **kwargs):
    """路由入口：项目工作区列表。"""
    from .api.workspaces import list_workspaces

    return list_workspaces(request, *args, **kwargs)


@route(
    path="projects/<uuid:project_id>/scm-entry",
    methods=["GET"],
    required_permission="plugin.training-workspace.workspace.read",
)
def _r_project_scm_entry(request, *args, **kwargs):
    """路由入口：项目 SCM 入口信息。"""
    from .api.workspaces import get_project_scm_entry

    return get_project_scm_entry(request, *args, **kwargs)


@route(
    path="projects/<uuid:project_id>/editor",
    methods=["GET"],
    required_permission="plugin.training-workspace.workspace.write",
)
def _r_private_editor_get(request, *args, **kwargs):
    """路由入口：读取私有编辑器状态。"""
    from .api.workspaces import get_private_editor

    return get_private_editor(request, *args, **kwargs)


@route(
    path="projects/<uuid:project_id>/editor",
    methods=["POST"],
    required_permission="plugin.training-workspace.workspace.write",
)
def _r_private_editor_ensure(request, *args, **kwargs):
    """路由入口：确保私有编辑器就绪。"""
    from .api.workspaces import ensure_private_editor

    return ensure_private_editor(request, *args, **kwargs)


@route(
    path="projects/<uuid:project_id>/workspaces",
    methods=["POST"],
    required_permission="plugin.manage",
)
def _r_workspaces_create(request, *args, **kwargs):
    """路由入口：创建工作区。"""
    from .api.workspaces import create_workspace

    return create_workspace(request, *args, **kwargs)


@route(
    path="projects/<uuid:project_id>/workspaces/<uuid:workspace_id>",
    methods=["GET"],
    required_permission="plugin.manage",
)
def _r_workspace_detail(request, *args, **kwargs):
    """路由入口：工作区详情。"""
    from .api.workspaces import get_workspace

    return get_workspace(request, *args, **kwargs)


@route(
    path="projects/<uuid:project_id>/workspaces/<uuid:workspace_id>/operations",
    methods=["GET"],
    required_permission="plugin.manage",
)
def _r_workspace_operations(request, *args, **kwargs):
    """路由入口：工作区操作历史。"""
    from .api.workspaces import list_workspace_operations

    return list_workspace_operations(request, *args, **kwargs)


@route(
    path="projects/<uuid:project_id>/workspaces/<uuid:workspace_id>/traffic",
    methods=["GET"],
    required_permission="plugin.manage",
)
def _r_workspace_traffic(request, *args, **kwargs):
    """路由入口：工作区流量统计。"""
    from .api.workspaces import get_workspace_traffic

    return get_workspace_traffic(request, *args, **kwargs)


@route(
    path="projects/<uuid:project_id>/workspaces/<uuid:workspace_id>/diagnostics",
    methods=["GET"],
    required_permission="plugin.manage",
)
def _r_workspace_diagnostics(request, *args, **kwargs):
    """路由入口：工作区诊断信息。"""
    from .api.workspaces import get_workspace_diagnostics

    return get_workspace_diagnostics(request, *args, **kwargs)


@route(
    path="projects/<uuid:project_id>/workspaces/<uuid:workspace_id>/start",
    methods=["POST"],
    required_permission="plugin.manage",
)
def _r_workspace_start(request, *args, **kwargs):
    """路由入口：启动工作区。"""
    from .api.workspaces import start_workspace

    return start_workspace(request, *args, **kwargs)


@route(
    path="projects/<uuid:project_id>/workspaces/<uuid:workspace_id>/resize",
    methods=["POST"],
    required_permission="plugin.manage",
)
def _r_workspace_resize(request, *args, **kwargs):
    """路由入口：调整工作区规格。"""
    from .api.workspaces import resize_workspace

    return resize_workspace(request, *args, **kwargs)


@route(
    path="projects/<uuid:project_id>/workspaces/<uuid:workspace_id>/policy",
    methods=["POST"],
    required_permission="plugin.manage",
)
def _r_workspace_policy(request, *args, **kwargs):
    """路由入口：更新工作区策略。"""
    from .api.workspaces import update_workspace_policy

    return update_workspace_policy(request, *args, **kwargs)


@route(
    path="projects/<uuid:project_id>/workspaces/<uuid:workspace_id>/activity",
    methods=["POST"],
    required_permission="plugin.training-workspace.workspace.write",
)
def _r_workspace_activity(request, *args, **kwargs):
    """路由入口：上报工作区活动。"""
    from .api.workspaces import report_activity

    return report_activity(request, *args, **kwargs)


@route(
    path="projects/<uuid:project_id>/workspaces/<uuid:workspace_id>/stop",
    methods=["POST"],
    required_permission="plugin.manage",
)
def _r_workspace_stop(request, *args, **kwargs):
    """路由入口：停止工作区。"""
    from .api.workspaces import stop_workspace

    return stop_workspace(request, *args, **kwargs)


@route(
    path="projects/<uuid:project_id>/editor/ide-ticket",
    methods=["POST"],
    required_permission="plugin.training-workspace.workspace.write",
)
def _r_private_editor_ide_ticket(request, *args, **kwargs):
    """路由入口：签发私有编辑器 IDE 票据。"""
    from .api.workspaces import issue_private_editor_ticket

    return issue_private_editor_ticket(request, *args, **kwargs)


@route(
    path="projects/<uuid:project_id>/workspaces/<uuid:workspace_id>/delete",
    methods=["POST"],
    required_permission="plugin.manage",
)
def _r_workspace_delete(request, *args, **kwargs):
    """路由入口：删除工作区。"""
    from .api.workspaces import delete_workspace

    return delete_workspace(request, *args, **kwargs)


@route(path="inference/providers", methods=["GET"], required_permission="plugin.training-workspace.workspace.inference.use")
def _r_inference_providers_list(request, *args, **kwargs):
    """路由入口：推理服务商列表。"""
    from .api.inference import list_providers
    return list_providers(request, *args, **kwargs)


@route(path="inference/providers", methods=["POST"], required_permission="plugin.training-workspace.workspace.inference.manage")
def _r_inference_providers_create(request, *args, **kwargs):
    """路由入口：创建推理服务商。"""
    from .api.inference import create_provider
    return create_provider(request, *args, **kwargs)


@route(path="inference/providers/<uuid:provider_id>", methods=["PUT"], required_permission="plugin.training-workspace.workspace.inference.manage")
def _r_inference_providers_update(request, *args, **kwargs):
    """路由入口：更新推理服务商。"""
    from .api.inference import update_provider
    return update_provider(request, *args, **kwargs)


@route(path="inference/credentials", methods=["POST"], required_permission="plugin.training-workspace.workspace.inference.use")
def _r_inference_user_credential(request, *args, **kwargs):
    """路由入口：保存用户推理凭据。"""
    from .api.inference import save_user_credential
    return save_user_credential(request, *args, **kwargs)


@route(path="inference/credentials", methods=["GET"], required_permission="plugin.training-workspace.workspace.inference.use")
def _r_inference_user_credentials_list(request, *args, **kwargs):
    """路由入口：用户推理凭据列表。"""
    from .api.inference import list_user_credentials
    return list_user_credentials(request, *args, **kwargs)


@route(path="inference/credentials/<uuid:credential_id>", methods=["DELETE"], required_permission="plugin.training-workspace.workspace.inference.use")
def _r_inference_user_credential_revoke(request, *args, **kwargs):
    """路由入口：吊销用户推理凭据。"""
    from .api.inference import revoke_user_credential
    return revoke_user_credential(request, *args, **kwargs)


@route(path="inference/platform-credentials", methods=["POST"], required_permission="plugin.training-workspace.workspace.inference.manage")
def _r_inference_platform_credential(request, *args, **kwargs):
    """路由入口：保存平台推理凭据。"""
    from .api.inference import save_platform_credential
    return save_platform_credential(request, *args, **kwargs)


@route(path="inference/platform-credentials", methods=["GET"], required_permission="plugin.training-workspace.workspace.inference.manage")
def _r_inference_platform_credentials_list(request, *args, **kwargs):
    """路由入口：平台推理凭据列表。"""
    from .api.inference import list_platform_credentials
    return list_platform_credentials(request, *args, **kwargs)


@route(path="inference/pool-members", methods=["POST"], required_permission="plugin.training-workspace.workspace.inference.manage")
def _r_inference_pool_member(request, *args, **kwargs):
    """路由入口：创建推理池成员。"""
    from .api.inference import create_pool_member
    return create_pool_member(request, *args, **kwargs)


@route(path="inference/providers/<uuid:provider_id>/pool-members", methods=["GET"], required_permission="plugin.training-workspace.workspace.inference.manage")
def _r_inference_pool_members_list(request, *args, **kwargs):
    """路由入口：推理池成员列表。"""
    from .api.inference import list_pool_members
    return list_pool_members(request, *args, **kwargs)


@route(path="inference/sessions", methods=["GET"], required_permission="plugin.training-workspace.workspace.inference.manage")
def _r_inference_sessions_all(request, *args, **kwargs):
    """路由入口：全部推理会话列表。"""
    from .api.inference import list_all_sessions
    return list_all_sessions(request, *args, **kwargs)


@route(path="inference/usage", methods=["GET"], required_permission="plugin.training-workspace.workspace.inference.manage")
def _r_inference_usage_all(request, *args, **kwargs):
    """路由入口：全部推理用量列表。"""
    from .api.inference import list_all_usage
    return list_all_usage(request, *args, **kwargs)


@route(path="projects/<uuid:project_id>/workspaces/<uuid:workspace_id>/inference/sessions", methods=["GET"], required_permission="plugin.training-workspace.workspace.inference.usage.read")
def _r_workspace_inference_sessions_list(request, *args, **kwargs):
    """路由入口：工作区推理会话列表。"""
    from .api.inference import list_workspace_sessions
    return list_workspace_sessions(request, *args, **kwargs)


@route(path="projects/<uuid:project_id>/workspaces/<uuid:workspace_id>/inference/sessions", methods=["POST"], required_permission="plugin.training-workspace.workspace.inference.use")
def _r_workspace_inference_sessions_open(request, *args, **kwargs):
    """路由入口：打开工作区推理会话。"""
    from .api.inference import open_workspace_session
    return open_workspace_session(request, *args, **kwargs)


@route(path="projects/<uuid:project_id>/workspaces/<uuid:workspace_id>/inference/usage", methods=["GET"], required_permission="plugin.training-workspace.workspace.inference.usage.read")
def _r_workspace_inference_usage(request, *args, **kwargs):
    """路由入口：工作区推理用量。"""
    from .api.inference import list_workspace_usage
    return list_workspace_usage(request, *args, **kwargs)


@route(path="extensions/policies", methods=["POST"], required_permission="plugin.training-workspace.workspace.extension.manage")
def _r_extension_policy(request, *args, **kwargs):
    """路由入口：设置扩展策略。"""
    from .api.inference import set_extension_policy
    return set_extension_policy(request, *args, **kwargs)


@route(path="extensions/policies", methods=["GET"], required_permission="plugin.training-workspace.workspace.extension.manage")
def _r_extension_policies_list(request, *args, **kwargs):
    """路由入口：扩展策略列表。"""
    from .api.inference import list_extension_policies
    return list_extension_policies(request, *args, **kwargs)


@route(path="extensions/sources", methods=["GET"], required_permission="plugin.training-workspace.workspace.extension.manage")
def _r_extension_sources_list(request, *args, **kwargs):
    """路由入口：扩展安装源列表。"""
    from .api.inference import list_extension_sources
    return list_extension_sources(request, *args, **kwargs)


@route(path="projects/<uuid:project_id>/workspaces/<uuid:workspace_id>/extensions", methods=["GET"], required_permission="plugin.training-workspace.workspace.extension.install")
def _r_workspace_extensions_list(request, *args, **kwargs):
    """路由入口：工作区已安装扩展列表。"""
    from .api.inference import list_workspace_extensions
    return list_workspace_extensions(request, *args, **kwargs)


@route(path="projects/<uuid:project_id>/extensions/catalog", methods=["GET"], required_permission="plugin.training-workspace.workspace.extension.install")
def _r_workspace_extensions_catalog(request, *args, **kwargs):
    """路由入口：项目扩展目录。"""
    from .api.inference import list_extension_catalog
    return list_extension_catalog(request, *args, **kwargs)




@route(path="projects/<uuid:project_id>/workspaces/<uuid:workspace_id>/extensions", methods=["POST"], required_permission="plugin.training-workspace.workspace.extension.install")
def _r_workspace_extensions_request(request, *args, **kwargs):
    """路由入口：申请安装工作区扩展。"""
    from .api.inference import request_workspace_extension
    return request_workspace_extension(request, *args, **kwargs)


@frontend_component(
    component_type="page",
    name="WorkspaceProjectSelector",
    entry="WorkspaceProjectSelector.vue",
    route="/plugins/training-workspace",
    required_permission="plugin.training-workspace.workspace.write",
    frontend_dependencies=["vue-router"],
)
def _frontend_workspace_project_selector():
    """前端页面组件声明：工作区项目选择器。"""
    return None


@frontend_component(
    component_type="page",
    name="WorkspaceEnvironmentSettings",
    entry="WorkspaceEnvironmentSettings.vue",
    route="/plugins/training-workspace/environment",
    # Guarded deep link and the manifest's host settings contribution share
    # this registered page component; neither creates a duplicate menu item.
    title="工作区环境设置",
    icon="mdi-tune",
    required_permission="plugin.training-workspace.workspace.environment.manage",
    frontend_dependencies=["vue-router", "vue-i18n"],
)
def _frontend_workspace_environment_settings():
    """前端页面组件声明：工作区环境设置。"""
    return None




@frontend_component(
    component_type="page",
    name="WorkspaceAiGovernance",
    entry="WorkspaceAiGovernance.vue",
    route="/plugins/training-workspace/ai-governance",
    title="工作区 AI 与扩展",
    icon="mdi-brain",
    required_permission="plugin.training-workspace.workspace.inference.use",
    frontend_dependencies=["vue-router"],
)
def _frontend_workspace_ai_governance():
    """前端页面组件声明：工作区 AI 与扩展治理。"""
    return None


@frontend_component(
    component_type="page",
    name="WorkspacePrivateEditorEntry",
    entry="WorkspacePrivateEditorEntry.vue",
    frontend_version="workspace-user-confirmed-stop-v1",
    route="/plugins/training-workspace/projects/:projectId/editor",
    title="编辑代码",
    icon="mdi-code-tags",
    required_permission="plugin.training-workspace.workspace.write",
    frontend_dependencies=["vue-router"],
)
def _frontend_workspace_private_editor_entry():
    """前端页面组件声明：私有编辑器入口。"""
    return None


# Compatibility target for already-issued Gateway ended-page links. This page
# never starts a new workspace and never grants the administrative list to users.
@frontend_component(
    component_type="page",
    name="WorkspaceProjectReturn",
    entry="WorkspaceProjectReturn.vue",
    route="/plugins/training-workspace/projects/:projectId/workspaces",
    title="返回面板",
    icon="mdi-monitor-edit",
    required_permission="plugin.training-workspace.workspace.write",
    frontend_dependencies=["vue-router"],
)
def _frontend_workspace_project_return():
    """前端页面组件声明：返回项目面板（兼容已签发的 Gateway 结束页链接）。"""
    return None


@frontend_component(
    component_type="widget",
    name="WorkspaceProjectSummary",
    entry="WorkspaceProjectSummary.vue",
)
def _frontend_workspace_project_summary():
    """为训练项目概览提供按最终用户权限自我收敛的工作区摘要。"""
    return None


@frontend_component(
    component_type="page",
    name="WorkspaceManager",
    entry="WorkspaceManager.vue",
    frontend_version="workspace-user-confirmed-stop-v1",
    route="/plugins/training-workspace/sessions",
    title="工作区管理",
    icon="mdi-monitor-edit",
    menu_title="工作区管理",
    menu_title_key="training_workspace.menu.workspaceManagement",
    menu_icon="mdi-monitor-edit",
    menu_order=98,
    menu_section="training",
    menu_parent="training-core-resources",
    menu_parent_title="训练资源管理",
    menu_parent_title_key="navigation.training.resources",
    menu_parent_icon="mdi-tune-vertical",
    menu_parent_order=97,
    required_permission="plugin.manage",
    # WorkspaceManager 的子组件使用 useI18n；运行时加载器只注入在入口
    # 元数据中显式声明的宿主模块，须将传递依赖一并声明。
    frontend_dependencies=["vue-i18n", "vue-router"],
)
def _frontend_workspace_manager():
    """前端页面组件声明：工作区管理页面。"""
    return None


@audit_action("training.workspace.created", module="TrainingWorkspace")
def _audit_workspace_created():
    """审计动作声明：工作区已创建。"""
    return None


@audit_action("training.workspace.started", module="TrainingWorkspace")
def _audit_workspace_started():
    """审计动作声明：工作区已启动。"""
    return None


@audit_action("training.workspace.stopped", module="TrainingWorkspace")
def _audit_workspace_stopped():
    """审计动作声明：工作区已停止。"""
    return None


@audit_action("training.workspace.deleted", module="TrainingWorkspace")
def _audit_workspace_deleted():
    """审计动作声明：工作区已删除。"""
    return None


@audit_action("training.workspace.resized", module="TrainingWorkspace")
def _audit_workspace_resized():
    """审计动作声明：工作区已调整规格。"""
    return None


@audit_action("training.workspace.stop_notice_dispatched", module="TrainingWorkspace")
def _audit_workspace_stop_notice_dispatched():
    """审计动作声明：停止通知已发出。"""
    return None


@audit_action("training.workspace.stop_notice_skipped", module="TrainingWorkspace")
def _audit_workspace_stop_notice_skipped():
    """审计动作声明：停止通知已跳过。"""
    return None


@audit_action("training.workspace.stop_notice_failed", module="TrainingWorkspace")
def _audit_workspace_stop_notice_failed():
    """审计动作声明：停止通知发出失败。"""
    return None


@audit_action("training.workspace.policy_updated", module="TrainingWorkspace")
def _audit_workspace_policy_updated():
    """审计动作声明：工作区策略已更新。"""
    return None


@audit_action("training.workspace.environment.preview_requested", module="TrainingWorkspace")
def _audit_workspace_environment_preview_requested():
    """审计动作声明：已请求环境预览。"""
    return None


@audit_action("training.workspace.environment.preview_stop_requested", module="TrainingWorkspace")
def _audit_workspace_environment_preview_stop_requested():
    """审计动作声明：已请求停止环境预览。"""
    return None


@audit_action("training.workspace.environment.preview_ticket_issued", module="TrainingWorkspace")
def _audit_workspace_environment_preview_ticket_issued():
    """审计动作声明：环境预览票据已签发。"""
    return None


@audit_action("training.workspace.environment.imported", module="TrainingWorkspace")
def _audit_workspace_environment_imported():
    """审计动作声明：环境已导入。"""
    return None


@audit_action("training.workspace.template.registered", module="TrainingWorkspace")
def _audit_workspace_template_registered():
    """审计动作声明：模板已注册。"""
    return None


@audit_action("training.workspace.template.transitioned", module="TrainingWorkspace")
def _audit_workspace_template_transitioned():
    """审计动作声明：模板状态已迁移。"""
    return None


@audit_action("training.workspace.template.blocked", module="TrainingWorkspace")
def _audit_workspace_template_blocked():
    """审计动作声明：模板已被阻断。"""
    return None


@audit_action("training.workspace.template.migrated", module="TrainingWorkspace")
def _audit_workspace_template_migrated():
    """审计动作声明：模板已完成迁移。"""
    return None


@audit_action(
    "training.workspace.template.migration_failed",
    module="TrainingWorkspace",
)
def _audit_workspace_template_migration_failed():
    """审计动作声明：模板迁移失败。"""
    return None


@audit_action("training.workspace.recovery.deleted", module="TrainingWorkspace")
def _audit_workspace_recovery_deleted():
    """审计动作声明：工作区被恢复性删除。"""
    return None


@audit_action("training.workspace.connection_unstable", module="TrainingWorkspace")
def _audit_workspace_connection_unstable():
    """审计动作声明：工作区连接不稳定。"""
    return None


@audit_action("training.workspace.traffic_limited", module="TrainingWorkspace")
def _audit_workspace_traffic_limited():
    """审计动作声明：工作区流量被限流。"""
    return None


@audit_action("training.workspace.storage_over_limit", module="TrainingWorkspace")
def _audit_workspace_storage_over_limit():
    """审计动作声明：工作区存储超限。"""
    return None


@audit_action("training.workspace.inference.provider_created", module="WorkspaceInferenceProvider")
def _audit_workspace_inference_provider_created():
    """审计动作声明：推理服务商已创建。"""
    return None


@audit_action("training.workspace.inference.provider_updated", module="WorkspaceInferenceProvider")
def _audit_workspace_inference_provider_updated():
    """审计动作声明：推理服务商已更新。"""
    return None


@audit_action("training.workspace.inference.platform_credential_saved", module="WorkspaceInferenceCredential")
def _audit_workspace_inference_platform_credential_saved():
    """审计动作声明：平台推理凭据已保存。"""
    return None


@audit_action("training.workspace.inference.user_credential_saved", module="WorkspaceInferenceCredential")
def _audit_workspace_inference_user_credential_saved():
    """审计动作声明：用户推理凭据已保存。"""
    return None


@audit_action("training.workspace.inference.user_credential_revoked", module="WorkspaceInferenceCredential")
def _audit_workspace_inference_user_credential_revoked():
    """审计动作声明：用户推理凭据已吊销。"""
    return None


@audit_action("training.workspace.inference.pool_member_created", module="WorkspaceInferencePoolMember")
def _audit_workspace_inference_pool_member_created():
    """审计动作声明：推理池成员已创建。"""
    return None


@audit_action("training.workspace.inference.session_opened", module="WorkspaceInferenceSession")
def _audit_workspace_inference_session_opened():
    """审计动作声明：推理会话已打开。"""
    return None


@audit_action("training.workspace.inference.broker_admitted", module="WorkspaceInferenceRun")
def _audit_workspace_inference_broker_admitted():
    """审计动作声明：推理代理已放行。"""
    return None


@audit_action("training.workspace.inference.broker_settled", module="WorkspaceInferenceRun")
def _audit_workspace_inference_broker_settled():
    """审计动作声明：推理代理已结算。"""
    return None


@audit_action("training.workspace.extension.policy_saved", module="WorkspaceExtensionPolicy")
def _audit_workspace_extension_policy_saved():
    """审计动作声明：扩展策略已保存。"""
    return None


@audit_action("training.workspace.extension.requested", module="WorkspaceExtensionInstallation")
def _audit_workspace_extension_requested():
    """审计动作声明：扩展安装已申请。"""
    return None
