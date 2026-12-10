"""Hook declarations for the Docker training runner."""

from __future__ import annotations

from collections.abc import Mapping

from src.plugin_sdk.hooks import audit_action, event, plugin_api, scheduler_job
from src.plugin_sdk.runtime import (
    get_actor_user_id,
    get_caller_plugin_id,
    get_plugin,
)


def _plugin():
    return get_plugin("training-runner-docker")


@event("training.scheduler.job.dispatched")
def on_scheduler_job_dispatched(event_payload):
    return _plugin().on_scheduler_job_dispatched(event_payload)


@event("training.scheduler.job.cancel_requested")
def on_scheduler_job_cancel_requested(event_payload):
    return _plugin().on_scheduler_job_cancel_requested(event_payload)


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
    schedule={"interval_seconds": 5},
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
