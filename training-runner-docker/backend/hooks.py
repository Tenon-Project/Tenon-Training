"""Hook declarations for the Docker training runner."""


from __future__ import annotations

from collections.abc import Mapping

from src.plugin_sdk.hooks import audit_action, event, node_action, plugin_api, scheduler_job
from src.plugin_sdk.runtime import (
    get_actor_user_id,
    get_caller_plugin_id,
    get_plugin,
)


def _plugin():
    return get_plugin("training-runner-docker")


@node_action(name="output_frame", needs_signature=True, direction="node_to_panel",
             protocol_version=8, channel="command")
def on_node_output_frame(payload):
    from src.plugin_sdk.runtime import get_node_action_origin
    from .event_handlers import _restore_secret_redactions, _LOG_REDACTORS
    from .services import state_cache
    from .services.reliable_log_ingress import on_output_frame
    plugin = _plugin()
    origin=get_node_action_origin()
    def load_execution(handle):
        execution=state_cache.load_exec_state(handle)
        if execution is not None:
            return execution
        # Ingress has already validated signed origin and frame identity before
        # this callback; recover only the exact durable Core scope.
        if (not isinstance(origin,tuple) or len(origin)!=2
                or origin[1]!="plugin:training-runner-docker:output_frame"):
            return None
        scope=plugin.call_plugin_api("training-core","training.logs.output_scope",
            payload["job_id"],exec_handle_id=handle,node_uuid=origin[0])
        if (not isinstance(scope,dict) or scope.get("job_id")!=payload["job_id"]
                or scope.get("exec_handle_id")!=handle or scope.get("node_uuid")!=origin[0]
                or scope.get("runner_kind")!="docker" or type(scope.get("owner_user_id")) is not int
                or scope["owner_user_id"]<=0 or type(scope.get("history_only")) is not bool
                or scope["history_only"] and (type(scope.get("terminal_final_sequence")) is not int
                    or scope["terminal_final_sequence"] < -1)):
            return None
        return {"job_id":scope["job_id"],"node_uuid":scope["node_uuid"],"handle_id":handle,
                "actor_context":{"user_id":scope["owner_user_id"],"is_superuser":False}}
    def load_redactor(handle):
        if _restore_secret_redactions(plugin, handle):
            return _LOG_REDACTORS.get(handle)
        return None
    return on_output_frame(plugin, payload, origin=origin,
                           load_execution=load_execution, load_redactor=load_redactor)

@event("training.scheduler.job.dispatched")
def on_scheduler_job_dispatched(event_payload):
    return _plugin().on_scheduler_job_dispatched(event_payload)


@event("training.scheduler.job.cancel_requested")
def on_scheduler_job_cancel_requested(event_payload):
    return _plugin().on_scheduler_job_cancel_requested(event_payload)


@plugin_api(name="training.runner.tensorboard.collect", description="读取当前执行的 TensorBoard 事件文件")
def collect_tensorboard(payload: object) -> dict:
    from .services import state_cache
    from .services.docker_spec import sanitize_workspace_id

    if get_caller_plugin_id() != "training-core":
        raise PermissionError("调用来源无效")
    if not isinstance(payload, Mapping) or set(payload) != {"job_id", "node_uuid", "handle", "files"}:
        raise ValueError("事件收集参数无效")
    execution = state_cache.load_exec_state(payload["handle"])
    if not execution or execution["job_id"] != payload["job_id"] or execution["node_uuid"] != payload["node_uuid"]:
        raise PermissionError("任务执行与节点不匹配")
    files = payload["files"]
    if type(files) is not list or len(files) > 1:
        raise ValueError("事件文件参数无效")
    for item in files:
        path = item["path"]
        if not path.split("/")[-1].startswith("events.out.tfevents.") or "*" in path or ".." in path.split("/"):
            raise ValueError("事件文件路径无效")
    response = _plugin().host_dispatch_docker_action(
        execution["actor_context"], execution["node_uuid"], "workspace", "collect",
        {"workspace_id": sanitize_workspace_id(execution["job_id"]), "directory": "tb-logs", "files": files},
    )
    if response.get("status") != "completed":
        raise RuntimeError("节点未完成事件收集")
    result = response["result"]
    return {"files": result.get("data", result)["receipts"]}


@plugin_api(
    name="training.runner.dispatch.v3",
    description="幂等接收 Scheduler V3 Docker 执行信封并返回冻结回执",
)
def dispatch_runner_v3(payload: object) -> dict[str, str]:
    from .services.dispatch_v3 import dispatch_runner_envelope_v3

    return dispatch_runner_envelope_v3(
        _plugin(),
        payload,
        trusted_caller_plugin_id=get_caller_plugin_id(),
        invocation_actor_user_id=get_actor_user_id(default=None),
    ).to_payload()



@plugin_api(
    name="training.runner.dispatch.reconcile.v3",
    description="仅核验已存在的单节点 Docker 执行并恢复原 V3 回执，绝不启动或重放执行",
)
def reconcile_runner_v3(payload: object) -> dict[str,str]:
    from .services.dispatch_v3 import dispatch_runner_envelope_v3
    return dispatch_runner_envelope_v3(_plugin(),payload,
        trusted_caller_plugin_id=get_caller_plugin_id(), invocation_actor_user_id=get_actor_user_id(default=None),
        reconcile_only=True).to_payload()

@plugin_api(name="training.runner.gang.network.prepare")
def prepare_gang_network(payload):
    from .services.gang_network import prepare_network
    return prepare_network(_plugin(), payload)


_CLEANUP_REPLAY_FIELDS = frozenset({
    "job_id",
    "project_id",
    "cleanup_event_id",
    "exec_handle_id",
    "handle_id",
    "node_uuid",
    "container_id",
    "retain_artifacts",
    "actor_user_id",
    "approval_id",
    "idempotency_key",
})


_DISPATCH_RESET_FIELDS = frozenset({"job_id", "dispatch_id", "actor_user_id"})


def _parse_dispatch_reset_payload(payload: object) -> dict[str, object]:
    """解析派发状态重置载荷，并拒绝未声明字段。

    管理面用它清除 ``uncertain`` 派发缓存：该状态一旦写入就永久禁止自动重放，
    没有重置入口时任务只能卡在 allocating。
    """
    if not isinstance(payload, Mapping):
        raise ValueError("dispatch reset payload must be an object")
    unknown = set(payload.keys()) - _DISPATCH_RESET_FIELDS
    if unknown:
        raise ValueError(
            f"unknown dispatch reset fields: {', '.join(sorted(str(k) for k in unknown))}"
        )
    data = {str(key): value for key, value in payload.items()}
    dispatch_id = str(data.get("dispatch_id") or "").strip()
    if not dispatch_id:
        raise ValueError("dispatch_id is required")
    return data


def _parse_cleanup_replay_payload(payload: object) -> dict[str, object]:
    """解析 Docker cleanup 重放载荷，并拒绝未声明字段。"""
    if not isinstance(payload, Mapping):
        raise ValueError("cleanup replay payload must be an object")
    unknown = set(payload.keys()) - _CLEANUP_REPLAY_FIELDS
    if unknown:
        raise ValueError(f"unknown cleanup replay fields: {', '.join(sorted(str(k) for k in unknown))}")
    data = {str(key): value for key, value in payload.items()}
    if not str(data.get("job_id") or "").strip():
        raise ValueError("job_id is required")
    if not str(data.get("node_uuid") or "").strip():
        raise ValueError("node_uuid is required")
    return data


@plugin_api(
    name="training.runner.dispatch.reset",
    description="清除某个 job 的 uncertain 派发缓存，使任务可被重新派发",
)
def reset_runner_dispatch(payload: object) -> dict[str, object]:
    """跨插件派发重置入口。

    仅清除缓存状态，不触碰节点上的容器/进程：是否清理残留由调用方先用
    cleanup 接口确认。「uncertain 永久禁止重放」是防止重复启动的保护，重置
    等于由管理员显式承担「可能已有残留执行」的风险。
    """
    from .services import state_cache

    data = _parse_dispatch_reset_payload(payload)
    dispatch_id = str(data["dispatch_id"]).strip()
    existed = state_cache.load_dispatch_state(dispatch_id) is not None
    try:
        state_cache.delete_dispatch_state(dispatch_id)
    except ValueError as exc:
        raise ValueError(f"dispatch_id 格式无效: {exc}") from exc
    return {
        "job_id": str(data.get("job_id") or ""),
        "dispatch_id": dispatch_id,
        "cleared": bool(existed),
    }


@plugin_api(
    name="training.runner.cleanup.replay",
    description="按已审计的 cleanup failed 事件重放 Docker 清理动作",
)
def replay_runner_cleanup(payload: object) -> dict[str, object]:
    """跨插件 cleanup 重放入口；仅接受 training-core 审批后的窄载荷。"""
    from .event_handlers import _build_lifecycle_deps
    from .services.lifecycle import do_replay_cleanup

    data = _parse_cleanup_replay_payload(payload)
    deps = _build_lifecycle_deps(_plugin(), {"user_id": int(data.get("actor_user_id") or 0)})
    return do_replay_cleanup(data, deps)


@audit_action(
    "runner.docker.prepare",
    module="TrainingRunnerDocker",
    description="准备 Docker 环境（拉取镜像、创建容器配置）",
)
def audit_runner_docker_prepare():
    return None


@audit_action(
    "runner.docker.launch",
    module="TrainingRunnerDocker",
    description="启动训练容器",
)
def audit_runner_docker_launch():
    return None


@audit_action(
    "runner.docker.signal",
    module="TrainingRunnerDocker",
    description="向训练容器发送信号 (TERM/KILL/PAUSE/RESUME)",
)
def audit_runner_docker_signal():
    return None


@audit_action(
    "runner.docker.cleanup",
    module="TrainingRunnerDocker",
    description="清理容器和临时资源",
)
def audit_runner_docker_cleanup():
    return None


@audit_action(
    "runner.docker.state_change",
    module="TrainingRunnerDocker",
    description="容器状态转换 (preparing/running/completed/failed/killed)",
)
def audit_runner_docker_state_change():
    return None


@audit_action(
    "runner.docker.log_flushed",
    module="TrainingRunnerDocker",
    description="训练日志缓冲刷盘到 S3存储",
)
def audit_runner_docker_log_flushed():
    return None


@scheduler_job(
    schedule={"interval_seconds": 1},
    id="runner-docker-monitor-tick",
    task_type="training_runner_docker.monitor_tick",
    payload={},
)
def runner_docker_monitor_tick():
    return None


@scheduler_job(
    schedule={"interval_seconds": 30},
    id="runner-docker-artifact-recovery",
    task_type="training_runner_docker.recover_artifact_cleanup",
    payload={},
    single_instance=True,
)
def runner_docker_artifact_recovery():
    return None
