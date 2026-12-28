"""Training Workspace 域插件后端。"""

import json
import time
import uuid
from datetime import datetime, timezone
from collections.abc import Mapping

from src.plugin_sdk import Log, PluginService
from src.plugin_sdk.runtime import get_plugin

from . import hooks as _hooks  # noqa: F401
from .runtime_host import workspace_runtime_host

if str(__package__ or "").startswith("plugins."):
    from . import environment_guard


def _enqueue_operation(plugin_service, payload: dict[str, object]) -> None:
    """把工作区操作任务入队（默认队列，幂等键按操作 ID）。"""
    plugin_service.host_enqueue_task(
        "default",
        "training_workspace.operation",
        payload,
        idempotency_key=f"workspace-operation:{payload['operation_id']}",
    )


def _enqueue_runtime_renewal(plugin_service, payload: dict[str, object]) -> None:
    """把工作区 Runtime 续期任务入队（workspace-renewals 队列）。"""
    plugin_service.host_enqueue_task(
        "workspace-renewals",
        "training_workspace.runtime_renewal",
        payload,
        idempotency_key=(
            f"workspace-runtime-renewal:{payload['lease_id']}:"
            f"{payload['binding_version']}"
        ),
    )


def _enqueue_training_submission(plugin_service, payload: dict[str, object]) -> None:
    """把训练快照提交任务入队；仅转发冻结的三字段任务契约。"""
    # `create_training_submission` returns a richer operation summary for the
    # runtime event response (including its current state).  The worker
    # consumer deliberately has a smaller, frozen task contract; forwarding
    # the summary verbatim would put the extra `state` field on the queue and
    # make the real worker reject the task before it can create a snapshot.
    task = {
        key: payload[key]
        for key in ("operation_id", "workspace_id", "attempt")
    }
    plugin_service.host_enqueue_task(
        "default",
        "training_workspace.training_submission",
        task,
        idempotency_key=(
            f"workspace-training-submission:{task['operation_id']}:"
            f"{task['attempt']}"
        ),
    )


def _enqueue_image_migration(plugin_service, payload: dict[str, object]) -> None:
    """把工作区镜像迁移任务入队（默认队列）。"""
    plugin_service.host_enqueue_task(
        "default",
        "training_workspace.image_migration",
        payload,
        idempotency_key=(
            f"workspace-image-migration:{payload['workspace_id']}:"
            f"{payload['binding_version']}"
        ),
    )


def _enqueue_deploy_key_migration(
    plugin_service, payload: dict[str, object]
) -> None:
    """把工作区部署密钥迁移任务入队（按工作区合并去重）。"""
    binding_version = payload["binding_version"]
    worker_payload = {
        key: payload[key]
        for key in ("operation_id", "workspace_id", "kind", "workspace_version")
    }
    plugin_service.host_enqueue_task(
        "default",
        "training_workspace.deploy_key_migration",
        worker_payload,
        coalesce_key=f"deploy-key-migration:{payload['workspace_id']}",
        idempotency_key=(
            f"workspace-deploy-key-migration:{payload['workspace_id']}:"
            f"{binding_version}"
        ),
    )


def _enqueue_stop_notice(plugin_service, payload: dict[str, object]) -> None:
    """将 stop_notice 任务入队，由 worker 异步派发到扩展端。

    :param plugin_service: 插件服务实例。
    :param payload: 包含 workspace_id/expected_version/reason/countdown_seconds/
        idempotency_key/request_id 的字典。
    """
    plugin_service.host_enqueue_task(
        "default",
        "training_workspace.stop_notice",
        payload,
        idempotency_key=str(payload["idempotency_key"]),
    )


def _enqueue_traffic_usage(plugin_service, payload: dict[str, object]) -> None:
    """把工作区流量用量事件入队（默认队列）。"""
    plugin_service.host_enqueue_task(
        "default",
        "training_workspace.traffic_usage",
        payload,
        idempotency_key=f"workspace-traffic-usage:{payload['nonce']}",
    )


def maintenance_worker_handler(payload):
    """维护 worker：执行恢复点保留策略等周期维护。"""
    if not isinstance(payload, dict) or payload:
        raise ValueError("maintenance payload must be an empty object")
    plugin_service = get_plugin("training-workspace")
    runtime_host = workspace_runtime_host(plugin_service)
    from .services.maintenance import WorkspaceMaintenanceService
    from .services.lifecycle import WorkspaceLifecycleService
    from .repositories import WorkspaceLifecycleRepository, WorkspaceMaintenanceRepository

    data = plugin_service.ctx.data
    audit_user_id = int(plugin_service.host_get_system_audit_user_id())

    def delete_recovery_point(value):
        """删除恢复点并落审计。"""
        result = runtime_host.delete_recovery_point(value)
        plugin_service.write_audit(
            audit_user_id,
            "training.workspace.recovery.deleted",
            "TrainingWorkspace",
            json.dumps(
                {
                    "outcome": "deleted",
                    "workspace_id": str(value["workspace_id"]),
                },
                ensure_ascii=False,
                separators=(",", ":"),
                sort_keys=True,
            ),
        )
        return result

    service = WorkspaceMaintenanceService(
        WorkspaceMaintenanceRepository(data),
        lifecycle=WorkspaceLifecycleService(
            WorkspaceLifecycleRepository(data),
            lambda item: _enqueue_operation(plugin_service, item),
        ),
        dispatch_operation=lambda item: _enqueue_operation(plugin_service, item),
        dispatch_training_submission=lambda item: _enqueue_training_submission(
            plugin_service,
            item,
        ),
        dispatch_image_migration=lambda item: _enqueue_image_migration(
            plugin_service,
            item,
        ),
        dispatch_deploy_key_migration=lambda item: _enqueue_deploy_key_migration(
            plugin_service,
            item,
        ),
        dispatch_stop_notice=lambda item: _enqueue_stop_notice(
            plugin_service,
            item,
        ),
        resolve_runtime_absence=runtime_host.resolve_runtime_absence,
        delete_recovery_point=delete_recovery_point,
    )
    retention_days = int(
        plugin_service.get_setting("recovery_retention_days", 30)
    )
    keep_versions = int(
        plugin_service.get_setting("recovery_keep_versions", 3)
    )
    return service.run(
        now=datetime.now(timezone.utc),
        recovery_retention_seconds=retention_days * 86400,
        recovery_keep_versions=keep_versions,
    )


def runtime_renewal_dispatch_worker_handler(payload):
    """续期派发 worker：为到期 Runtime 生成续期任务。"""
    if not isinstance(payload, dict) or payload:
        raise ValueError("runtime renewal dispatch payload must be an empty object")
    plugin_service = get_plugin("training-workspace")
    from .services.runtime_operations import WorkspaceRuntimeRenewalDispatchService
    from .repositories import WorkspaceRuntimeOperationRepository

    count = WorkspaceRuntimeRenewalDispatchService(
        WorkspaceRuntimeOperationRepository(plugin_service.ctx.data),
        dispatch_renewal=lambda item: _enqueue_runtime_renewal(plugin_service, item),
    ).run()
    return {"renewal_enqueued": count}


def runtime_renewal_worker_handler(payload):
    """续期 worker：解析租约并向 Runtime 发起续期。"""
    if not isinstance(payload, dict):
        raise ValueError("runtime renewal payload must be an object")
    plugin_service = get_plugin("training-workspace")
    runtime_host = workspace_runtime_host(plugin_service)
    from .services.runtime_operations import WorkspaceRuntimeRenewalService
    from .repositories import WorkspaceRuntimeOperationRepository

    return WorkspaceRuntimeRenewalService(
        WorkspaceRuntimeOperationRepository(plugin_service.ctx.data),
        resolve_runtime_lease=runtime_host.resolve_runtime_lease,
        renew_runtime=runtime_host.renew_runtime,
    ).process(payload)


def image_migration_worker_handler(payload):
    """镜像迁移 worker：创建恢复点、迁移卷并审计结果。"""
    if not isinstance(payload, dict) or set(payload) != {
        "workspace_id",
        "binding_version",
    }:
        raise ValueError("image migration payload fields are invalid")
    workspace_id = payload["workspace_id"]
    binding_version = payload["binding_version"]
    if not isinstance(workspace_id, str) or not workspace_id:
        raise ValueError("image migration workspace is invalid")
    if (
        isinstance(binding_version, bool)
        or not isinstance(binding_version, int)
        or binding_version < 1
    ):
        raise ValueError("image migration binding version is invalid")
    plugin_service = get_plugin("training-workspace")
    runtime_host = workspace_runtime_host(plugin_service)
    from .services.image_migration import WorkspaceImageMigrationService
    from .repositories import WorkspaceImageMigrationRepository

    audit_user_id = int(plugin_service.host_get_system_audit_user_id())
    service = WorkspaceImageMigrationService(
        WorkspaceImageMigrationRepository(plugin_service.ctx.data),
        create_recovery_point=runtime_host.create_recovery_point,
        migrate_volume=runtime_host.migrate_volume,
        restore_recovery_point=runtime_host.restore_recovery_point,
    )
    try:
        result = service.process(
            workspace_id,
            expected_binding_version=binding_version,
        )
    except Exception:
        plugin_service.write_audit(
            audit_user_id,
            "training.workspace.template.migration_failed",
            "TrainingWorkspace",
            json.dumps(
                {
                    "binding_version": binding_version,
                    "outcome": "failed",
                    "workspace_id": workspace_id,
                },
                ensure_ascii=False,
                separators=(",", ":"),
                sort_keys=True,
            ),
        )
        raise
    plugin_service.write_audit(
        audit_user_id,
        "training.workspace.template.migrated",
        "TrainingWorkspace",
        json.dumps(
            {
                "binding_version": binding_version,
                "outcome": "applied",
                "recovery_point_id": str(
                    result["recovery_point"].get("id") or ""
                ),
                "workspace_id": workspace_id,
            },
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        ),
    )
    return result


def stop_notice_worker_handler(payload):
    """处理 stop_notice 任务：解析 lease 并派发 Runtime stop_notice。

    best-effort：派发失败写 audit 但不重试（预警失败不阻塞 reconcile）。
    """
    if not isinstance(payload, dict) or set(payload) != {
        "workspace_id",
        "project_id",
        "expected_version",
        "reason",
        "countdown_seconds",
        "idempotency_key",
        "request_id",
    }:
        raise ValueError("stop_notice payload fields are invalid")
    workspace_id = payload["workspace_id"]
    expected_version = payload["expected_version"]
    project_id = payload["project_id"]
    reason = payload["reason"]
    countdown_seconds = payload["countdown_seconds"]
    idempotency_key = payload["idempotency_key"]
    request_id = payload["request_id"]
    if not isinstance(workspace_id, str) or not workspace_id:
        raise ValueError("stop_notice workspace_id is invalid")
    if not isinstance(project_id, str) or not project_id:
        raise ValueError("stop_notice project_id is invalid")
    if (
        isinstance(expected_version, bool)
        or not isinstance(expected_version, int)
        or expected_version < 1
    ):
        raise ValueError("stop_notice expected_version is invalid")
    if reason not in {
        "user_requested",
        "idle_timeout",
        "max_runtime",
        "security_update",
        "admin_forced",
    }:
        raise ValueError("stop_notice reason is invalid")
    if (
        isinstance(countdown_seconds, bool)
        or not isinstance(countdown_seconds, int)
        or not 120 <= countdown_seconds <= 600
    ):
        raise ValueError("stop_notice countdown_seconds is invalid")
    if not isinstance(idempotency_key, str) or not idempotency_key:
        raise ValueError("stop_notice idempotency_key is invalid")
    if not isinstance(request_id, str) or not request_id:
        raise ValueError("stop_notice request_id is invalid")
    plugin_service = get_plugin("training-workspace")
    runtime_host = workspace_runtime_host(plugin_service)
    audit_user_id = int(plugin_service.host_get_system_audit_user_id())
    # 解析当前 lease 以获取 lease_id / fencing_epoch / placement_version。
    try:
        lease = runtime_host.resolve_runtime_lease(workspace_id)
    except Exception:
        lease = None
    if not isinstance(lease, Mapping):
        plugin_service.write_audit(
            audit_user_id,
            "training.workspace.stop_notice_skipped",
            "TrainingWorkspace",
            json.dumps(
                {
                    "workspace_id": workspace_id,
                    "reason": reason,
                    "outcome": "lease_unresolved",
                },
                ensure_ascii=False,
                separators=(",", ":"),
                sort_keys=True,
            ),
        )
        return {"notified": False, "workspace_id": workspace_id}
    if not lease.get("active"):
        plugin_service.write_audit(
            audit_user_id,
            "training.workspace.stop_notice_skipped",
            "TrainingWorkspace",
            json.dumps(
                {
                    "workspace_id": workspace_id,
                    "reason": reason,
                    "outcome": "lease_inactive",
                },
                ensure_ascii=False,
                separators=(",", ":"),
                sort_keys=True,
            ),
        )
        return {"notified": False, "workspace_id": workspace_id}
    if reason in {"idle_timeout", "max_runtime"}:
        # A delayed automatic warning must not be retargeted to a newer
        # workspace lifecycle or lease after activity/restart. The original
        # payload is intentionally unchanged (old queued notices remain valid).
        from .repositories.stop_notice import current_automatic_stop_notice

        try:
            current = current_automatic_stop_notice(
                plugin_service.ctx.data, workspace_id=workspace_id, project_id=project_id,
                expected_version=expected_version, reason=reason, lease=lease,
                now=datetime.now(timezone.utc),
            )
        except Exception:
            current = False
        if not current:
            plugin_service.write_audit(
                audit_user_id, "training.workspace.stop_notice_skipped", "TrainingWorkspace",
                json.dumps({"workspace_id": workspace_id, "reason": reason, "outcome": "stale_notice"},
                           ensure_ascii=False, separators=(",", ":"), sort_keys=True),
            )
            return {"notified": False, "workspace_id": workspace_id}
    request_payload = {
        "request_id": request_id,
        "idempotency_key": idempotency_key,
        "workspace_id": workspace_id,
        "lease_id": lease["lease_id"],
        "fencing_epoch": lease["fencing_epoch"],
        "placement_version": lease["placement_version"],
        "reason": reason,
        "countdown_seconds": countdown_seconds,
    }
    try:
        result = runtime_host.notify_stop_imminent(request_payload)
    except Exception as error:
        plugin_service.write_audit(
            audit_user_id,
            "training.workspace.stop_notice_failed",
            "TrainingWorkspace",
            json.dumps(
                {
                    "workspace_id": workspace_id,
                    "reason": reason,
                    "outcome": "dispatch_failed",
                    "error": type(error).__name__,
                },
                ensure_ascii=False,
                separators=(",", ":"),
                sort_keys=True,
            ),
        )
        # best-effort：不重试，避免阻塞 reconcile。
        return {"notified": False, "workspace_id": workspace_id}
    notified = bool(isinstance(result, Mapping) and result.get("notified") is True)
    plugin_service.write_audit(
        audit_user_id,
        "training.workspace.stop_notice_dispatched",
        "TrainingWorkspace",
        json.dumps(
            {
                "workspace_id": workspace_id,
                "reason": reason,
                "countdown_seconds": countdown_seconds,
                "notified": notified,
                "outcome": "delivered" if notified else "undelivered",
            },
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        ),
    )
    return {"notified": notified, "workspace_id": workspace_id}


def runtime_event_handler(payload):
    """Runtime 事件 worker：预览、流量用量、Git SSH 与运行时事件分发。"""
    if not isinstance(payload, dict):
        raise ValueError("runtime event payload must be an object")
    plugin_service = get_plugin("training-workspace")
    runtime_host = workspace_runtime_host(plugin_service)
    from .services.environment_preview import preview_runtime_event
    preview = preview_runtime_event(plugin_service, payload)
    if preview is not None:
        return preview
    if payload.get("event_type") == "traffic_usage":
        from .services.traffic_usage import parse_traffic_usage_event

        event = parse_traffic_usage_event(payload)
        _enqueue_traffic_usage(plugin_service, event)
        return {"accepted": True, "usage_id": event["nonce"]}
    from .services.runtime_events import WorkspaceRuntimeEventService
    from .services.git_ssh_auth import runtime_git_ssh_action
    from .repositories import WorkspaceRuntimeEventRepository
    from .api._helpers import capability_service, inference_service

    def admit_inference_broker(event, value):
        """只有 Agent 认证的 Broker socket 收到这个结果。

        公共工作区容器无法打开该 socket。保持解析出的 key 短暂存在，且不在响应中携带 SecretRef。
        """
        if not isinstance(value, dict) or set(value) != {
            "capability", "protocol", "model_id", "request_sha256", "stream",
        }:
            raise ValueError("inference Broker admission payload is invalid")
        capability = value["capability"]
        if not isinstance(capability, str):
            raise ValueError("inference Broker capability is invalid")
        identity = capability_service().authenticate_inference(capability)
        if (
            identity["workspace_id"] != event["workspace_id"]
            or identity["project_id"] is None
            or identity["owner_user_id"] is None
        ):
            raise ValueError("inference Broker capability binding differs")
        actor = identity["actor"]
        from .dtos import ActorContext
        if not isinstance(actor, ActorContext):
            raise ValueError("inference Broker identity is invalid")
        result = inference_service().admit_run(
            actor,
            workspace={
                "id": identity["workspace_id"],
                "project_id": identity["project_id"],
                "owner_user_id": identity["owner_user_id"],
            },
            protocol=value["protocol"],
            model_id=value["model_id"],
            request_hash=value["request_sha256"],
            idempotency_key=(
                f"agent-broker:{identity['workspace_id']}:{value['protocol']}:"
                f"{value['request_sha256']}"
            ),
        )
        relay_provider_key = result.pop("relay_provider_key", "")
        relay_base_url = result.pop("relay_base_url", "")
        if relay_provider_key:
            # 中转模式：上游 API key 明文**不出宿主**。经宿主系统服务签发
            # 绑定 (provider, user, workspace) 的会话票据，容器拿到的是
            # 短期、不可跨供应商复用的授权；前缀缓存与用量计量统一收口宿主。
            ticket_result = plugin_service.host_issue_llm_relay_ticket(
                provider_key=str(relay_provider_key),
                session_key=str(identity["workspace_id"]),
                purpose="workspace_ai",
            )
            plugin_service.write_audit(
                actor.user_id,
                "training.workspace.inference.broker_admitted",
                "WorkspaceInferenceRun",
                json.dumps(
                    {
                        "run_id": result["run_id"],
                        "workspace_id": identity["workspace_id"],
                        "model_id": result["model_id"],
                        "mode": "host_relay",
                    },
                    separators=(",", ":"),
                ),
            )
            return {
                **result,
                "base_url": str(ticket_result.relay_base_url),
                "relay": True,
                "credential": str(ticket_result.ticket),
            }

        credential_ref = result.pop("credential_ref", None)
        from urllib.parse import unquote, urlsplit
        parsed = urlsplit(str(credential_ref or ""))
        parts = tuple(unquote(part) for part in parsed.path.split("/") if part)
        if (
            parsed.scheme != "plugin-secret"
            or parsed.netloc != "training-workspace"
            or len(parts) != 2
            or parts[0] != "workspace-inference"
        ):
            raise ValueError("inference Broker credential reference is invalid")
        credential_result = plugin_service.host_resolve_secret(parts[0], parts[1])
        # Secret resolution is a public SDK capability.  The concrete result
        # type intentionally belongs to the host and must not be imported by
        # this sandboxed plugin.
        credential = str(credential_result.value or "")
        if not credential:
            raise ValueError("inference Broker credential is unavailable")
        plugin_service.write_audit(
            actor.user_id,
            "training.workspace.inference.broker_admitted",
            "WorkspaceInferenceRun",
            json.dumps(
                {"run_id": result["run_id"], "workspace_id": identity["workspace_id"], "model_id": result["model_id"]},
                separators=(",", ":"),
            ),
        )
        return {**result, "credential": credential}

    def settle_inference_broker(event, value):
        """结算 inference Broker 运行并落审计。"""
        if not isinstance(value, dict) or set(value) != {
            "run_id", "usage", "outcome",
        }:
            raise ValueError("inference Broker settlement payload is invalid")
        result = inference_service().settle_runtime_broker_run(
            workspace_id=event["workspace_id"],
            run_id=value["run_id"],
            usage=value["usage"],
            outcome=value["outcome"],
        )
        if not isinstance(result, Mapping) or result.get("state") != "settled":
            raise ValueError("inference Broker settlement result is invalid")
        plugin_service.write_audit(
            int(plugin_service.host_get_system_audit_user_id()),
            "training.workspace.inference.broker_settled",
            "WorkspaceInferenceRun",
            json.dumps(
                {"run_id": result["run_id"], "workspace_id": event["workspace_id"], "outcome": value["outcome"]},
                separators=(",", ":"),
            ),
        )
        return {"run_id": result["run_id"], "state": "settled"}

    def inference_broker_action(event, value):
        """分发 Broker action：admit 或 settle。"""
        action = event.get("payload")
        if not isinstance(action, Mapping):
            raise ValueError("inference Broker action is invalid")
        if action.get("name") == "inference_broker_admit":
            return admit_inference_broker(event, value)
        if action.get("name") == "inference_broker_settle":
            return settle_inference_broker(event, value)
        raise ValueError("inference Broker action is invalid")

    def extension_receipt(event, value):
        """应用扩展回执：对账并返回清单状态。"""
        if not isinstance(value, Mapping) or set(value) != {"receipt"}:
            raise ValueError("workspace extension receipt payload is invalid")
        from .repositories.inference import WorkspaceInferenceRepository
        from .services.extension_reconcile import WorkspaceExtensionReconcileService

        result = WorkspaceExtensionReconcileService(
            WorkspaceInferenceRepository(plugin_service.ctx.data),
            read=plugin_service.host_storage_read,
            write=plugin_service.host_storage_write,
            resolve_secret=plugin_service.host_resolve_secret,
        ).apply_receipt(value["receipt"], workspace_id=event["workspace_id"])
        return {"state": result["state"], "manifest_revision": result["manifest_revision"], "installations": result["installations"]}

    def invoke_training(api, actor, value):
        """经宿主委托调用 training-core plugin_api。"""
        purpose = f"workspace-runtime:{payload['workspace_id']}:{api}"
        lease = plugin_service.host_issue_invocation_delegation(
            caller_plugin_id="training-workspace", target_plugin_id="training-core",
            api_name=api, final_user_id=actor["user_id"], project_ids=(value["project_id"],),
            purpose=purpose, expires_at=int(time.time()) + 60,
        )
        return plugin_service.call_plugin_api_delegated(
            "training-core", api, lease.reference, purpose, actor, **value,
        )

    def native_stop_action(event, name, value):
        """处理原生停止 action：先持久化停止意图再派发。"""
        from .repositories import WorkspaceLifecycleRepository
        from .services.lifecycle import WorkspaceLifecycleService
        from .services.stop_intent import WorkspaceStopIntentService
        from .services.runtime_self_stop import WorkspaceNativeStopService
        from .services.code_access import require_code_access

        data = plugin_service.ctx.data
        repository = WorkspaceLifecycleRepository(data)
        # The stop is durable before the ACK. Short dispatch delay gives the authenticated IDE response
        # a chance to travel back before its container is shut down; the original Worker still owns stop.
        lifecycle = WorkspaceLifecycleService(repository,
            lambda item: plugin_service.host_enqueue_task('default', 'training_workspace.operation', item,
                idempotency_key=f"workspace-operation:{item['operation_id']}", delay_seconds=2))
        intents = WorkspaceStopIntentService(repository, cache=plugin_service.ctx.cache.namespace('stop_intents'),
            resolve_lease=runtime_host.resolve_runtime_lease, resolve_usage_lease=runtime_host.resolve_runtime_usage_lease)
        return WorkspaceNativeStopService(WorkspaceRuntimeEventRepository(data), lifecycle=lifecycle, intents=intents,
            require_code_access=lambda project, user: require_code_access(plugin_service, project, user)).handle(event, name, value)

    return WorkspaceRuntimeEventService(
        WorkspaceRuntimeEventRepository(plugin_service.ctx.data),
        resolve_runtime_lease=runtime_host.resolve_runtime_lease,
        resolve_runtime_usage_lease=runtime_host.resolve_runtime_usage_lease,
        training_read=lambda actor, value: invoke_training("training.workspace.read", actor, value),
        prepare_code_upload=lambda actor, value: invoke_training("training.code_upload.prepare", actor, value),
        complete_code_upload=lambda actor, value: invoke_training("training.code_upload.complete", actor, value),
        dispatch_training_submission=lambda item: _enqueue_training_submission(
            plugin_service,
            item,
        ),
        inference_broker_action=inference_broker_action,
        extension_receipt=extension_receipt,
        git_ssh_action=lambda event, context, value: runtime_git_ssh_action(plugin_service, event, context, value),
        storage_accounting=_storage_accounting_service(plugin_service),
        native_stop_action=native_stop_action,
        dispatch_recovery_measurement=lambda event, result: _dispatch_recovery_measurement(plugin_service, event, result),
    ).handle(payload)


def traffic_usage_worker_handler(payload):
    """流量用量 worker：入账用量并在触发阈值时告警。"""
    if not isinstance(payload, dict):
        raise ValueError("traffic usage payload must be an object")
    plugin_service = get_plugin("training-workspace")
    from .repositories import WorkspaceTrafficUsageRepository
    from .services.traffic_usage import WorkspaceTrafficUsageService, claim_traffic_warning
    from datetime import datetime, timezone

    result = WorkspaceTrafficUsageService(
        WorkspaceTrafficUsageRepository(plugin_service.ctx.data),
        ingress_gib_cost_microunits=int(
            plugin_service.get_setting(
                "traffic_ingress_gib_cost_microunits",
                0,
            )
        ),
        egress_gib_cost_microunits=int(
            plugin_service.get_setting(
                "traffic_egress_gib_cost_microunits",
                0,
            )
        ),
    ).ingest(payload)
    if not result["alert"]:
        return result
    cache = plugin_service.ctx.cache.namespace("traffic_alerts")
    claim = claim_traffic_warning(cache, payload, now_ms=int(datetime.now(timezone.utc).timestamp() * 1000))
    result["alert"] = claim is not None
    if claim is None:
        return result
    kind, cooldown = claim
    if kind == "traffic_limited":
        title = "工作区访问触发限流"
        message = "部分请求或新连接已被拒绝。请减少并发访问，稍后重试。"
    else:
        title = "工作区连接持续异常"
        message = "连接或传输异常已持续至少 3 分钟。若编辑器无法使用，请检查网络和工作区状态。"
    content = json.dumps({
        "outcome": kind,
        "project_id": result["project_id"],
        "usage_id": result["usage_id"],
        "workspace_id": result["workspace_id"],
    }, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    try:
        plugin_service.write_audit(
            int(plugin_service.host_get_system_audit_user_id()),
            f"training.workspace.{kind}", "TrainingWorkspace", content,
        )
        plugin_service.host_send_notification([int(result["owner_user_id"])], title, message, "warning")
    except Exception:
        cache.delete(key=cooldown)
        raise
    return result


def _storage_governance_service(plugin_service):
    """装配存储治理服务（生命周期联动与通知）。"""
    from .repositories import (
        WorkspaceLifecycleRepository,
        WorkspaceStorageGovernanceRepository,
    )
    from .services.lifecycle import WorkspaceLifecycleService
    from .services.storage_governance import WorkspaceStorageGovernanceService

    data = plugin_service.ctx.data
    return WorkspaceStorageGovernanceService(
        WorkspaceStorageGovernanceRepository(data),
        lifecycle=WorkspaceLifecycleService(
            WorkspaceLifecycleRepository(data),
            lambda item: _enqueue_operation(plugin_service, item),
        ),
        send_notification=plugin_service.host_send_notification,
        write_audit=lambda user_id, content: plugin_service.write_audit(
            user_id,
            "training.workspace.storage_over_limit",
            "TrainingWorkspace",
            content,
        ),
    )



def storage_governance_worker_handler(payload):
    """存储治理 worker：执行周期治理任务。"""
    if not isinstance(payload, dict) or payload:
        raise ValueError("storage governance payload must be an empty object")
    return _storage_governance_service(get_plugin("training-workspace")).run()


def _enqueue_recovery_probe(plugin_service, workspace_id, *, event=None, operation_id=None):
    """把存储恢复探测任务入队（幂等键含租约与代）。"""
    from .repositories import WorkspaceStorageGovernanceRepository
    probe = WorkspaceStorageGovernanceRepository(plugin_service.ctx.data).recovery_probe_identity(workspace_id=workspace_id)
    if probe is None:
        return
    if event is not None and (any(probe[key] != event[key] for key in ("workspace_id", "lease_id", "placement_version"))
            or probe["generation"] != event["payload"]["generation"]):
        return
    if operation_id is not None and probe["start_operation_id"] != operation_id:
        return
    key = f"ws-recovery:{workspace_id}:{probe['lease_id']}:{probe['generation']}"
    plugin_service.host_enqueue_task("default", "training_workspace.storage_recovery_probe", probe,
                                     idempotency_key=key, coalesce_key=key)


def _current_recovery_usage(plugin_service, workspace_id):
    """返回当前待投递的恢复用量身份与版本。"""
    from src.plugin_sdk.data import RecordKey
    from .repositories import WorkspaceAccessRepository
    data = plugin_service.ctx.data
    row = data.repository("Workspace").get(key=RecordKey(workspace_id))
    if row is None or row.fields.get("state") != "stopped":
        return None
    facts = WorkspaceAccessRepository(data).current_recovery_restart_usage(workspace_id=workspace_id,
        project_id=row.fields["project_id"], owner_user_id=row.fields["owner_user_id"], expected_version=row.version)
    if facts is None or facts["delivered"]:
        return None
    identity = {key: facts[key] for key in ("workspace_id", "stop_operation_id", "placement_version", "generation", "outbox_id")}
    return identity, facts["outbox_version"], row.version


def _enqueue_recovery_usage(plugin_service, workspace_id, *, stop_id=None, event=None):
    """把恢复用量投递任务入队（校验停止操作与租约）。"""
    current = _current_recovery_usage(plugin_service, workspace_id)
    if current is None:
        return
    identity, _, _ = current
    if stop_id is not None and identity["stop_operation_id"] != stop_id:
        return
    if event is not None:
        from src.plugin_sdk.data import RecordKey
        from .repositories.lifecycle import _stop_hash
        if (event["placement_version"] != identity["placement_version"]
                or event["payload"]["generation"] != identity["generation"]):
            return
        stop = plugin_service.ctx.data.repository("WorkspaceOperation").get(key=RecordKey(identity["stop_operation_id"]))
        fence = (stop.fields.get("request_json") or {}).get("stop_fence") if stop is not None else None
        if not isinstance(fence, Mapping) or fence.get("lease") != _stop_hash([event["lease_id"], event["placement_version"]]):
            return
    key = f"ws-usage:{workspace_id}:{identity['stop_operation_id']}:{identity['generation']}"
    plugin_service.host_enqueue_task("default", "training_workspace.storage_recovery_usage", identity,
                                     idempotency_key=key, coalesce_key=key)


def _dispatch_recovery_measurement(plugin_service, event, result):
    """按结果类型派发恢复探测或用量任务。"""
    if result.get("recovery_probe"):
        _enqueue_recovery_probe(plugin_service, event["workspace_id"], event=event)
    elif result.get("recovery_tail"):
        _enqueue_recovery_usage(plugin_service, event["workspace_id"], event=event)


def _validate_recovery_task(payload, *, uuid_fields, integer_fields):
    """校验恢复任务的 UUID 与整型字段。"""
    if not isinstance(payload, dict) or set(payload) != {*uuid_fields, *integer_fields}:
        raise ValueError("storage recovery task fields are invalid")
    if (any(type(payload[k]) is not str or str(uuid.UUID(payload[k])) != payload[k] for k in uuid_fields)
            or any(type(payload[k]) is not int or not 0 < payload[k] < 2**63 for k in integer_fields)):
        raise ValueError("storage recovery task identity is invalid")


def storage_recovery_probe_worker_handler(payload):
    """存储恢复探测 worker：执行恢复探测。"""
    _validate_recovery_task(payload, uuid_fields=("workspace_id", "lease_id", "start_operation_id"),
                            integer_fields=("placement_version", "generation"))
    plugin_service = get_plugin("training-workspace")
    return _storage_governance_service(plugin_service).run_recovery_probe(probe=payload,
        resolve_runtime_lease=workspace_runtime_host(plugin_service).resolve_runtime_lease)


def storage_recovery_usage_worker_handler(payload):
    """存储恢复用量 worker：投递恢复用量并结算。"""
    _validate_recovery_task(payload, uuid_fields=("workspace_id", "stop_operation_id", "outbox_id"),
                            integer_fields=("placement_version", "generation"))
    plugin_service = get_plugin("training-workspace")
    current = _current_recovery_usage(plugin_service, payload["workspace_id"])
    if current is None or current[0] != payload:
        return {"delivered": 0, "failed": 0}
    from .repositories import WorkspaceStorageAccountingRepository
    from .services.storage_accounting import WorkspaceStorageAccountingOutboxService
    return WorkspaceStorageAccountingOutboxService(WorkspaceStorageAccountingRepository(plugin_service.ctx.data),
        _storage_accounting_service(plugin_service)).run_usage(workspace_id=payload["workspace_id"],
            generation=payload["generation"], outbox_id=payload["outbox_id"], expected_version=current[1],
            workspace_version=current[2])


def _storage_accounting_service(plugin_service):
    """装配存储记账服务：把 storage.* 调用委托给 training-core。"""
    from .repositories import WorkspaceStorageAccountingRepository
    from .services.storage_accounting import WorkspaceStorageAccountingService

    repository = WorkspaceStorageAccountingRepository(plugin_service.ctx.data)

    def operation(name):
        """构造单个 storage 操作的可调用委托。"""

        def invoke(actor, value):
            """执行委托调用：校验委托事实后经宿主票据调用 training-core。"""
            if name not in {"training.storage.reserve", "training.storage.summary"}:
                return plugin_service.call_plugin_api(
                    "training-core",
                    name,
                    dict(value),
                )
            actor_user_id = actor.get("user_id") if isinstance(actor, dict) else None
            project_id = value.get("project_id") if isinstance(value, dict) else None
            workspace_id = value.get("workspace_id") if isinstance(value, dict) else None
            if (
                type(actor_user_id) is not int
                or actor_user_id < 1
                or type(project_id) is not str
                or not project_id
                or type(workspace_id) is not str
                or not workspace_id
            ):
                raise ValueError("storage delegation identity is invalid")
            facts = repository.volume_facts(
                workspace_id=workspace_id,
                project_id=project_id,
            )
            if (
                facts is None
                or value.get("user_id") != facts.owner_user_id
                or value.get("owner_plugin_id") != "training-workspace"
                or value.get("resource_kind") != "workspace_volume"
                or (
                    actor_user_id != facts.owner_user_id
                    and value.get("delegated_by_user_id") != actor_user_id
                )
                or (
                    actor_user_id == facts.owner_user_id
                    and value.get("delegated_by_user_id") is not None
                )
            ):
                raise PermissionError("storage delegation facts do not match")
            purpose = f"workspace-storage:{name}:{workspace_id}"
            lease = plugin_service.host_issue_invocation_delegation(
                caller_plugin_id="training-workspace",
                target_plugin_id="training-core",
                api_name=name,
                final_user_id=actor_user_id,
                project_ids=(facts.project_id,),
                purpose=purpose,
                expires_at=int(time.time()) + 300,
            )
            return plugin_service.call_plugin_api_delegated(
                "training-core",
                name,
                lease.reference,
                purpose,
                dict(value),
            )

        return invoke

    return WorkspaceStorageAccountingService(
        repository,
        reserve=operation("training.storage.reserve"),
        commit=operation("training.storage.commit"),
        release=operation("training.storage.release"),
        publish=operation("training.storage.publish"),
        summary=operation("training.storage.summary"),
    )


def storage_accounting_worker_handler(payload):
    """存储记账 worker：运行 Outbox 投递。"""
    if not isinstance(payload, dict) or payload:
        raise ValueError("storage accounting payload must be an empty object")
    plugin_service = get_plugin("training-workspace")
    from .repositories import WorkspaceStorageAccountingRepository
    from .services.storage_accounting import WorkspaceStorageAccountingOutboxService

    repository = WorkspaceStorageAccountingRepository(plugin_service.ctx.data)
    return WorkspaceStorageAccountingOutboxService(
        repository,
        _storage_accounting_service(plugin_service),
    ).run()


def extension_reconcile_worker_handler(payload):
    """在 Runtime 外暂存已验签扩展；任务只携带持久化记录 ID。"""
    plugin_service = get_plugin("training-workspace")
    from .repositories.inference import WorkspaceInferenceRepository
    from .services.extension_reconcile import WorkspaceExtensionReconcileService

    return WorkspaceExtensionReconcileService(
        WorkspaceInferenceRepository(plugin_service.ctx.data),
        read=plugin_service.host_storage_read,
        write=plugin_service.host_storage_write,
        resolve_secret=plugin_service.host_resolve_secret,
    ).reconcile(payload)


def training_submission_worker_handler(payload):
    """训练提交 worker：创建快照并提交作业。"""
    if not isinstance(payload, dict):
        raise ValueError("training submission payload must be an object")
    plugin_service = get_plugin("training-workspace")
    from .dtos import ActorContext
    from .repositories import (
        WorkspaceGitBindingRepository,
        WorkspaceTrainingSubmissionRepository,
    )
    from .services.snapshot_credentials import WorkspaceSnapshotCredentialService
    from .services.code_access import require_code_access
    from .services.training_submission import WorkspaceTrainingSubmissionService
    from .services.training_continuation import WorkspaceTrainingContinuation

    task = WorkspaceTrainingSubmissionService._task(payload)
    continuation = WorkspaceTrainingContinuation(plugin_service, operation_id=task['operation_id'], workspace_id=task['workspace_id'])

    snapshot_credentials = WorkspaceSnapshotCredentialService(
        WorkspaceGitBindingRepository(plugin_service.ctx.data),
        issue_delegation=plugin_service.host_issue_secret_delegation,
        create_snapshot=continuation.create_snapshot,
        storage_accounting=_storage_accounting_service(plugin_service),
        require_code_access=lambda project, user: require_code_access(plugin_service, project, user),
    )

    def create_snapshot(actor, context):
        """以属主 ActorContext 创建代码快照。"""
        return snapshot_credentials.create(
            ActorContext(
                user_id=actor['user_id'],
                username=actor['username'],
                is_superuser=False,
            ),
            context,
        )

    return WorkspaceTrainingSubmissionService(
        WorkspaceTrainingSubmissionRepository(plugin_service.ctx.data),
        create_snapshot=create_snapshot,
        get_snapshot=continuation.get_snapshot,
        submit_job=continuation.submit_job,
    ).process(payload)


def operation_worker_handler(payload, *, deploy_key_migration=False):
    """工作区操作 worker：处理 create/start/stop/delete 全生命周期。"""
    if not isinstance(payload, dict):
        raise ValueError("operation payload must be an object")
    plugin_service = get_plugin("training-workspace")
    runtime_host = workspace_runtime_host(plugin_service)
    kind = payload.get("kind")
    if kind in {"start", "stop", "delete"}:
        from .services.provisioning_key_material import delete_workspace_git_secret
        from .services.project_delete import reclaim_private_recovery_points
        from .services.code_access import require_code_access
        from .repositories.code_access import WorkspaceCodeAccessRepository
        from .api._helpers import capability_service
        from .services.runtime_operations import WorkspaceRuntimeOperationService
        from .repositories.runtime_start_cleanup import WorkspaceRuntimeStartCleanupRepository
        from .services.lifecycle import WorkspaceLifecycleService
        from .services.image_rollout import WorkspaceImageRolloutService
        from .repositories import (
            WorkspaceImageRolloutRepository,
            WorkspaceLifecycleRepository,
            WorkspaceRuntimeOperationRepository,
        )

        data = plugin_service.ctx.data
        try:
            presign_reader = plugin_service.host_storage_presigned_get
        except AttributeError:
            presign_reader = None
        try:
            head_reader = plugin_service.host_storage_head
        except AttributeError:
            head_reader = None
        result = WorkspaceRuntimeOperationService(
            WorkspaceRuntimeOperationRepository(data),
            lifecycle=WorkspaceLifecycleService(WorkspaceLifecycleRepository(data)),
            image_rollout=WorkspaceImageRolloutService(
                WorkspaceImageRolloutRepository(data)
            ),
            list_runtime_pools=runtime_host.list_pools,
            resolve_runtime_lease=runtime_host.resolve_runtime_lease,
            resolve_runtime_placement=runtime_host.resolve_runtime_placement,
            choose_runtime_target=runtime_host.choose_runtime_target,
            resolve_runtime_absence=runtime_host.resolve_runtime_absence,
            prepare_runtime=runtime_host.prepare_runtime,
            start_runtime=runtime_host.start_runtime,
            stop_runtime=runtime_host.stop_runtime,
            cancel_runtime_start=runtime_host.cancel_runtime_start,
            delete_volume=runtime_host.delete_volume,
            reclaim_private_points=lambda workspace: reclaim_private_recovery_points(
                workspace, data=data, delete_recovery=runtime_host.delete_recovery_point,
            ),
                revoke_deploy_key=lambda value: plugin_service.host_call_scm_provider(
                    "credential.deploy_key.revoke",
                    value,
                ),
                revoke_legacy_credential=lambda value: (
                    plugin_service.host_call_scm_provider(
                        "credential.revoke",
                        value,
                    )
                ),
                delete_secret=lambda namespace, key: delete_workspace_git_secret(plugin_service, namespace, key),
            capability_service=capability_service(),
            start_cleanup_repository=WorkspaceRuntimeStartCleanupRepository(data),
            require_code_access=lambda project, user: require_code_access(plugin_service, project, user),
            require_code_policy=WorkspaceCodeAccessRepository(data).assert_writable,
            storage_accounting=_storage_accounting_service(plugin_service),
            presign_extension_artifact=(
                (lambda key: presign_reader(key, expires_seconds=900, absolute=True))
                if callable(presign_reader) else None
            ),
            extension_artifact_is_verified=(
                (lambda key: bool(head_reader(key)))
                if callable(head_reader) else None
            ),
        ).process(payload)
        # Completion already committed: fast-path dispatch must not turn a successful operation into a failure.
        try:
            workspace, operation = result.get("workspace"), result.get("operation")
            if isinstance(workspace, dict) and isinstance(operation, dict) and operation.get("state") == "succeeded":
                if kind == "start" and workspace.get("storage_recovery_mode") is True:
                    _enqueue_recovery_probe(plugin_service, workspace["id"], operation_id=operation["id"])
                elif kind == "stop" and (operation.get("request_json") or {}).get("reason") == "storage_recovery_ready":
                    _enqueue_recovery_usage(plugin_service, workspace["id"], stop_id=operation["id"])
        except Exception:
            # Periodic 60s governance and 15s accounting still reconcile durable state.
            Log.warning("[training-workspace] targeted storage recovery dispatch deferred to periodic worker")
        if kind == "stop":
            _audit_forced_stop_risk(plugin_service, result)
            _restart_storage_recovery(plugin_service, result)
        return result
    if kind != "create":
        raise ValueError("workspace operation kind is not supported")
    from .repositories import (
        WorkspaceLifecycleRepository,
        WorkspaceProvisioningRepository,
    )
    from .services.lifecycle import WorkspaceLifecycleService
    from .services.deploy_key_material import generate_workspace_deploy_key_pair
    from .services.provisioning_key_material import WorkspaceProvisioningKeyStore, delete_workspace_git_secret
    from .services.provisioning import WorkspaceProvisioningService
    from .services.code_access import require_code_access
    from .services.scm_membership import enqueue_project_membership
    from .services.editor_repository import resolve_editor_repository
    from .services.external_url import is_portable_e2e_git_http_enabled
    from .services.repository_registration import register_managed_repository

    def register_code_repository(value):
        """登记托管代码仓库：经宿主短期委托以属主身份注册。"""
        # 后台 worker 无 HTTP 最终用户上下文：经宿主短期委托以工作区属主
        # 身份登记（与 editor_binding 同路径），身份由宿主 invocation 固定。
        return register_managed_repository(plugin_service, value)

    data = plugin_service.ctx.data
    lifecycle = WorkspaceLifecycleService(WorkspaceLifecycleRepository(data))
    service = WorkspaceProvisioningService(
        WorkspaceProvisioningRepository(data),
        create_remote_repository=lambda value: plugin_service.host_call_scm_provider(
            "repository.create",
            value,
        ),
        get_remote_repository=lambda value: plugin_service.host_call_scm_provider('repository.get', value),
        resolve_editor_repository=lambda project, user, repository: resolve_editor_repository(plugin_service, project, user, repository),
        register_code_repository=register_code_repository,
        ensure_deploy_key=lambda value: plugin_service.host_call_scm_provider(
            "credential.deploy_key.ensure",
            value,
        ),
        revoke_deploy_key=lambda value: plugin_service.host_call_scm_provider(
            "credential.deploy_key.revoke",
            value,
        ),
        key_store=WorkspaceProvisioningKeyStore(claim=plugin_service.host_claim_secret,
            describe=plugin_service.host_describe_secret, resolve=plugin_service.host_resolve_secret,
            generate=generate_workspace_deploy_key_pair,
            retire=lambda namespace, key: delete_workspace_git_secret(plugin_service, namespace, key)),
        get_deploy_key_policy=lambda value: plugin_service.host_call_scm_provider('credential.deploy_key.policy', value),
        get_deploy_key_status=lambda value: plugin_service.host_call_scm_provider('credential.deploy_key.status', value),
        begin_operation=lifecycle.begin_operation,
        complete_create=lifecycle.complete_create,
        require_code_access=lambda project, user: require_code_access(plugin_service, project, user),
        enqueue_membership=lambda project, actor, repository, workspace: enqueue_project_membership(
            # 初始同步键必须含工作区：私有编辑器工作区在同一托管仓库上跨代重建
            # （墓碑硬删后同名重建），仓库级键会被上一代消费，新一代的优先成员
            # 任务被幂等跳过后其代码访问策略永不被应用，start 将永久等待收敛。
            plugin_service, project_id=project, actor_user_id=actor, key=f'scm-project-initial:{repository}:{workspace}', priority_user_id=actor,
        ),
        allow_portable_e2e_git_http=lambda: is_portable_e2e_git_http_enabled(plugin_service),
    )
    return service.process(payload, deploy_key_migration=True) if deploy_key_migration else service.process(payload)


def _restart_storage_recovery(plugin_service, result) -> None:
    """恢复会话复测合格且停止后，以同一属主身份申请正常启动。"""
    from .dtos import ActorContext
    from .exceptions import TrainingWorkspaceError
    from .repositories import WorkspaceAccessRepository, WorkspaceLifecycleRepository
    from .services.access import WorkspaceAccessService
    from .services.code_access import require_code_access
    from .services.lifecycle import WorkspaceLifecycleService

    workspace = result.get("workspace") if isinstance(result, dict) else None
    operation = result.get("operation") if isinstance(result, dict) else None
    if (not isinstance(workspace, dict) or not isinstance(operation, dict)
            or workspace.get("state") != "stopped" or operation.get("state") != "succeeded"
            or (operation.get("request_json") or {}).get("reason") != "storage_recovery_ready"):
        return
    workspace_id, project_id, user_id = workspace["id"], workspace["project_id"], workspace["owner_user_id"]
    if type(user_id) is not int or user_id < 1:
        return
    runtime_host = workspace_runtime_host(plugin_service)
    accounting = _storage_accounting_service(plugin_service)

    def role(actor, project):
        """校验存储恢复重启的操作者身份并返回角色。"""
        if actor.user_id != user_id or project != project_id:
            raise PermissionError("workspace storage recovery actor differs")
        require_code_access(plugin_service, project_id, user_id)
        return "member"

    def dispatch(value):
        """把工作区操作任务入队（默认队列）。"""
        plugin_service.host_enqueue_task("default", "training_workspace.operation", value,
                                         idempotency_key=f"workspace-operation:{value['operation_id']}")

    service = WorkspaceAccessService(
        WorkspaceAccessRepository(plugin_service.ctx.data),
        lifecycle=WorkspaceLifecycleService(WorkspaceLifecycleRepository(plugin_service.ctx.data), dispatch,
            max_workspaces_per_user=plugin_service.get_setting("max_workspaces_per_user", 10),
            max_running_workspaces_per_user=plugin_service.get_setting("max_running_workspaces_per_user", 1),
            storage_accounting=accounting),
        resolve_project_role=role, list_runtime_pools=lambda actor: runtime_host.list_pools(actor.to_plugin_payload()),
        require_code_access=lambda project, user: require_code_access(plugin_service, project, user),
        resolve_runtime_placement=runtime_host.resolve_runtime_placement, storage_accounting=accounting,
    )
    restart_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"workspace-storage-recovery-restart:{operation['id']}"))
    try:
        service.request_start(ActorContext(user_id=user_id, username=f"user-{user_id}", is_superuser=False),
            project_id=project_id, workspace_id=workspace_id, expected_version=int(workspace["version"]),
            operation_id=restart_id, idempotency_key=f"storage-recovery-restart:{operation['id']}",
            require_recovery_restart=True)
    except TrainingWorkspaceError:
        # 例如旧主机不具备硬配额、成员已撤权或管理员已改变版本；保留停止会话和数据，
        # 下次由用户正常入口重试，不能使已完成的停止操作回滚或重复删除。
        return


def deploy_key_migration_worker_handler(payload):
    """部署密钥迁移 worker：执行迁移版 create 操作。"""
    if (
        not isinstance(payload, dict)
        or set(payload)
        != {"operation_id", "workspace_id", "kind", "workspace_version"}
        or payload.get("kind") != "create"
    ):
        raise ValueError("deploy key migration payload is invalid")
    return operation_worker_handler(payload, deploy_key_migration=True)


def deploy_key_migration_terminal_failure_handler(payload, failure):
    """部署密钥迁移终态失败处理：必要时安排重试。"""
    from src.plugin_sdk.workers import WorkerTerminalFailure
    from .repositories import WorkspaceMaintenanceRepository

    if (
        not isinstance(payload, dict)
        or set(payload)
        != {"operation_id", "workspace_id", "kind", "workspace_version"}
        or payload.get("kind") != "create"
        or type(failure) is not WorkerTerminalFailure
        or failure.task_type != "training_workspace.deploy_key_migration"
    ):
        raise ValueError("deploy key migration terminal failure payload is invalid")
    plugin_service = get_plugin("training-workspace")
    repository = WorkspaceMaintenanceRepository(plugin_service.ctx.data)
    candidates = repository.deploy_key_migration_tasks(limit=1000)
    candidate = next(
        (
            item
            for item in candidates
            if item["operation_id"] == payload["operation_id"]
            and item["workspace_id"] == payload["workspace_id"]
        ),
        None,
    )
    if candidate is None:
        return {"retry_scheduled": False}
    return {
        "retry_scheduled": repository.bump_deploy_key_migration_version(
            workspace_id=payload["workspace_id"],
            expected_version=int(candidate["binding_version"]),
        )
    }


def operation_worker_terminal_failure_handler(payload, failure):
    """工作区操作终态失败处理：标记操作失败。"""
    from src.plugin_sdk.workers import WorkerTerminalFailure

    if (
        not isinstance(payload, dict)
        or set(payload)
        != {"operation_id", "workspace_id", "kind", "workspace_version"}
        or payload.get("kind") not in {"create", "start", "stop", "delete"}
        or type(failure) is not WorkerTerminalFailure
        or failure.task_type != "training_workspace.operation"
    ):
        raise ValueError("operation terminal failure payload is invalid")
    plugin_service = get_plugin("training-workspace")
    from .repositories import WorkspaceLifecycleRepository
    from .services.lifecycle import WorkspaceLifecycleService

    return WorkspaceLifecycleService(
        WorkspaceLifecycleRepository(plugin_service.ctx.data)
    ).fail_operation(
        operation_id=payload["operation_id"],
        workspace_id=payload["workspace_id"],
        error_code="workspace_worker_retry_exhausted",
        error_message=(
            failure.error_message
            or "Workspace operation exhausted Worker retries"
        ),
    )


def training_submission_terminal_failure_handler(payload, failure):
    """训练提交终态失败处理：可恢复错误安排重试，否则落失败。"""
    from src.plugin_sdk.workers import WorkerTerminalFailure

    if (
        not isinstance(payload, dict)
        or set(payload)
        != {"operation_id", "workspace_id", "attempt"}
        or type(failure) is not WorkerTerminalFailure
        or failure.task_type != "training_workspace.training_submission"
    ):
        raise ValueError("training submission terminal failure payload is invalid")
    message = failure.error_message or ""
    if (
        "storage summary differs from workspace usage:" in message
        or "storage summary is not fresh" in message
    ):
        # Workspace usage is published asynchronously to training-core.  A
        # freshly measured volume can therefore be one generation ahead of
        # the transactional quota summary for a short period.  Keeping the
        # operation running lets the bounded maintenance recovery dispatch a
        # new attempt after the outbox has caught up; failing it here would
        # turn a safe, fail-closed check into a permanent user-visible error.
        return {"retry_scheduled": True}
    plugin_service = get_plugin("training-workspace")
    from .repositories import WorkspaceTrainingSubmissionRepository

    repository = WorkspaceTrainingSubmissionRepository(plugin_service.ctx.data)
    return repository.fail(
        operation_id=payload["operation_id"],
        code="training_submission_retry_exhausted",
        message=(
            failure.error_message
            or "Training submission exhausted Worker retries"
        ),
        completed_at=datetime.now(timezone.utc),
    )


def _audit_forced_stop_risk(plugin_service, result: object) -> None:
    """对带未保存风险的强制停止落审计。"""
    if not isinstance(result, Mapping):
        return
    workspace = result.get("workspace")
    operation = result.get("operation")
    if not isinstance(workspace, Mapping) or not isinstance(operation, Mapping):
        return
    operation_result = operation.get("result_json")
    if (
        not isinstance(operation_result, Mapping)
        or operation_result.get("forced_with_unsaved_risk") is not True
    ):
        return
    actor_user_id = operation.get("actor_user_id")
    if isinstance(actor_user_id, bool) or not isinstance(actor_user_id, int):
        raise ValueError("stop operation audit actor is invalid")
    audit_user_id = (
        actor_user_id
        if actor_user_id > 0
        else int(plugin_service.host_get_system_audit_user_id())
    )
    content = json.dumps(
        {
            "operation_id": str(operation.get("id") or ""),
            "outcome": "forced_with_unsaved_risk",
            "project_id": str(workspace.get("project_id") or ""),
            "workspace_id": str(workspace.get("id") or ""),
        },
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    )
    plugin_service.write_audit(
        audit_user_id,
        "training.workspace.stopped",
        "TrainingWorkspace",
        content,
    )


class TrainingWorkspace(PluginService):
    """Training Workspace 插件服务入口：注册全部 worker 与事件处理器。"""

    plugin_id = "training-workspace"
    plugin_name = "Training Workspace"
    version = "0.1.0"
    author = "Tenon"
    description = "持久训练代码工作区与在线 IDE Runtime 控制面"

    def on_load(self):
        """插件加载：注册全部 worker、终态失败处理器与 Runtime 事件处理器。"""
        from .services.environment_legacy import reconcile_legacy
        self.host_register_worker_handler("training_workspace.environment_legacy", lambda payload: reconcile_legacy(self, payload))
        from .services.environment_worker import reconcile
        from .services.environment_preview import reconcile_previews, process_preview
        # Runtime Gateway start has its own 110s deadline and the host RPC
        # allows up to 180s. A 30s outer sandbox timeout falsely finalizes
        # in-flight starts before the fenced host operation can return.
        self.host_register_worker_handler("training_workspace.environment_preview",
                                          lambda payload: reconcile_previews(self, payload))
        self.host_register_worker_handler("training_workspace.environment_preview_operation",
                                          lambda payload: process_preview(self, payload, kind="operation"),
                                          timeout_seconds=300)
        self.host_register_worker_handler("training_workspace.environment_preview_renewal",
                                          lambda payload: process_preview(self, payload, kind="renewal"),
                                          timeout_seconds=60)
        self.host_register_worker_handler("training_workspace.environment", lambda payload: reconcile(self, payload))
        from .services.runtime_start_cleanup import runtime_start_cleanup_worker
        from .services.capability import capability_cleanup_worker, capability_orphan_cleanup_worker
        from .services.scm_membership import (
            TASK_TYPE, PROJECT_TASK_TYPE, RECONCILE_TASK_TYPE,
            scm_membership_worker, scm_project_membership_worker, scm_membership_reconcile_worker,
        )

        self.host_register_worker_handler(TASK_TYPE, lambda payload: scm_membership_worker(self, payload))
        self.host_register_worker_handler('training_workspace.capability_cleanup', capability_cleanup_worker)
        self.host_register_worker_handler('training_workspace.capability_orphan_cleanup', capability_orphan_cleanup_worker)
        self.host_register_worker_handler('training_workspace.runtime_start_cleanup', lambda payload: runtime_start_cleanup_worker(self, payload))
        self.host_register_worker_handler(PROJECT_TASK_TYPE, lambda payload: scm_project_membership_worker(self, payload))
        self.host_register_worker_handler(RECONCILE_TASK_TYPE, lambda payload: scm_membership_reconcile_worker(self, payload))
        workspace_runtime_host(self).register_event_handler(runtime_event_handler)
        self.host_register_worker_handler(
            "training_workspace.maintenance",
            maintenance_worker_handler,
        )
        self.host_register_worker_handler(
            "training_workspace.operation",
            operation_worker_handler,
            timeout_seconds=300,
        )
        self.host_register_worker_handler(
            "training_workspace.deploy_key_migration",
            deploy_key_migration_worker_handler,
        )
        self.host_register_worker_terminal_failure_handler(
            "training_workspace.operation",
            operation_worker_terminal_failure_handler,
        )
        self.host_register_worker_terminal_failure_handler(
            "training_workspace.deploy_key_migration",
            deploy_key_migration_terminal_failure_handler,
        )
        self.host_register_worker_handler(
            "training_workspace.runtime_renewal_dispatch",
            runtime_renewal_dispatch_worker_handler,
        )
        self.host_register_worker_handler(
            "training_workspace.runtime_renewal",
            runtime_renewal_worker_handler,
        )
        self.host_register_worker_handler(
            "training_workspace.image_migration",
            image_migration_worker_handler,
        )
        self.host_register_worker_handler(
            "training_workspace.stop_notice",
            stop_notice_worker_handler,
        )
        self.host_register_worker_handler(
            "training_workspace.training_submission",
            training_submission_worker_handler,
        )
        self.host_register_worker_terminal_failure_handler(
            "training_workspace.training_submission",
            training_submission_terminal_failure_handler,
        )
        self.host_register_worker_handler(
            "training_workspace.traffic_usage",
            traffic_usage_worker_handler,
        )
        self.host_register_worker_handler(
            "training_workspace.storage_governance",
            storage_governance_worker_handler,
        )
        self.host_register_worker_handler(
            "training_workspace.storage_accounting",
            storage_accounting_worker_handler,
        )
        self.host_register_worker_handler(
            "training_workspace.storage_recovery_probe",
            storage_recovery_probe_worker_handler,
        )
        self.host_register_worker_handler(
            "training_workspace.storage_recovery_usage",
            storage_recovery_usage_worker_handler,
        )
        self.host_register_worker_handler(
            "training_workspace.extension.reconcile",
            extension_reconcile_worker_handler,
        )
        Log.info("[training-workspace] maintenance and operation workers registered")

plugin = TrainingWorkspace()


__all__ = [
    "TrainingWorkspace",
    "deploy_key_migration_terminal_failure_handler",
    "deploy_key_migration_worker_handler",
    "extension_reconcile_worker_handler",
    "image_migration_worker_handler",
    "maintenance_worker_handler",
    "operation_worker_handler",
    "runtime_renewal_dispatch_worker_handler",
    "runtime_renewal_worker_handler",
    "runtime_event_handler",
    "stop_notice_worker_handler",
    "storage_governance_worker_handler",
    "storage_accounting_worker_handler",
    "traffic_usage_worker_handler",
    "training_submission_terminal_failure_handler",
    "training_submission_worker_handler",
    "plugin",
]
