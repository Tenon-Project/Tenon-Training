"""training-core Hook 声明 — 替代 YAML 中的业务定义。

所有 API 路由、数据模型、调度任务、插件间 API、插件间 Hook、
事件订阅、审计动作和前端组件均通过声明式装饰器注册，
由 HookRegistry.collect() 收集并与 YAML manifest 合并（Hook 优先）。
"""

from __future__ import annotations

from src.plugin_sdk.hooks import (
    route,
    audit_action,
    model,
    event,
    scheduler_job,
    plugin_api,
    plugin_hook,
    frontend_component,
)

from .model_definitions import DATABASE_MODELS_BY_NAME


@model(**DATABASE_MODELS_BY_NAME["TrainingGangExecution"])
def _model_training_gang_execution():
    """注册 TrainingGangExecution 数据模型（声明体为空，仅承载装饰器）。"""
    pass


@plugin_api(name="training.job.gang.members.ensure")
def _api_gang_members_ensure(payload):
    """插件间 API：确保 Gang 执行成员集合完整。"""
    from .services.gang_executions import ensure_members
    return ensure_members(payload)


@plugin_api(name="training.runner.gang.network.members")
def _api_gang_network_members(*, job_id, gang_id):
    """插件间 API：查询 Gang 的网络成员列表。"""
    from .services.gang_executions import network_members
    return network_members(job_id=job_id, gang_id=gang_id)


@plugin_api(name="training.job.gang.network.record")
def _api_gang_network_record(*, job_id, gang_id, report):
    """插件间 API：记录 Gang 网络状态上报。"""
    from .services.gang_executions import record_network
    record_network(job_id=job_id, gang_id=gang_id, report=report)


# API 路由 (api_routes) — 每个 handler 惰性导入实际 API 函数

# Scheduler facade：队列、GPU 池与 GPU 库存（调度器 2026-12 并入 core，
# 原 training-scheduler 的 HTTP 路由由本 facade 统一承接）

@route(path="gpu-pools", methods=["GET"], required_permission="plugin.training-core.training.scheduler.read")
def _r_gpu_pools_list(request, *a, **kw):
    """路由转发：GET gpu-pools 列出 GPU 资源池。"""
    from .api.scheduler_facade import list_resource_pools
    return list_resource_pools(request, *a, **kw)

@route(path="gpu-inventory", methods=["GET"], required_permission="plugin.training-core.training.scheduler.read")
def _r_gpu_inventory(request, *a, **kw):
    """路由转发：GET gpu-inventory 返回 GPU 库存。"""
    from .api.scheduler_facade import gpu_inventory
    return gpu_inventory(request, *a, **kw)

@route(path="gpu-catalog", methods=["GET"], required_permission="plugin.training-core.training.scheduler.read")
def _r_gpu_catalog(request, *a, **kw):
    """路由转发：GET gpu-catalog 返回 GPU 目录。"""
    from .api.scheduler_facade import resource_pool_catalog
    return resource_pool_catalog(request, *a, **kw)

@route(path="gpu-pools", methods=["POST"], required_permission="plugin.training-core.training.scheduler.admin")
@route(path="gpu-pools/upsert", methods=["POST"], required_permission="plugin.training-core.training.scheduler.admin")
def _r_gpu_pools_upsert(request, *a, **kw):
    """路由转发：POST gpu-pools 新建或更新 GPU 资源池。"""
    from .api.scheduler_facade import upsert_resource_pool
    return upsert_resource_pool(request, *a, **kw)

@route(path="gpu-pools/<slug:slug>/delete", methods=["POST"], required_permission="plugin.training-core.training.scheduler.admin")
def _r_gpu_pools_delete(request, *a, **kw):
    """路由转发：POST gpu-pools/<slug>/delete 删除 GPU 资源池。"""
    from .api.scheduler_facade import delete_resource_pool
    return delete_resource_pool(request, *a, **kw)

@route(path="gpu-pools/capacity", methods=["GET"], required_permission="plugin.training-core.training.scheduler.read")
def _r_gpu_pools_capacity(request, *a, **kw):
    """路由转发：GET gpu-pools/capacity 返回全部池容量汇总。"""
    from .api.scheduler_facade import resource_pool_capacity
    return resource_pool_capacity(request, *a, **kw)

@route(path="cluster-capacity", methods=["GET"], required_permission="plugin.training-core.training.scheduler.capacity.read")
def _r_cluster_capacity(request, *a, **kw):
    """路由转发：GET cluster-capacity 返回集群容量快照。"""
    from .api.scheduler_facade import cluster_capacity
    return cluster_capacity(request, *a, **kw)

@route(path="gpu-pools/<slug:slug>/capacity", methods=["GET"], required_permission="plugin.training-core.training.scheduler.read")
def _r_gpu_pools_one_capacity(request, *a, **kw):
    """路由转发：GET gpu-pools/<slug>/capacity 返回单池容量。"""
    from .api.scheduler_facade import resource_pool_capacity
    return resource_pool_capacity(request, *a, **kw)

@route(path="gpu-pools/<slug:slug>/allocations", methods=["GET"], required_permission="plugin.training-core.training.scheduler.read")
def _r_gpu_pools_allocations(request, *a, **kw):
    """路由转发：GET gpu-pools/<slug>/allocations 返回单池分配明细。"""
    from .api.scheduler_facade import resource_pool_allocations
    return resource_pool_allocations(request, *a, **kw)

@route(path="gpu-devices/state", methods=["POST"], required_permission="plugin.training-core.training.scheduler.admin")
def _r_gpu_devices_state(request, *a, **kw):
    """路由转发：POST gpu-devices/state 设置 GPU 设备状态。"""
    from .api.scheduler_facade import set_gpu_device_state
    return set_gpu_device_state(request, *a, **kw)

@route(path="queue", methods=["GET"], required_permission="plugin.training-core.training.scheduler.read")
def _r_scheduler_queue_list(request, *a, **kw):
    """路由转发：GET queue 列出调度队列。"""
    from .api.scheduler_facade import list_queue
    return list_queue(request, *a, **kw)

@route(path="queue/telemetry-stream-ticket", methods=["POST"], required_permission="plugin.training-core.training.scheduler.read")
def _r_queue_telemetry_ticket(request, *a, **kw):
    """路由转发：POST queue/telemetry-stream-ticket 签发队列遥测流票据。"""
    from .api.scheduler_facade import get_queue_telemetry_stream_ticket
    return get_queue_telemetry_stream_ticket(request, *a, **kw)


@plugin_api(name="training.queue.user.telemetry.authorized")
def _api_queue_user_telemetry_authorized(user_id):
    """插件间 API：授权指定用户订阅队列遥测流。"""
    from .services.queue_realtime_stream import authorize_queue_user_subscription
    return authorize_queue_user_subscription(user_id)


@plugin_api(name="training.queue.admin.telemetry.authorized")
def _api_queue_admin_telemetry_authorized():
    """插件间 API：授权当前超管订阅管理员队列遥测流。"""
    from .services.queue_realtime_stream import authorize_queue_admin_subscription
    return authorize_queue_admin_subscription()


@route(path="queue/<uuid:job_id>/priority", methods=["POST"], required_permission="plugin.training-core.training.scheduler.admin")
def _r_scheduler_queue_priority(request, *a, **kw):
    """路由转发：POST queue/<job_id>/priority 调整队列优先级。"""
    from .api.scheduler_facade import adjust_queue_priority
    return adjust_queue_priority(request, *a, **kw)

@route(path="queue/<uuid:job_id>/requeue", methods=["POST"], required_permission="plugin.training-core.training.scheduler.admin")
def _r_scheduler_queue_requeue(request, *a, **kw):
    """路由转发：POST queue/<job_id>/requeue 重新入队任务。"""
    from .api.scheduler_facade import requeue_job
    return requeue_job(request, *a, **kw)

@route(path="queue/<uuid:job_id>/cancel", methods=["POST"], required_permission="plugin.training-core.training.scheduler.admin")
def _r_scheduler_queue_cancel(request, *a, **kw):
    """路由转发：POST queue/<job_id>/cancel 取消队列任务。"""
    from .api.scheduler_facade import cancel_queue_entry
    return cancel_queue_entry(request, *a, **kw)

@route(path="queue/<uuid:job_id>/dispatch-reset", methods=["POST"], required_permission="plugin.training-core.training.scheduler.admin")
def _r_scheduler_queue_dispatch_reset(request, *a, **kw):
    """清除 uncertain 派发缓存（管理员显式承担重放风险）。"""
    from .api.scheduler_facade import reset_job_dispatch
    return reset_job_dispatch(request, *a, **kw)

@route(path="projects", methods=["GET"], required_permission="plugin.training-core.project.read")
def _r_projects_list(request, *a, **kw):
    """路由转发：GET projects 列出当前用户可见项目。"""
    from .api.projects import list_projects
    return list_projects(request, *a, **kw)

@route(path="projects/create", methods=["POST"], required_permission="plugin.training-core.project.write")
def _r_projects_create(request, *a, **kw):
    """路由转发：POST projects/create 创建项目。"""
    from .api.projects import create_project
    return create_project(request, *a, **kw)

@route(path="projects/<uuid:project_id>", methods=["GET"], required_permission="plugin.training-core.project.read")
def _r_projects_get(request, *a, **kw):
    """路由转发：GET projects/<id> 读取项目详情。"""
    from .api.projects import get_project
    return get_project(request, *a, **kw)

@route(path="projects/<uuid:project_id>", methods=["PATCH"], required_permission="plugin.training-core.project.admin")
def _r_project_pools_patch(request, *a, **kw):
    from .api.projects import patch_project_pools
    return patch_project_pools(request, *a, **kw)


@route(path="projects/<uuid:project_id>/update", methods=["POST"], required_permission="plugin.training-core.project.write")
def _r_projects_update(request, *a, **kw):
    """路由转发：POST projects/<id>/update 更新项目元信息。"""
    from .api.projects import update_project
    return update_project(request, *a, **kw)

@route(path="projects/<uuid:project_id>/pool/update", methods=["POST"], required_permission="plugin.training-core.project.admin")
def _r_projects_pool_update(request, *a, **kw):
    """路由转发：POST projects/<id>/pool/update 调整项目资源池。"""
    from .api.projects import update_pool
    return update_pool(request, *a, **kw)

@route(path="projects/<uuid:project_id>/resource-pool-options", methods=["GET"], required_permission="plugin.training-core.project.admin")
def _r_projects_resource_pool_options(request, *a, **kw):
    """路由转发：GET projects/<id>/resource-pool-options 列出可选资源池。"""
    from .api.projects import list_resource_pool_options
    return list_resource_pool_options(request, *a, **kw)

@route(path="projects/<uuid:project_id>/resource-pool", methods=["POST"], required_permission="plugin.training-core.project.admin")
def _r_projects_resource_pool_update(request, *a, **kw):
    """路由转发：POST projects/<id>/resource-pool 更新项目资源池绑定。"""
    from .api.projects import update_resource_pool
    return update_resource_pool(request, *a, **kw)

@route(path="projects/<uuid:project_id>/resource-settings", methods=["POST"], required_permission="plugin.training-core.project.admin")
def _r_projects_resource_settings_update(request, *a, **kw):
    """路由转发：POST projects/<id>/resource-settings 更新项目资源配置。"""
    from .api.projects import update_resource_settings
    return update_resource_settings(request, *a, **kw)

@route(path="projects/<uuid:project_id>/pool/preview", methods=["POST"], required_permission="plugin.training-core.project.read")
def _r_projects_pool_preview(request, *a, **kw):
    """路由转发：POST projects/<id>/pool/preview 预览资源池调整影响。"""
    from .api.projects import preview_pool_update
    return preview_pool_update(request, *a, **kw)

@route(path="projects/<uuid:project_id>/budget-source/transfer", methods=["POST"], required_permission="plugin.training-core.project.admin")
def _r_projects_budget_transfer(request, *a, **kw):
    """路由转发：POST projects/<id>/budget-source/transfer 转移预算来源。"""
    from .api.projects import transfer_budget_source
    return transfer_budget_source(request, *a, **kw)

@route(path="projects/<uuid:project_id>/members", methods=["GET"], required_permission="plugin.training-core.project.read")
def _r_projects_members_list(request, *a, **kw):
    """路由转发：GET projects/<id>/members 列出项目成员。"""
    from .api.projects import list_members
    return list_members(request, *a, **kw)

@route(path="projects/<uuid:project_id>/members/candidates", methods=["GET"], required_permission="plugin.training-core.project.admin")
def _r_projects_members_candidates(request, *a, **kw):
    """路由转发：GET projects/<id>/members/candidates 列出可添加成员候选。"""
    from .api.projects import list_member_candidates
    return list_member_candidates(request, *a, **kw)

@route(path="projects/<uuid:project_id>/members/add", methods=["POST"], required_permission="plugin.training-core.project.admin")
def _r_projects_members_add(request, *a, **kw):
    """路由转发：POST projects/<id>/members/add 添加项目成员。"""
    from .api.projects import add_member
    return add_member(request, *a, **kw)

@route(path="projects/<uuid:project_id>/members/<int:member_user_id>/remove", methods=["POST"], required_permission="plugin.training-core.project.admin")
def _r_projects_members_remove(request, *a, **kw):
    """路由转发：POST projects/<id>/members/<uid>/remove 移除项目成员。"""
    from .api.projects import remove_member
    return remove_member(request, *a, **kw)

@route(path="projects/<uuid:project_id>/members/<int:member_user_id>/update-role", methods=["POST"], required_permission="plugin.training-core.project.admin")
def _r_projects_members_role(request, *a, **kw):
    """路由转发：POST projects/<id>/members/<uid>/update-role 修改成员角色。"""
    from .api.projects import update_member_role
    return update_member_role(request, *a, **kw)

@route(path="projects/<uuid:project_id>/delete", methods=["POST"], required_permission="plugin.training-core.project.admin")
def _r_projects_delete(request, *a, **kw):
    """路由转发：POST projects/<id>/delete 删除项目。"""
    from .api.projects import delete_project
    return delete_project(request, *a, **kw)

@route(path="projects/<uuid:project_id>/delete-preview", methods=["GET"], required_permission="plugin.training-core.project.admin")
def _r_projects_delete_preview(request, *a, **kw):
    """路由转发：GET projects/<id>/delete-preview 预览删除影响。"""
    from .api.projects import project_delete_preview
    return project_delete_preview(request, *a, **kw)


@route(path="projects/<uuid:project_id>/delete-status", methods=["GET"], required_permission="plugin.training-core.project.admin")
def _r_projects_delete_status(request, *a, **kw):
    """路由转发：GET projects/<id>/delete-status 查询删除进度。"""
    from .api.projects import project_delete_status
    return project_delete_status(request, *a, **kw)

@route(path="projects/<uuid:project_id>/notifications/preferences", methods=["GET"], required_permission="plugin.training-core.project.read")
def _r_notif_pref_get(request, *a, **kw):
    """路由转发：GET notifications/preferences 读取我的通知偏好。"""
    from .api.notifications import get_my_preferences
    return get_my_preferences(request, *a, **kw)

@route(path="projects/<uuid:project_id>/notifications/preferences", methods=["POST"], required_permission="plugin.training-core.project.read")
def _r_notif_pref_upd(request, *a, **kw):
    """路由转发：POST notifications/preferences 更新我的通知偏好。"""
    from .api.notifications import update_my_preferences
    return update_my_preferences(request, *a, **kw)

@route(path="projects/<uuid:project_id>/notifications/webhooks", methods=["GET"], required_permission="plugin.training-core.project.admin")
def _r_notif_wh_list(request, *a, **kw):
    """路由转发：GET notifications/webhooks 列出项目 Webhook。"""
    from .api.notifications import list_webhooks
    return list_webhooks(request, *a, **kw)

@route(path="projects/<uuid:project_id>/notifications/webhooks/create", methods=["POST"], required_permission="plugin.training-core.project.admin")
def _r_notif_wh_create(request, *a, **kw):
    """路由转发：POST notifications/webhooks/create 创建 Webhook。"""
    from .api.notifications import create_webhook
    return create_webhook(request, *a, **kw)

@route(path="projects/<uuid:project_id>/notifications/webhooks/<uuid:webhook_id>/update", methods=["POST"], required_permission="plugin.training-core.project.admin")
def _r_notif_wh_update(request, *a, **kw):
    """路由转发：POST notifications/webhooks/<id>/update 更新 Webhook。"""
    from .api.notifications import update_webhook
    return update_webhook(request, *a, **kw)

@route(path="projects/<uuid:project_id>/notifications/webhooks/<uuid:webhook_id>/delete", methods=["POST"], required_permission="plugin.training-core.project.admin")
def _r_notif_wh_delete(request, *a, **kw):
    """路由转发：POST notifications/webhooks/<id>/delete 删除 Webhook。"""
    from .api.notifications import delete_webhook
    return delete_webhook(request, *a, **kw)

@route(path="alerts/projects", methods=["GET"], required_permission="plugin.training-core.project.read")
def _r_alerts_projects(request, *a, **kw):
    """返回可访问告警项目选项。"""
    from .api.notifications import list_alert_projects
    return list_alert_projects(request, *a, **kw)


@route(path="alerts", methods=["GET"], required_permission="plugin.training-core.project.read")
def _r_alerts_all(request, *a, **kw):
    """分页列出可访问项目的告警。"""
    from .api.notifications import list_alerts
    return list_alerts(request, *a, **kw)


@route(path="alerts/summary", methods=["GET"], required_permission="plugin.training-core.project.read")
def _r_alerts_all_summary(request, *a, **kw):
    """返回可访问项目的告警统计。"""
    from .api.notifications import summarize_alerts
    return summarize_alerts(request, *a, **kw)


@route(path="projects/<uuid:project_id>/alerts", methods=["GET"], required_permission="plugin.training-core.project.read")
def _r_alerts_list(request, *a, **kw):
    """路由转发：GET alerts 列出项目告警。"""
    from .api.notifications import list_alerts
    return list_alerts(request, *a, **kw)

@route(path="projects/<uuid:project_id>/alerts/summary", methods=["GET"], required_permission="plugin.training-core.project.read")
def _r_alerts_summary(request, *a, **kw):
    """路由转发：GET alerts/summary 返回告警计数汇总。"""
    from .api.notifications import summarize_alerts
    return summarize_alerts(request, *a, **kw)

@route(path="projects/<uuid:project_id>/alerts/<uuid:alert_id>/resolve", methods=["POST"], required_permission="plugin.training-core.project.admin")
def _r_alerts_resolve(request, *a, **kw):
    """路由转发：POST alerts/<id>/resolve 解决告警。"""
    from .api.notifications import resolve_alert
    return resolve_alert(request, *a, **kw)


@route(path="projects/<uuid:project_id>/secrets", methods=["GET"], required_permission="plugin.training-core.secret.read")
def _r_secrets_list(request, *a, **kw):
    """路由转发：GET secrets 列出项目 Secret（不含明文）。"""
    from .api.secrets import list_secrets
    return list_secrets(request, *a, **kw)

@route(path="projects/<uuid:project_id>/secrets/create", methods=["POST"], required_permission="plugin.training-core.secret.write")
def _r_secrets_create(request, *a, **kw):
    """路由转发：POST secrets/create 创建项目 Secret。"""
    from .api.secrets import create_secret
    return create_secret(request, *a, **kw)

@route(path="projects/<uuid:project_id>/secrets/<uuid:secret_id>/update", methods=["POST"], required_permission="plugin.training-core.secret.write")
def _r_secrets_update(request, *a, **kw):
    """路由转发：POST secrets/<id>/update 更新项目 Secret。"""
    from .api.secrets import update_secret
    return update_secret(request, *a, **kw)

@route(path="projects/<uuid:project_id>/secrets/<uuid:secret_id>/rotate", methods=["POST"], required_permission="plugin.training-core.secret.write")
def _r_secrets_rotate(request, *a, **kw):
    """路由转发：POST secrets/<id>/rotate 轮转项目 Secret。"""
    from .api.secrets import rotate_secret
    return rotate_secret(request, *a, **kw)

@route(path="projects/<uuid:project_id>/secrets/<uuid:secret_id>/delete", methods=["POST"], required_permission="plugin.training-core.secret.write")
def _r_secrets_delete(request, *a, **kw):
    """路由转发：POST secrets/<id>/delete 删除项目 Secret。"""
    from .api.secrets import delete_secret
    return delete_secret(request, *a, **kw)


@route(path="projects/<uuid:project_id>/experiments", methods=["GET"], required_permission="plugin.training-core.experiment.read")
def _r_exp_list(request, *a, **kw):
    """路由转发：GET experiments 列出项目实验。"""
    from .api.experiments import list_experiments
    return list_experiments(request, *a, **kw)

@route(path="projects/<uuid:project_id>/experiments/create", methods=["POST"], required_permission="plugin.training-core.experiment.write")
def _r_exp_create(request, *a, **kw):
    """路由转发：POST experiments/create 创建实验。"""
    from .api.experiments import create_experiment
    return create_experiment(request, *a, **kw)

@route(path="experiments/<uuid:experiment_id>", methods=["GET"], required_permission="plugin.training-core.experiment.read")
def _r_exp_get(request, *a, **kw):
    """路由转发：GET experiments/<id> 读取实验详情。"""
    from .api.experiments import get_experiment
    return get_experiment(request, *a, **kw)

@route(path="experiments/<uuid:experiment_id>/analysis", methods=["POST"], required_permission="plugin.training-core.experiment.read")
def _r_exp_analyze(request, *a, **kw):
    """路由转发：POST experiments/<id>/analysis 触发实验分析。"""
    from .api.experiments import analyze_experiment
    return analyze_experiment(request, *a, **kw)

@route(path="experiments/<uuid:experiment_id>/delete", methods=["POST"], required_permission="plugin.training-core.experiment.write")
def _r_exp_delete(request, *a, **kw):
    """路由转发：POST experiments/<id>/delete 删除实验。"""
    from .api.experiments import delete_experiment
    return delete_experiment(request, *a, **kw)


@route(path="projects/<uuid:project_id>/container-images", methods=["GET"], required_permission="plugin.training-core.env.read")
def _r_ep_container_images(request, *a, **kw):
    """路由转发：GET projects/<id>/container-images 列出项目可用容器镜像。"""
    from .api.envpresets import list_container_images
    return list_container_images(request, *a, **kw)

@route(path="container-images", methods=["GET"], required_permission="plugin.training-core.project.write")
def _r_ep_catalog_container_images(request):
    """返回项目创建前可选的已发布容器镜像目录。"""
    from .api.envpresets import list_catalog_container_images
    return list_catalog_container_images(request)

@route(path="projects/<uuid:project_id>/env-presets", methods=["GET"], required_permission="plugin.training-core.env.read")
def _r_ep_list(request, *a, **kw):
    """路由转发：GET env-presets 列出环境预设。"""
    from .api.envpresets import list_presets
    return list_presets(request, *a, **kw)

@route(path="projects/<uuid:project_id>/env-presets/create", methods=["POST"], required_permission="plugin.training-core.env.write")
def _r_ep_create(request, *a, **kw):
    """路由转发：POST env-presets/create 创建环境预设。"""
    from .api.envpresets import create_preset
    return create_preset(request, *a, **kw)

@route(path="projects/<uuid:project_id>/env-presets/<uuid:preset_id>/versions", methods=["GET"], required_permission="plugin.training-core.env.read")
def _r_ep_ver_list(request, *a, **kw):
    """路由转发：GET env-presets/<id>/versions 列出预设版本。"""
    from .api.envpresets import list_preset_versions
    return list_preset_versions(request, *a, **kw)

@route(path="env-presets/<uuid:preset_id>/versions/create", methods=["POST"], required_permission="plugin.training-core.env.write")
def _r_ep_ver_create(request, *a, **kw):
    """路由转发：POST env-presets/<id>/versions/create 创建预设版本。"""
    from .api.envpresets import create_preset_version
    return create_preset_version(request, *a, **kw)

@route(path="env-presets/<uuid:preset_id>/versions/<uuid:version_id>", methods=["GET"], required_permission="plugin.training-core.env.read")
def _r_ep_ver_get(request, *a, **kw):
    """路由转发：GET env-presets/<id>/versions/<vid> 读取预设版本详情。"""
    from .api.envpresets import get_preset_version
    return get_preset_version(request, *a, **kw)

@route(path="env-presets/<uuid:preset_id>/versions/<uuid:version_id>/wheelhouse", methods=["GET"], required_permission="plugin.training-core.env.read")
def _r_ep_wh_get(request, *a, **kw):
    """路由转发：GET wheelhouse 读取版本 wheelhouse 状态。"""
    from .api.envpresets import get_wheelhouse
    return get_wheelhouse(request, *a, **kw)

@route(path="env-presets/<uuid:preset_id>/versions/<uuid:version_id>/wheelhouse/build", methods=["POST"], required_permission="plugin.training-core.env.write")
def _r_ep_wh_build(request, *a, **kw):
    """路由转发：POST wheelhouse/build 构建版本 wheelhouse。"""
    from .api.envpresets import build_wheelhouse
    return build_wheelhouse(request, *a, **kw)

@route(path="env-presets/<uuid:preset_id>/versions/<uuid:version_id>/wheelhouse/log", methods=["GET"], required_permission="plugin.training-core.env.read")
def _r_ep_wh_log(request, *a, **kw):
    """路由转发：GET wheelhouse/log 读取 wheelhouse 构建日志。"""
    from .api.envpresets import get_wheelhouse_log
    return get_wheelhouse_log(request, *a, **kw)

@route(path="env-presets/<uuid:preset_id>/versions/<uuid:version_id>/wheelhouse/log-stream-ticket", methods=["POST"], required_permission="plugin.training-core.env.read")
def _r_ep_wh_log_ticket(request, *a, **kw):
    """路由转发：POST wheelhouse/log-stream-ticket 签发构建日志流票据。"""
    from .api.envpresets import get_wheelhouse_log_stream_ticket
    return get_wheelhouse_log_stream_ticket(request, *a, **kw)

@route(path="env-presets/<uuid:preset_id>/delete", methods=["POST"], required_permission="plugin.training-core.env.write")
def _r_ep_delete(request, *a, **kw):
    """路由转发：POST env-presets/<id>/delete 删除环境预设。"""
    from .api.envpresets import delete_preset
    return delete_preset(request, *a, **kw)

@route(path="env-presets/<uuid:preset_id>/versions/<uuid:version_id>/delete", methods=["POST"], required_permission="plugin.training-core.env.write")
def _r_ep_ver_delete(request, *a, **kw):
    """路由转发：POST env-presets/<id>/versions/<vid>/delete 删除预设版本。"""
    from .api.envpresets import delete_preset_version
    return delete_preset_version(request, *a, **kw)


@route(path="projects/<uuid:project_id>/datasets", methods=["GET"], required_permission="plugin.training-core.dataset.read")
def _r_ds_list(request, *a, **kw):
    """路由转发：GET datasets 列出项目数据集。"""
    from .api.datasets import list_datasets
    return list_datasets(request, *a, **kw)

@route(path="projects/<uuid:project_id>/datasets/create", methods=["POST"], required_permission="plugin.training-core.dataset.write")
def _r_ds_create(request, *a, **kw):
    """路由转发：POST datasets/create 创建数据集。"""
    from .api.datasets import create_dataset
    return create_dataset(request, *a, **kw)

@route(path="projects/<uuid:project_id>/datasets/availability", methods=["GET"], required_permission="plugin.training-core.dataset.write")
def _r_ds_availability(request, *a, **kw):
    """路由转发：GET datasets/availability 检查上传可用性。"""
    from .api.datasets import check_upload_availability
    return check_upload_availability(request, *a, **kw)

@route(path="projects/<uuid:project_id>/datasets/sftp-status", methods=["GET"], required_permission="plugin.training-core.dataset.write")
def _r_ds_sftp_status(request, *a, **kw):
    """路由转发：GET datasets/sftp-status 返回 SFTP 上传通道状态。"""
    from .api.datasets import sftp_status
    return sftp_status(request, *a, **kw)

@route(path="projects/<uuid:project_id>/datasets/reserve", methods=["POST"], required_permission="plugin.training-core.dataset.write")
def _r_ds_reserve(request, *a, **kw):
    """路由转发：POST datasets/reserve 预留上传会话。"""
    from .api.datasets import reserve_dataset
    return reserve_dataset(request, *a, **kw)

@route(path="projects/<uuid:project_id>/datasets/<uuid:dataset_id>/abandon", methods=["POST"], required_permission="plugin.training-core.dataset.write")
def _r_ds_abandon(request, *a, **kw):
    """路由转发：POST datasets/<id>/abandon 放弃上传会话。"""
    from .api.datasets import abandon_dataset
    return abandon_dataset(request, *a, **kw)

@route(path="projects/<uuid:project_id>/datasets/<uuid:dataset_id>/versions", methods=["GET"], required_permission="plugin.training-core.dataset.read")
def _r_ds_ver_list(request, *a, **kw):
    """路由转发：GET datasets/<id>/versions 列出数据集版本。"""
    from .api.datasets import list_dataset_versions
    return list_dataset_versions(request, *a, **kw)

@route(path="projects/<uuid:project_id>/datasets/<uuid:dataset_id>/versions/prepare-upload", methods=["POST"], required_permission="plugin.training-core.dataset.write")
def _r_ds_prep_upload(request, *a, **kw):
    """路由转发：POST versions/prepare-upload 准备单文件上传。"""
    from .api.datasets import prepare_upload
    return prepare_upload(request, *a, **kw)

@route(path="projects/<uuid:project_id>/datasets/<uuid:dataset_id>/versions/git-push-status", methods=["GET"], required_permission="plugin.training-core.dataset.write")
def _r_ds_git_push_status(request, *a, **kw):
    """路由转发：GET versions/git-push-status 返回 Git 推送状态。"""
    from .api.datasets import git_push_status
    return git_push_status(request, *a, **kw)

@route(path="projects/<uuid:project_id>/datasets/<uuid:dataset_id>/versions/sftp-commit", methods=["POST"], required_permission="plugin.training-core.dataset.write")
def _r_ds_sftp_commit(request, *a, **kw):
    """路由转发：POST versions/sftp-commit 提交 SFTP 上传结果。"""
    from .api.datasets import sftp_commit
    return sftp_commit(request, *a, **kw)

@route(path="projects/<uuid:project_id>/datasets/<uuid:dataset_id>/versions/prepare-directory-upload", methods=["POST"], required_permission="plugin.training-core.dataset.write")
def _r_ds_prep_dir(request, *a, **kw):
    """路由转发：POST versions/prepare-directory-upload 准备目录上传。"""
    from .api.datasets import prepare_directory_upload
    return prepare_directory_upload(request, *a, **kw)

@route(path="projects/<uuid:project_id>/datasets/<uuid:dataset_id>/upload-operations/<uuid:operation_id>", methods=["GET"], required_permission="plugin.training-core.dataset.write")
def _r_ds_upload_operation(request, *a, **kw):
    """路由转发：GET upload-operations/<oid> 查询上传操作状态。"""
    from .api.datasets import upload_operation
    return upload_operation(request, *a, **kw)

@route(path="projects/<uuid:project_id>/datasets/<uuid:dataset_id>/versions/prepare-directory-file", methods=["POST"], required_permission="plugin.training-core.dataset.write")
def _r_ds_prep_dir_file(request, *a, **kw):
    """路由转发：POST versions/prepare-directory-file 准备目录内单文件上传。"""
    from .api.datasets import prepare_directory_file_upload
    return prepare_directory_file_upload(request, *a, **kw)

@route(path="projects/<uuid:project_id>/datasets/<uuid:dataset_id>/versions/prepare-directory-files", methods=["POST"], required_permission="plugin.training-core.dataset.write")
def _r_ds_prep_dir_files(request, *a, **kw):
    """路由转发：POST versions/prepare-directory-files 批量准备目录文件上传。"""
    from .api.datasets import prepare_directory_files
    return prepare_directory_files(request, *a, **kw)

@route(path="projects/<uuid:project_id>/datasets/<uuid:dataset_id>/versions/complete-directory-upload", methods=["POST"], required_permission="plugin.training-core.dataset.write")
def _r_ds_complete_dir(request, *a, **kw):
    """路由转发：POST versions/complete-directory-upload 完成目录上传。"""
    from .api.datasets import complete_directory_upload
    return complete_directory_upload(request, *a, **kw)

@route(path="projects/<uuid:project_id>/datasets/<uuid:dataset_id>/versions/commit-upload", methods=["POST"], required_permission="plugin.training-core.dataset.write")
def _r_ds_commit(request, *a, **kw):
    """路由转发：POST versions/commit-upload 提交上传生成版本。"""
    from .api.datasets import commit_upload
    return commit_upload(request, *a, **kw)

@route(path="datasets/<uuid:dataset_id>/versions/create", methods=["POST"], required_permission="plugin.training-core.dataset.write")
def _r_ds_ver_create(request, *a, **kw):
    """路由转发：POST datasets/<id>/versions/create 直接创建数据集版本。"""
    from .api.datasets import create_dataset_version
    return create_dataset_version(request, *a, **kw)

@route(path="datasets/<uuid:dataset_id>/versions/<uuid:version_id>", methods=["GET"], required_permission="plugin.training-core.dataset.read")
def _r_ds_ver_get(request, *a, **kw):
    """路由转发：GET datasets/<id>/versions/<vid> 读取版本详情。"""
    from .api.datasets import get_dataset_version
    return get_dataset_version(request, *a, **kw)

@route(path="datasets/<uuid:dataset_id>/revision", methods=["GET"], required_permission="plugin.training-core.dataset.read")
def _r_ds_revision(request, *a, **kw):
    """把内容哈希、哈希前缀、标签或分支名解析为具体版本。"""
    from .api.datasets import resolve_revision
    return resolve_revision(request, *a, **kw)

@route(path="datasets/<uuid:dataset_id>/card", methods=["GET"], required_permission="plugin.training-core.dataset.read")
def _r_ds_card_get(request, *a, **kw):
    """读取数据集数据卡。"""
    from .api.dataset_catalog import get_card
    return get_card(request, *a, **kw)

@route(path="datasets/<uuid:dataset_id>/card", methods=["PUT"], required_permission="plugin.training-core.dataset.write")
def _r_ds_card_set(request, *a, **kw):
    """写入数据集数据卡。"""
    from .api.dataset_catalog import set_card
    return set_card(request, *a, **kw)

@route(path="datasets/<uuid:dataset_id>/configs", methods=["GET"], required_permission="plugin.training-core.dataset.read")
def _r_ds_configs(request, *a, **kw):
    """列出数据集配置与切分。"""
    from .api.dataset_catalog import list_configs
    return list_configs(request, *a, **kw)

@route(path="datasets/<uuid:dataset_id>/configs/create", methods=["POST"], required_permission="plugin.training-core.dataset.write")
def _r_ds_config_upsert(request, *a, **kw):
    """创建或更新数据集配置。"""
    from .api.dataset_catalog import upsert_config
    return upsert_config(request, *a, **kw)

@route(path="datasets/<uuid:dataset_id>/configs/<uuid:config_id>/splits/create", methods=["POST"], required_permission="plugin.training-core.dataset.write")
def _r_ds_split_upsert(request, *a, **kw):
    """创建或更新切分。"""
    from .api.dataset_catalog import upsert_split
    return upsert_split(request, *a, **kw)

@route(path="datasets/<uuid:dataset_id>/configs/<uuid:config_id>/delete", methods=["POST"], required_permission="plugin.training-core.dataset.write")
def _r_ds_config_delete(request, *a, **kw):
    """删除数据集配置及其切分。"""
    from .api.dataset_catalog import delete_config
    return delete_config(request, *a, **kw)

@route(path="projects/<uuid:project_id>/datasets/<uuid:dataset_id>/versions/<uuid:version_id>/import-source", methods=["GET"], required_permission="plugin.training-core.dataset.read")
def _r_get_dataset_import_source(request, *a, **kw):
    """路由转发：GET import-source 读取版本导入来源。"""
    from .api.dataset_import import get_import_source
    return get_import_source(request, *a, **kw)


@route(path="projects/<uuid:project_id>/datasets/<uuid:dataset_id>/versions/<uuid:version_id>/update-import", methods=["POST"], required_permission="plugin.training-core.dataset.write")
def _r_update_dataset_import(request, *a, **kw):
    """路由转发：POST update-import 更新数据集导入配置。"""
    from .api.dataset_import import update_import
    return update_import(request, *a, **kw)


@route(path="projects/<uuid:project_id>/dataset-imports", methods=["GET"], required_permission="plugin.training-core.dataset.read")
def _r_ds_imports(request, *a, **kw):
    """列出项目的外部数据集导入作业。"""
    from .api.dataset_import import list_imports
    return list_imports(request, *a, **kw)

@route(path="projects/<uuid:project_id>/dataset-imports/create", methods=["POST"], required_permission="plugin.training-core.dataset.write")
def _r_ds_import_start(request, *a, **kw):
    """从 HuggingFace 或 ModelScope 导入数据集。"""
    from .api.dataset_import import start_import
    return start_import(request, *a, **kw)

@route(path="projects/<uuid:project_id>/dataset-imports/<uuid:job_id>/cancel", methods=["POST"], required_permission="plugin.training-core.dataset.write")
def _r_ds_import_cancel(request, *a, **kw):
    """取消一个进行中的外部数据集导入作业。"""
    from .api.dataset_import import cancel_import
    return cancel_import(request, *a, **kw)

@route(path="projects/<uuid:project_id>/dataset-imports/<uuid:job_id>/modify", methods=["POST"], required_permission="plugin.training-core.dataset.write")
def _r_ds_import_modify(request, *a, **kw):
    """路由转发：POST dataset-imports/<jid>/modify 修改导入作业。"""
    from .api.dataset_import import start_import
    return start_import(request, *a, **kw)

@route(path="projects/<uuid:project_id>/dataset-imports/<uuid:job_id>/dismiss", methods=["POST"], required_permission="plugin.training-core.dataset.write")
def _r_ds_import_dismiss(request, *a, **kw):
    """路由转发：POST dataset-imports/<jid>/dismiss 忽略导入作业。"""
    from .api.dataset_import import dismiss_import
    return dismiss_import(request, *a, **kw)

@route(path="projects/<uuid:project_id>/dataset-imports/<uuid:job_id>/resubmit", methods=["POST"], required_permission="plugin.training-core.dataset.write")
def _r_ds_import_resubmit(request, *a, **kw):
    """原地重新提交已失败、已取消或已卡死的外部数据集导入作业。"""
    from .api.dataset_import import resubmit_import
    return resubmit_import(request, *a, **kw)

@route(path="projects/<uuid:project_id>/dataset-imports/revisions", methods=["GET"], required_permission="plugin.training-core.dataset.read")
def _r_ds_import_revisions(request, *a, **kw):
    """列出远端仓库可选的分支与标签。"""
    from .api.dataset_import import list_remote_revisions
    return list_remote_revisions(request, *a, **kw)

@route(path="projects/<uuid:project_id>/dataset-imports/commits", methods=["GET"], required_permission="plugin.training-core.dataset.read")
def _r_ds_import_commits(request, *a, **kw):
    """列出远端仓库某个分支下的提交历史。"""
    from .api.dataset_import import list_remote_commits
    return list_remote_commits(request, *a, **kw)

@route(path="datasets/<uuid:dataset_id>/versions/<uuid:version_id>/consumption-profiles", methods=["GET"], required_permission="plugin.training-core.dataset.read")
def _r_ds_consumption_profiles(request, *a, **kw):
    """路由转发：GET consumption-profiles 列出版本消费配置。"""
    from .api.datasets import list_consumption_profiles
    return list_consumption_profiles(request, *a, **kw)

@route(path="datasets/<uuid:dataset_id>/delete", methods=["POST"], required_permission="plugin.training-core.dataset.write")
def _r_ds_delete(request, *a, **kw):
    """路由转发：POST datasets/<id>/delete 删除数据集。"""
    from .api.datasets import delete_dataset
    return delete_dataset(request, *a, **kw)

@route(path="datasets/<uuid:dataset_id>/versions/<uuid:version_id>/edit-file", methods=["POST"], required_permission="plugin.training-core.dataset.write")
def _r_ds_edit_file(request, *a, **kw):
    """路由转发：POST versions/<vid>/edit-file 在线编辑版本文件。"""
    from .api.datasets import edit_dataset_file
    return edit_dataset_file(request, *a, **kw)


@route(path="datasets/<uuid:dataset_id>/versions/<uuid:version_id>/delete", methods=["POST"], required_permission="plugin.training-core.dataset.write")
def _r_ds_ver_delete(request, *a, **kw):
    """路由转发：POST datasets/<id>/versions/<vid>/delete 删除版本。"""
    from .api.datasets import delete_dataset_version
    return delete_dataset_version(request, *a, **kw)

@route(path="projects/<uuid:project_id>/datasets/<uuid:dataset_id>/versions/<uuid:version_id>/tree", methods=["GET"], required_permission="plugin.training-core.dataset.read")
def _r_ds_tree(request, *a, **kw):
    """路由转发：GET versions/<vid>/tree 返回版本文件树。"""
    from .api.datasets import version_tree
    return version_tree(request, *a, **kw)

@route(path="projects/<uuid:project_id>/datasets/<uuid:dataset_id>/versions/<uuid:version_id>/files/<path:file_path>", methods=["GET"], required_permission="plugin.training-core.dataset.read")
def _r_ds_file(request, *a, **kw):
    """路由转发：GET versions/<vid>/files/<path> 读取版本文件内容。"""
    from .api.datasets import version_file
    return version_file(request, *a, **kw)

@route(path="datasets/<uuid:dataset_id>/diff", methods=["GET"], required_permission="plugin.training-core.dataset.read")
def _r_ds_diff(request, *a, **kw):
    """路由转发：GET datasets/<id>/diff 对比两个版本差异。"""
    from .api.datasets import version_diff
    return version_diff(request, *a, **kw)

@route(path="datasets/<uuid:dataset_id>/diff/blob", methods=["GET"], required_permission="plugin.training-core.dataset.read")
def _r_ds_diff_blob(request, *a, **kw):
    """路由转发：GET diff/blob 读取差异对象内容。"""
    from .api.datasets import version_diff_blob
    return version_diff_blob(request, *a, **kw)

@route(path="datasets/<uuid:dataset_id>", methods=["GET"], required_permission="plugin.training-core.dataset.read")
def _r_ds_detail(request, *a, **kw):
    """路由转发：GET datasets/<id> 读取数据集详情。"""
    from .api.datasets import get_dataset_detail
    return get_dataset_detail(request, *a, **kw)

@route(path="datasets/<uuid:dataset_id>/branches", methods=["GET"], required_permission="plugin.training-core.dataset.read")
def _r_ds_branches_list(request, *a, **kw):
    """路由转发：GET branches 列出数据集分支。"""
    from .api.datasets import list_branches
    return list_branches(request, *a, **kw)

@route(path="datasets/<uuid:dataset_id>/branches/create", methods=["POST"], required_permission="plugin.training-core.dataset.write")
def _r_ds_branches_create(request, *a, **kw):
    """路由转发：POST branches/create 创建数据集分支。"""
    from .api.datasets import create_branch
    return create_branch(request, *a, **kw)

@route(path="datasets/<uuid:dataset_id>/branches/<uuid:branch_id>/delete", methods=["POST"], required_permission="plugin.training-core.dataset.admin")
def _r_ds_branches_delete(request, *a, **kw):
    """路由转发：POST branches/<bid>/delete 删除数据集分支。"""
    from .api.datasets import delete_branch
    return delete_branch(request, *a, **kw)

@route(path="datasets/<uuid:dataset_id>/branches/<uuid:branch_id>/lock", methods=["POST"], required_permission="plugin.training-core.dataset.admin")
def _r_ds_branches_lock(request, *a, **kw):
    """路由转发：POST branches/<bid>/lock 锁定或解锁分支。"""
    from .api.datasets import lock_branch
    return lock_branch(request, *a, **kw)

@route(path="datasets/<uuid:dataset_id>/branches/merge", methods=["POST"], required_permission="plugin.training-core.dataset.write")
def _r_ds_branches_merge(request, *a, **kw):
    """路由转发：POST branches/merge 合并数据集分支。"""
    from .api.datasets import merge_branch
    return merge_branch(request, *a, **kw)

@route(path="datasets/<uuid:dataset_id>/tags", methods=["GET"], required_permission="plugin.training-core.dataset.read")
def _r_ds_tags_list(request, *a, **kw):
    """路由转发：GET tags 列出数据集标签。"""
    from .api.datasets import list_tags
    return list_tags(request, *a, **kw)

@route(path="datasets/<uuid:dataset_id>/tags/create", methods=["POST"], required_permission="plugin.training-core.dataset.write")
def _r_ds_tags_create(request, *a, **kw):
    """路由转发：POST tags/create 创建数据集标签。"""
    from .api.datasets import create_tag
    return create_tag(request, *a, **kw)

@route(path="datasets/<uuid:dataset_id>/tags/<uuid:tag_id>/delete", methods=["POST"], required_permission="plugin.training-core.dataset.admin")
def _r_ds_tags_delete(request, *a, **kw):
    """路由转发：POST tags/<tid>/delete 删除数据集标签。"""
    from .api.datasets import delete_tag
    return delete_tag(request, *a, **kw)

# 数据治理与 Lineage

@route(path="datasets/<uuid:dataset_id>/versions/<uuid:version_id>/profile", methods=["GET"], required_permission="plugin.training-core.dataset.governance.read")
def _r_gov_profile_get(request, *a, **kw):
    """路由转发：GET profile 读取版本最新数据画像。"""
    from .api.dataset_governance import get_latest_profile
    return get_latest_profile(request, *a, **kw)

@route(path="datasets/<uuid:dataset_id>/versions/<uuid:version_id>/profiles", methods=["GET"], required_permission="plugin.training-core.dataset.governance.read")
def _r_gov_profile_list(request, *a, **kw):
    """路由转发：GET profiles 列出版本数据画像。"""
    from .api.dataset_governance import list_profiles
    return list_profiles(request, *a, **kw)

@route(path="datasets/<uuid:dataset_id>/versions/<uuid:version_id>/profile/build", methods=["POST"], required_permission="plugin.training-core.dataset.governance.write")
def _r_gov_profile_build(request, *a, **kw):
    """路由转发：POST profile/build 构建版本数据画像。"""
    from .api.dataset_governance import build_profile
    return build_profile(request, *a, **kw)

@route(path="profiles/<uuid:profile_id>", methods=["GET"], required_permission="plugin.training-core.dataset.governance.read")
def _r_gov_profile_detail(request, *a, **kw):
    """路由转发：GET profiles/<pid> 读取画像详情。"""
    from .api.dataset_governance import get_profile_by_id
    return get_profile_by_id(request, *a, **kw)

@route(path="datasets/<uuid:dataset_id>/versions/<uuid:version_id>/schema", methods=["GET"], required_permission="plugin.training-core.dataset.governance.read")
def _r_gov_schema_get(request, *a, **kw):
    """路由转发：GET schema 读取版本最新数据 Schema。"""
    from .api.dataset_governance import get_latest_schema
    return get_latest_schema(request, *a, **kw)

@route(path="datasets/<uuid:dataset_id>/versions/<uuid:version_id>/schema/infer", methods=["POST"], required_permission="plugin.training-core.dataset.governance.write")
def _r_gov_schema_infer(request, *a, **kw):
    """路由转发：POST schema/infer 推断版本数据 Schema。"""
    from .api.dataset_governance import infer_schema
    return infer_schema(request, *a, **kw)

@route(path="datasets/<uuid:dataset_id>/versions/<uuid:version_id>/schema/set", methods=["POST"], required_permission="plugin.training-core.dataset.governance.write")
def _r_gov_schema_set(request, *a, **kw):
    """路由转发：POST schema/set 手工设置版本数据 Schema。"""
    from .api.dataset_governance import set_schema
    return set_schema(request, *a, **kw)

@route(path="datasets/<uuid:dataset_id>/quality-rules", methods=["GET"], required_permission="plugin.training-core.dataset.governance.read")
def _r_gov_quality_rules_list(request, *a, **kw):
    """路由转发：GET quality-rules 列出数据质量规则。"""
    from .api.dataset_governance import list_quality_rules
    return list_quality_rules(request, *a, **kw)

@route(path="datasets/<uuid:dataset_id>/quality-rules/create", methods=["POST"], required_permission="plugin.training-core.dataset.governance.write")
def _r_gov_quality_rule_create(request, *a, **kw):
    """路由转发：POST quality-rules/create 创建质量规则。"""
    from .api.dataset_governance import create_quality_rule
    return create_quality_rule(request, *a, **kw)

@route(path="quality-rules/<uuid:rule_id>/update", methods=["POST"], required_permission="plugin.training-core.dataset.governance.write")
def _r_gov_quality_rule_update(request, *a, **kw):
    """路由转发：POST quality-rules/<rid>/update 更新质量规则。"""
    from .api.dataset_governance import update_quality_rule
    return update_quality_rule(request, *a, **kw)

@route(path="quality-rules/<uuid:rule_id>/delete", methods=["POST"], required_permission="plugin.training-core.dataset.governance.write")
def _r_gov_quality_rule_delete(request, *a, **kw):
    """路由转发：POST quality-rules/<rid>/delete 删除质量规则。"""
    from .api.dataset_governance import delete_quality_rule
    return delete_quality_rule(request, *a, **kw)

@route(path="datasets/<uuid:dataset_id>/versions/<uuid:version_id>/quality-check", methods=["POST"], required_permission="plugin.training-core.dataset.governance.write")
def _r_gov_quality_check(request, *a, **kw):
    """路由转发：POST quality-check 执行版本质量检查。"""
    from .api.dataset_governance import run_quality_check
    return run_quality_check(request, *a, **kw)

@route(path="datasets/<uuid:dataset_id>/versions/<uuid:version_id>/quality-results", methods=["GET"], required_permission="plugin.training-core.dataset.governance.read")
def _r_gov_quality_results(request, *a, **kw):
    """路由转发：GET quality-results 列出版本质量检查结果。"""
    from .api.dataset_governance import list_quality_results
    return list_quality_results(request, *a, **kw)

@route(path="datasets/<uuid:dataset_id>/versions/<uuid:version_id>/slices", methods=["GET"], required_permission="plugin.training-core.dataset.governance.read")
def _r_gov_slices_list(request, *a, **kw):
    """路由转发：GET slices 列出版本数据切片。"""
    from .api.dataset_governance import list_slices
    return list_slices(request, *a, **kw)

@route(path="datasets/<uuid:dataset_id>/versions/<uuid:version_id>/slices/create", methods=["POST"], required_permission="plugin.training-core.dataset.governance.write")
def _r_gov_slice_create(request, *a, **kw):
    """路由转发：POST slices/create 创建数据切片。"""
    from .api.dataset_governance import create_slice
    return create_slice(request, *a, **kw)

@route(path="slices/<uuid:slice_id>/delete", methods=["POST"], required_permission="plugin.training-core.dataset.governance.write")
def _r_gov_slice_delete(request, *a, **kw):
    """路由转发：POST slices/<sid>/delete 删除数据切片。"""
    from .api.dataset_governance import delete_slice
    return delete_slice(request, *a, **kw)

@route(path="projects/<uuid:project_id>/lineage/graph", methods=["GET"], required_permission="plugin.training-core.dataset.governance.read")
def _r_gov_lineage_graph(request, *a, **kw):
    """路由转发：GET lineage/graph 返回项目血缘图。"""
    from .api.dataset_governance import get_lineage_graph
    return get_lineage_graph(request, *a, **kw)

@route(path="lineage/dataset-versions/<uuid:dataset_version_id>", methods=["GET"], required_permission="plugin.training-core.dataset.governance.read")
def _r_gov_lineage_dataset(request, *a, **kw):
    """路由转发：GET lineage/dataset-versions/<vid> 返回数据集版本血缘。"""
    from .api.dataset_governance import get_dataset_lineage
    return get_dataset_lineage(request, *a, **kw)

@route(path="lineage/model-versions/<uuid:model_version_id>", methods=["GET"], required_permission="plugin.training-core.dataset.governance.read")
def _r_gov_lineage_model(request, *a, **kw):
    """路由转发：GET lineage/model-versions/<vid> 返回模型版本血缘。"""
    from .api.dataset_governance import get_model_lineage
    return get_model_lineage(request, *a, **kw)


# 代码交付（代码仓库与快照）

@route(path="code-repositories", methods=["GET"], required_permission="plugin.training-core.project.read")
def _r_code_repositories(request, *a, **kw):
    """查询项目代码仓库。"""
    from .api.code_delivery import list_repositories
    return list_repositories(request, *a, **kw)


@route(path="projects/<uuid:project_id>/code-snapshots", methods=["GET"], required_permission="plugin.training-core.project.read")
def _r_list_code_snapshots(request, *a, **kw):
    """路由转发：GET code-snapshots 列出项目代码快照。"""
    from .api.code_delivery import list_code_snapshots
    return list_code_snapshots(request, *a, **kw)


@route(path="projects/<uuid:project_id>/code-uploads/prepare", methods=["POST"], required_permission="plugin.training-core.project.write")
def _r_prepare_code_upload(request, *a, **kw):
    """签发代码包直传地址。"""
    from .api.code_delivery import prepare_code_upload
    return prepare_code_upload(request, *a, **kw)


@route(path="projects/<uuid:project_id>/code-uploads/<uuid:upload_id>/complete", methods=["POST"], required_permission="plugin.training-core.project.write")
def _r_complete_code_upload(request, *a, **kw):
    """确认代码包上传并固化为代码镜像。"""
    from .api.code_delivery import complete_code_upload
    return complete_code_upload(request, *a, **kw)


@route(path='projects/<uuid:project_id>/managed-code-repositories/capabilities', methods=['GET'], required_permission='plugin.training-core.project.read')
def _r_managed_repository_capabilities(request, *args, **kwargs):
    """路由转发：GET managed-code-repositories/capabilities 探测托管仓库能力。"""
    from .api.managed_repositories import capabilities
    return capabilities(request, *args, **kwargs)

@route(path='projects/<uuid:project_id>/code-repository-operations/<uuid:operation_id>', methods=['GET'], required_permission='plugin.training-core.project.read')
def _r_managed_repository_detail(request, *args, **kwargs):
    """路由转发：GET code-repository-operations/<oid> 读取托管仓库操作详情。"""
    from .api.managed_repositories import detail
    return detail(request, *args, **kwargs)


@route(path='projects/<uuid:project_id>/code-repository-operations', methods=['GET'], required_permission='plugin.training-core.project.read')
def _r_managed_repository_operations(request, *args, **kwargs):
    """路由转发：GET code-repository-operations 列出托管仓库操作。"""
    from .api.managed_repositories import operations
    return operations(request, *args, **kwargs)


@route(path='projects/<uuid:project_id>/code-repository-operations/<uuid:operation_id>/retry', methods=['POST'], required_permission='plugin.training-core.project.admin')
def _r_managed_repository_retry(request, *args, **kwargs):
    """路由转发：POST code-repository-operations/<oid>/retry 重试托管仓库操作。"""
    from .api.managed_repositories import retry
    return retry(request, *args, **kwargs)

@route(path="code-repositories/<uuid:repository_id>/branches", methods=["GET"], admission_class="heavy", required_permission="plugin.training-core.project.read")
def _r_code_repository_branches(request, *a, **kw):
    """列出仓库分支。"""
    from .api.code_refs import list_repository_branches
    return list_repository_branches(request, *a, **kw)

@route(path="code-repositories/<uuid:repository_id>/commits", methods=["GET"], admission_class="heavy", required_permission="plugin.training-core.project.read")
def _r_code_repository_commits(request, *a, **kw):
    """列出仓库提交历史。"""
    from .api.code_refs import list_repository_commits
    return list_repository_commits(request, *a, **kw)

@route(path="code-repositories/<uuid:repository_id>/commit-history", methods=["GET"], required_permission="plugin.training-core.project.read")
def _r_code_repository_commit_history(request, *a, **kw):
    """读取已落库的提交投影。"""
    from .api.code_commits import list_commits
    return list_commits(request, *a, **kw)

@route(path="code-repositories/<uuid:repository_id>/refs", methods=["GET"], required_permission="plugin.training-core.project.read")
def _r_code_repository_refs(request, *a, **kw):
    """把分支、标签或 SHA 前缀解析为完整提交 SHA。"""
    from .api.code_commits import resolve_ref
    return resolve_ref(request, *a, **kw)

@route(path="git-http/auth", methods=["GET"], required_permission="allowAny")
def _r_git_access_http(request, *args, **kwargs):
    """路由转发：GET git-http/auth 处理 Git HTTP 凭据认证。"""
    from .api.git_access_http import authenticate_git_http
    return authenticate_git_http(request)


@route(path="git-credentials/tokens", methods=["GET"], required_permission="plugin.training-core.git.token.read")
def _r_git_tokens(request, *a, **kw):
    """列出当前用户的 Git 访问令牌。"""
    from .api.git_credentials import list_tokens
    return list_tokens(request, *a, **kw)

@route(path="git-credentials/tokens/create", methods=["POST"], required_permission="plugin.training-core.git.token.write")
def _r_git_token_create(request, *a, **kw):
    """创建 Git 访问令牌。"""
    from .api.git_credentials import create_token
    return create_token(request, *a, **kw)

@route(path="git-credentials/tokens/<uuid:token_id>/revoke", methods=["POST"], required_permission="plugin.training-core.git.token.write")
def _r_git_token_revoke(request, *a, **kw):
    """吊销 Git 访问令牌。"""
    from .api.git_credentials import revoke_token
    return revoke_token(request, *a, **kw)

@route(path="git-credentials/ssh-keys", methods=["GET"], required_permission="plugin.training-core.git.ssh_key.read")
def _r_git_ssh_keys(request, *a, **kw):
    """列出当前用户的 SSH 公钥。"""
    from .api.git_credentials import list_ssh_keys
    return list_ssh_keys(request, *a, **kw)

@route(path="git-credentials/ssh-keys/create", methods=["POST"], required_permission="plugin.training-core.git.ssh_key.write")
def _r_git_ssh_key_create(request, *a, **kw):
    """登记 SSH 公钥。"""
    from .api.git_credentials import add_ssh_key
    return add_ssh_key(request, *a, **kw)

@route(path="git-credentials/ssh-keys/<uuid:key_id>/sync", methods=["POST"], required_permission="plugin.training-core.git.ssh_key.write")
def _r_git_ssh_key_sync(request, *a, **kw):
    """路由转发：POST ssh-keys/<kid>/sync 同步 SSH 公钥到节点。"""
    from .api.git_credentials import sync_ssh_key
    return sync_ssh_key(request, *a, **kw)

@route(path="git-credentials/ssh-keys/<uuid:key_id>/delete", methods=["POST"], required_permission="plugin.training-core.git.ssh_key.write")
def _r_git_ssh_key_delete(request, *a, **kw):
    """删除 SSH 公钥。"""
    from .api.git_credentials import delete_ssh_key
    return delete_ssh_key(request, *a, **kw)

@route(path="git-credentials/repositories/<uuid:repository_id>/probe", methods=["POST"], required_permission="plugin.training-core.git.token.read")
def _r_git_repository_probe(request, *a, **kw):
    """探测当前身份能否读取指定仓库的引用。"""
    from .api.git_credentials import probe_repository_access
    return probe_repository_access(request, *a, **kw)

@route(path="code-repositories/<uuid:repository_id>/tree", methods=["GET"], required_permission="plugin.training-core.project.read")
def _r_code_repository_tree(request, *a, **kw):
    """浏览仓库目录内容。"""
    from .api.code_refs import browse_repository_tree
    return browse_repository_tree(request, *a, **kw)

@route(path="code-repositories/<uuid:repository_id>/file", methods=["GET"], required_permission="plugin.training-core.project.read")
def _r_code_repository_file(request, *a, **kw):
    """读取仓库单个文件内容。"""
    from .api.code_refs import read_repository_file
    return read_repository_file(request, *a, **kw)

@route(path="code-repositories/<uuid:repository_id>/file/commit", methods=["POST"], required_permission="plugin.training-core.code.file.write")
def _r_code_repository_file_commit(request, *a, **kw):
    """路由转发：POST file/commit 在线提交仓库单文件变更。"""
    from .api.code_refs import commit_repository_file
    return commit_repository_file(request, *a, **kw)

@route(path="code-repositories/<uuid:repository_id>/files/commit", methods=["POST"], required_permission="plugin.training-core.code.file.write")
def _r_code_repository_files_commit(request, *a, **kw):
    """路由转发：POST files/commit 在线批量提交仓库文件变更。"""
    from .api.code_refs import commit_repository_files
    return commit_repository_files(request, *a, **kw)

@route(path="experiments/<uuid:experiment_id>/jobs/submit", methods=["POST"], required_permission="plugin.training-core.job.submit")
def _r_job_submit(request, *a, **kw):
    """路由转发：POST experiments/<id>/jobs/submit 提交训练任务。"""
    from .api.jobs import submit_job
    return submit_job(request, *a, **kw)

@route(path="jobs/<uuid:job_id>/retry", methods=["POST"], required_permission="plugin.training-core.job.submit")
def _r_job_retry(request, *a, **kw):
    """路由转发：POST jobs/<id>/retry 重试训练任务。"""
    from .api.jobs import retry_job
    return retry_job(request, *a, **kw)

@route(path="jobs/<uuid:job_id>/clone", methods=["POST"], required_permission="plugin.training-core.job.submit")
def _r_job_clone(request, *a, **kw):
    """路由转发：POST jobs/<id>/clone 克隆训练任务。"""
    from .api.jobs import clone_job
    return clone_job(request, *a, **kw)

@route(path="jobs/<uuid:job_id>/cancel", methods=["POST"], required_permission="plugin.training-core.job.cancel")
def _r_job_cancel(request, *a, **kw):
    """路由转发：POST jobs/<id>/cancel 取消训练任务。"""
    from .api.jobs import cancel_job
    return cancel_job(request, *a, **kw)

@route(path="jobs/<uuid:job_id>/delete", methods=["POST"], required_permission="plugin.training-core.job.delete")
def _r_job_delete(request, *a, **kw):
    """路由转发：POST jobs/<id>/delete 删除训练任务。"""
    from .api.jobs import delete_job
    return delete_job(request, *a, **kw)

@route(path="jobs/<uuid:job_id>/archive", methods=["POST"], required_permission="plugin.training-core.job.submit")
def _r_job_archive(request, *a, **kw):
    """路由转发：POST jobs/<id>/archive 归档训练任务。"""
    from .api.jobs import archive_job
    return archive_job(request, *a, **kw)

@route(path="jobs/<uuid:job_id>/timeline", methods=["GET"], admission_class="heavy", required_permission="plugin.training-core.job.read")
def _r_job_timeline(request, *a, **kw):
    """路由转发：GET jobs/<id>/timeline 返回任务事件时间线。"""
    from .api.jobs import get_job_timeline
    return get_job_timeline(request, *a, **kw)

@route(path="jobs/<uuid:job_id>/resource-series", methods=["GET"], required_permission="plugin.training-core.job.read")
def _r_job_resource_series(request, *a, **kw):
    """返回任务运行期 CPU / 内存 / 加速器资源曲线。"""
    from .api.jobs import get_job_resource_series
    return get_job_resource_series(request, *a, **kw)

@route(path="jobs/<uuid:job_id>/metrics", methods=["GET"], required_permission="plugin.training-core.job.read")
def _r_job_metrics(request, *a, **kw):
    """实际任务指标（同时要求 tracking.read 与任务项目归属）。"""
    from .api.jobs import get_job_metrics
    return get_job_metrics(request, *a, **kw)


@route(path="jobs/<uuid:job_id>/log-stream-ticket", methods=["POST"], required_permission="plugin.training-core.job.read")
def _r_job_log_stream_ticket(request, *a, **kw):
    """签发 training-core 自有 Job 日志流票据。"""
    from .api.jobs import get_job_log_stream_ticket
    return get_job_log_stream_ticket(request, *a, **kw)


@plugin_api(name="training.job.telemetry.authorized")
def _api_telemetry_subscription_authorized(job_id):
    """插件间 API：授权任务实时遥测流订阅。"""
    from .services.job_telemetry_stream import authorize_live_telemetry_subscription
    return authorize_live_telemetry_subscription(job_id)


@plugin_api(name="training.experiment.telemetry.authorized")
def _api_experiment_telemetry_authorized(experiment_id):
    """插件间 API：授权实验实时遥测流订阅。"""
    from .services.view_realtime_stream import authorize_experiment_telemetry_subscription
    return authorize_experiment_telemetry_subscription(experiment_id)


@plugin_api(name="training.project.telemetry.authorized")
def _api_project_telemetry_authorized(project_id):
    """插件间 API：授权项目实时遥测流订阅。"""
    from .services.view_realtime_stream import authorize_project_telemetry_subscription
    return authorize_project_telemetry_subscription(project_id)


@plugin_api(name="training.projects.telemetry.authorized")
def _api_projects_list_telemetry_authorized(user_id):
    """插件间 API：授权项目列表页用户作用域遥测流订阅。"""
    from .services.view_realtime_stream import authorize_projects_list_telemetry_subscription
    return authorize_projects_list_telemetry_subscription(user_id)


@route(path="jobs/<uuid:job_id>/telemetry-stream-ticket", methods=["POST"], required_permission="plugin.training-core.job.read")
def _r_job_telemetry_stream_ticket(request, *a, **kw):
    """签发 training-core 自有 Job 资源与指标实时 SSE 流票据。"""
    from .api.jobs import get_job_telemetry_stream_ticket
    return get_job_telemetry_stream_ticket(request, *a, **kw)


@route(path="experiments/<uuid:experiment_id>/telemetry-stream-ticket", methods=["POST"], required_permission="plugin.training-core.experiment.read")
def _r_experiment_telemetry_stream_ticket(request, *a, **kw):
    """签发实验详情页实时 SSE 流票据。"""
    from .api.experiments import get_experiment_telemetry_stream_ticket
    return get_experiment_telemetry_stream_ticket(request, *a, **kw)


@route(path="projects/<uuid:project_id>/telemetry-stream-ticket", methods=["POST"], required_permission="plugin.training-core.project.read")
def _r_project_telemetry_stream_ticket(request, *a, **kw):
    """签发项目详情页实时 SSE 流票据。"""
    from .api.projects import get_project_telemetry_stream_ticket
    return get_project_telemetry_stream_ticket(request, *a, **kw)


@route(path="projects/telemetry-stream-ticket", methods=["POST"], required_permission="plugin.training-core.project.read")
def _r_projects_list_telemetry_stream_ticket(request, *a, **kw):
    """签发项目列表页用户作用域实时 SSE 流票据。"""
    from .api.projects import get_projects_list_telemetry_stream_ticket
    return get_projects_list_telemetry_stream_ticket(request, *a, **kw)

@route(path="jobs/<uuid:job_id>/logs", methods=["GET"], required_permission="plugin.training-core.job.read")
def _r_job_log_history(request, *a, **kw):
    """读取 training-core 自有对象命名空间中的历史日志。"""
    from .api.jobs import get_job_log_history
    return get_job_log_history(request, *a, **kw)

@route(path="jobs/<uuid:job_id>/logs/context", methods=["GET"], required_permission="plugin.training-core.job.read")
def _r_job_log_context(request, *a, **kw):
    from .api.jobs import get_job_log_context
    return get_job_log_context(request, *a, **kw)


@route(path="jobs/<uuid:job_id>/logs/searches", methods=["POST"], required_permission="plugin.training-core.job.read")
def _r_job_log_search_create(request, *a, **kw):
    from .api.log_searches import create
    return create(request, *a, **kw)


@route(path="jobs/<uuid:job_id>/logs/searches/<str:search_id>/events", methods=["GET"], required_permission="plugin.training-core.job.read")
def _r_job_log_search_events(request, *a, **kw):
    from .api.log_searches import events
    return events(request, *a, **kw)


@route(path="jobs/<uuid:job_id>/logs/searches/<str:search_id>", methods=["DELETE"], required_permission="plugin.training-core.job.read")
def _r_job_log_search_cancel(request, *a, **kw):
    from .api.log_searches import cancel
    return cancel(request, *a, **kw)


@route(path="jobs/<uuid:job_id>/logs/export", methods=["GET"], required_permission="plugin.training-core.job.read")
def _r_job_log_export(request, *a, **kw):
    """按顺序流式导出任务全量日志（有界字节上限与单块容错）。"""
    from .api.jobs import export_job_logs
    return export_job_logs(request, *a, **kw)

@route(path="jobs/<uuid:job_id>/diagnostics/<slug:diagnosis_code>/resolve", methods=["POST"], required_permission="plugin.training-core.project.admin")
def _r_job_diagnosis_resolve(request, *a, **kw):
    """路由转发：POST diagnostics/<code>/resolve 解决任务诊断项。"""
    from .api.jobs import resolve_job_diagnosis
    return resolve_job_diagnosis(request, *a, **kw)


@route(path="jobs/<uuid:job_id>/diagnostics/<slug:diagnosis_code>/cleanup-replay", methods=["POST"], required_permission="plugin.training-core.project.admin")
def _r_job_diagnosis_cleanup_replay(request, *a, **kw):
    """受审批保护的 Runner cleanup 重放入口。"""
    from .api.jobs import replay_runner_cleanup_diagnosis
    return replay_runner_cleanup_diagnosis(request, *a, **kw)

@route(path="jobs/<uuid:job_id>", methods=["GET"], required_permission="plugin.training-core.job.read")
def _r_job_get(request, *a, **kw):
    """路由转发：GET jobs/<id> 读取任务详情。"""
    from .api.jobs import get_job
    return get_job(request, *a, **kw)

@route(path="jobs", methods=["GET"], required_permission="plugin.training-core.job.read")
def _r_job_list(request, *a, **kw):
    """路由转发：GET jobs 列出任务。"""
    from .api.jobs import list_jobs
    return list_jobs(request, *a, **kw)


@route(path="experiments/<uuid:experiment_id>/jobs/submitter-email-search", methods=["POST"], required_permission="plugin.training-core.job.read")
def _r_job_submitter_email_search(request, *a, **kw):
    from .api.job_submitter_search import match_submitter_email
    return match_submitter_email(request, *a, **kw)


@route(path="projects/<uuid:project_id>/tracking/runs", methods=["GET"], required_permission="plugin.training-core.tracking.read")
def _r_tracking_runs_list(request, *a, **kw):
    """路由转发：GET tracking/runs 列出项目追踪 Run。"""
    from .api.tracking import list_project_runs
    return list_project_runs(request, *a, **kw)

@route(path="experiments/<uuid:experiment_id>/tracking-context", methods=["GET"], required_permission="plugin.training-core.tracking.read")
def _r_tracking_experiment_context(request, *a, **kw):
    """路由转发：GET tracking-context 返回实验追踪上下文。"""
    from .api.tracking import get_experiment_context
    return get_experiment_context(request, *a, **kw)

@route(path="projects/<uuid:project_id>/tracking/runs/start", methods=["POST"], required_permission="plugin.training-core.tracking.write")
def _r_tracking_run_start(request, *a, **kw):
    """路由转发：POST tracking/runs/start 启动追踪 Run。"""
    from .api.tracking import start_run
    return start_run(request, *a, **kw)

@route(path="tracking/runs/<uuid:run_id>", methods=["GET"], required_permission="plugin.training-core.tracking.read")
def _r_tracking_run_get(request, *a, **kw):
    """路由转发：GET tracking/runs/<rid> 读取 Run 详情。"""
    from .api.tracking import get_run
    return get_run(request, *a, **kw)

@route(path="tracking/runs/<uuid:run_id>/flush", methods=["POST"], required_permission="plugin.training-core.tracking.write")
def _r_tracking_run_flush(request, *a, **kw):
    """路由转发：POST tracking/runs/<rid>/flush 落盘 Run 缓冲指标。"""
    from .api.tracking import flush_run
    return flush_run(request, *a, **kw)

@route(path="tracking/runs/<uuid:run_id>/end", methods=["POST"], required_permission="plugin.training-core.tracking.write")
def _r_tracking_run_end(request, *a, **kw):
    """路由转发：POST tracking/runs/<rid>/end 结束追踪 Run。"""
    from .api.tracking import end_run
    return end_run(request, *a, **kw)

@route(path="tracking/runs/<uuid:run_id>/tokens/issue", methods=["POST"], required_permission="plugin.training-core.tracking.write")
def _r_tracking_token_issue(request, *a, **kw):
    """路由转发：POST tracking/runs/<rid>/tokens/issue 签发 Run 接入令牌。"""
    from .api.tracking import issue_token
    return issue_token(request, *a, **kw)

@route(path="tracking/ingest", methods=["POST"], required_permission="allowAny")
def _r_tracking_ingest(request, *a, **kw):
    """路由转发：POST tracking/ingest 经令牌摄取追踪数据。"""
    from .api.tracking import ingest_with_token
    return ingest_with_token(request, *a, **kw)

@route(path="tracking/artifacts/prepare-upload", methods=["POST"], required_permission="allowAny")
def _r_tracking_artifact_prepare_upload(request, *a, **kw):
    """路由转发：POST artifacts/prepare-upload 准备追踪产物上传。"""
    from .api.tracking import prepare_artifact_upload
    return prepare_artifact_upload(request, *a, **kw)

@route(path="tracking/artifacts/complete-upload", methods=["POST"], required_permission="allowAny")
def _r_tracking_artifact_complete_upload(request, *a, **kw):
    """路由转发：POST artifacts/complete-upload 完成追踪产物上传。"""
    from .api.tracking import complete_artifact_upload
    return complete_artifact_upload(request, *a, **kw)

# 追踪读取：Run 详情、指标序列与 SDK 接入指南

@route(path="tracking/runs/<uuid:run_id>/detail", methods=["GET"], required_permission="plugin.training-core.tracking.read")
def _r_tracking_run_detail(request, *a, **kw):
    """路由转发：GET tracking/runs/<rid>/detail 返回 Run 完整详情。"""
    from .api.tracking import get_run_detail
    return get_run_detail(request, *a, **kw)

@route(path="tracking/runs/<uuid:run_id>/metrics", methods=["GET"], required_permission="plugin.training-core.tracking.read")
def _r_tracking_run_metrics(request, *a, **kw):
    """路由转发：GET tracking/runs/<rid>/metrics 返回 Run 指标序列。"""
    from .api.tracking import get_run_metrics
    return get_run_metrics(request, *a, **kw)

@route(path="tracking/runs/<uuid:run_id>/metric-names", methods=["GET"], required_permission="plugin.training-core.tracking.read")
def _r_tracking_run_metric_names(request, *a, **kw):
    """路由转发：GET tracking/runs/<rid>/metric-names 列出 Run 指标名。"""
    from .api.tracking import list_run_metric_names
    return list_run_metric_names(request, *a, **kw)

@route(path="projects/<uuid:project_id>/tracking/sdk-guide", methods=["GET"], required_permission="plugin.training-core.tracking.read")
def _r_tracking_sdk_guide(request, *a, **kw):
    """路由转发：GET tracking/sdk-guide 返回 SDK 接入指南。"""
    from .api.tracking import get_sdk_guide
    return get_sdk_guide(request, *a, **kw)

# TensorBoard 会话

@route(path="projects/<uuid:project_id>/tensorboard-sessions", methods=["GET"], required_permission="plugin.training-core.tensorboard.read")
def _r_tb_sessions_list(request, *a, **kw):
    """路由转发：GET tensorboard-sessions 列出 TensorBoard 会话。"""
    from .api.tensorboard_session import list_tensorboard_sessions
    return list_tensorboard_sessions(request, *a, **kw)

@route(path="projects/<uuid:project_id>/tensorboard-sessions/create", methods=["POST"], required_permission="plugin.training-core.tensorboard.admin")
def _r_tb_session_create(request, *a, **kw):
    """路由转发：POST tensorboard-sessions/create 创建 TensorBoard 会话。"""
    from .api.tensorboard_session import create_tensorboard_session
    return create_tensorboard_session(request, *a, **kw)

@route(path="tensorboard-sessions/<uuid:session_id>", methods=["GET"], required_permission="plugin.training-core.tensorboard.read")
def _r_tb_session_get(request, *a, **kw):
    """路由转发：GET tensorboard-sessions/<sid> 读取会话详情。"""
    from .api.tensorboard_session import get_tensorboard_session
    return get_tensorboard_session(request, *a, **kw)

@route(path="tensorboard-sessions/<uuid:session_id>/proxy-info", methods=["GET"], required_permission="plugin.training-core.tensorboard.read")
def _r_tb_session_proxy(request, *a, **kw):
    """路由转发：GET proxy-info 返回会话代理信息。"""
    from .api.tensorboard_session import get_tensorboard_session_proxy_info
    return get_tensorboard_session_proxy_info(request, *a, **kw)

@route(path="tensorboard-sessions/<uuid:session_id>/proxy-ticket", methods=["POST"], required_permission="plugin.training-core.tensorboard.read")
def _r_tb_session_proxy_ticket(request, *a, **kw):
    """路由转发：POST proxy-ticket 签发会话代理访问票据。"""
    from .api.tensorboard_session import create_tensorboard_proxy_ticket
    return create_tensorboard_proxy_ticket(request, *a, **kw)

@route(path="tensorboard-sessions/<uuid:session_id>/proxy", methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"], required_permission="allowAny")
def _r_tb_session_proxy_root(request, *a, **kw):
    """路由转发：代理 TensorBoard 会话根路径请求。"""
    from .api.tensorboard_session import proxy_tensorboard_session
    return proxy_tensorboard_session(request, *a, **kw)

@route(path="tensorboard-sessions/<uuid:session_id>/proxy/<path:proxy_path>", methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"], required_permission="allowAny")
def _r_tb_session_proxy_path(request, *a, **kw):
    """路由转发：代理 TensorBoard 会话子路径请求。"""
    from .api.tensorboard_session import proxy_tensorboard_session
    return proxy_tensorboard_session(request, *a, **kw)

@route(path="tensorboard-sessions/<uuid:session_id>/touch", methods=["POST"], required_permission="plugin.training-core.tensorboard.read")
def _r_tb_session_touch(request, *a, **kw):
    """路由转发：POST touch 续活 TensorBoard 会话。"""
    from .api.tensorboard_session import touch_tensorboard_session
    return touch_tensorboard_session(request, *a, **kw)

@route(path="tensorboard-sessions/<uuid:session_id>/stop", methods=["POST"], required_permission="plugin.training-core.tensorboard.admin")
def _r_tb_session_stop(request, *a, **kw):
    """路由转发：POST stop 停止 TensorBoard 会话。"""
    from .api.tensorboard_session import stop_tensorboard_session
    return stop_tensorboard_session(request, *a, **kw)

@route(path="tensorboard-sessions/<uuid:session_id>/extend", methods=["POST"], required_permission="plugin.training-core.tensorboard.admin")
def _r_tb_session_extend(request, *a, **kw):
    """路由转发：POST extend 延长 TensorBoard 会话有效期。"""
    from .api.tensorboard_session import extend_tensorboard_session
    return extend_tensorboard_session(request, *a, **kw)

# 统一时间线

@route(path="projects/<uuid:project_id>/unified-timeline", methods=["GET"], required_permission="plugin.training-core.tracking.read")
def _r_unified_timeline_list(request, *a, **kw):
    """路由转发：GET unified-timeline 列出统一时间线事件。"""
    from .api.unified_timeline import list_unified_timeline
    return list_unified_timeline(request, *a, **kw)

@route(path="projects/<uuid:project_id>/unified-timeline/summary", methods=["GET"], required_permission="plugin.training-core.tracking.read")
def _r_unified_timeline_summary(request, *a, **kw):
    """路由转发：GET unified-timeline/summary 返回时间线聚合摘要。"""
    from .api.unified_timeline import get_unified_timeline_summary
    return get_unified_timeline_summary(request, *a, **kw)

# Run 检索、对比与保存的视图

@route(path="projects/<uuid:project_id>/runs/search", methods=["GET", "POST"], required_permission="plugin.training-core.tracking.read")
def _r_run_search(request, *a, **kw):
    """路由转发：GET/POST runs/search 检索追踪 Run。"""
    from .api.run_search import search_runs
    return search_runs(request, *a, **kw)

@route(path="projects/<uuid:project_id>/runs/count", methods=["GET"], required_permission="plugin.training-core.tracking.read")
def _r_run_count(request, *a, **kw):
    """路由转发：GET runs/count 统计 Run 数量。"""
    from .api.run_search import count_runs
    return count_runs(request, *a, **kw)

@route(path="projects/<uuid:project_id>/runs/compare", methods=["POST"], required_permission="plugin.training-core.tracking.read")
def _r_run_compare(request, *a, **kw):
    """路由转发：POST runs/compare 对比多个 Run。"""
    from .api.run_search import compare_runs
    return compare_runs(request, *a, **kw)

@route(path="projects/<uuid:project_id>/runs/visualize/parallel-coordinates", methods=["POST"], required_permission="plugin.training-core.tracking.read")
def _r_run_parallel_coords(request, *a, **kw):
    """路由转发：POST runs/visualize/parallel-coordinates 生成平行坐标图数据。"""
    from .api.run_search import parallel_coordinates
    return parallel_coordinates(request, *a, **kw)

@route(path="projects/<uuid:project_id>/runs/visualize/scatter", methods=["POST"], required_permission="plugin.training-core.tracking.read")
def _r_run_scatter(request, *a, **kw):
    """路由转发：POST runs/visualize/scatter 生成散点图数据。"""
    from .api.run_search import scatter_plot
    return scatter_plot(request, *a, **kw)

@route(path="projects/<uuid:project_id>/saved-views", methods=["GET"], required_permission="plugin.training-core.tracking.read")
def _r_saved_views_list(request, *a, **kw):
    """路由转发：GET saved-views 列出保存的视图。"""
    from .api.run_search import list_saved_views
    return list_saved_views(request, *a, **kw)

@route(path="projects/<uuid:project_id>/saved-views/create", methods=["POST"], required_permission="plugin.training-core.tracking.read")
def _r_saved_views_create(request, *a, **kw):
    """路由转发：POST saved-views/create 创建保存视图。"""
    from .api.run_search import create_saved_view
    return create_saved_view(request, *a, **kw)

@route(path="saved-views/<uuid:view_id>", methods=["GET"], required_permission="plugin.training-core.tracking.read")
def _r_saved_views_get(request, *a, **kw):
    """路由转发：GET saved-views/<vid> 读取保存视图。"""
    from .api.run_search import get_saved_view
    return get_saved_view(request, *a, **kw)

@route(path="saved-views/<uuid:view_id>/update", methods=["POST"], required_permission="plugin.training-core.tracking.read")
def _r_saved_views_update(request, *a, **kw):
    """路由转发：POST saved-views/<vid>/update 更新保存视图。"""
    from .api.run_search import update_saved_view
    return update_saved_view(request, *a, **kw)

@route(path="saved-views/<uuid:view_id>/delete", methods=["POST"], required_permission="plugin.training-core.tracking.read")
def _r_saved_views_delete(request, *a, **kw):
    """路由转发：POST saved-views/<vid>/delete 删除保存视图。"""
    from .api.run_search import delete_saved_view
    return delete_saved_view(request, *a, **kw)

@route(path="projects/<uuid:project_id>/comparison-sets", methods=["GET"], required_permission="plugin.training-core.tracking.read")
def _r_comparison_sets_list(request, *a, **kw):
    """路由转发：GET comparison-sets 列出对比集。"""
    from .api.run_search import list_comparison_sets
    return list_comparison_sets(request, *a, **kw)

@route(path="projects/<uuid:project_id>/comparison-sets/create", methods=["POST"], required_permission="plugin.training-core.tracking.read")
def _r_comparison_sets_create(request, *a, **kw):
    """路由转发：POST comparison-sets/create 创建对比集。"""
    from .api.run_search import create_comparison_set
    return create_comparison_set(request, *a, **kw)

@route(path="comparison-sets/<uuid:set_id>", methods=["GET"], required_permission="plugin.training-core.tracking.read")
def _r_comparison_sets_get(request, *a, **kw):
    """路由转发：GET comparison-sets/<sid> 读取对比集。"""
    from .api.run_search import get_comparison_set
    return get_comparison_set(request, *a, **kw)

@route(path="comparison-sets/<uuid:set_id>/update", methods=["POST"], required_permission="plugin.training-core.tracking.read")
def _r_comparison_sets_update(request, *a, **kw):
    """路由转发：POST comparison-sets/<sid>/update 更新对比集。"""
    from .api.run_search import update_comparison_set
    return update_comparison_set(request, *a, **kw)

@route(path="comparison-sets/<uuid:set_id>/delete", methods=["POST"], required_permission="plugin.training-core.tracking.read")
def _r_comparison_sets_delete(request, *a, **kw):
    """路由转发：POST comparison-sets/<sid>/delete 删除对比集。"""
    from .api.run_search import delete_comparison_set
    return delete_comparison_set(request, *a, **kw)

# 实验报告

@route(path="projects/<uuid:project_id>/reports/generate", methods=["POST"], required_permission="plugin.training-core.report.write")
def _r_report_generate(request, *a, **kw):
    """路由转发：POST reports/generate 生成实验报告。"""
    from .api.experiment_reports import generate_report
    return generate_report(request, *a, **kw)

@route(path="projects/<uuid:project_id>/reports", methods=["GET"], required_permission="plugin.training-core.report.read")
def _r_reports_list(request, *a, **kw):
    """路由转发：GET reports 列出实验报告。"""
    from .api.experiment_reports import list_reports
    return list_reports(request, *a, **kw)

@route(path="projects/<uuid:project_id>/reports/<uuid:report_id>", methods=["GET"], required_permission="plugin.training-core.report.read")
def _r_report_get(request, *a, **kw):
    """路由转发：GET reports/<rid> 读取实验报告。"""
    from .api.experiment_reports import get_report
    return get_report(request, *a, **kw)

@route(path="projects/<uuid:project_id>/reports/<uuid:report_id>/delete", methods=["POST"], required_permission="plugin.training-core.report.write")
def _r_report_delete(request, *a, **kw):
    """路由转发：POST reports/<rid>/delete 删除实验报告。"""
    from .api.experiment_reports import delete_report
    return delete_report(request, *a, **kw)

# 模型登记

@route(path="projects/<uuid:project_id>/models", methods=["GET"], required_permission="plugin.training-core.model.read")
def _r_models_list(request, *a, **kw):
    """路由转发：GET models 列出注册模型。"""
    from .api.model_registry import list_models
    return list_models(request, *a, **kw)

@route(path="projects/<uuid:project_id>/models/create", methods=["POST"], required_permission="plugin.training-core.model.write")
def _r_models_create(request, *a, **kw):
    """路由转发：POST models/create 创建注册模型。"""
    from .api.model_registry import create_model
    return create_model(request, *a, **kw)

@route(path="models/<uuid:model_id>", methods=["GET"], required_permission="plugin.training-core.model.read")
def _r_models_get(request, *a, **kw):
    """路由转发：GET models/<mid> 读取注册模型详情。"""
    from .api.model_registry import get_model
    return get_model(request, *a, **kw)

@route(path="models/<uuid:model_id>/update", methods=["POST"], required_permission="plugin.training-core.model.write")
def _r_models_update(request, *a, **kw):
    """路由转发：POST models/<mid>/update 更新注册模型。"""
    from .api.model_registry import update_model
    return update_model(request, *a, **kw)

@route(path="models/<uuid:model_id>/delete", methods=["POST"], required_permission="plugin.training-core.model.admin")
def _r_models_delete(request, *a, **kw):
    """路由转发：POST models/<mid>/delete 删除注册模型。"""
    from .api.model_registry import delete_model
    return delete_model(request, *a, **kw)

@route(path="models/<uuid:model_id>/versions", methods=["GET"], required_permission="plugin.training-core.model.read")
def _r_versions_list(request, *a, **kw):
    """路由转发：GET models/<mid>/versions 列出模型版本。"""
    from .api.model_registry import list_versions
    return list_versions(request, *a, **kw)

@route(path="models/<uuid:model_id>/versions/create", methods=["POST"], required_permission="plugin.training-core.model.write")
def _r_versions_create(request, *a, **kw):
    """路由转发：POST models/<mid>/versions/create 创建模型版本。"""
    from .api.model_registry import create_version
    return create_version(request, *a, **kw)

@route(path="model-versions/<uuid:version_id>", methods=["GET"], required_permission="plugin.training-core.model.read")
def _r_versions_get(request, *a, **kw):
    """路由转发：GET model-versions/<vid> 读取模型版本详情。"""
    from .api.model_registry import get_version
    return get_version(request, *a, **kw)

@route(path="model-versions/<uuid:version_id>/transition-stage", methods=["POST"], required_permission="plugin.training-core.model.write")
def _r_versions_transition(request, *a, **kw):
    """路由转发：POST transition-stage 流转模型版本阶段。"""
    from .api.model_registry import transition_version_stage
    return transition_version_stage(request, *a, **kw)

@route(path="model-versions/<uuid:version_id>/download", methods=["GET"], required_permission="plugin.training-core.model.read", download_stream=True)
def _r_versions_guarded_download(request,*a,**kw):
    """路由转发：GET download 受控流式下载模型版本对象。"""
    from .api.model_registry import download_guarded_version
    return download_guarded_version(request,*a,**kw)

@route(path="model-versions/<uuid:version_id>/download-url", methods=["POST"], required_permission="plugin.training-core.model.read")
def _r_versions_download_url(request, *a, **kw):
    """获取注册模型版本对象的预签名下载 URL。"""
    from .api.model_registry import get_version_download_url
    return get_version_download_url(request, *a, **kw)

@route(path="models/<uuid:model_id>/aliases", methods=["GET"], required_permission="plugin.training-core.model.read")
def _r_aliases_list(request, *a, **kw):
    """路由转发：GET aliases 列出模型别名。"""
    from .api.model_registry import list_aliases
    return list_aliases(request, *a, **kw)

@route(path="models/<uuid:model_id>/aliases/set", methods=["POST"], required_permission="plugin.training-core.model.write")
def _r_aliases_set(request, *a, **kw):
    """路由转发：POST aliases/set 设置模型别名指向。"""
    from .api.model_registry import set_alias
    return set_alias(request, *a, **kw)

@route(path="models/<uuid:model_id>/aliases/<slug:alias>/delete", methods=["POST"], required_permission="plugin.training-core.model.admin")
def _r_aliases_delete(request, *a, **kw):
    """路由转发：POST aliases/<alias>/delete 删除模型别名。"""
    from .api.model_registry import delete_alias
    return delete_alias(request, *a, **kw)

@route(path="model-versions/<uuid:version_id>/signature", methods=["GET"], required_permission="plugin.training-core.model.read")
def _r_signature_get(request, *a, **kw):
    """路由转发：GET signature 读取模型版本签名。"""
    from .api.model_registry import get_signature
    return get_signature(request, *a, **kw)

@route(path="model-versions/<uuid:version_id>/signature", methods=["POST"], required_permission="plugin.training-core.model.write")
def _r_signature_set(request, *a, **kw):
    """路由转发：POST signature 写入模型版本签名。"""
    from .api.model_registry import set_signature
    return set_signature(request, *a, **kw)

@route(path="model-versions/<uuid:version_id>/card", methods=["GET"], required_permission="plugin.training-core.model.read")
def _r_card_get(request, *a, **kw):
    """路由转发：GET card 读取模型版本数据卡。"""
    from .api.model_registry import get_card
    return get_card(request, *a, **kw)

@route(path="model-versions/<uuid:version_id>/card", methods=["POST"], required_permission="plugin.training-core.model.write")
def _r_card_set(request, *a, **kw):
    """路由转发：POST card 写入模型版本数据卡。"""
    from .api.model_registry import set_card
    return set_card(request, *a, **kw)

@route(path="projects/<uuid:project_id>/promotion-requests", methods=["GET"], required_permission="plugin.training-core.model.read")
def _r_promotions_list(request, *a, **kw):
    """路由转发：GET promotion-requests 列出模型晋升申请。"""
    from .api.model_registry import list_promotion_requests
    return list_promotion_requests(request, *a, **kw)

@route(path="promotion-requests/<uuid:request_id>", methods=["GET"], required_permission="plugin.training-core.model.read")
def _r_promotions_get(request, *a, **kw):
    """路由转发：GET promotion-requests/<rid> 读取晋升申请详情。"""
    from .api.model_registry import get_promotion_request
    return get_promotion_request(request, *a, **kw)

@route(path="promotion-requests/<uuid:request_id>/approve", methods=["POST"], required_permission="plugin.training-core.model.admin")
def _r_promotions_approve(request, *a, **kw):
    """路由转发：POST promotion-requests/<rid>/approve 批准晋升申请。"""
    from .api.model_registry import approve_promotion
    return approve_promotion(request, *a, **kw)

@route(path="promotion-requests/<uuid:request_id>/reject", methods=["POST"], required_permission="plugin.training-core.model.admin")
def _r_promotions_reject(request, *a, **kw):
    """路由转发：POST promotion-requests/<rid>/reject 驳回晋升申请。"""
    from .api.model_registry import reject_promotion
    return reject_promotion(request, *a, **kw)

# 超参搜索

@route(path="projects/<uuid:project_id>/hpo-studies", methods=["GET"], required_permission="plugin.training-core.hpo.read")
def _r_hpo_studies_list(request, *a, **kw):
    """路由转发：GET hpo-studies 列出超参搜索 Study。"""
    from .api.hpo import list_studies
    return list_studies(request, *a, **kw)

@route(path="projects/<uuid:project_id>/hpo-studies/create", methods=["POST"], required_permission="plugin.training-core.hpo.write")
def _r_hpo_studies_create(request, *a, **kw):
    """路由转发：POST hpo-studies/create 创建超参搜索 Study。"""
    from .api.hpo import create_study
    return create_study(request, *a, **kw)

@route(path="projects/<uuid:project_id>/hpo-studies/<uuid:study_id>", methods=["GET"], required_permission="plugin.training-core.hpo.read")
def _r_hpo_studies_get(request, *a, **kw):
    """路由转发：GET hpo-studies/<sid> 读取 Study 详情。"""
    from .api.hpo import get_study
    return get_study(request, *a, **kw)

@route(path="projects/<uuid:project_id>/hpo-studies/<uuid:study_id>/start", methods=["POST"], required_permission="plugin.training-core.hpo.write")
def _r_hpo_studies_start(request, *a, **kw):
    """路由转发：POST hpo-studies/<sid>/start 启动超参搜索。"""
    from .api.hpo import start_study
    return start_study(request, *a, **kw)

@route(path="projects/<uuid:project_id>/hpo-studies/<uuid:study_id>/pause", methods=["POST"], required_permission="plugin.training-core.hpo.write")
def _r_hpo_studies_pause(request, *a, **kw):
    """路由转发：POST hpo-studies/<sid>/pause 暂停超参搜索。"""
    from .api.hpo import pause_study
    return pause_study(request, *a, **kw)

@route(path="projects/<uuid:project_id>/hpo-studies/<uuid:study_id>/cancel", methods=["POST"], required_permission="plugin.training-core.hpo.write")
def _r_hpo_studies_cancel(request, *a, **kw):
    """路由转发：POST hpo-studies/<sid>/cancel 取消超参搜索。"""
    from .api.hpo import cancel_study
    return cancel_study(request, *a, **kw)

@route(path="projects/<uuid:project_id>/hpo-studies/<uuid:study_id>/trials", methods=["GET"], required_permission="plugin.training-core.hpo.read")
def _r_hpo_trials_list(request, *a, **kw):
    """路由转发：GET hpo-studies/<sid>/trials 列出 Study 试验。"""
    from .api.hpo import list_trials
    return list_trials(request, *a, **kw)


@route(path="jobs/<uuid:job_id>/artifacts", methods=["GET"], admission_class="heavy", required_permission="plugin.training-core.artifact.read")
def _r_art_list(request, *a, **kw):
    """路由转发：GET jobs/<jid>/artifacts 列出任务产物。"""
    from .api.artifacts import list_job_artifacts
    return list_job_artifacts(request, *a, **kw)

@route(path="jobs/<uuid:job_id>/artifacts/register", methods=["POST"], required_permission="plugin.training-core.artifact.write")
def _r_art_register(request, *a, **kw):
    """路由转发：POST artifacts/register 登记任务产物。"""
    from .api.artifacts import register_artifact
    return register_artifact(request, *a, **kw)

@route(path="jobs/<uuid:job_id>/artifacts/retry", methods=["POST"], required_permission="plugin.training-core.artifact.write")
def _r_art_retry(request, *a, **kw):
    """路由转发：POST artifacts/retry 重试任务产物收集。"""
    from .api.artifacts import retry_job_artifact_collection
    return retry_job_artifact_collection(request, *a, **kw)

@route(path="jobs/<uuid:job_id>/artifacts/discard", methods=["POST"], required_permission="plugin.training-core.job.delete")
def _r_art_discard(request, *a, **kw):
    """路由转发：POST artifacts/discard 丢弃任务产物收集。"""
    from .api.artifacts import discard_job_artifact_collection
    return discard_job_artifact_collection(request, *a, **kw)


@route(path="artifacts/<uuid:artifact_id>/delete", methods=["POST"], required_permission="plugin.training-core.artifact.delete")
def _r_art_delete(request, *a, **kw):
    """路由转发：POST artifacts/<aid>/delete 删除任务产物。"""
    from .api.artifacts import delete_artifact
    return delete_artifact(request, *a, **kw)

@route(path="artifacts/<uuid:artifact_id>/download", methods=["GET"], required_permission="plugin.training-core.artifact.read", download_stream=True)
def _r_artifacts_guarded_download(request,*a,**kw):
    """路由转发：GET download 受控流式下载任务产物。"""
    from .api.artifacts import download_guarded_artifact
    return download_guarded_artifact(request,*a,**kw)

@route(path="artifacts/<uuid:artifact_id>/download-url", methods=["POST"], required_permission="plugin.training-core.artifact.read")
def _r_art_download(request, *a, **kw):
    """路由转发：POST download-url 获取产物预签名下载 URL。"""
    from .api.artifacts import get_artifact_download_url
    return get_artifact_download_url(request, *a, **kw)

@route(path="jobs/<uuid:job_id>/checkpoints", methods=["GET"], required_permission="plugin.training-core.artifact.read")
def _r_ckpt_list(request, *a, **kw):
    """路由转发：GET jobs/<jid>/checkpoints 列出任务检查点。"""
    from .api.artifacts import list_job_checkpoints
    return list_job_checkpoints(request, *a, **kw)

@route(path="checkpoints/<uuid:checkpoint_id>/mark-latest", methods=["POST"], required_permission="plugin.training-core.artifact.write")
def _r_ckpt_latest(request, *a, **kw):
    """路由转发：POST mark-latest 标记最新检查点。"""
    from .api.artifacts import mark_checkpoint_latest
    return mark_checkpoint_latest(request, *a, **kw)

@route(path="checkpoints/<uuid:checkpoint_id>/mark-best", methods=["POST"], required_permission="plugin.training-core.artifact.write")
def _r_ckpt_best(request, *a, **kw):
    """路由转发：POST mark-best 标记最优检查点。"""
    from .api.artifacts import mark_checkpoint_best
    return mark_checkpoint_best(request, *a, **kw)

@route(path="jobs/<uuid:job_id>/model-versions", methods=["GET"], required_permission="plugin.training-core.model.read")
def _r_mv_list(request, *a, **kw):
    """路由转发：GET jobs/<jid>/model-versions 列出任务产出的模型版本。"""
    from .api.artifacts import list_job_model_versions
    return list_job_model_versions(request, *a, **kw)

@route(path="jobs/<uuid:job_id>/model-versions/register", methods=["POST"], required_permission="plugin.training-core.model.write")
def _r_mv_register(request, *a, **kw):
    """路由转发：POST model-versions/register 从任务产物登记模型版本。"""
    from .api.artifacts import register_model_version
    return register_model_version(request, *a, **kw)

@route(path="model-versions/<uuid:model_version_id>/evaluations", methods=["GET"], required_permission="plugin.training-core.model.read")
def _r_eval_list(request, *a, **kw):
    """路由转发：GET evaluations 列出模型版本评估记录。"""
    from .api.artifacts import list_model_evaluations
    return list_model_evaluations(request, *a, **kw)

@route(path="model-versions/<uuid:model_version_id>/evaluations/register", methods=["POST"], required_permission="plugin.training-core.model.write")
def _r_eval_register(request, *a, **kw):
    """路由转发：POST evaluations/register 登记模型评估记录。"""
    from .api.artifacts import register_evaluation
    return register_evaluation(request, *a, **kw)


@route(path="outbox/<uuid:event_id>/replay", methods=["POST"], required_permission="plugin.training-core.outbox.admin")
def _r_outbox_replay(request, *a, **kw):
    """路由转发：POST outbox/<eid>/replay 重放 Outbox 事件。"""
    from .api.outbox import replay_outbox_event
    return replay_outbox_event(request, *a, **kw)


@route(path="pools/me", methods=["GET"], required_permission="plugin.training-core.project.read")
def _r_pool_me(request, *a, **kw):
    """路由转发：GET pools/me 返回当前用户资源池状态。"""
    from .api.pools import get_user_pool
    return get_user_pool(request, *a, **kw)

@route(path="projects/<uuid:project_id>/pool", methods=["GET"], required_permission="plugin.training-core.project.read")
def _r_pool_proj(request, *a, **kw):
    """路由转发：GET projects/<id>/pool 返回项目资源池快照。"""
    from .api.pools import get_project_pool
    return get_project_pool(request, *a, **kw)

@route(path="projects/<uuid:project_id>/pools/budget-precheck", methods=["POST"], required_permission="plugin.training-core.job.submit")
def _r_pool_precheck(request, *a, **kw):
    """路由转发：POST pools/budget-precheck 任务提交前预算预检。"""
    from .api.pools import budget_precheck
    return budget_precheck(request, *a, **kw)

@route(path="pools/users/<int:user_id>/update", methods=["POST"], required_permission="plugin.manage")
def _r_pool_upd_user(request, *a, **kw):
    """路由转发：POST pools/users/<uid>/update 更新用户资源池。"""
    from .api.pools import update_user_pool
    return update_user_pool(request, *a, **kw)

@route(path="pools/users", methods=["GET"], required_permission="plugin.manage")
def _r_pool_list_users(request, *a, **kw):
    """路由转发：GET pools/users 列出全部用户资源池。"""
    from .api.pools import list_user_pools
    return list_user_pools(request, *a, **kw)

@route(path="pools/quota-catalog", methods=["GET"], required_permission="plugin.manage")
def _r_pool_quota_catalog(request, *a, **kw):
    """路由转发：GET pools/quota-catalog 返回配额目录。"""
    from .api.pools import get_quota_catalog
    return get_quota_catalog(request, *a, **kw)

@route(path="pools/quota-overview", methods=["GET"], required_permission="plugin.manage")
def _r_pool_quota_overview(request, *a, **kw):
    """路由转发：GET pools/quota-overview 返回配额总览。"""
    from .api.pools import get_quota_overview
    return get_quota_overview(request, *a, **kw)

@route(path="pools/users/<int:user_id>", methods=["GET"], required_permission="plugin.training-core.project.read")
def _r_pool_user_status(request, *a, **kw):
    """路由转发：GET pools/users/<uid> 返回指定用户资源池状态。"""
    from .api.pools import get_user_pool_status
    return get_user_pool_status(request, *a, **kw)

@route(path="pools/users/<int:user_id>/reset", methods=["POST"], required_permission="plugin.manage")
def _r_pool_reset(request, *a, **kw):
    """路由转发：POST pools/users/<uid>/reset 重置用户资源池周期。"""
    from .api.pools import reset_user_pool
    return reset_user_pool(request, *a, **kw)

@route(path="pools/users/reset-records", methods=["GET"], required_permission="plugin.training-core.project.read")
def _r_pool_reset_records(request, *a, **kw):
    """路由转发：GET pools/users/reset-records 列出资源池重置记录。"""
    from .api.pools import list_user_pool_reset_records
    return list_user_pool_reset_records(request, *a, **kw)


@route(path="projects/<uuid:project_id>/archives", methods=["GET"], required_permission="plugin.training-core.archive.read")
def _r_archive_list(request, *a, **kw):
    """路由转发：GET projects/<id>/archives 列出项目归档。"""
    from .api.archive import list_project_archives
    return list_project_archives(request, *a, **kw)

@route(path="archives/<uuid:archive_id>", methods=["GET"], required_permission="plugin.training-core.archive.read")
def _r_archive_get(request, *a, **kw):
    """路由转发：GET archives/<aid> 读取归档详情。"""
    from .api.archive import get_archive
    return get_archive(request, *a, **kw)


@route(path="projects/<uuid:project_id>/pipelines", methods=["GET"], required_permission="plugin.training-core.pipeline.read")
def _r_pl_list(request, *a, **kw):
    """路由转发：GET pipelines 列出项目流水线。"""
    from .api.pipelines import list_pipelines
    return list_pipelines(request, *a, **kw)

@route(path="projects/<uuid:project_id>/pipelines/create", methods=["POST"], required_permission="plugin.training-core.pipeline.write")
def _r_pl_create(request, *a, **kw):
    """路由转发：POST pipelines/create 创建流水线。"""
    from .api.pipelines import create_pipeline
    return create_pipeline(request, *a, **kw)

@route(path="pipelines/<uuid:pipeline_id>", methods=["GET"], required_permission="plugin.training-core.pipeline.read")
def _r_pl_get(request, *a, **kw):
    """路由转发：GET pipelines/<pid> 读取流水线详情。"""
    from .api.pipelines import get_pipeline
    return get_pipeline(request, *a, **kw)

@route(path="pipelines/<uuid:pipeline_id>/run", methods=["POST"], required_permission="plugin.training-core.pipeline.run")
def _r_pl_run(request, *a, **kw):
    """路由转发：POST pipelines/<pid>/run 触发流水线运行。"""
    from .api.pipelines import trigger_pipeline_run
    return trigger_pipeline_run(request, *a, **kw)

@route(path="pipeline-runs/<uuid:run_id>", methods=["GET"], required_permission="plugin.training-core.pipeline.read")
def _r_pl_run_get(request, *a, **kw):
    """路由转发：GET pipeline-runs/<rid> 读取流水线运行详情。"""
    from .api.pipelines import get_pipeline_run
    return get_pipeline_run(request, *a, **kw)

@route(path="pipeline-runs/<uuid:run_id>/cancel", methods=["POST"], required_permission="plugin.training-core.pipeline.run")
def _r_pl_run_cancel(request, *a, **kw):
    """路由转发：POST pipeline-runs/<rid>/cancel 取消流水线运行。"""
    from .api.pipelines import cancel_pipeline_run
    return cancel_pipeline_run(request, *a, **kw)

@route(path="pipelines/<uuid:pipeline_id>/update", methods=["POST"], required_permission="plugin.training-core.pipeline.write")
def _r_pl_update(request, *a, **kw):
    """路由转发：POST pipelines/<pid>/update 更新流水线。"""
    from .api.pipelines import update_pipeline
    return update_pipeline(request, *a, **kw)

@route(path="pipelines/<uuid:pipeline_id>/validate", methods=["POST"], required_permission="plugin.training-core.pipeline.read")
def _r_pl_validate(request, *a, **kw):
    """路由转发：POST pipelines/<pid>/validate 校验流水线定义。"""
    from .api.pipelines import validate_pipeline
    return validate_pipeline(request, *a, **kw)

@route(path="pipelines/<uuid:pipeline_id>/delete", methods=["POST"], required_permission="plugin.training-core.pipeline.write")
def _r_pl_delete(request, *a, **kw):
    """路由转发：POST pipelines/<pid>/delete 删除流水线。"""
    from .api.pipelines import delete_pipeline
    return delete_pipeline(request, *a, **kw)

@route(path="projects/<uuid:project_id>/pipeline-runs", methods=["GET"], required_permission="plugin.training-core.pipeline.read")
def _r_pl_runs_list(request, *a, **kw):
    """路由转发：GET pipeline-runs 列出流水线运行记录。"""
    from .api.pipelines import list_pipeline_runs
    return list_pipeline_runs(request, *a, **kw)

@route(path="pipelines/<uuid:pipeline_id>/lineage", methods=["GET"], required_permission="plugin.training-core.pipeline.read")
def _r_pl_lineage(request, *a, **kw):
    """路由转发：GET pipelines/<pid>/lineage 返回流水线血缘。"""
    from .api.pipelines import get_pipeline_lineage
    return get_pipeline_lineage(request, *a, **kw)

@route(path="pipelines/<uuid:pipeline_id>/steps/<uuid:step_id>/contracts", methods=["GET"], required_permission="plugin.training-core.pipeline.read")
def _r_pl_contracts_get(request, *a, **kw):
    """路由转发：GET steps/<sid>/contracts 读取步骤契约。"""
    from .api.pipelines import get_step_contracts
    return get_step_contracts(request, *a, **kw)

@route(path="pipelines/<uuid:pipeline_id>/steps/<uuid:step_id>/contracts/set", methods=["POST"], required_permission="plugin.training-core.pipeline.write")
def _r_pl_contracts_set(request, *a, **kw):
    """路由转发：POST steps/<sid>/contracts/set 设置步骤契约。"""
    from .api.pipelines import set_step_contract
    return set_step_contract(request, *a, **kw)

@route(path="pipelines/<uuid:pipeline_id>/conditionals", methods=["GET"], required_permission="plugin.training-core.pipeline.read")
def _r_pl_conditionals_get(request, *a, **kw):
    """路由转发：GET conditionals 读取条件边。"""
    from .api.pipelines import get_conditionals
    return get_conditionals(request, *a, **kw)

@route(path="pipelines/<uuid:pipeline_id>/conditionals/set", methods=["POST"], required_permission="plugin.training-core.pipeline.write")
def _r_pl_conditionals_set(request, *a, **kw):
    """路由转发：POST conditionals/set 设置条件边。"""
    from .api.pipelines import set_conditional_edge
    return set_conditional_edge(request, *a, **kw)


@model(**DATABASE_MODELS_BY_NAME["UserResourcePool"])
class _M_UserResourcePool:
    """注册 UserResourcePool 数据模型（声明体为空，仅承载装饰器）。"""

    pass

@model(**DATABASE_MODELS_BY_NAME["ManagedCodeRepositoryOperation"])
class _M_ManagedCodeRepositoryOperation:
    """注册 ManagedCodeRepositoryOperation 数据模型（声明体为空，仅承载装饰器）。"""

    pass

@model(**DATABASE_MODELS_BY_NAME['ManagedSnapshotSource'])
class _M_ManagedSnapshotSource:
    """注册 ManagedSnapshotSource 数据模型（声明体为空，仅承载装饰器）。"""

    pass

@model(**DATABASE_MODELS_BY_NAME["UserPoolResetRecord"])
class _M_UserPoolResetRecord:
    """注册 UserPoolResetRecord 数据模型（声明体为空，仅承载装饰器）。"""

    pass

@model(**DATABASE_MODELS_BY_NAME["Project"])
class _M_Project:
    """注册 Project 数据模型（声明体为空，仅承载装饰器）。"""

    pass

@model(**DATABASE_MODELS_BY_NAME['ProjectCreationIntent'])
class _M_ProjectCreationIntent:
    """声明项目创建的不可变调用人与请求指纹。"""

@model(**DATABASE_MODELS_BY_NAME['ProjectDeletionIntent'])
class _M_ProjectDeletionIntent:
    """注册 ProjectDeletionIntent 数据模型（声明体为空，仅承载装饰器）。"""

    pass

@model(**DATABASE_MODELS_BY_NAME["ProjectMember"])
class _M_ProjectMember:
    """注册 ProjectMember 数据模型（声明体为空，仅承载装饰器）。"""

    pass

@model(**DATABASE_MODELS_BY_NAME["Experiment"])
class _M_Experiment:
    """注册 Experiment 数据模型（声明体为空，仅承载装饰器）。"""

    pass

@model(**DATABASE_MODELS_BY_NAME["CodeRepository"])
class _M_CodeRepository:
    """注册 CodeRepository 数据模型（声明体为空，仅承载装饰器）。"""

    pass

@model(**DATABASE_MODELS_BY_NAME["CodeBranch"])
class _M_CodeBranch:
    """注册 CodeBranch 数据模型（声明体为空，仅承载装饰器）。"""

    pass

@model(**DATABASE_MODELS_BY_NAME["CodeCommit"])
class _M_CodeCommit:
    """注册 CodeCommit 数据模型（声明体为空，仅承载装饰器）。"""

    pass

@model(**DATABASE_MODELS_BY_NAME["GitAccessToken"])
class _M_GitAccessToken:
    """注册 GitAccessToken 数据模型（声明体为空，仅承载装饰器）。"""

    pass

@model(**DATABASE_MODELS_BY_NAME["GitSshKey"])
class _M_GitSshKey:
    """注册 GitSshKey 数据模型（声明体为空，仅承载装饰器）。"""

    pass

@model(**DATABASE_MODELS_BY_NAME["CodeUploadPackage"])
class _M_CodeUploadPackage:
    """注册 CodeUploadPackage 数据模型（声明体为空，仅承载装饰器）。"""

    pass

@model(**DATABASE_MODELS_BY_NAME["CodeUploadAdmissionGate"])
class _M_CodeUploadAdmissionGate:
    """注册 CodeUploadAdmissionGate 数据模型（声明体为空，仅承载装饰器）。"""

    pass

@model(**DATABASE_MODELS_BY_NAME["CodeSnapshot"])
class _M_CodeSnapshot:
    """注册 CodeSnapshot 数据模型（声明体为空，仅承载装饰器）。"""

    pass

@model(**DATABASE_MODELS_BY_NAME["EnvPreset"])
class _M_EnvPreset:
    """注册 EnvPreset 数据模型（声明体为空，仅承载装饰器）。"""

    pass

@model(**DATABASE_MODELS_BY_NAME["EnvPresetVersion"])
class _M_EnvPresetVersion:
    """注册 EnvPresetVersion 数据模型（声明体为空，仅承载装饰器）。"""

    pass

@model(**DATABASE_MODELS_BY_NAME["EnvWheelhouseBuild"])
class _M_EnvWheelhouseBuild:
    """注册 EnvWheelhouseBuild 数据模型（声明体为空，仅承载装饰器）。"""

    pass

@model(**DATABASE_MODELS_BY_NAME["Dataset"])
class _M_Dataset:
    """注册 Dataset 数据模型（声明体为空，仅承载装饰器）。"""

    pass

@model(**DATABASE_MODELS_BY_NAME["DatasetCard"])
class _M_DatasetCard:
    """注册 DatasetCard 数据模型（声明体为空，仅承载装饰器）。"""

    pass

@model(**DATABASE_MODELS_BY_NAME["DatasetConfig"])
class _M_DatasetConfig:
    """注册 DatasetConfig 数据模型（声明体为空，仅承载装饰器）。"""

    pass

@model(**DATABASE_MODELS_BY_NAME["DatasetSplit"])
class _M_DatasetSplit:
    """注册 DatasetSplit 数据模型（声明体为空，仅承载装饰器）。"""

    pass

@model(**DATABASE_MODELS_BY_NAME["DatasetImportJob"])
class _M_DatasetImportJob:
    """注册 DatasetImportJob 数据模型（声明体为空，仅承载装饰器）。"""

    pass

@model(**DATABASE_MODELS_BY_NAME["DatasetUploadOperation"])
class _M_DatasetUploadOperation:
    """注册 DatasetUploadOperation 数据模型（声明体为空，仅承载装饰器）。"""

    pass

@model(**DATABASE_MODELS_BY_NAME["DatasetRunnerArchive"])
class _M_DatasetRunnerArchive:
    pass


@model(**DATABASE_MODELS_BY_NAME["DatasetVersion"])
class _M_DatasetVersion:
    """注册 DatasetVersion 数据模型（声明体为空，仅承载装饰器）。"""

    pass

@model(**DATABASE_MODELS_BY_NAME["DatasetFile"])
class _M_DatasetFile:
    """注册 DatasetFile 数据模型（声明体为空，仅承载装饰器）。"""

    pass

@model(**DATABASE_MODELS_BY_NAME["DatasetBlobGrant"])
class _M_DatasetBlobGrant:
    """注册 DatasetBlobGrant 数据模型（声明体为空，仅承载装饰器）。"""

    pass

@model(**DATABASE_MODELS_BY_NAME["DatasetConsumptionProfile"])
class _M_DatasetConsumptionProfile:
    """注册 DatasetConsumptionProfile 数据模型（声明体为空，仅承载装饰器）。"""

    pass

@model(**DATABASE_MODELS_BY_NAME["DatasetExternalImportLease"])
class _M_DatasetExternalImportLease:
    """注册 DatasetExternalImportLease 数据模型（声明体为空，仅承载装饰器）。"""

    pass

@model(**DATABASE_MODELS_BY_NAME["DatasetBlobReference"])
class _M_DatasetBlobReference:
    """注册 DatasetBlobReference 数据模型（声明体为空，仅承载装饰器）。"""

    pass

@model(**DATABASE_MODELS_BY_NAME["DatasetBranch"])
class _M_DatasetBranch:
    """注册 DatasetBranch 数据模型（声明体为空，仅承载装饰器）。"""

    pass

@model(**DATABASE_MODELS_BY_NAME["DatasetTag"])
class _M_DatasetTag:
    """注册 DatasetTag 数据模型（声明体为空，仅承载装饰器）。"""

    pass

@model(**DATABASE_MODELS_BY_NAME["TrainingJob"])
class _M_TrainingJob:
    """注册 TrainingJob 数据模型（声明体为空，仅承载装饰器）。"""

    pass

@model(**DATABASE_MODELS_BY_NAME["TrainingJobAttempt"])
class _M_TrainingJobAttempt:
    """注册 TrainingJobAttempt 数据模型（声明体为空，仅承载装饰器）。"""

    pass

@model(**DATABASE_MODELS_BY_NAME["TrackingRun"])
class _M_TrackingRun:
    """注册 TrackingRun 数据模型（声明体为空，仅承载装饰器）。"""

    pass

@model(**DATABASE_MODELS_BY_NAME["TrackingParam"])
class _M_TrackingParam:
    """注册 TrackingParam 数据模型（声明体为空，仅承载装饰器）。"""

    pass

@model(**DATABASE_MODELS_BY_NAME["TrackingTag"])
class _M_TrackingTag:
    """注册 TrackingTag 数据模型（声明体为空，仅承载装饰器）。"""

    pass

@model(**DATABASE_MODELS_BY_NAME["TrackingMetricSample"])
class _M_TrackingMetricSample:
    """注册 TrackingMetricSample 数据模型（声明体为空，仅承载装饰器）。"""

    pass

@model(**DATABASE_MODELS_BY_NAME["TrackingMetricAgg"])
class _M_TrackingMetricAgg:
    """注册 TrackingMetricAgg 数据模型（声明体为空，仅承载装饰器）。"""

    pass

@model(**DATABASE_MODELS_BY_NAME["TrackingArtifactRef"])
class _M_TrackingArtifactRef:
    """注册 TrackingArtifactRef 数据模型（声明体为空，仅承载装饰器）。"""

    pass

@model(**DATABASE_MODELS_BY_NAME["TrackingInputDataset"])
class _M_TrackingInputDataset:
    """注册 TrackingInputDataset 数据模型（声明体为空，仅承载装饰器）。"""

    pass

@model(**DATABASE_MODELS_BY_NAME["TrackingTokenGrant"])
class _M_TrackingTokenGrant:
    """注册 TrackingTokenGrant 数据模型（声明体为空，仅承载装饰器）。"""

    pass

@model(**DATABASE_MODELS_BY_NAME["TrackingIngestBatch"])
class _M_TrackingIngestBatch:
    """注册 TrackingIngestBatch 数据模型（声明体为空，仅承载装饰器）。"""

    pass

@model(**DATABASE_MODELS_BY_NAME["TrainingReliableOutputCursor"])
class _M_TrainingReliableOutputCursor:
    """注册 TrainingReliableOutputCursor 数据模型（声明体为空，仅承载装饰器）。"""

    pass


@model(**DATABASE_MODELS_BY_NAME["TrainingReliableOutputReceipt"])
class _M_TrainingReliableOutputReceipt:
    """注册 TrainingReliableOutputReceipt 数据模型（声明体为空，仅承载装饰器）。"""

    pass


@model(**DATABASE_MODELS_BY_NAME["TrainingReliableOutputBatchReceipt"])
class _M_TrainingReliableOutputBatchReceipt:
    pass


@model(**DATABASE_MODELS_BY_NAME["TrainingJobLogChunk"])
class _M_TrainingJobLogChunk:
    """注册 TrainingJobLogChunk 数据模型（声明体为空，仅承载装饰器）。"""

    pass

@model(**DATABASE_MODELS_BY_NAME["TrainingJobMetric"])
class _M_TrainingJobMetric:
    """注册 TrainingJobMetric 数据模型（声明体为空，仅承载装饰器）。"""

    pass

@model(**DATABASE_MODELS_BY_NAME["TrainingArtifact"])
class _M_TrainingArtifact:
    """注册 TrainingArtifact 数据模型（声明体为空，仅承载装饰器）。"""

    pass

@model(**DATABASE_MODELS_BY_NAME["Checkpoint"])
class _M_Checkpoint:
    """注册 Checkpoint 数据模型（声明体为空，仅承载装饰器）。"""

    pass

@model(**DATABASE_MODELS_BY_NAME["ModelVersion"])
class _M_ModelVersion:
    """注册 ModelVersion 数据模型（声明体为空，仅承载装饰器）。"""

    pass

@model(**DATABASE_MODELS_BY_NAME["EvaluationResult"])
class _M_EvaluationResult:
    """注册 EvaluationResult 数据模型（声明体为空，仅承载装饰器）。"""

    pass

@model(**DATABASE_MODELS_BY_NAME["RegisteredModel"])
class _M_RegisteredModel:
    """注册 RegisteredModel 数据模型（声明体为空，仅承载装饰器）。"""

    pass

@model(**DATABASE_MODELS_BY_NAME["RegisteredModelVersion"])
class _M_RegisteredModelVersion:
    """注册 RegisteredModelVersion 数据模型（声明体为空，仅承载装饰器）。"""

    pass

@model(**DATABASE_MODELS_BY_NAME["ModelAlias"])
class _M_ModelAlias:
    """注册 ModelAlias 数据模型（声明体为空，仅承载装饰器）。"""

    pass

@model(**DATABASE_MODELS_BY_NAME["ModelSignature"])
class _M_ModelSignature:
    """注册 ModelSignature 数据模型（声明体为空，仅承载装饰器）。"""

    pass

@model(**DATABASE_MODELS_BY_NAME["ModelCard"])
class _M_ModelCard:
    """注册 ModelCard 数据模型（声明体为空，仅承载装饰器）。"""

    pass

@model(**DATABASE_MODELS_BY_NAME["ModelPromotionRequest"])
class _M_ModelPromotionRequest:
    """注册 ModelPromotionRequest 数据模型（声明体为空，仅承载装饰器）。"""

    pass

@model(**DATABASE_MODELS_BY_NAME["ModelRegistryAdmissionGate"])
class _M_ModelRegistryAdmissionGate:
    """注册 ModelRegistryAdmissionGate 数据模型（声明体为空，仅承载装饰器）。"""

    pass

@model(**DATABASE_MODELS_BY_NAME["TrainingNotificationPreference"])
class _M_TrainingNotificationPreference:
    """注册 TrainingNotificationPreference 数据模型（声明体为空，仅承载装饰器）。"""

    pass

@model(**DATABASE_MODELS_BY_NAME["TrainingNotificationDeliveryClaim"])
class _M_TrainingNotificationDeliveryClaim:
    """注册 TrainingNotificationDeliveryClaim 数据模型（声明体为空，仅承载装饰器）。"""

    pass

@model(**DATABASE_MODELS_BY_NAME["TrainingWebhookSubscription"])
class _M_TrainingWebhookSubscription:
    """注册 TrainingWebhookSubscription 数据模型（声明体为空，仅承载装饰器）。"""

    pass

@model(**DATABASE_MODELS_BY_NAME["TrainingAlertState"])
class _M_TrainingAlertState:
    """注册 TrainingAlertState 数据模型（声明体为空，仅承载装饰器）。"""

    pass

@model(**DATABASE_MODELS_BY_NAME["TrainingProjectSecret"])
class _M_TrainingProjectSecret:
    """注册 TrainingProjectSecret 数据模型（声明体为空，仅承载装饰器）。"""

    pass

@model(**DATABASE_MODELS_BY_NAME["ExperimentArchive"])
class _M_ExperimentArchive:
    """注册 ExperimentArchive 数据模型（声明体为空，仅承载装饰器）。"""

    pass

@model(**DATABASE_MODELS_BY_NAME["ExperimentArchiveClaim"])
class _M_ExperimentArchiveClaim:
    """注册 ExperimentArchiveClaim 数据模型（声明体为空，仅承载装饰器）。"""

    pass

@model(**DATABASE_MODELS_BY_NAME["JobOutboxEvent"])
class _M_JobOutboxEvent:
    """注册 JobOutboxEvent 数据模型（声明体为空，仅承载装饰器）。"""

    pass

@model(**DATABASE_MODELS_BY_NAME["TrainingJobTimelineEvent"])
class _M_TrainingJobTimelineEvent:
    """注册 TrainingJobTimelineEvent 数据模型（声明体为空，仅承载装饰器）。"""

    pass

@model(**DATABASE_MODELS_BY_NAME["TrainingFailureDiagnosis"])
class _M_TrainingFailureDiagnosis:
    """注册 TrainingFailureDiagnosis 数据模型（声明体为空，仅承载装饰器）。"""

    pass

@model(**DATABASE_MODELS_BY_NAME["Pipeline"])
class _M_Pipeline:
    """注册 Pipeline 数据模型（声明体为空，仅承载装饰器）。"""

    pass

@model(**DATABASE_MODELS_BY_NAME["PipelineStep"])
class _M_PipelineStep:
    """注册 PipelineStep 数据模型（声明体为空，仅承载装饰器）。"""

    pass

@model(**DATABASE_MODELS_BY_NAME["PipelineEdge"])
class _M_PipelineEdge:
    """注册 PipelineEdge 数据模型（声明体为空，仅承载装饰器）。"""

    pass

@model(**DATABASE_MODELS_BY_NAME["PipelineRun"])
class _M_PipelineRun:
    """注册 PipelineRun 数据模型（声明体为空，仅承载装饰器）。"""

    pass

@model(**DATABASE_MODELS_BY_NAME["PipelineStepRun"])
class _M_PipelineStepRun:
    """注册 PipelineStepRun 数据模型（声明体为空，仅承载装饰器）。"""

    pass

@model(**DATABASE_MODELS_BY_NAME["PipelineCacheEntry"])
class _M_PipelineCacheEntry:
    """注册 PipelineCacheEntry 数据模型（声明体为空，仅承载装饰器）。"""

    pass

@model(**DATABASE_MODELS_BY_NAME["PipelineStepContract"])
class _M_PipelineStepContract:
    """注册 PipelineStepContract 数据模型（声明体为空，仅承载装饰器）。"""

    pass

@model(**DATABASE_MODELS_BY_NAME["PipelineConditional"])
class _M_PipelineConditional:
    """注册 PipelineConditional 数据模型（声明体为空，仅承载装饰器）。"""

    pass

@model(**DATABASE_MODELS_BY_NAME["TensorBoardEventFile"])
class _M_TensorBoardEventFile:
    """注册 TensorBoardEventFile 数据模型（声明体为空，仅承载装饰器）。"""

    pass

@model(**DATABASE_MODELS_BY_NAME["TensorBoardSession"])
class _M_TensorBoardSession:
    """注册 TensorBoardSession 数据模型（声明体为空，仅承载装饰器）。"""

    pass

@model(**DATABASE_MODELS_BY_NAME["TensorBoardProxyGrant"])
class _M_TensorBoardProxyGrant:
    """注册 TensorBoardProxyGrant 数据模型（声明体为空，仅承载装饰器）。"""

    pass

@model(**DATABASE_MODELS_BY_NAME["ProfilerTraceSummary"])
class _M_ProfilerTraceSummary:
    """注册 ProfilerTraceSummary 数据模型（声明体为空，仅承载装饰器）。"""

    pass

@model(**DATABASE_MODELS_BY_NAME["TrainingUnifiedTimelineEvent"])
class _M_TrainingUnifiedTimelineEvent:
    """注册 TrainingUnifiedTimelineEvent 数据模型（声明体为空，仅承载装饰器）。"""

    pass

@model(**DATABASE_MODELS_BY_NAME["RunSavedView"])
class _M_RunSavedView:
    """注册 RunSavedView 数据模型（声明体为空，仅承载装饰器）。"""

    pass

@model(**DATABASE_MODELS_BY_NAME["RunComparisonSet"])
class _M_RunComparisonSet:
    """注册 RunComparisonSet 数据模型（声明体为空，仅承载装饰器）。"""

    pass

@model(**DATABASE_MODELS_BY_NAME["ExperimentReport"])
class _M_ExperimentReport:
    """注册 ExperimentReport 数据模型（声明体为空，仅承载装饰器）。"""

    pass

@model(**DATABASE_MODELS_BY_NAME["HpoStudy"])
class _M_HpoStudy:
    """注册 HpoStudy 数据模型（声明体为空，仅承载装饰器）。"""

    pass

@model(**DATABASE_MODELS_BY_NAME["HpoTrial"])
class _M_HpoTrial:
    """注册 HpoTrial 数据模型（声明体为空，仅承载装饰器）。"""

    pass

@model(**DATABASE_MODELS_BY_NAME["HpoSearcherSnapshot"])
class _M_HpoSearcherSnapshot:
    """注册 HpoSearcherSnapshot 数据模型（声明体为空，仅承载装饰器）。"""

    pass

@model(**DATABASE_MODELS_BY_NAME["HpoControllerTick"])
class _M_HpoControllerTick:
    """注册 HpoControllerTick 数据模型（声明体为空，仅承载装饰器）。"""

    pass

@model(**DATABASE_MODELS_BY_NAME["HpoProjectAdmissionGate"])
class _M_HpoProjectAdmissionGate:
    """注册 HpoProjectAdmissionGate 数据模型（声明体为空，仅承载装饰器）。"""

    pass

# 数据治理与 Lineage

@model(**DATABASE_MODELS_BY_NAME["DatasetProfile"])
class _M_DatasetProfile:
    """注册 DatasetProfile 数据模型（声明体为空，仅承载装饰器）。"""

    pass

@model(**DATABASE_MODELS_BY_NAME["DatasetSchema"])
class _M_DatasetSchema:
    """注册 DatasetSchema 数据模型（声明体为空，仅承载装饰器）。"""

    pass

@model(**DATABASE_MODELS_BY_NAME["DatasetQualityRule"])
class _M_DatasetQualityRule:
    """注册 DatasetQualityRule 数据模型（声明体为空，仅承载装饰器）。"""

    pass

@model(**DATABASE_MODELS_BY_NAME["DatasetQualityResult"])
class _M_DatasetQualityResult:
    """注册 DatasetQualityResult 数据模型（声明体为空，仅承载装饰器）。"""

    pass

@model(**DATABASE_MODELS_BY_NAME["DatasetSlice"])
class _M_DatasetSlice:
    """注册 DatasetSlice 数据模型（声明体为空，仅承载装饰器）。"""

    pass

@model(**DATABASE_MODELS_BY_NAME["TrainingLineageEdge"])
class _M_TrainingLineageEdge:
    """注册 TrainingLineageEdge 数据模型（声明体为空，仅承载装饰器）。"""

    pass


@model(**DATABASE_MODELS_BY_NAME["StorageQuotaScope"])
class _M_StorageQuotaScope:
    """注册 StorageQuotaScope 数据模型（声明体为空，仅承载装饰器）。"""

    pass


@model(**DATABASE_MODELS_BY_NAME["StorageReservation"])
class _M_StorageReservation:
    """注册 StorageReservation 数据模型（声明体为空，仅承载装饰器）。"""

    pass


@model(**DATABASE_MODELS_BY_NAME["StorageAllocation"])
class _M_StorageAllocation:
    """注册 StorageAllocation 数据模型（声明体为空，仅承载装饰器）。"""

    pass


@model(**DATABASE_MODELS_BY_NAME["StorageUsageCurrent"])
class _M_StorageUsageCurrent:
    """注册 StorageUsageCurrent 数据模型（声明体为空，仅承载装饰器）。"""

    pass


@model(**DATABASE_MODELS_BY_NAME["StorageUsageLedger"])
class _M_StorageUsageLedger:
    """注册 StorageUsageLedger 数据模型（声明体为空，仅承载装饰器）。"""

    pass


@scheduler_job(
    schedule={"interval_seconds": 60},
    id="job-state-reconciler",
    task_type="training_core.reconcile_job_states",
    payload={},
)
def _job_state_reconciler(*args, **kwargs):
    """任务状态对账 — 每 60 秒"""
    from . import _require_plugin
    from .services.workers_live_v3 import reconcile_job_states_handler_v3
    payload = args[0] if args else kwargs
    return reconcile_job_states_handler_v3(_require_plugin(), payload)


@scheduler_job(schedule={'interval_seconds': 10}, id='project-deletion-reconciler',
               task_type='training_core.project_deletion_reconcile', payload={}, single_instance=True)
def _project_deletion_reconciler(payload):
    """调度任务：项目删除 Saga 对账，周期推进待处理删除意图。"""
    from . import _require_plugin
    from .services.project_deletion_saga import reconcile
    return reconcile(_require_plugin(), payload)


@plugin_api(name="training.project_delete.process")
def _api_project_delete_process(payload):
    """插件间 API：执行项目删除 Saga 的资源回收步骤。"""
    from .services.project_deletion_saga import process
    return process(payload)


@plugin_api(name="training.project_delete.authorize")
def _api_project_delete_authorize(payload):
    """插件间 API：授权项目删除 Saga 的下一步骤。"""
    from .services.project_deletion_saga import authorize
    return authorize(payload)


@plugin_api(name="training.project_delete.verify_repository_scope",
            description="Verify exact approved exclusive managed repository reclamation scope")
def _api_project_delete_verify_repository_scope(payload):
    """插件间 API：核验已批准的独占受管仓库回收范围。"""
    from .services.project_deletion_saga import verify_repository_scope
    return verify_repository_scope(payload)


@plugin_api(name="training.project_delete.verify_workspace_scope",
            description="Verify exact approved workspace reclamation scope")
def _api_project_delete_verify_workspace_scope(payload):
    """插件间 API：核验已批准的工作区回收范围。"""
    from .services.project_deletion_saga import verify_workspace_scope
    return verify_workspace_scope(payload)


@scheduler_job(schedule={'interval_seconds': 60}, id='managed-repository-reconciler',
    task_type='training_core.managed_repository_reconcile', payload={}, single_instance=True)
def _managed_repository_reconciler(payload):
    """调度任务：受管代码仓库状态对账。"""
    from . import _require_plugin
    from .services.managed_repositories import reconcile
    return reconcile(_require_plugin(), payload)


@scheduler_job(schedule={'interval_seconds': 300}, id='workspace-storage-metering',
    task_type='training_core.workspace_storage_metering', payload={}, single_instance=True)
def _workspace_storage_metering(payload):
    """调度任务：把工作区存储分配迁移为统一计量口径。"""
    from . import _require_plugin
    from .repositories.storage_accounting import StorageAccountingRepository
    return StorageAccountingRepository(_require_plugin().ctx.data).migrate_workspace_allocations(payload)


@scheduler_job(schedule={'interval_seconds': 300}, id='managed-repository-backfill',
    task_type='training_core.managed_repository_backfill', payload={}, single_instance=True)
def _managed_repository_backfill(payload: dict[str, object]) -> dict[str, int]:
    """补齐漏掉开通事件的项目。"""
    from . import _require_plugin
    from .services.managed_repositories import backfill
    return backfill(_require_plugin(), payload)

@scheduler_job(schedule={'interval_seconds': 30}, id='managed-snapshot-cleanup',
    task_type='training_core.managed_snapshot_cleanup', payload={}, single_instance=True)
def _managed_snapshot_cleanup(payload):
    """调度任务：清理过期的受管快照源记录。"""
    from . import _require_plugin
    from .services.managed_snapshot_sources import reconcile
    return reconcile(_require_plugin(), payload)

@scheduler_job(
    schedule={"interval_seconds": 300},
    id="archive-pending-experiments",
    task_type="training_core.archive_pending",
    payload={},
)
def _archive_pending_experiments(*args, **kwargs):
    """归档待处理实验 — 每 300 秒"""
    from .services.archive import archive_pending_handler
    return archive_pending_handler(*args, **kwargs)

@scheduler_job(
    schedule={"interval_seconds": 60},
    id="tensorboard-event-scan",
    task_type="training_core.tensorboard_scan",
    payload={},
)
def _tensorboard_event_scan(*args, **kwargs):
    """TensorBoard 事件扫描 — 每 60 秒"""
    from .services.tensorboard_scan import tensorboard_scan_handler
    return tensorboard_scan_handler(*args, **kwargs)

@scheduler_job(
    schedule={"interval_seconds": 120},
    id="tensorboard-event-parse",
    task_type="training_core.tensorboard_event_parse",
    payload={"limit": 50},
)
def _tensorboard_event_parse(*args, **kwargs):
    """TensorBoard event 文件解析 — 每 120 秒"""
    from . import _require_plugin
    from .services.workers_live_v3 import tensorboard_event_parse_handler_v3
    payload = args[0] if args else kwargs
    return tensorboard_event_parse_handler_v3(_require_plugin(), payload)

@scheduler_job(
    schedule={"interval_seconds": 300},
    id="tensorboard-session-sweep",
    task_type="training_core.tensorboard_session_sweep",
    payload={},
)
def _tensorboard_session_sweep(*args, **kwargs):
    """TensorBoard 会话过期清理 — 每 300 秒"""
    from . import _require_plugin
    from .services.workers_live_v3 import tensorboard_session_sweep_handler_v3
    payload = args[0] if args else kwargs
    return tensorboard_session_sweep_handler_v3(_require_plugin(), payload)

@scheduler_job(
    schedule={"interval_seconds": 600},
    id="artifact-retention-cleanup",
    task_type="training_core.cleanup_artifacts",
    payload={"limit": 200},
)
def _artifact_retention_cleanup(*args, **kwargs):
    """产出物保留清理 — 每 600 秒"""
    from .services.artifacts import cleanup_artifacts_handler
    return cleanup_artifacts_handler(*args, **kwargs)

@scheduler_job(
    schedule={"interval_seconds": 300},
    id="code-upload-cleanup",
    task_type="training_core.cleanup_code_uploads",
    payload={"limit": 100},
)
def _code_upload_cleanup(*args, **kwargs):
    """过期和失败代码直传清理 — 每 300 秒"""
    from .services.code_delivery import cleanup_stale_code_uploads
    return cleanup_stale_code_uploads(*args, **kwargs)


@scheduler_job(schedule={'interval_seconds': 60}, id='code-snapshot-recovery',
    task_type='training_core.recover_code_snapshots', payload={'limit': 100}, single_instance=True)
def _code_snapshot_recovery(payload):
    """调度任务：恢复中断的代码快照采集流程。"""
    from .services.code_snapshot_recovery import reconcile_code_snapshots
    return reconcile_code_snapshots(payload)

@scheduler_job(schedule={'interval_seconds': 60}, id='dataset-upload-recovery',
    task_type='training_core.dataset_upload_recovery', payload={}, single_instance=True)
def _dataset_upload_recovery(payload):
    """调度任务：恢复中断的数据集上传操作。"""
    from .services.dataset_upload_operations import recover
    return recover(payload)

@scheduler_job(schedule={'interval_seconds': 300}, id='dataset-runner-archive-gc',
    task_type='training_core.dataset_runner_archive_gc_enqueue', payload={}, single_instance=True)
def _dataset_runner_archive_gc_enqueue(payload):
    from .services.dataset_runner_archive import enqueue_gc
    return enqueue_gc(payload)


@scheduler_job(schedule={'interval_seconds': 1800}, id='reserved-dataset-reclaim',
    task_type='training_core.reclaim_reserved_datasets', payload={}, single_instance=True)
def _reserved_dataset_reclaim(payload):
    """回收超时且从未产生版本的预留数据集，每 1800 秒。

    浏览器上传在 reserve 之后失败会留下零版本空壳，占用项目内唯一名称，
    使同名重试被 409 挡住、删除又需审批。回收任务只清理零版本记录，任何
    产生过版本的数据集仍必须走审批删除。
    """
    from .services.dataset import reclaim_reserved_datasets
    if payload not in (None, {}, {'older_than_seconds': 21600, 'limit': 200}):
        raise ValueError('预留数据集回收任务参数非法')
    return reclaim_reserved_datasets()

@scheduler_job(
    schedule={"interval_seconds": 300},
    id="budget-alert-scan",
    task_type="training_core.scan_budget_alerts",
    payload={"limit": 500},
)
def _budget_alert_scan(*args, **kwargs):
    """预算告警扫描 — 每 300 秒"""
    from .services.notifications import scan_budget_alerts_handler
    return scan_budget_alerts_handler(*args, **kwargs)

@scheduler_job(
    schedule={"interval_seconds": 300},
    id="job-stall-alert-scan",
    task_type="training_core.scan_job_stall_alerts",
    payload={"limit": 500, "no_log_seconds": 900, "metric_stall_seconds": 1800, "min_runtime_seconds": 300},
)
def _job_stall_alert_scan(*args, **kwargs):
    """任务停滞告警扫描 — 每 300 秒"""
    from .services.notifications import scan_job_stall_alerts_handler
    return scan_job_stall_alerts_handler(*args, **kwargs)

@scheduler_job(
    schedule={"interval_seconds": 300},
    id="retry-exhaustion-alert-scan",
    task_type="training_core.scan_retry_exhaustion_alerts",
    payload={"limit": 500, "max_retry_attempts": 3},
)
def _retry_exhaustion_alert_scan(*args, **kwargs):
    """重试耗尽告警扫描 — 每 300 秒"""
    from .services.notifications import scan_retry_exhaustion_alerts_handler
    return scan_retry_exhaustion_alerts_handler(*args, **kwargs)

@scheduler_job(
    schedule={"interval_seconds": 60},
    id="auto-retry-scan",
    task_type="training_core.scan_auto_retries",
    payload={"limit": 200},
)
def _auto_retry_scan(*args, **kwargs):
    """自动重试扫描 — 每 60 秒"""
    from .services.auto_retry import scan_auto_retries_handler
    return scan_auto_retries_handler(*args, **kwargs)

@scheduler_job(
    schedule={"interval_seconds": 15},
    id="pending-cancellation-reconcile",
    task_type="training_core.scan_pending_cancellations",
    payload={},
    single_instance=True,
)
def _pending_cancellation_reconcile(payload):
    """调度任务：对账待处理的训练任务取消请求。"""
    from . import _require_plugin
    from .scheduler.services.cancellation_reconcile import scan_pending_cancellations
    return scan_pending_cancellations(_require_plugin(), payload)


@scheduler_job(
    schedule={"interval_seconds": 30},
    id="reliable-metric-reconciler",
    task_type="training_core.reliable_metric_reconcile",
    payload={},
    single_instance=True,
)
def reconcile_reliable_metrics(payload):
    """周期恢复已确认的训练指标进度。"""
    from .services.reliable_metric_worker import reconcile_reliable_metrics as handle
    return handle(payload)


@scheduler_job(
    schedule={"interval_seconds": 60},
    id="outbox-publisher",
    task_type="training_core.publish_outbox_events",
    payload={},
)
def _outbox_publisher(*args, **kwargs):
    """Outbox 事件发布 — 每 60 秒"""
    from . import _require_plugin
    from .services.workers_live_v3 import publish_outbox_events_handler_v3
    payload = args[0] if args else kwargs
    return publish_outbox_events_handler_v3(_require_plugin(), payload)

@scheduler_job(
    schedule={"interval_seconds": 300},
    id="outbox-dead-letter-scan",
    task_type="training_core.scan_outbox_dead_letters",
    payload={"limit": 200, "ttl_seconds": 600},
)
def _outbox_dead_letter_scan(*args, **kwargs):
    """Outbox 死信扫描 — 每 300 秒"""
    from .services.outbox_dead_letter_scanner import scan_outbox_dead_letters_handler
    return scan_outbox_dead_letters_handler(*args, **kwargs)

@scheduler_job(
    schedule={"interval_seconds": 3600},
    id="user-pool-monthly-reset",
    task_type="training_core.auto_reset_user_pools",
    payload={},
)
def _user_pool_monthly_reset(*args, **kwargs):
    """用户池月度重置 — 每 3600 秒"""
    from .services.project import auto_reset_expired_user_pools
    return auto_reset_expired_user_pools()

@scheduler_job(
    schedule={"interval_seconds": 60},
    id="hpo-controller-tick",
    task_type="training_core.hpo_controller_tick",
    payload={},
)
def _hpo_controller_tick(*args, **kwargs):
    """HPO 控制器周期任务 — 每 60 秒"""
    from .services.hpo import hpo_controller_tick_handler
    return hpo_controller_tick_handler(*args, **kwargs)

@scheduler_job(
    schedule={"interval_seconds": 300},
    id="lineage-materialize",
    task_type="training_core.lineage_materialize",
    payload={},
)
def _lineage_materialize(*args, **kwargs):
    """血缘物化周期任务 - 每 300 秒，从已有关系物化 TrainingLineageEdge"""
    from .services.dataset_governance import materialize_lineage_handler
    return materialize_lineage_handler(*args, **kwargs)


@scheduler_job(
    schedule={"interval_seconds": 120},
    id="pipeline-reconcile",
    task_type="training_core.pipeline_reconcile",
    payload={},
)
def _pipeline_reconcile(*args, **kwargs):
    """流水线卡住运行恢复周期任务 - 每 120 秒，恢复卡住的 PipelineRun"""
    from .services.pipeline import pipeline_reconcile_handler
    return pipeline_reconcile_handler(*args, **kwargs)


@plugin_api(name="training.project.get")
def _api_project_get(*args, **kwargs):
    """插件间 API：按 ID 查询项目。"""
    from .services.job_query import api_project_get
    return api_project_get(*args, **kwargs)

@plugin_api(name="training.project.access")
def _api_project_access(*args, **kwargs):
    """插件间 API：查询项目访问权限。"""
    from .services.job_query import api_project_access
    return api_project_access(*args, **kwargs)


@plugin_api(name="training.project.scm_membership", description="向受权代码适配器提供最新项目成员权限")
def _api_project_scm_membership(payload):
    """插件间 API：向受权代码适配器提供最新项目成员权限快照。"""
    from .services.scm_membership import scm_membership_snapshot
    return scm_membership_snapshot(payload)


@plugin_api(name="training.project.scm_members", description="向受权代码适配器提供项目成员同步目录")
def _api_project_scm_members(payload):
    """插件间 API：向受权代码适配器提供项目成员同步目录。"""
    from .services.scm_membership import scm_membership_user_ids
    return scm_membership_user_ids(payload)


@plugin_api(name="training.project.code_access", description="向编辑会话控制面返回目标用户当前代码写权限")
def _api_project_code_access(payload):
    """插件间 API：向编辑会话控制面返回目标用户当前代码写权限。"""
    from .services.scm_membership import project_code_access
    return project_code_access(payload)

@plugin_api(name="training.project.list")
def _api_project_list(*args, **kwargs):
    """插件间 API：列出项目。"""
    from .services.job_query import api_project_list
    return api_project_list(*args, **kwargs)


@plugin_api(name="training.project.delete")
def _api_project_delete(*args, **kwargs):
    """插件间 API：删除项目。"""
    from .services.write_api import api_project_delete
    return api_project_delete(*args, **kwargs)

@plugin_api(name="training.experiment.get")
def _api_experiment_get(*args, **kwargs):
    """插件间 API：按 ID 查询实验。"""
    from .services.job_query import api_experiment_get
    return api_experiment_get(*args, **kwargs)

@plugin_api(name="training.experiment.list")
def _api_experiment_list(*args, **kwargs):
    """插件间 API：列出实验。"""
    from .services.job_query import api_experiment_list
    return api_experiment_list(*args, **kwargs)


@plugin_api(name="training.experiment.delete")
def _api_experiment_delete(*args, **kwargs):
    """插件间 API：删除实验。"""
    from .services.write_api import api_experiment_delete
    return api_experiment_delete(*args, **kwargs)

@plugin_api(name="training.job.get")
def _api_job_get(*args, **kwargs):
    """插件间 API：按 ID 查询训练任务。"""
    from .services.job_query import api_job_get
    return api_job_get(*args, **kwargs)

@plugin_api(name="training.job.list")
def _api_job_list(*args, **kwargs):
    """插件间 API：列出训练任务。"""
    from .services.job_query import api_job_list
    return api_job_list(*args, **kwargs)

@plugin_api(name="training.job.update_state")
def _api_job_update_state(*args, **kwargs):
    """插件间 API：更新训练任务状态。"""
    from .services.job_query import api_job_update_state
    return api_job_update_state(*args, **kwargs)


@plugin_api(name="training.job.dispatch.ensure.v3")
def _api_job_dispatch_ensure_v3(payload):
    """插件间 API：v3 调度器任务派发前置确保。"""
    from .services.v3_scheduler_job_api import ensure_dispatch_from_plugin_api

    return ensure_dispatch_from_plugin_api(payload)


@plugin_api(name="training.job.dispatch.commit.v3")
def _api_job_dispatch_commit_v3(payload):
    """插件间 API：v3 调度器任务派发提交。"""
    from .services.v3_scheduler_job_api import commit_dispatch_from_plugin_api

    return commit_dispatch_from_plugin_api(payload)

@plugin_api(name="training.dataset.resolve")
def _api_dataset_resolve(*args, **kwargs):
    """插件间 API：解析数据集引用。"""
    from .services.job_query import api_dataset_resolve
    return api_dataset_resolve(*args, **kwargs)


@plugin_api(name="training.dataset.delete")
def _api_dataset_delete(*args, **kwargs):
    """插件间 API：删除数据集。"""
    from .services.write_api import api_dataset_delete
    return api_dataset_delete(*args, **kwargs)

@plugin_api(name="training.dataset.upload.process")
def _api_dataset_upload_process(payload):
    """插件间 API：处理数据集上传操作队列。"""
    from .services.dataset_upload_operations import process
    return process(payload)

@plugin_api(name="training.dataset.external_tree_import.source")
def _api_external_tree_import_source(*args, **kwargs):
    """插件间 API：外部树导入源信息查询。"""
    from .services.external_tree_import import api_external_tree_import_source
    return api_external_tree_import_source(*args, **kwargs)


@plugin_api(name="training.dataset.external_tree_import.start")
def _api_external_tree_import_start(*args, **kwargs):
    """插件间 API：启动外部树导入。"""
    from .services.external_tree_import import api_external_tree_import_start
    return api_external_tree_import_start(*args, **kwargs)

@plugin_api(name="training.dataset.external_tree_import.finalize")
def _api_external_tree_import_finalize(*args, **kwargs):
    """插件间 API：完成外部树导入。"""
    from .services.external_tree_import import api_external_tree_import_finalize
    return api_external_tree_import_finalize(*args, **kwargs)

@plugin_api(name="training.dataset.external_tree_import.inspect")
def _api_external_tree_import_inspect(*args, **kwargs):
    """插件间 API：检查外部树导入状态。"""
    from .services.external_tree_import import api_external_tree_import_inspect
    return api_external_tree_import_inspect(*args, **kwargs)


@plugin_api(name="training.dataset.external_tree_import.abort")
def _api_external_tree_import_abort(*args, **kwargs):
    """插件间 API：中止外部树导入。"""
    from .services.external_tree_import import api_external_tree_import_abort
    return api_external_tree_import_abort(*args, **kwargs)

@plugin_api(name="training.dataset.consumption.register")
def _api_dataset_consumption_register(*args, **kwargs):
    """插件间 API：登记数据集消费画像。"""
    from .services.dataset_consumption import api_dataset_register_consumption_profile
    return api_dataset_register_consumption_profile(*args, **kwargs)

@plugin_api(name="training.dataset.consumption.list")
def _api_dataset_consumption_list(*args, **kwargs):
    """插件间 API：列出数据集消费画像。"""
    from .services.dataset_consumption import api_dataset_list_consumption_profiles
    return api_dataset_list_consumption_profiles(*args, **kwargs)

@plugin_api(name="training.env.resolve")
def _api_env_resolve(*args, **kwargs):
    """插件间 API：解析环境预设引用。"""
    from .services.job_query import api_env_resolve
    return api_env_resolve(*args, **kwargs)


@plugin_api(name="training.envpreset.modify")
def _api_envpreset_modify(*args, **kwargs):
    """插件间 API：修改环境预设。"""
    from .services.write_api import api_envpreset_modify
    return api_envpreset_modify(*args, **kwargs)


@plugin_api(name="training.envpreset.delete")
def _api_envpreset_delete(*args, **kwargs):
    """插件间 API：删除环境预设。"""
    from .services.write_api import api_envpreset_delete
    return api_envpreset_delete(*args, **kwargs)

@plugin_api(name="training.budget.snapshot")
def _api_budget_snapshot(*args, **kwargs):
    """插件间 API：查询项目预算快照。"""
    from .services.job_query import api_budget_snapshot
    return api_budget_snapshot(*args, **kwargs)


@plugin_api(name="training.storage.reserve")
def _api_storage_reserve(payload):
    """插件间 API：预留存储配额。"""
    from .services.storage_accounting import api_storage_reserve
    from .services.plugin_api_errors import call_storage_plugin_api

    return call_storage_plugin_api("reserve", lambda: api_storage_reserve(payload))


@plugin_api(name="training.storage.commit")
def _api_storage_commit(payload):
    """插件间 API：提交存储占用。"""
    from .services.storage_accounting import api_storage_commit
    from .services.plugin_api_errors import call_storage_plugin_api

    return call_storage_plugin_api("commit", lambda: api_storage_commit(payload))


@plugin_api(name="training.storage.release")
def _api_storage_release(payload):
    """插件间 API：释放存储预留。"""
    from .services.storage_accounting import api_storage_release
    from .services.plugin_api_errors import call_storage_plugin_api

    return call_storage_plugin_api("release", lambda: api_storage_release(payload))


@plugin_api(name="training.storage.publish")
def _api_storage_publish(payload):
    """插件间 API：发布存储对象。"""
    from .services.storage_accounting import api_storage_publish
    from .services.plugin_api_errors import call_storage_plugin_api

    return call_storage_plugin_api("publish", lambda: api_storage_publish(payload))


@plugin_api(name="training.storage.summary")
def _api_storage_summary(payload):
    """插件间 API：汇总存储用量。"""
    from .services.storage_accounting import api_storage_summary
    from .services.plugin_api_errors import call_storage_plugin_api

    return call_storage_plugin_api("summary", lambda: api_storage_summary(payload))


@plugin_api(name="training.secrets.resolve_for_job")
def _api_resolve_job_secrets(*args, **kwargs):
    """插件间 API：为任务执行解析项目 Secret。"""
    from .services.job_query import api_resolve_job_secrets_for_runner
    return api_resolve_job_secrets_for_runner(*args, **kwargs)

@plugin_api(name="training.code_snapshot.resolve_for_runner")
def _api_resolve_code_snapshot_for_runner(snapshot_id: str) -> dict[str, str]:
    """为受信任 Runner 签发代码快照短期下载地址。"""
    from .services.code_delivery import resolve_snapshot_for_runner
    return resolve_snapshot_for_runner(snapshot_id)

@plugin_api(name="training.code_snapshot.create")
def _api_create_code_snapshot(*args, **kwargs):
    """插件间 API：创建 Git 代码快照。"""
    from .services.code_delivery import api_create_git_snapshot
    return api_create_git_snapshot(*args, **kwargs)


@plugin_api(name='training.code_snapshot.native_prepare')
def _api_native_snapshot_prepare(payload):
    """插件间 API：受管快照源的原生准备。"""
    from .services.managed_snapshot_sources import native_prepare
    return native_prepare(payload)


@plugin_api(name='training.code_snapshot.source_spec')
def _managed_snapshot_source_spec(payload):
    """插件间 API：受管快照源规格查询。"""
    from .services.managed_snapshot_sources import api_source_spec
    return api_source_spec(payload)

@plugin_api(name="training.code_snapshot.get")
def _api_get_code_snapshot(*args, **kwargs):
    """插件间 API：查询代码快照详情。"""
    from .services.code_delivery import api_get_code_snapshot
    return api_get_code_snapshot(*args, **kwargs)


@plugin_api(name="training.code_upload.prepare")
def _api_prepare_code_upload(*args, **kwargs):
    """插件间 API：准备代码直传包。"""
    from .services.code_delivery import api_prepare_upload_package
    return api_prepare_upload_package(*args, **kwargs)


@plugin_api(name="training.code_upload.complete")
def _api_complete_code_upload(*args, **kwargs):
    """插件间 API：完成代码直传包。"""
    from .services.code_delivery import api_complete_upload_package
    return api_complete_upload_package(*args, **kwargs)


@plugin_api(name="training.code_repository.register_managed")
def _api_register_managed_code_repository(*args, **kwargs):
    """插件间 API：登记受管代码仓库。"""
    from .services.code_delivery import api_register_managed_repository
    return api_register_managed_repository(*args, **kwargs)


@plugin_api(name='training.code_repository.native_operation')
def _api_native_repository_operation(payload):
    """插件间 API：受管仓库原生操作。"""
    from .services.managed_native_repository import native_operation
    return native_operation(payload)


@plugin_api(name='training.code_repository.provisioning_spec')
def _api_managed_repository_spec(payload):
    """插件间 API：受管仓库开通规格。"""
    from .services.managed_repository_spec import api_provisioning_spec
    return api_provisioning_spec(payload)


@plugin_api(name='training.code_repository.editor_binding')
def _api_editor_repository_binding(payload):
    """插件间 API：编辑器仓库绑定查询。"""
    from .services.editor_repository import api_editor_binding
    return api_editor_binding(payload)

@plugin_api(name="training.budget.settle")
def _api_budget_settle(*args, **kwargs):
    """插件间 API：任务预算结算。"""
    from .services.settlement import api_settle
    return api_settle(*args, **kwargs)

@plugin_api(name="training.workspace.read")
def _api_workspace_read(*args, **kwargs):
    """插件间 API：受权读取工作区内容。"""
    from .services.workspace_reads import workspace_read
    return workspace_read(*args, **kwargs)


@plugin_api(name="training.job.submit")
def _api_job_submit(*args, **kwargs):
    """插件间 API：提交训练任务。"""
    from .services.job_query import api_job_submit
    return api_job_submit(*args, **kwargs)

@plugin_api(name="training.job.cancel")
def _api_job_cancel(*args, **kwargs):
    """插件间 API：取消训练任务。"""
    from .services.job_query import api_job_cancel
    return api_job_cancel(*args, **kwargs)

@plugin_api(name="training.job.gpu_series")
def _api_gpu_series(*args, **kwargs):
    """插件间 API：查询 GPU 序列。"""
    from .services.job_query import api_gpu_series
    return api_gpu_series(*args, **kwargs)

@plugin_api(name="training.job.metrics")
def _api_job_metrics(*args, **kwargs):
    """插件间 API：查询任务指标。"""
    from .services.job_query import api_job_metrics
    return api_job_metrics(*args, **kwargs)

@plugin_api(name="training.job.filter_visible")
def _api_filter_visible(*args, **kwargs):
    """插件间 API：按可见性过滤任务列表。"""
    from .services.job_query import api_filter_visible_jobs
    return api_filter_visible_jobs(*args, **kwargs)

@plugin_api(name="training.tracking.start_run")
def _api_tracking_start_run(*args: object, **kwargs: object) -> dict[str, object]:
    """启动用户态 TrackingRun 的跨插件 API 入口。"""

    from .services.tracking import api_start_run
    return api_start_run(*args, **kwargs)

@plugin_api(name="training.tracking.start_run_for_job")
def _api_tracking_start_run_for_job(*args: object, **kwargs: object) -> dict[str, object]:
    """为 Runner 绑定任务执行尝试并启动 TrackingRun。"""

    from .services.tracking import api_start_run_for_job
    return api_start_run_for_job(*args, **kwargs)

@plugin_api(name="training.tracking.update_attempt")
def _api_tracking_update_attempt(*args: object, **kwargs: object) -> dict[str, object]:
    """由 scheduler 回写 TrainingJobAttempt 生命周期。"""

    from .services.tracking import api_update_attempt_lifecycle
    return api_update_attempt_lifecycle(*args, **kwargs)


@plugin_api(name="training.runner.execution.register")
def _api_runner_execution_register(*args: object, **kwargs: object) -> dict[str, object]:
    """插件间 API：登记 Runner 执行记录。"""
    from .services.tracking import api_register_runner_execution

    return api_register_runner_execution(*args, **kwargs)


@plugin_api(name="training.runner.gang.member.terminal")
def _api_gang_member_terminal(*, job_id, handle, resource_id):
    """插件间 API：标记 Gang 成员执行终态。"""
    from .services.gang_executions import mark_terminal
    from .services.tracking import _data
    mark_terminal(_data(), job_id=job_id, handle=handle, resource_id=resource_id)


@plugin_api(name="training.artifacts.read_chunk", bulk_response={
    "callers":["training-runner-venv","training-runner-docker"],"body_field":"body_b64",
    "fields":["job_id","project_id","exec_handle_id","node_uuid","artifact_id","path","offset","next_offset","size_bytes","sha256","chunk_sha256","body_b64","eof"],
    "max_raw_bytes":524288,"max_serialized_bytes":750000,"allow_empty":True})
def _api_read_runner_artifact_chunk(*args,**kwargs):
    """插件间 API：分块读取 Runner 产出物。"""
    from .services.artifact_delivery import api_read_runner_artifact_chunk
    return api_read_runner_artifact_chunk(*args,**kwargs)

@plugin_api(name="training.artifacts.inputs")
def _api_runner_artifact_inputs(*args, **kwargs):
    """插件间 API：列出任务产出物输入清单。"""
    from .services.artifact_delivery import api_runner_artifact_inputs
    return api_runner_artifact_inputs(*args, **kwargs)


@plugin_api(name="training.artifacts.prepare")
def _api_prepare_runner_artifacts(*args, **kwargs):
    """插件间 API：准备 Runner 产出物上传。"""
    from .services.artifact_delivery import api_prepare_runner_artifacts
    return api_prepare_runner_artifacts(*args, **kwargs)


@plugin_api(name="training.artifacts.accept_manifest")
def _api_accept_runner_artifacts(*args, **kwargs):
    """插件间 API：接受 Runner 产出物清单。"""
    from .services.artifact_delivery import api_accept_runner_artifact_manifest
    return api_accept_runner_artifact_manifest(*args, **kwargs)


@plugin_api(name="training.artifacts.push_chunk", bulk_request={
    "callers": ["training-runner-venv", "training-runner-docker"],
    "body_field": "body_b64",
    "fields": ["job_id", "exec_handle_id", "node_uuid", "transfer_id", "index", "offset", "chunk_sha256", "body_b64"],
    "max_raw_bytes": 524288, "max_serialized_bytes": 750000,
})
def _api_push_runner_artifact_chunk(*args, **kwargs):
    """插件间 API：分块推送 Runner 产出物。"""
    from .services.artifact_delivery import api_push_runner_artifact_chunk
    return api_push_runner_artifact_chunk(*args, **kwargs)


@plugin_api(name="training.artifacts.finish")
def _api_finish_runner_artifacts(*args, **kwargs):
    """插件间 API：完成 Runner 产出物交付。"""
    from .services.artifact_delivery import api_finish_runner_artifacts
    return api_finish_runner_artifacts(*args, **kwargs)


@plugin_api(name="training.artifacts.recover")
def _api_runner_artifact_recovery():
    """插件间 API：恢复 Runner 产出物交付。"""
    from .services.artifact_delivery import api_runner_artifact_recovery
    return api_runner_artifact_recovery()


@plugin_api(name="training.artifacts.cleanup_done")
def _api_runner_artifact_cleanup_done(*args, **kwargs):
    """插件间 API：确认 Runner 产出物清理完成。"""
    from .services.artifact_delivery import api_runner_artifact_cleanup_done
    return api_runner_artifact_cleanup_done(*args, **kwargs)

@plugin_api(name="training.runner.execution.list_active")
def _api_runner_execution_list_active(*args: object, **kwargs: object) -> dict[str, object]:
    """插件间 API：列出活跃 Runner 执行。"""
    from .services.tracking import api_list_active_runner_executions

    return api_list_active_runner_executions(*args, **kwargs)


@plugin_api(name="training.logs.commit_frame")
def _api_runner_log_commit_frame(*args: object, **kwargs: object) -> dict[str, object]:
    """插件间 API：提交可靠日志帧。"""
    from .services.reliable_logs import api_commit_reliable_frame
    return api_commit_reliable_frame(*args, **kwargs)


@plugin_api(name="training.logs.commit_batch")
def _api_runner_log_commit_batch(*args: object, **kwargs: object) -> dict[str,object]:
    from .services.reliable_logs import api_commit_reliable_batch
    return api_commit_reliable_batch(*args,**kwargs)


@plugin_api(name="training.logs.commit_gap")
def _api_runner_log_commit_gap(*args: object, **kwargs: object) -> dict[str,object]:
    from .services.reliable_logs import api_commit_reliable_gap
    return api_commit_reliable_gap(*args,**kwargs)


@plugin_api(name="training.logs.open_reliable_output")
def _api_runner_log_open_output(*args: object, **kwargs: object) -> dict[str, object]:
    """插件间 API：打开可靠输出流。"""
    from .services.reliable_logs import api_open_reliable_output
    return api_open_reliable_output(*args, **kwargs)


@plugin_api(name="training.logs.existing_output_scope")
def _api_runner_existing_output_scope(*args: object, **kwargs: object) -> dict[str, object]:
    """插件间 API：查询已有可靠输出范围。"""
    from .services.reliable_logs import api_existing_output_scope
    return api_existing_output_scope(*args, **kwargs)

@plugin_api(name="training.logs.output_scope")
def _api_runner_log_output_scope(*args: object, **kwargs: object) -> dict[str, object]:
    """插件间 API：查询可靠输出范围。"""
    from .services.reliable_logs import api_reliable_output_scope
    return api_reliable_output_scope(*args, **kwargs)


@plugin_api(name="training.logs.seal_output")
def _api_runner_log_seal_output(*args: object, **kwargs: object) -> dict[str, object]:
    """插件间 API：封板可靠输出。"""
    from .services.reliable_logs import api_seal_reliable_output
    return api_seal_reliable_output(*args, **kwargs)


@plugin_api(name="training.logs.resume_offsets")
def _api_runner_log_resume_offsets(*args: object, **kwargs: object) -> dict[str, int]:
    """插件间 API：查询日志断点续传偏移。"""
    from .services.log_ingest import api_runner_log_resume_offsets
    return api_runner_log_resume_offsets(*args, **kwargs)


@plugin_api(name="training.runner.execution.get")
def _api_runner_execution_get(*args: object, **kwargs: object) -> dict[str, object] | None:
    """插件间 API：查询单个 Runner 执行。"""
    from .services.tracking import api_get_runner_execution

    return api_get_runner_execution(*args, **kwargs)

@plugin_api(name="training.tracking.flush")
def _api_tracking_flush(*args: object, **kwargs: object) -> dict[str, object]:
    """写入用户态 TrackingRun 的幂等批次。"""

    from .services.tracking import api_flush_run
    return api_flush_run(*args, **kwargs)

@plugin_api(name="training.tracking.issue_token")
def _api_tracking_issue_token(*args: object, **kwargs: object) -> dict[str, object]:
    """为 TrackingRun 签发短期最小权限写入 token。"""

    from .services.tracking import api_issue_tracking_token
    return api_issue_tracking_token(*args, **kwargs)

@plugin_api(name="training.tracking.ingest")
def _api_tracking_ingest(*args: object, **kwargs: object) -> dict[str, object]:
    """使用短期 tracking token 写入 SDK 批次。"""

    from .services.tracking import api_ingest_batch_with_token
    return api_ingest_batch_with_token(*args, **kwargs)

@plugin_api(name="training.logs.store_chunk")
def _api_store_runner_log_chunk(*args: object, **kwargs: object) -> dict[str, object]:
    """把 Runner 日志分块写入 training-core 自有对象命名空间。"""

    from .services.log_ingest import api_store_runner_log_chunk
    return api_store_runner_log_chunk(*args, **kwargs)


@plugin_hook(name="training.scheduler.gpu.allocated")
def _hook_gpu_allocated(*args, **kwargs):
    """插件 Hook：消费调度器 GPU 分配事件。"""
    from .services.scheduler_hooks import on_gpu_allocated
    return on_gpu_allocated(*args, **kwargs)

@plugin_hook(name="training.scheduler.job.dispatched")
def _hook_job_dispatched(*args, **kwargs):
    """插件 Hook：消费调度器任务派发事件。"""
    from .services.scheduler_hooks import on_job_dispatched
    return on_job_dispatched(*args, **kwargs)

@event(name="training.job.state_changed")
def _event_training_job_state_changed(value):
    """事件订阅：训练任务状态变化通知。"""
    from .services.notifications import on_training_event
    return on_training_event("training.job.state_changed", value)


@event(name="training.job.settled")
def _event_training_job_settled(value):
    """事件订阅：任务结算，触发归档并发送通知。"""
    from .services.notifications import on_training_event
    from .services.archival import on_job_settled
    on_job_settled(value)
    return on_training_event("training.job.settled", value)


@event(name="training.job.diagnosis.updated")
def _event_training_job_diagnosis_updated(value):
    """事件订阅：任务失败诊断更新通知。"""
    from .services.notifications import on_training_event
    return on_training_event("training.job.diagnosis.updated", value)


@event(name="training.job.auto_retry_exhausted")
def _event_training_job_auto_retry_exhausted(value):
    """事件订阅：自动重试耗尽通知。"""
    from .services.notifications import on_training_event
    return on_training_event("training.job.auto_retry_exhausted", value)


@event(name="training.scheduler.queue.wait_overdue")
def _event_training_scheduler_queue_wait_overdue(value):
    """事件订阅：调度队列等待超期通知。"""
    from .services.notifications import on_training_event
    return on_training_event("training.scheduler.queue.wait_overdue", value)


@event(name="training.scheduler.gang.scheduling_failed")
def _event_training_scheduler_gang_scheduling_failed(value):
    """事件订阅：Gang 调度失败通知。"""
    from .services.notifications import on_training_event
    return on_training_event("training.scheduler.gang.scheduling_failed", value)


@event(name="training.scheduler.gpu.low_utilization")
def _event_training_scheduler_gpu_low_utilization(value):
    """事件订阅：GPU 低利用率告警。"""
    from .services.notifications import on_training_event
    return on_training_event("training.scheduler.gpu.low_utilization", value)


@event(name="training.scheduler.gpu.low_utilization_recovered")
def _event_training_scheduler_gpu_low_utilization_recovered(value):
    """事件订阅：GPU 低利用率恢复通知。"""
    from .services.notifications import on_training_event
    return on_training_event("training.scheduler.gpu.low_utilization_recovered", value)


@event(name="training.scheduler.gpu_device.state_changed")
def _event_training_scheduler_gpu_device_state_changed(value):
    """事件订阅：GPU 设备状态变化通知。"""
    from .services.notifications import on_training_event
    return on_training_event("training.scheduler.gpu_device.state_changed", value)


@event(name="training.scheduler.job.completed")
def _event_job_completed(value):
    """事件订阅：任务完成，转交调度器终态处理。"""
    from .services.scheduler_hooks import on_job_terminal
    return on_job_terminal(value)


@event(name="training.scheduler.job.failed")
def _event_job_failed(value):
    """事件订阅：任务失败，转交调度器终态处理。"""
    from .services.scheduler_hooks import on_job_terminal
    return on_job_terminal(value)

@plugin_hook(name="training.scheduler.job.cancel_requested")
def _hook_job_cancel_requested(*args, **kwargs):
    """消费调度器发出的取消请求事件，推进关联的流水线步骤。"""
    from .services.scheduler_hooks import on_job_cancelled
    return on_job_cancelled(*args, **kwargs)

@plugin_hook(name="runner.exec.state_changed")
def _hook_runner_state_changed(*args, **kwargs):
    """插件 Hook：消费 Runner 执行状态变化。"""
    from .services.scheduler_hooks import on_runner_state_changed
    return on_runner_state_changed(*args, **kwargs)

@event(name="runner.cleanup.completed")
def _evt_verified_runner_cleanup_completed(value):
    """事件订阅：已验证 Runner 清理完成。"""
    from .services.scheduler_hooks import on_verified_runner_cleanup
    return on_verified_runner_cleanup(value)


@event(name="runner.cleanup.failed")
def _evt_verified_runner_cleanup_failed(value):
    """事件订阅：已验证 Runner 清理失败。"""
    from .services.scheduler_hooks import on_verified_runner_cleanup
    return on_verified_runner_cleanup(value)

@plugin_hook(name="runner.cleanup.completed")
def _hook_runner_cleanup_completed(*args: object, **kwargs: object) -> dict[str, bool]:
    """消费 Runner 清理成功事件，并写入训练可观测性 outbox。"""
    from .services.scheduler_hooks import on_runner_cleanup_completed
    return on_runner_cleanup_completed(*args, **kwargs)

@plugin_hook(name="runner.cleanup.failed")
def _hook_runner_cleanup_failed(*args: object, **kwargs: object) -> dict[str, bool]:
    """消费 Runner 清理失败事件，并写入训练可观测性 outbox。"""
    from .services.scheduler_hooks import on_runner_cleanup_failed
    return on_runner_cleanup_failed(*args, **kwargs)

@event(name="training.project.member.added")
@event(name="training.project.member.role_changed")
@event(name="training.project.member.removed")
@event(name="training.project.deleted")
def _evt_native_scm_membership(event):
    """事件订阅：项目成员与删除事件同步原生 SCM 成员。"""
    from .services.managed_native_repository import membership_event
    return membership_event(event)


@event(name="training.project.created")
def _evt_project_created(*args, **kwargs):
    """消费项目创建事件，为新项目自动开通代码仓库。

    仓库属于项目基础设施，用户不手动新建；事件由 Outbox 在创建事务提交后
    发布，因此处理方不在写事务内，可以安全入队 Worker。
    """
    from .services.auto_repository import on_project_created
    return on_project_created(*args, **kwargs)


@event(name="runner.exec.heartbeat")
def _evt_runner_heartbeat(*args, **kwargs):
    """消费 Runner 心跳事件，把资源样本转交 Worker 落库。

    心跳由 Runner 作为全局事件发布，必须用 `@event` 订阅；`@plugin_hook`
    只能被显式触发，收不到事件总线上的心跳。
    """
    from .services.scheduler_hooks import on_runner_heartbeat
    return on_runner_heartbeat(*args, **kwargs)

@plugin_hook(name="approval.decision")
def _hook_approval_decision(*args, **kwargs):
    """插件 Hook：消费审批决策事件。"""
    from .services.scheduler_hooks import on_approval_decision
    return on_approval_decision(*args, **kwargs)


@event(name="runner.exec.artifact_ready")
def _evt_artifact_ready(*args, **kwargs):
    """事件订阅：Runner 产出物就绪。"""
    from .services.artifacts import on_runner_artifact_ready
    return on_runner_artifact_ready(*args, **kwargs)

@event(name="runner.exec.log_chunk")
def _evt_log_chunk(*args, **kwargs):
    """事件订阅：Runner 日志分块入库。"""
    from .services.log_ingest import on_runner_log_chunk
    return on_runner_log_chunk(*args, **kwargs)


# 审计动作（audit_actions）：纯声明，无业务逻辑
@audit_action(action="training.project.agent_threshold.updated", module="TrainingProjects")
def _audit_project_agent_threshold_updated():
    """声明审计动作：项目 Agent 阈值更新。"""
    pass


@audit_action(action="training.project.created", module="TrainingProjects")
def _audit_project_created():
    """声明审计动作：项目创建。"""
    pass

@audit_action(action='training.code_repository.file_committed', module='TrainingProjects')
def _audit_code_repository_file_committed():
    """声明审计动作：代码仓库文件提交。"""
    pass

@audit_action(action='training.code_repository.requested', module='TrainingProjects')
def _audit_code_repository_requested():
    """声明审计动作：代码仓库申请。"""
    pass

@audit_action(action='training.code_snapshot.source_changed', module='TrainingProjects')
def _audit_code_snapshot_source_changed():
    """声明审计动作：代码快照来源变更。"""
    pass

@audit_action(action='training.code_repository.provisioned', module='TrainingProjects')
def _audit_code_repository_provisioned():
    """声明审计动作：代码仓库开通。"""
    pass

@audit_action(action='training.code_repository.ready', module='TrainingProjects')
def _audit_code_repository_ready():
    """声明审计动作：代码仓库就绪。"""
    pass

@audit_action(action='training.code_repository.failed', module='TrainingProjects')
def _audit_code_repository_failed():
    """声明审计动作：代码仓库失败。"""
    pass

@audit_action(action='training.code_repository.retry_requested', module='TrainingProjects')
def _audit_code_repository_retry_requested():
    """声明审计动作：代码仓库重试申请。"""
    pass

@audit_action(action="training.project.deleted", module="TrainingProjects")
def _audit_project_deleted():
    """声明审计动作：项目删除。"""
    pass

@audit_action(action="training.project.member.added", module="TrainingProjects")
def _audit_member_added():
    """声明审计动作：项目成员添加。"""
    pass

@audit_action(action="training.project.member.removed", module="TrainingProjects")
def _audit_member_removed():
    """声明审计动作：项目成员移除。"""
    pass

@audit_action(action="training.project.member.role_changed", module="TrainingProjects")
def _audit_member_role_changed():
    """声明审计动作：项目成员角色变更。"""
    pass

@audit_action(action="training.project.pool.update", module="TrainingProjects")
def _audit_pool_update():
    """声明审计动作：项目资源池更新。"""
    pass

@audit_action(action="training.project.resource_pool.update", module="TrainingProjects")
def _audit_resource_pool_update():
    """声明审计动作：项目资源池配置更新。"""
    pass

@audit_action(action="training.project.budget_source_transferred", module="TrainingProjects")
def _audit_budget_transferred():
    """声明审计动作：项目预算来源转移。"""
    pass

@audit_action(action="core.outbox.dead_letter_detected", module="TrainingCore")
def _audit_outbox_dead_letter():
    """声明审计动作：Outbox 死信检测。"""
    pass

@audit_action(action="core.outbox.replayed", module="TrainingCore")
def _audit_outbox_replayed():
    """声明审计动作：Outbox 事件重放。"""
    pass

@audit_action(action="training.secret.created", module="TrainingSecrets")
def _audit_secret_created():
    """声明审计动作：项目 Secret 创建。"""
    pass

@audit_action(action="training.secret.updated", module="TrainingSecrets")
def _audit_secret_updated():
    """声明审计动作：项目 Secret 更新。"""
    pass

@audit_action(action="training.secret.rotated", module="TrainingSecrets")
def _audit_secret_rotated():
    """声明审计动作：项目 Secret 轮换。"""
    pass

@audit_action(action="training.secret.deleted", module="TrainingSecrets")
def _audit_secret_deleted():
    """声明审计动作：项目 Secret 删除。"""
    pass

@audit_action(action="training.secret.used", module="TrainingSecrets")
def _audit_secret_used():
    """声明审计动作：项目 Secret 使用。"""
    pass

@audit_action(action="training.webhook.created", module="TrainingWebhooks")
def _audit_webhook_created():
    """声明审计动作：Webhook 订阅创建。"""
    pass

@audit_action(action="training.webhook.updated", module="TrainingWebhooks")
def _audit_webhook_updated():
    """声明审计动作：Webhook 订阅更新。"""
    pass

@audit_action(action="training.webhook.deleted", module="TrainingWebhooks")
def _audit_webhook_deleted():
    """声明审计动作：Webhook 订阅删除。"""
    pass

@audit_action(action="training.pipeline.created", module="TrainingPipelines")
def _audit_pipeline_created():
    """声明审计动作：流水线创建。"""
    pass

@audit_action(action="training.pipeline.updated", module="TrainingPipelines")
def _audit_pipeline_updated():
    """声明审计动作：流水线更新。"""
    pass

@audit_action(action="training.pipeline.deleted", module="TrainingPipelines")
def _audit_pipeline_deleted():
    """声明审计动作：流水线删除。"""
    pass

@audit_action(action="training.pipeline.run_started", module="TrainingPipelines")
def _audit_pipeline_run_started():
    """声明审计动作：流水线运行开始。"""
    pass

@audit_action(action="training.pipeline.run_completed", module="TrainingPipelines")
def _audit_pipeline_run_completed():
    """声明审计动作：流水线运行完成。"""
    pass

@audit_action(action="training.pipeline.run_failed", module="TrainingPipelines")
def _audit_pipeline_run_failed():
    """声明审计动作：流水线运行失败。"""
    pass

@audit_action(action="training.pipeline.run_cancelled", module="TrainingPipelines")
def _audit_pipeline_run_cancelled():
    """声明审计动作：流水线运行取消。"""
    pass

@audit_action(action="training.tensorboard.session.created", module="TrainingTensorBoard")
def _audit_tb_session_created():
    """声明审计动作：TensorBoard 会话创建。"""
    pass

@audit_action(action="training.tensorboard.session.stopped", module="TrainingTensorBoard")
def _audit_tb_session_stopped():
    """声明审计动作：TensorBoard 会话停止。"""
    pass

@audit_action(action="training.tensorboard.session.accessed", module="TrainingTensorBoard")
def _audit_tb_session_accessed():
    """声明审计动作：TensorBoard 会话访问。"""
    pass

@audit_action(action="training.tensorboard.session.extended", module="TrainingTensorBoard")
def _audit_tb_session_extended():
    """声明审计动作：TensorBoard 会话延期。"""
    pass

@audit_action(action="training.report.generated", module="TrainingReports")
def _audit_report_generated():
    """声明审计动作：实验报告生成。"""
    pass

@audit_action(action="training.report.deleted", module="TrainingReports")
def _audit_report_deleted():
    """声明审计动作：实验报告删除。"""
    pass

@audit_action(action="training.run.saved_view.created", module="TrainingRunSearch")
def _audit_saved_view_created():
    """声明审计动作：运行搜索保存视图创建。"""
    pass

@audit_action(action="training.run.saved_view.updated", module="TrainingRunSearch")
def _audit_saved_view_updated():
    """声明审计动作：运行搜索保存视图更新。"""
    pass

@audit_action(action="training.run.saved_view.deleted", module="TrainingRunSearch")
def _audit_saved_view_deleted():
    """声明审计动作：运行搜索保存视图删除。"""
    pass

@audit_action(action="training.run.comparison_set.created", module="TrainingRunSearch")
def _audit_comparison_set_created():
    """声明审计动作：运行对比集创建。"""
    pass

@audit_action(action="training.run.comparison_set.updated", module="TrainingRunSearch")
def _audit_comparison_set_updated():
    """声明审计动作：运行对比集更新。"""
    pass

@audit_action(action="training.run.comparison_set.deleted", module="TrainingRunSearch")
def _audit_comparison_set_deleted():
    """声明审计动作：运行对比集删除。"""
    pass

@audit_action(action="training.model.registered_model.created", module="TrainingModelRegistry")
def _audit_registered_model_created():
    """声明审计动作：注册模型创建。"""
    pass

@audit_action(action="training.model.registered_model.updated", module="TrainingModelRegistry")
def _audit_registered_model_updated():
    """声明审计动作：注册模型更新。"""
    pass

@audit_action(action="training.model.registered_model.deleted", module="TrainingModelRegistry")
def _audit_registered_model_deleted():
    """声明审计动作：注册模型删除。"""
    pass

@audit_action(action="training.model.version.created", module="TrainingModelRegistry")
def _audit_registry_version_created():
    """声明审计动作：注册模型版本创建。"""
    pass

@audit_action(action="training.model.version.stage_transitioned", module="TrainingModelRegistry")
def _audit_version_stage_transitioned():
    """声明审计动作：注册模型版本阶段流转。"""
    pass

@audit_action(action="training.model.alias.set", module="TrainingModelRegistry")
def _audit_alias_set():
    """声明审计动作：模型别名设置。"""
    pass

@audit_action(action="training.model.alias.deleted", module="TrainingModelRegistry")
def _audit_alias_deleted():
    """声明审计动作：模型别名删除。"""
    pass

@audit_action(action="training.model.signature.set", module="TrainingModelRegistry")
def _audit_signature_set():
    """声明审计动作：模型签名设置。"""
    pass

@audit_action(action="training.model.card.set", module="TrainingModelRegistry")
def _audit_card_set():
    """声明审计动作：模型卡片设置。"""
    pass

@audit_action(action="training.model.promotion.approved", module="TrainingModelRegistry")
def _audit_promotion_approved():
    """声明审计动作：模型晋级申请批准。"""
    pass

@audit_action(action="training.model.promotion.rejected", module="TrainingModelRegistry")
def _audit_promotion_rejected():
    """声明审计动作：模型晋级申请拒绝。"""
    pass

@audit_action(action="training.hpo.study.created", module="TrainingHpo")
def _audit_hpo_study_created():
    """声明审计动作：HPO 研究创建。"""
    pass

@audit_action(action="training.hpo.study.started", module="TrainingHpo")
def _audit_hpo_study_started():
    """声明审计动作：HPO 研究启动。"""
    pass

@audit_action(action="training.hpo.study.paused", module="TrainingHpo")
def _audit_hpo_study_paused():
    """声明审计动作：HPO 研究暂停。"""
    pass

@audit_action(action="training.hpo.study.cancelled", module="TrainingHpo")
def _audit_hpo_study_cancelled():
    """声明审计动作：HPO 研究取消。"""
    pass

@audit_action(action="training.hpo.study.completed", module="TrainingHpo")
def _audit_hpo_study_completed():
    """声明审计动作：HPO 研究完成。"""
    pass

@audit_action(action="training.experiment.created", module="TrainingExperiments")
def _audit_experiment_created():
    """声明审计动作：实验创建。"""
    pass

@audit_action(action="training.experiment.deleted", module="TrainingExperiments")
def _audit_experiment_deleted():
    """声明审计动作：实验删除。"""
    pass

@audit_action(action="training.envpreset.version.created", module="TrainingEnv")
def _audit_envpreset_version_created():
    """声明审计动作：环境预设版本创建。"""
    pass

@audit_action(action="training.envpreset.deleted", module="TrainingEnv")
def _audit_envpreset_deleted():
    """声明审计动作：环境预设删除。"""
    pass

@audit_action(action="training.dataset.version.created", module="TrainingDatasets")
def _audit_dataset_version_created():
    """声明审计动作：数据集版本创建。"""
    pass

@audit_action(action="training.dataset.git_push.completed", module="TrainingDatasets")
def _audit_dataset_git_push_completed():
    """声明审计动作：数据集 Git 推送完成。"""
    pass

@audit_action(action="training.dataset.deleted", module="TrainingDatasets")
def _audit_dataset_deleted():
    """声明审计动作：数据集删除。"""
    pass

@audit_action(action="training.dataset.metadata.changed", module="TrainingDatasets")
def _audit_dataset_metadata_changed():
    """声明审计动作：数据集元数据变更。"""
    pass

# 数据治理审计动作

@audit_action(action="training.dataset.profile.built", module="TrainingDatasets")
def _audit_dataset_profile_built():
    """声明审计动作：数据集画像构建。"""
    pass

@audit_action(action="training.dataset.schema.inferred", module="TrainingDatasets")
def _audit_dataset_schema_inferred():
    """声明审计动作：数据集结构推断。"""
    pass

@audit_action(action="training.dataset.schema.set", module="TrainingDatasets")
def _audit_dataset_schema_set():
    """声明审计动作：数据集结构设置。"""
    pass

@audit_action(action="training.dataset.quality_rule.created", module="TrainingDatasets")
def _audit_dataset_quality_rule_created():
    """声明审计动作：数据集质量规则创建。"""
    pass

@audit_action(action="training.dataset.quality_rule.deleted", module="TrainingDatasets")
def _audit_dataset_quality_rule_deleted():
    """声明审计动作：数据集质量规则删除。"""
    pass

@audit_action(action="training.dataset.quality.checked", module="TrainingDatasets")
def _audit_dataset_quality_checked():
    """声明审计动作：数据集质量检查。"""
    pass

@audit_action(action="training.job.submitted", module="TrainingJobs")
def _audit_job_submitted():
    """声明审计动作：训练任务提交。"""
    pass

@audit_action(action="training.job.cancelled", module="TrainingJobs")
def _audit_job_cancelled():
    """声明审计动作：训练任务取消。"""
    pass

@audit_action(action="training.job.archived", module="TrainingJobs")
def _audit_job_archived():
    """声明审计动作：训练任务归档。"""
    pass

@audit_action(action="training.job.state_changed", module="TrainingJobs")
def _audit_job_state_changed():
    """声明审计动作：训练任务状态变化。"""
    pass

@audit_action(action="training.job.auto_retry_created", module="TrainingJobs")
def _audit_job_auto_retry_created():
    """声明审计动作：训练任务自动重试创建。"""
    pass

@audit_action(action="training.job.auto_retry_exhausted", module="TrainingJobs")
def _audit_job_auto_retry_exhausted():
    """声明审计动作：训练任务自动重试耗尽。"""
    pass

@audit_action(action="training.job.diagnosis.resolved", module="TrainingJobs")
def _audit_job_diagnosis_resolved():
    """声明审计动作：训练任务失败诊断解决。"""
    pass


@audit_action(action="training.job.cleanup.replay.requested", module="TrainingJobs")
def _audit_job_cleanup_replay_requested():
    """声明 Runner cleanup 重放请求审计动作。"""
    return None

@audit_action(action="training.tracking.run.started", module="TrainingTracking")
def _audit_tracking_run_started():
    """声明审计动作：Tracking 运行开始。"""
    pass

@audit_action(action="training.tracking.context.read", module="TrainingTracking")
def _audit_tracking_context_read():
    """声明审计动作：Tracking 上下文读取。"""
    return None

@audit_action(action="training.tracking.run.ended", module="TrainingTracking")
def _audit_tracking_run_ended():
    """声明审计动作：Tracking 运行结束。"""
    pass

@audit_action(action="training.tracking.batch.ingested", module="TrainingTracking")
def _audit_tracking_batch_ingested():
    """声明审计动作：Tracking 批次入库。"""
    pass

@audit_action(action="training.archive.completed", module="TrainingArchives")
def _audit_archive_completed():
    """声明审计动作：实验归档完成。"""
    pass

@audit_action(action="training.artifact.registered", module="TrainingArtifacts")
def _audit_artifact_registered():
    """声明审计动作：产出物登记。"""
    pass

@audit_action(action="training.job.deleted", module="TrainingJobs")
def _audit_job_deleted():
    """声明审计动作：训练任务删除。"""
    pass

@audit_action(action="training.job.storage_cleanup_requested", module="TrainingJobs")
def _audit_job_storage_cleanup():
    """声明审计动作：训练任务存储清理请求。"""
    pass

@audit_action(action="training.artifact.deleted", module="TrainingArtifacts")
def _audit_artifact_deleted():
    """声明审计动作：产出物删除。"""
    pass

@audit_action(action="training.checkpoint.marked", module="TrainingArtifacts")
def _audit_checkpoint_marked():
    """声明审计动作：Checkpoint 标记。"""
    pass

@audit_action(action="training.model.version.registered", module="TrainingModels")
def _audit_model_version_registered():
    """声明审计动作：模型版本注册。"""
    pass

@audit_action(action="training.evaluation.registered", module="TrainingModels")
def _audit_evaluation_registered():
    """声明审计动作：评估结果注册。"""
    pass

@audit_action(action="training.user_pool.updated", module="TrainingPools")
def _audit_user_pool_updated():
    """声明审计动作：用户资源池更新。"""
    pass

@audit_action(action="training.user_pool.cycle_reset", module="TrainingPools")
def _audit_user_pool_cycle_reset():
    """声明审计动作：用户资源池周期重置。"""
    pass

@audit_action(action="training.project.over_committed", module="TrainingProjects")
def _audit_over_committed():
    """声明审计动作：项目超额承诺。"""
    pass

@audit_action(action="training.project.over_commit_cleared", module="TrainingProjects")
def _audit_over_commit_cleared():
    """声明审计动作：项目超额承诺清除。"""
    pass

@audit_action(action="training.job.settled", module="TrainingJobs")
def _audit_job_settled():
    """声明审计动作：训练任务结算。"""
    pass


@frontend_component(
    component_type="dashboard",
    name="PersonalQuotaCard",
    entry="HostSlots/PersonalQuotaCard.vue",
    frontend_version="personal-quota-dashboard-v1",
    title="个人额度",
    icon="mdi-gauge",
    required_permission="plugin.training-core.project.read",
    props={"embedded": True},
    dashboard={
        "moduleType": "plugin.training-core.personal-quota",
        "default_hidden": True,
        "category": "plugin",
        "color": "primary",
        "minW": 4, "minH": 4,
        "defaultW": 6, "defaultH": 4,
        "maxW": 12, "maxH": 8,
        "displayModes": [{"mode": "card", "label": "卡片", "icon": "mdi-card-text-outline"}],
    },
)
def _fe_personal_quota_dashboard():
    """声明前端组件：个人额度仪表盘卡片。"""
    pass


@frontend_component(component_type="page", name="TrainingProjectsList", entry="TrainingProjectsList.vue", frontend_version="project-list-v7-resource-pool-multi", route="/plugins/training-core/projects", menu_title="训练项目", menu_title_key="navigation.training.projects", menu_icon="mdi-rocket-launch", menu_order=70, required_permission="plugin.training-core.project.read", frontend_dependencies=["vue-router"], menu_section="training", menu_parent="training-core", menu_parent_title="训练管理", menu_parent_title_key="navigation.training.operations", menu_parent_icon="mdi-rocket-launch", menu_parent_order=70)
def _fe_projects_list():
    """声明前端组件：训练项目列表页。"""
    pass

@frontend_component(component_type="page", name="TrainingProjectDetail", entry="TrainingProjectDetail.vue", frontend_version="project-detail-v11-resource-pool-multi", route="/plugins/training-core/projects/:projectId", menu_active_route="/plugins/training-core/projects", title="项目详情", icon="mdi-folder-cog", required_permission="plugin.training-core.project.read", frontend_dependencies=["vue-router"])
def _fe_project_detail():
    """声明前端组件：项目详情页。"""
    pass

@frontend_component(component_type="page", name="TrainingExperimentDetail", entry="TrainingExperimentDetail.vue", frontend_version="experiment-diagnosis-v1", route="/plugins/training-core/experiments/:experimentId", menu_active_route="/plugins/training-core/projects", title="实验详情", icon="mdi-flask", required_permission="plugin.training-core.experiment.read", frontend_dependencies=["vue-router"])
def _fe_experiment_detail():
    """声明前端组件：实验详情页。"""
    pass

@frontend_component(component_type="page", name="TrainingJobSubmit", entry="TrainingJobSubmit.vue", frontend_version="code-source-version-v3", route="/plugins/training-core/experiments/:experimentId/jobs/submit", menu_active_route="/plugins/training-core/projects", title="提交训练任务", icon="mdi-send", required_permission="plugin.training-core.job.submit", frontend_dependencies=["vue-router"])
def _fe_job_submit():
    """声明前端组件：提交训练任务页。"""
    pass

@frontend_component(component_type="page", name="TrainingJobDetail", entry="TrainingJobDetail.vue", frontend_version="checkpoint-presentation-v12-artifact-recovery-telemetry-v2", route="/plugins/training-core/jobs/:jobId", menu_active_route="/plugins/training-core/projects", title="训练任务详情", icon="mdi-console-line", required_permission="plugin.training-core.job.read", frontend_dependencies=["vue-router"])
def _fe_job_detail():
    """声明前端组件：训练任务详情页。"""
    pass

@frontend_component(component_type="page", name="GitCredentials", entry="GitCredentials.vue", frontend_version="git-identity-v1", route="/plugins/training-core/git-credentials", menu_active_route="/plugins/training-core/projects", title="Git 访问凭据", icon="mdi-key-chain", required_permission="plugin.training-core.git.token.read", frontend_dependencies=["vue-router"])
def _fe_git_credentials():
    """声明前端组件：Git 访问凭据页。"""
    pass

@frontend_component(component_type="page", name="TrainingEnvPresetList", entry="TrainingEnvPresetList.vue", frontend_version="env-preset-view-v1", route="/plugins/training-core/projects/:projectId/env-presets", menu_active_route="/plugins/training-core/projects", title="环境预设", icon="mdi-package-variant", required_permission="plugin.training-core.env.read", frontend_dependencies=["vue-router"])
def _fe_env_preset_list():
    """声明前端组件：环境预设列表页。"""
    pass

@frontend_component(component_type="page", name="TrainingDatasetList", entry="TrainingDatasetList.vue", frontend_version="dataset-list-state-v2-catalog-surface", route="/plugins/training-core/projects/:projectId/datasets", menu_active_route="/plugins/training-core/projects", title="数据集", icon="mdi-database", required_permission="plugin.training-core.dataset.read", frontend_dependencies=["vue-router"])
def _fe_dataset_list():
    """声明前端组件：数据集列表页。"""
    pass

@frontend_component(component_type="page", name="DatasetDetail", entry="DatasetDetail.vue", route="/plugins/training-core/datasets/:datasetId", menu_active_route="/plugins/training-core/projects", title="数据集详情", icon="mdi-database", required_permission="plugin.training-core.dataset.read", frontend_dependencies=["vue-router"], frontend_version="dataset-detail-version-scope-v2")
def _fe_dataset_detail():
    """声明前端组件：数据集详情页。"""
    pass

@frontend_component(component_type="page", name="DatasetResourceExplorer", entry="DatasetResourceExplorer.vue", route="/plugins/training-core/datasets/:datasetId/resources", menu_active_route="/plugins/training-core/projects", title="数据集资源管理器", icon="mdi-folder-open-outline", required_permission="plugin.training-core.dataset.read", frontend_dependencies=["vue-router"])
def _fe_dataset_resource_explorer():
    """声明前端组件：数据集资源管理器页。"""
    pass

@frontend_component(component_type="page", name="DatasetCompare", entry="DatasetCompare.vue", route="/plugins/training-core/datasets/:datasetId/compare", menu_active_route="/plugins/training-core/projects", title="版本对比", icon="mdi-compare", required_permission="plugin.training-core.dataset.read", frontend_dependencies=["vue-router"])
def _fe_dataset_compare():
    """声明前端组件：数据集版本对比页。"""
    pass

# 数据治理与 Lineage 前端页面

@frontend_component(component_type="page", name="DatasetProfilePanel", entry="DatasetProfilePanel.vue", route="/plugins/training-core/datasets/:datasetId/versions/:versionId/profile", menu_active_route="/plugins/training-core/projects", title="数据画像", icon="mdi-chart-box-outline", required_permission="plugin.training-core.dataset.governance.read", frontend_dependencies=["vue-router"])
def _fe_dataset_profile():
    """声明前端组件：数据画像页。"""
    pass

@frontend_component(component_type="page", name="DatasetSchemaPanel", entry="DatasetSchemaPanel.vue", route="/plugins/training-core/datasets/:datasetId/versions/:versionId/schema", menu_active_route="/plugins/training-core/projects", title="数据结构", icon="mdi-file-tree-outline", required_permission="plugin.training-core.dataset.governance.read", frontend_dependencies=["vue-router"])
def _fe_dataset_schema():
    """声明前端组件：数据结构页。"""
    pass

@frontend_component(component_type="page", name="DatasetQualityRules", entry="DatasetQualityRules.vue", route="/plugins/training-core/datasets/:datasetId/quality", menu_active_route="/plugins/training-core/projects", title="质量规则", icon="mdi-shield-check", required_permission="plugin.training-core.dataset.governance.read", frontend_dependencies=["vue-router"])
def _fe_dataset_quality():
    """声明前端组件：质量规则页。"""
    pass

@frontend_component(component_type="page", name="DatasetSliceManager", entry="DatasetSliceManager.vue", route="/plugins/training-core/datasets/:datasetId/versions/:versionId/slices", menu_active_route="/plugins/training-core/projects", title="数据切片", icon="mdi-content-cut", required_permission="plugin.training-core.dataset.governance.read", frontend_dependencies=["vue-router"])
def _fe_dataset_slice():
    """声明前端组件：数据切片页。"""
    pass

@frontend_component(component_type="page", name="TrainingLineageGraph", entry="TrainingLineageGraph.vue", route="/plugins/training-core/projects/:projectId/lineage", menu_active_route="/plugins/training-core/projects", title="数据关联", icon="mdi-graph-outline", required_permission="plugin.training-core.dataset.governance.read", frontend_dependencies=["vue-router"])
def _fe_lineage_graph():
    """声明前端组件：数据关联图页。"""
    pass

@frontend_component(component_type="page", name="TrainingUserPools", entry="TrainingUserPools.vue", frontend_version="storage-quota-config-v1", route="/plugins/training-core/pools/users", menu_title="用户额度", menu_title_key="navigation.training.userQuota", menu_icon="mdi-account-cash", menu_order=97, required_permission="plugin.manage", frontend_dependencies=["vue-router"], menu_section="training", menu_parent="training-core-resources", menu_parent_title="训练资源管理", menu_parent_title_key="navigation.training.resources", menu_parent_icon="mdi-tune-vertical", menu_parent_order=97)
def _fe_user_pools():
    """声明前端组件：用户额度页。"""
    pass

@frontend_component(component_type="page", name="TrainingQueueView", entry="TrainingQueueView.vue", frontend_version="queue-presentation-v4-sse-acl", route="/plugins/training-core/queue", menu_title="调度队列", menu_title_key="navigation.training.queue", menu_icon="mdi-format-list-numbered", menu_order=71, required_permission="plugin.training-core.training.scheduler.read", frontend_dependencies=["vue-router"], menu_section="training", menu_parent="training-core", menu_parent_title="训练管理", menu_parent_title_key="navigation.training.operations", menu_parent_icon="mdi-rocket-launch", menu_parent_order=70)
def _fe_queue_view():
    """声明前端组件：调度队列页。"""
    pass

@frontend_component(component_type="page", name="TrainingAlerts", entry="TrainingAlerts.vue", frontend_version="alerts-multi-project-v3", route="/plugins/training-core/alerts", menu_title="告警中心", menu_title_key="navigation.training.alerts", menu_icon="mdi-bell-alert", menu_order=72, required_permission="plugin.training-core.project.read", frontend_dependencies=["vue-router"], menu_section="training", menu_parent="training-core", menu_parent_title="训练管理", menu_parent_title_key="navigation.training.operations", menu_parent_icon="mdi-rocket-launch", menu_parent_order=70)
def _fe_alerts():
    """声明前端组件：告警中心页。"""
    pass

@frontend_component(component_type="page", name="TrainingRunList", entry="TrainingRunList.vue", route="/plugins/training-core/experiments/:experimentId/runs", menu_active_route="/plugins/training-core/projects", title="实验记录", icon="mdi-chart-line-variant", required_permission="plugin.training-core.tracking.read", frontend_dependencies=["vue-router"])
def _fe_run_list():
    """声明前端组件：实验记录列表页。"""
    pass

@frontend_component(component_type="page", name="TrainingRunDetail", entry="TrainingRunDetail.vue", frontend_version="runner-projection-metrics-v2-grid-telemetry-v2", route="/plugins/training-core/runs/:runId", menu_active_route="/plugins/training-core/projects", title="实验记录详情", icon="mdi-chart-bell-curve", required_permission="plugin.training-core.tracking.read", frontend_dependencies=["vue-router"])
def _fe_run_detail():
    """声明前端组件：实验记录详情页。"""
    pass

@frontend_component(component_type="page", name="TrackingSdkGuide", entry="TrackingSdkGuide.vue", route="/plugins/training-core/projects/:projectId/tracking-guide", menu_active_route="/plugins/training-core/projects", title="实验追踪接入指南", icon="mdi-language-python", required_permission="plugin.training-core.tracking.read", frontend_dependencies=["vue-router"])
def _fe_sdk_guide():
    """声明前端组件：实验追踪接入指南页。"""
    pass

@frontend_component(component_type="page", name="TrainingRunSearch", entry="TrainingRunSearch.vue", route="/plugins/training-core/projects/:projectId/runs/search", menu_active_route="/plugins/training-core/projects", title="运行搜索", icon="mdi-magnify", required_permission="plugin.training-core.tracking.read", frontend_dependencies=["vue-router"])
def _fe_run_search():
    """声明前端组件：运行搜索页。"""
    pass

@frontend_component(component_type="page", name="TrainingExperimentReports", entry="TrainingExperimentReports.vue", route="/plugins/training-core/projects/:projectId/reports", menu_active_route="/plugins/training-core/projects", title="实验报告", icon="mdi-file-document-multiple", required_permission="plugin.training-core.report.read", frontend_dependencies=["vue-router"])
def _fe_reports():
    """声明前端组件：实验报告页。"""
    pass

@frontend_component(component_type="page", name="TrainingModelRegistry", entry="TrainingModelRegistry.vue", route="/plugins/training-core/projects/:projectId/models", menu_active_route="/plugins/training-core/projects", title="模型注册表", icon="mdi-archive-eye-outline", required_permission="plugin.training-core.model.read", frontend_dependencies=["vue-router"])
def _fe_model_registry():
    """声明前端组件：模型注册表页。"""
    pass

@frontend_component(component_type="page", name="TrainingHpoStudyList", entry="TrainingHpoStudyList.vue", route="/plugins/training-core/projects/:projectId/hpo", menu_active_route="/plugins/training-core/projects", title="超参搜索", icon="mdi-tune-vertical", required_permission="plugin.training-core.hpo.read", frontend_dependencies=["vue-router"])
def _fe_hpo_study_list():
    """声明前端组件：超参搜索页。"""
    pass

@frontend_component(component_type="page", name="TrainingPipelineList", entry="TrainingPipelineList.vue", route="/plugins/training-core/projects/:projectId/pipelines", menu_active_route="/plugins/training-core/projects", title="流水线", icon="mdi-sitemap", required_permission="plugin.training-core.pipeline.read", frontend_dependencies=["vue-router"])
def _fe_pipeline_list():
    """声明前端组件：流水线列表页。"""
    pass

@frontend_component(component_type="page", name="TrainingPipelineEditor", entry="TrainingPipelineEditor.vue", route="/plugins/training-core/pipelines/:pipelineId", menu_active_route="/plugins/training-core/projects", title="流水线编辑器", icon="mdi-graph", required_permission="plugin.training-core.pipeline.read", frontend_dependencies=["vue-router"])
def _fe_pipeline_editor():
    """声明前端组件：流水线编辑器页。"""
    pass

@frontend_component(component_type="page", name="TrainingPipelineRunDetail", entry="TrainingPipelineRunDetail.vue", route="/plugins/training-core/pipeline-runs/:runId", menu_active_route="/plugins/training-core/projects", title="流水线运行详情", icon="mdi-play-circle", required_permission="plugin.training-core.pipeline.read", frontend_dependencies=["vue-router"])
def _fe_pipeline_run_detail():
    """声明前端组件：流水线运行详情页。"""
    pass
