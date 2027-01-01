"""venv 训练 Runner 的 Hook 声明。"""


from __future__ import annotations

from collections.abc import Mapping

from src.plugin_sdk.hooks import audit_action, event, node_action, plugin_api, scheduler_job
from src.plugin_sdk.runtime import (
    get_actor_user_id,
    get_caller_plugin_id,
    get_plugin,
)


def _plugin():
    """获取本插件服务对象。"""
    return get_plugin("training-runner-venv")


@event("training.scheduler.job.dispatched")
def on_scheduler_job_dispatched(event_payload):
    """调度器派发事件入口：转发到插件实例。"""
    return _plugin().on_scheduler_job_dispatched(event_payload)


@event("training.scheduler.job.cancel_requested")
def on_scheduler_job_cancel_requested(event_payload):
    """调度器取消请求事件入口：转发到插件实例。"""
    return _plugin().on_scheduler_job_cancel_requested(event_payload)


@plugin_api(name="training.runner.tensorboard.collect", description="读取当前执行的 TensorBoard 事件文件")
def collect_tensorboard(payload: object) -> dict:
    """校验并收集当前执行的 TensorBoard 事件文件。

    仅接受 training-core 调用；载荷限定 job_id/node_uuid/handle/files，
    事件文件路径必须位于 workspace/tb-logs 且不含通配符或路径穿越，
    执行状态与节点归属核验后经节点 action 收集。

    Args:
        payload: 收集请求载荷。

    Returns:
        含节点 receipts 的字典。

    Raises:
        PermissionError: 调用来源无效或执行与节点不匹配时。
        ValueError: 载荷或事件文件路径非法时。
        RuntimeError: 节点未完成收集时。
    """
    from .services import state_cache
    from .services.lifecycle import NODE_VENV_COLLECT
    from uuid import uuid4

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
    response = _plugin().host_dispatch_node_action(
        execution["actor_context"], execution["node_uuid"], NODE_VENV_COLLECT,
        {"request_id": uuid4().hex, "job_id": execution["job_id"], "directory": "workspace/tb-logs", "files": files},
    )
    if response.get("status") != "completed":
        raise RuntimeError("节点未完成事件收集")
    result = response["result"]
    return {"files": result.get("result", result)["receipts"]}


@plugin_api(
    name="training.runner.dispatch.v3",
    description="幂等接收 Scheduler V3 Venv 执行信封并返回冻结回执",
)
def dispatch_runner_v3(payload: object) -> dict[str, str]:
    """幂等接收 Scheduler V3 Venv 执行信封并返回冻结回执。"""
    from .services.dispatch_v3 import dispatch_runner_envelope_v3

    return dispatch_runner_envelope_v3(
        _plugin(),
        payload,
        trusted_caller_plugin_id=get_caller_plugin_id(),
        invocation_actor_user_id=get_actor_user_id(default=None),
    ).to_payload()


@plugin_api(name="training.runner.dispatch.reconcile.v3", description="核验已有 Venv 进程回执")
def reconcile_runner_v3(payload: object) -> dict[str, str]:
    from .services.dispatch_v3 import dispatch_runner_envelope_v3

    return dispatch_runner_envelope_v3(
        _plugin(), payload, trusted_caller_plugin_id=get_caller_plugin_id(),
        invocation_actor_user_id=get_actor_user_id(default=None), reconcile_only=True,
    ).to_payload()


@node_action(
    name="state_changed",
    needs_signature=True,
    direction="node_to_panel",
    protocol_version=9,
    channel="command",
)
def on_node_state_changed(payload: object):
    """处理节点插件状态回传。"""
    return _plugin().on_node_state_changed(payload)


@node_action(
    name="output",
    needs_signature=True,
    direction="node_to_panel",
    protocol_version=8,
    channel="command",
)
def on_node_output(payload: object):
    """处理节点插件输出回传。"""
    return _plugin().on_node_output(payload)


@node_action(name="output_batch", needs_signature=True, direction="node_to_panel",
             protocol_version=8, channel="command")
def on_node_output_batch(payload: object):
    from .node_actions import handle_output_frame
    return handle_output_frame(_plugin(), payload, batch=True)


@node_action(name="output_frame", needs_signature=True, direction="node_to_panel",
             protocol_version=8, channel="command")
def on_node_output_frame(payload: object):
    """处理节点日志帧回传：转发到 node_actions 的帧处理。"""
    from .node_actions import handle_output_frame
    return handle_output_frame(_plugin(), payload)


_CLEANUP_REPLAY_FIELDS = frozenset({
    "job_id",
    "project_id",
    "cleanup_event_id",
    "exec_handle_id",
    "handle_id",
    "node_uuid",
    "process_id",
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
    if not str(data.get("dispatch_id") or "").strip():
        raise ValueError("dispatch_id is required")
    return data


def _parse_cleanup_replay_payload(payload: object) -> dict[str, object]:
    """解析 Venv cleanup 重放载荷，并拒绝未声明字段。"""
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

    仅清除缓存状态，不触碰节点上的进程：是否清理残留由调用方先用 cleanup
    接口确认。「uncertain 永久禁止重放」是防止重复启动的保护，重置等于由
    管理员显式承担「可能已有残留执行」的风险。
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
    description="按已审计的 cleanup failed 事件重放 Venv 清理动作",
)
def replay_runner_cleanup(payload: object) -> dict[str, object]:
    """跨插件 cleanup 重放入口；仅接受 training-core 审批后的窄载荷。"""
    from .event_handlers import _build_lifecycle_deps
    from .services.lifecycle import do_replay_cleanup

    data = _parse_cleanup_replay_payload(payload)
    deps = _build_lifecycle_deps(_plugin(), {"user_id": int(data.get("actor_user_id") or 0)})
    return do_replay_cleanup(data, deps)


@audit_action(
    "runner.venv.prepare",
    module="TrainingRunnerVenv",
    description="准备 venv 环境（创建虚拟环境、安装依赖）",
)
def audit_runner_venv_prepare():
    """审计动作占位：准备 venv 环境。"""
    return None


@audit_action(
    "runner.venv.launch",
    module="TrainingRunnerVenv",
    description="启动训练进程",
)
def audit_runner_venv_launch():
    """审计动作占位：启动训练进程。"""
    return None


@audit_action(
    "runner.venv.signal",
    module="TrainingRunnerVenv",
    description="向训练进程发送信号 (TERM/KILL/PAUSE/RESUME)",
)
def audit_runner_venv_signal():
    """审计动作占位：发送进程信号。"""
    return None


@audit_action(
    "runner.venv.cleanup",
    module="TrainingRunnerVenv",
    description="清理 venv 环境和临时文件",
)
def audit_runner_venv_cleanup():
    """审计动作占位：清理环境与临时文件。"""
    return None


@audit_action(
    "runner.venv.state_change",
    module="TrainingRunnerVenv",
    description="进程状态转换 (preparing/running/completed/failed/killed)",
)
def audit_runner_venv_state_change():
    """审计动作占位：进程状态转换。"""
    return None


@audit_action(
    "runner.venv.log_flushed",
    module="TrainingRunnerVenv",
    description="训练日志缓冲刷盘到 S3存储",
)
def audit_runner_venv_log_flushed():
    """审计动作占位：日志刷盘。"""
    return None


@scheduler_job(
    schedule={"interval_seconds": 1},
    id="runner-venv-monitor-tick",
    task_type="training_runner_venv.monitor_tick",
    payload={},
)
def runner_venv_monitor_tick():
    """调度任务占位：每秒 monitor tick。"""
    return None


@scheduler_job(
    schedule={"interval_seconds": 30},
    id="runner-venv-artifact-recovery",
    task_type="training_runner_venv.recover_artifact_cleanup",
    payload={},
    single_instance=True,
)
def runner_venv_artifact_recovery():
    """调度任务占位：每 30 秒制品清理恢复（单实例）。"""
    return None
