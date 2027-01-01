"""venv 训练执行的生命周期编排：prepare/launch/signal/probe/日志/清理的节点派发与状态管理。"""
from __future__ import annotations

import hashlib
import json
import math
import re
import shlex
import time
import uuid
from dataclasses import dataclass
from typing import Callable, Mapping, Optional

from src.plugin_sdk import Log


def _prep_record(**fields: object) -> str:
    """构造 [TENON_PREP_V1] 前缀的准备阶段日志记录（紧凑 JSON）。"""
    return "[TENON_PREP_V1] " + json.dumps(fields, ensure_ascii=True, separators=(",", ":"))


NODE_VENV_PREPARE = "plugin:training-runner-venv:prepare"
NODE_VENV_LAUNCH = "plugin:training-runner-venv:launch"
NODE_VENV_SIGNAL = "plugin:training-runner-venv:signal"
NODE_VENV_PROBE = "plugin:training-runner-venv:probe"
NODE_VENV_CLEANUP = "plugin:training-runner-venv:cleanup"
NODE_VENV_CANCEL_PREPARE = "plugin:training-runner-venv:cancel_prepare"
NODE_VENV_COLLECT = "plugin:training-runner-venv:collect"
NODE_VENV_COLLECT_MANIFEST = "plugin:training-runner-venv:collect_manifest"
NODE_VENV_COLLECT_CHUNK = "plugin:training-runner-venv:collect_chunk"

SIGNAL_TO_NODE_SIGNAL = {
    "TERM": "TERM",
    "KILL": "KILL",
    "PAUSE": "PAUSE",
    "RESUME": "RESUME",
}

DEFAULT_DISPATCH_TIMEOUT_SECONDS = 30
DEFAULT_DISPATCH_POLL_INTERVAL_SECONDS = 0.5
# 节点侧的 prepare 允许 `venv -m venv` 与 pip install 分别跑到 600s / 1800s；
# Panel 侧统一用 30s 等待会让首次（无缓存）prepare 几乎必然超时，进而补偿成
# 可重试失败、下一轮重建 venv —— 甚至与仍在节点上运行的 pip 争抢同一临时目录。
_DISPATCH_TIMEOUT_BY_ACTION = {
    NODE_VENV_PREPARE: 2500,
    NODE_VENV_LAUNCH: 600,
    NODE_VENV_CLEANUP: 600,
    NODE_VENV_CANCEL_PREPARE: 60,
    NODE_VENV_COLLECT: 600,
    NODE_VENV_COLLECT_MANIFEST: 600,
    NODE_VENV_COLLECT_CHUNK: 30,
}
SECRET_REDACTED_VALUE = "[REDACTED_SECRET]"
_RUNTIME_LAUNCH_SPECS: dict[str, dict] = {}
_TRANSPORT_LEVEL_VENV_CODES = frozenset({
    "NODE_DISCONNECTED",
    "TOO_MANY_PENDING_REQUESTS",
    "NODE_OFFLINE",
})
_TRANSPORT_LEVEL_FAILURE_MARKERS = (
    "节点断开",
    "节点已断开",
    "连接中断",
    "请求过多",
    "timeout",
    "timed out",
    "connection reset",
    "broken pipe",
)


@dataclass
class LifecycleDeps:
    """venv 生命周期编排所需的全部宿主能力（依赖注入接缝）。

    由 event_handlers 的默认构造函数绑定插件宿主能力，测试可整体替换；
    字段语义与 training-runner-docker 的对应接缝一致。
    """

    # 调度器派发事件中的 actor_context（job 提交者）。
    actor_context: dict

    # host_execute_command_on_node：以 shell 命令形式在节点执行动作（旧派发通道）。
    execute_command_on_node: Callable[..., object]

    # host_get_node_operation_result(actor, request_id)：查询节点操作结果。
    get_node_operation_result: Callable[[dict, str], dict]

    # host_publish_event(event_name, payload)：发布域事件。
    publish_event: Callable[[str, dict], None]

    # host_dispatch_node_action(actor, node_uuid, action, payload)：签名节点 action 派发（可选）。
    dispatch_node_action: Optional[Callable[[dict, str, str, dict], dict]] = None

    # requirements 预签名回调：已有 URL 直接返回，文本先落对象存储再取 URL（可选）。
    presign_requirements: Optional[Callable[[object], str]] = None

    # host_open_realtime_stream(stream_id, owner_actor)：打开实时日志流（可选）。
    open_realtime_stream: Optional[Callable[[str, object], object]] = None

    # host_close_realtime_stream(stream_id)：关闭实时日志流（可选）。
    close_realtime_stream: Optional[Callable[[str], None]] = None

    # —— 可选的按进程加速器采样控制（节点级，增强能力） ——
    enable_gpu_sampling: Optional[Callable[..., None]] = None
    """host_enable_per_process_gpu(actor, node_uuid, **kwargs)"""

    disable_gpu_sampling: Optional[Callable[[dict, str], None]] = None
    """host_disable_per_process_gpu(actor, node_uuid)"""

    read_gpu_sampling: Optional[Callable[[dict, str], object]] = None
    """host_get_per_process_gpu_config(actor, node_uuid)"""

    # 经 training-core 存储 prepare/launch 阶段日志（job_id, handle_id, stream, offset, text）（可选）。
    publish_preparation_log: Optional[Callable[[str, str, str, int, str], None]] = None

    # 核验 Core 持久取消投影与当前派发绑定是否一致（job_id, handle_id, generation, node_uuid）（可选）。
    check_cancellation: Optional[Callable[[str, str, int, str], bool]] = None

    # 发布可信取消回执事件（publish_event_strict，event_name, payload）（可选）。
    publish_cancellation_receipt: Optional[Callable[[str, dict], None]] = None

    # 判断任务是否启用可靠输出（job_id, handle_id, node_uuid）（可选）。
    reliable_output_enabled: Optional[Callable[[str, str, str], bool]] = None

    # 向 Core 登记可靠输出意图并核验 opened 回执（job_id, handle_id, node_uuid）（可选）。
    open_reliable_output: Optional[Callable[[str,str,str], None]] = None

    # 清理阶段向 Core 提交可靠输出最终封章（job_id, handle_id, node_uuid, proof）（可选）。
    seal_cleanup_output: Optional[Callable[[str,str,str,dict], None]] = None

    # 节点结果轮询的总超时秒数（具名动作另有独立超时表）。
    dispatch_timeout_seconds: int = DEFAULT_DISPATCH_TIMEOUT_SECONDS

    # 节点结果轮询的间隔秒数。
    dispatch_poll_interval_seconds: float = DEFAULT_DISPATCH_POLL_INTERVAL_SECONDS

    # 轮询间隔休眠函数（测试注入用）。
    sleep: Callable[[float], None] = time.sleep

    # 单调时钟函数（测试注入用）。
    clock: Callable[[], float] = time.monotonic


class VenvDispatchError(RuntimeError):
    """节点 venv action 派发失败或超时。"""


class VenvDispatchUncertainError(VenvDispatchError):
    """外部进程可能仍存在，调用方不得自动重放 dispatch。"""


def _attempt_fields(handle_id: str, generation: int | None) -> dict[str, object]:
    """构造 attempt 绑定字段（attempt_id/attempt_generation）；无世代时返回空 dict。"""
    if generation is None:
        return {}
    if type(generation) is not int or not 1 <= generation <= 2**63 - 1 or re.fullmatch(r"dispatch-[0-9a-f]{64}", handle_id) is None:
        raise ValueError("invalid dispatch attempt binding")
    return {"attempt_id": handle_id, "attempt_generation": generation}


def cancel_proven_attempt(deps: LifecycleDeps, *, actor: dict, job_id: str, node_uuid: str,
                          handle_id: str, generation: int) -> None:
    """取得宿主快停及串行清理回执后才发出可信精确取消确认。"""
    attempt = _attempt_fields(handle_id, generation)
    expected = {"job_id": job_id, **attempt}
    try:
        stop = _dispatch_and_wait(deps, actor, node_uuid, NODE_VENV_CANCEL_PREPARE,
            {"request_id": f"{handle_id}-cancel-{uuid.uuid4().hex}", **expected}, uncertain_after_dispatch_attempt=True)
        if stop.get("ok") is not True or stop.get("stopped") is not True or any(stop.get(k) != v for k, v in expected.items()):
            raise VenvDispatchUncertainError("节点取消快停回执与任务绑定不匹配")
        cleaned = _dispatch_and_wait(deps, actor, node_uuid, NODE_VENV_CLEANUP,
            {"request_id": f"{handle_id}-cancel-cleanup-{uuid.uuid4().hex}", **expected, "retain_artifacts": False},
            uncertain_after_dispatch_attempt=True)
        if cleaned.get("ok") is not True or cleaned.get("cleaned") is not True or any(cleaned.get(k) != v for k, v in expected.items()):
            raise VenvDispatchUncertainError("节点未提供匹配的任务清理回执")
        _apply_cleanup_capture_proof(deps,actor,job_id,node_uuid,handle_id,cleaned)
        # Core 侧凭据保留精确身份用于 ACK 重试；本地监控不得继续探测已确认
        # 清理完毕的工作负载。为延迟或可靠的最终日志投递保留有界的
        # 输出/脱敏元数据。
        from . import state_cache
        _RUNTIME_LAUNCH_SPECS.pop(handle_id, None)
        _drop_progress_binding(handle_id, "prepare")
        _drop_progress_binding(handle_id, "launch")
        try:
            state_cache.remove_active_exec(handle_id)
            state_cache.delete_prep_state(handle_id)
            if not (state_cache.load_exec_state(handle_id) or {}).get("reliable_output_ack_pending"):
                state_cache.delete_exec_state(handle_id)
        except Exception as local_exc:
            Log.warning(f"cancelled attempt local state cleanup deferred: {type(local_exc).__name__}")
        if deps.publish_cancellation_receipt is None:
            raise VenvDispatchUncertainError("trusted cancellation receipt publication unavailable")
        deps.publish_cancellation_receipt("runner.exec.state_changed", {
            "job_id": job_id, "handle_id": handle_id, "runner_kind": "venv", "node_uuid": node_uuid,
            "state": "cancelled", "cancel_cleanup_ack": True, "dispatch_id": handle_id.removeprefix("dispatch-"),
            "queue_entry_version": generation, "ts": _now_ms(),
        })
    except Exception as exc:
        raise VenvDispatchUncertainError("Venv取消清理尚未确认，保留资源租约") from exc


def _apply_cleanup_capture_proof(deps, actor, job_id, node_uuid, handle_id, result):
    """核验 cleanup 回执中的可靠输出捕获证明并提交封章。

    仅当节点声明 reliable_output 且捕获已关闭时生效；final/ack 序号与
    不完整标记类型非法时报不确定。ack 落后于 final 时把 exec state 标
    记为待 ACK，等待后续可靠输出补投。
    """
    if (deps.seal_cleanup_output is None or result.get("reliable_output") is not True
            or result.get("output_capture_closed") is not True):
        return
    final,ack=result.get("output_final_seq"),result.get("output_ack_seq")
    partial=result.get("output_capture_incomplete")
    if type(final) is not int or type(ack) is not int or not -1<=ack<=final or type(partial) is not bool:
        raise VenvDispatchUncertainError("invalid signed output cleanup proof")
    deps.seal_cleanup_output(job_id,handle_id,node_uuid,dict(result))
    if ack<final:
        from . import state_cache
        existing=state_cache.load_exec_state(handle_id) or {}
        state_cache.save_exec_state(handle_id,{**existing,"handle_id":handle_id,"job_id":job_id,
            "node_uuid":node_uuid,"actor_context":dict(actor),"reliable_output":True,
            "reliable_output_ack_pending":True,"reliable_output_final_seq":final})


def _cleanup_bound_attempt(deps: LifecycleDeps, *, actor: dict, job_id: str, node_uuid: str,
                           handle_id: str, generation: int | None) -> None:
    """对绑定了 attempt 世代的执行发起 cleanup 并核验回执；无世代时跳过。"""
    if generation is None:
        return
    identity = {"job_id": job_id, **_attempt_fields(handle_id, generation)}
    try:
        result = _dispatch_and_wait(deps, actor, node_uuid, NODE_VENV_CLEANUP,
            {"request_id": str(uuid.uuid4()), **identity, "retain_artifacts": False},
            uncertain_after_dispatch_attempt=True)
        if result.get("ok") is not True or result.get("cleaned") is not True or any(result.get(k) != v for k, v in identity.items()):
            raise VenvDispatchUncertainError("节点清理回执不匹配")
        _apply_cleanup_capture_proof(deps,actor,job_id,node_uuid,handle_id,result)
    except Exception as exc:
        raise VenvDispatchUncertainError("旧派发世代未经清理确认，禁止自动重试") from exc


def _cancel_check(deps: LifecycleDeps, *, actor: dict, job_id: str, node_uuid: str,
                  handle_id: str, generation: int | None):
    """新的确定性派发周期性检查持久取消状态；失败时禁止继续 launch。"""
    if generation is None:
        return lambda **_kwargs: None
    if deps.check_cancellation is None:
        raise VenvDispatchUncertainError("确定性派发缺少取消状态检查")
    last = [float("-inf")]

    def check(*, force: bool = False):
        """带 2 秒节流的取消状态检查；确认取消后禁止派发重放。"""
        now = deps.clock()
        if not force and now - last[0] < 2.0:
            return
        last[0] = now
        try:
            cancelled = deps.check_cancellation(job_id, handle_id, generation, node_uuid)
        except Exception as exc:
            raise VenvDispatchUncertainError("任务取消状态无法确认") from exc
        if type(cancelled) is not bool:
            raise VenvDispatchUncertainError("任务取消状态无效")
        if cancelled:
            cancel_proven_attempt(deps, actor=actor, job_id=job_id, node_uuid=node_uuid,
                                  handle_id=handle_id, generation=generation)
            raise VenvDispatchUncertainError("Venv任务已按取消意图完成清理，禁止派发重放")

    return check


class _VenvDispatchRejectedError(VenvDispatchError):
    """节点明确拒绝请求，且确认未创建目标资源。"""

    def __init__(self, message: str, *, preparation_logs_incomplete: bool = False):
        """记录拒绝消息并标记准备日志是否不完整。"""
        super().__init__(message)
        self.preparation_logs_incomplete = preparation_logs_incomplete


@dataclass(frozen=True)
class PrepHandleData:
    """prepare 阶段成功后的句柄数据：派发句柄与目标节点。"""

    handle_id: str
    node_uuid: str


@dataclass(frozen=True)
class ExecHandleData:
    """launch 阶段成功后的执行句柄数据：进程身份、节点、任务与启动时间。"""

    handle_id: str
    process_id: str
    node_uuid: str
    job_id: str
    started_at_ms: int


def _progress_token(handle_id: str, job_id: str, operation: str) -> str:
    """生成进度令牌并登记 SHA-256 哈希绑定；存储失败时返回空串（不阻断主流程）。"""
    from . import state_cache
    token = uuid.uuid4().hex
    try:
        state_cache.save_prep_state(f"log-{handle_id}-{operation}", {
            "job_id": job_id, "token_sha256": hashlib.sha256(token.encode("ascii")).hexdigest(),
        })
    except Exception as exc:
        Log.warning(f"preparation log binding unavailable: {type(exc).__name__}")
        return ""
    return token


def _drop_progress_binding(handle_id: str, operation: str) -> None:
    """关闭进度令牌绑定：写入 closed_at 作为有界排空窗口。"""
    from . import state_cache
    try:
        key = f"log-{handle_id}-{operation}"
        binding = state_cache.load_prep_state(key)
        if binding:
            # 网关异步投递可能在操作完成后才到达；只保留短期有界的
            # 排空窗口证明。
            state_cache.save_prep_state(key, {**binding, "closed_at": time.time()})
    except Exception:
        # 绑定只存证明哈希、自动过期，且仍需 training-core 当前执行的
        # 授权；失败可安全忽略。
        pass


def _startup_failure_label(exc: Exception) -> str:
    """把启动失败归类为已知固定类别；绝不回显底层错误原文（可能含私有参数）。"""
    # 只匹配已知的固定失败类别；底层错误消息可能包含私有命令参数或
    # 环境值，绝不外传。
    detail = str(exc).lower()
    if "native account isolation startup failed" in detail or "systemd" in detail:
        return "isolation"
    if "cap_sys_admin" in detail or "quota" in detail or "配额卷" in detail:
        return "quota"
    if "entrypoint" in detail or "训练入口文件不存在" in detail:
        return "entrypoint"
    if "modulenotfounderror" in detail:
        return "dependency"
    if "隔离账户" in detail or "系统账户" in detail:
        return "account"
    return "generic"


def _prepare_failure_label(exc: Exception) -> str:
    """返回已知的准备失败诊断类别，不包含命令参数。"""
    detail = str(exc).lower()
    known = (
        ("package install failed:", "package_install"),
        ("environment create failed:", "venv_create"),
        ("environment python version verification failed:", "venv_verify"),
        ("requirements must not reference direct urls or local paths", "requirements_direct"),
        ("requirements must contain only pep508", "requirements_invalid"),
        ("requirements file exceeds bounded installer input", "requirements_invalid"),
        ("requirements artifact is not verified", "requirements_invalid"),
        ("wheel metadata", "wheel_metadata"),
        ("wheel dependency", "wheel_metadata"),
        ("wheel is not verified", "wheel_unverified"),
        ("offline installer requires verified wheels", "wheel_unverified"),
        ("offline install requires wheel directories", "wheel_unverified"),
        ("wheelhouse archive contains no wheel files", "wheel_unverified"),
        ("pep508 validator unavailable", "installer_unavailable"),
        ("installer output delivery failed", "installer_output"),
        ("installer output exceeded bounded sequence range", "installer_output"),
    )
    for marker, category in known:
        if marker in detail:
            return category
    if "quota" in detail or "配额" in detail:
        return "quota"
    return "generic"


def _preparation_log(deps, job_id, handle_id, stream, offset, text) -> bool:
    """尽力发布一条 prepare/launch 阶段日志；回调缺失或失败时静默跳过。"""
    if deps.publish_preparation_log is not None:
        try:
            deps.publish_preparation_log(job_id, handle_id, stream, offset, text)
            return True
        except Exception as exc:
            Log.warning(f"preparation log unavailable: {type(exc).__name__}")
    return False


def _preparation_log_warning(deps, job_id, handle_id) -> bool:
    """发布 preparation_logs_incomplete 告警记录（stderr 固定偏移 90_500_000）。"""
    return _preparation_log(deps, job_id, handle_id, "stderr", 90_500_000,
                            _prep_record(stage="preparation_logs_incomplete"))


def _preparation_logs_incomplete(result: object) -> bool:
    """仅节点显式签名的布尔字段才构成 prepare 日志不完整告警。"""
    if not isinstance(result, Mapping) or "preparation_logs_incomplete" not in result:
        return False
    value = result["preparation_logs_incomplete"]
    if type(value) is not bool:
        raise VenvDispatchUncertainError("prepare log completeness receipt is invalid")
    return value


def do_prepare(
    job,
    allocation,
    deps: LifecycleDeps,
    *,
    handle_id: str | None = None,
    dispatch_id: str = "",
    request_digest: str = "",
    attempt_generation: int | None = None,
) -> PrepHandleData:
    """准备 venv 执行环境：构建 spec、落盘 prep state 并派发节点 prepare 动作。

    派发前写入运行时 launch spec（含 Secret），先发布 preparing 事件再
    dispatch；失败路径按拒绝/不确定区分清理策略，并在 V3 派发下补齐
    preparation 日志标记。

    Args:
        job: 训练任务对象。
        allocation: 节点分配结果。
        deps: 生命周期依赖集合。
        handle_id: 指定派发句柄；缺省生成 uuid。
        dispatch_id: V3 派发的 dispatch id；空串表示非 V3 路径。
        request_digest: V3 派发请求摘要，写入 prep state 供幂等复验。
        attempt_generation: 确定性派发的 attempt 世代号。

    Returns:
        PrepHandleData（handle_id 与 node_uuid）。

    Raises:
        VenvDispatchError: 节点派发失败或超时。
        VenvDispatchUncertainError: 派发结果不确定或取消状态无法确认。
        ValueError: attempt 绑定字段非法。
    """
    from .venv_spec import build_venv_run_spec
    from . import state_cache

    req_url = deps.presign_requirements(job) if deps.presign_requirements is not None else None
    spec = build_venv_run_spec(job, allocation, requirements_url=req_url)
    handle_id = str(handle_id or uuid.uuid4())
    spec_payload = spec.to_node_payload()
    attempt = _attempt_fields(handle_id, attempt_generation)
    spec_payload.update(attempt)
    if any(item.get('transfer_protocol')=='guarded_chunk_v1' for item in spec_payload.get('input_file_refs',[])):
        spec_payload['project_id']=str(job.project_id)
    check_cancel = _cancel_check(deps, actor=dict(deps.actor_context or {}), job_id=str(job.job_id),
                                 node_uuid=spec.node_uuid, handle_id=handle_id, generation=attempt_generation)
    check_cancel(force=True)
    # prepare / launch 各自使用独立的 operation request_id，避免 v3 dispatch 下
    # 两者共用 dispatch-<id> 造成 operation 结果互相串台。
    # 后缀是跨端契约：节点 bundle 的 output 事件会剥离 `-launch` 还原 exec_handle
    # （见 node/handler.py），两侧必须同步修改。
    spec_payload["request_id"] = f"{handle_id}-prepare" if dispatch_id else handle_id
    secret_env_keys = _secret_env_keys(job)
    _store_runtime_launch_spec(handle_id, spec_payload, secret_env_keys)
    state = {
        "job_id": job.job_id,
        "project_id": job.project_id,
        "node_uuid": spec.node_uuid,
        "spec": _redact_spec_env(spec_payload, secret_env_keys),
        "secret_env_keys": list(secret_env_keys),
        "collect_artifacts": spec_payload.get("collect_artifacts") is True,
        "actor_context": dict(deps.actor_context or {}),
        "created_at_ms": _now_ms(),
        **attempt,
    }
    if dispatch_id:
        state["dispatch_id"] = str(dispatch_id)
        state["request_digest"] = str(request_digest)
    try:
        state_cache.save_prep_state(handle_id, state)
    except Exception:
        if dispatch_id:
            _RUNTIME_LAUNCH_SPECS.pop(handle_id, None)
        raise
    # B1 修复：先 publish "preparing" 事件再 dispatch 节点命令。
    # 订阅者收到 preparing 时表示"正在准备中"，而非"已准备完成"。
    event_payload = {
        "handle_id": handle_id,
        "job_id": job.job_id,
        "runner_kind": "venv",
        "state": "preparing",
        "ts": _now_ms(),
    }
    if not dispatch_id:
        deps.publish_event("runner.exec.state_changed", event_payload)
    else:
        try:
            deps.publish_event("runner.exec.state_changed", event_payload)
        except Exception:
            _pop_runtime_launch_spec(handle_id, secret_env_keys)
            state_cache.delete_prep_state(handle_id)
            raise
    prepare_payload = _prepare_payload(spec_payload)
    if dispatch_id:
        token = _progress_token(handle_id, str(job.job_id), "prepare")
        if token:
            prepare_payload["progress_token"] = token
        _preparation_log(deps, str(job.job_id), handle_id, "stdout", 0,
                         _prep_record(stage="node_allocated"))
    try:
        check_cancel(force=True)
        prepare_result = _dispatch_and_wait(
            deps, state["actor_context"], spec.node_uuid, NODE_VENV_PREPARE,
            prepare_payload, uncertain_after_dispatch_attempt=bool(dispatch_id), before_poll=check_cancel,
        )
        if dispatch_id and _preparation_logs_incomplete(prepare_result):
            state["preparation_logs_incomplete"] = True
            state["preparation_log_warning_committed"] = _preparation_log_warning(deps, str(job.job_id), handle_id)
            state_cache.save_prep_state(handle_id, state)
        check_cancel(force=True)
    except VenvDispatchUncertainError:
        # 传输级失败后节点可能仍在安装依赖。丢弃原始 Secret，但保留确定
        # 性的、已脱敏的 prep 身份；绝不宣告补偿或自动重放下一次准备。
        _RUNTIME_LAUNCH_SPECS.pop(handle_id, None)
        raise
    except Exception as prepare_exc:
        try:
            check_cancel(force=True)
            _cleanup_bound_attempt(deps, actor=state["actor_context"], job_id=str(job.job_id),
                                   node_uuid=spec.node_uuid, handle_id=handle_id, generation=attempt_generation)
        except VenvDispatchUncertainError:
            _RUNTIME_LAUNCH_SPECS.pop(handle_id, None)
            raise
        if dispatch_id:
            if isinstance(prepare_exc, _VenvDispatchRejectedError) and prepare_exc.preparation_logs_incomplete:
                _preparation_log_warning(deps, str(job.job_id), handle_id)
            _preparation_log(deps, str(job.job_id), handle_id, "stderr", 90000000,
                             _prep_record(stage="prepare_failed", reason=_prepare_failure_label(prepare_exc)))
            _drop_progress_binding(handle_id, "prepare")
        # A4 修复：prepare 失败时清理 prep state，避免孤儿状态残留（TTL 1h）。
        if dispatch_id:
            try:
                _pop_runtime_launch_spec(handle_id, secret_env_keys)
            except Exception:
                pass
        try:
            state_cache.delete_prep_state(handle_id)
        except Exception as cleanup_exc:
            Log.warning(
                f"[training-runner-venv] prep state cleanup failed "
                f"handle={handle_id}: {cleanup_exc}"
            )
        raise
    if dispatch_id:
        _preparation_log(deps, str(job.job_id), handle_id, "stdout", 91000000,
                         _prep_record(stage="prepare_complete"))
    return PrepHandleData(handle_id=handle_id, node_uuid=spec.node_uuid)


def do_launch(
    prep_handle_id: str,
    deps: LifecycleDeps,
    *,
    exec_handle_id: str | None = None,
    before_launch: Callable[[str], None] | None = None,
) -> ExecHandleData:
    """从 prep state 启动训练进程：核验取消状态、派发节点 launch 并落盘 exec state。

    V3 派发（exec_handle_id 非空）时复用既有 exec state 做幂等返回；
    失败路径按拒绝/不确定区分补偿，process identity 不确定时抛
    VenvDispatchUncertainError 禁止自动重放。

    Args:
        prep_handle_id: prepare 阶段句柄。
        deps: 生命周期依赖集合。
        exec_handle_id: V3 派发指定的执行句柄；None 表示非 V3 路径。
        before_launch: 派发前的回调（用于 V3 分配副作用登记）。

    Returns:
        ExecHandleData（执行句柄、进程身份、节点、任务与启动时间）。

    Raises:
        VenvDispatchError: prep state 缺失、派发失败或超时。
        VenvDispatchUncertainError: 派发结果或进程身份不确定。
    """
    from . import state_cache
    from .monitor import add_active_exec

    prep = state_cache.load_prep_state(prep_handle_id)
    if prep is None:
        raise VenvDispatchError(f"prep handle not found: {prep_handle_id}")

    node_uuid = str(prep["node_uuid"])
    job_id = str(prep["job_id"])
    project_id = str(prep["project_id"])
    secret_env_keys = tuple(str(k) for k in (prep.get("secret_env_keys") or ()))
    actor = dict(prep.get("actor_context") or deps.actor_context or {})
    dispatch_id = str(prep.get("dispatch_id") or "")
    request_digest = str(prep.get("request_digest") or "")
    is_v3_dispatch = exec_handle_id is not None
    if is_v3_dispatch and prep.get("preparation_logs_incomplete") is True and prep.get("preparation_log_warning_committed") is not True:
        prep["preparation_log_warning_committed"] = _preparation_log_warning(deps, job_id, prep_handle_id)
        state_cache.save_prep_state(prep_handle_id, prep)
    chosen_exec_handle_id = str(exec_handle_id or uuid.uuid4())
    generation = prep.get("attempt_generation")
    attempt = _attempt_fields(chosen_exec_handle_id, generation)
    check_cancel = _cancel_check(deps, actor=actor, job_id=job_id, node_uuid=node_uuid,
                                 handle_id=chosen_exec_handle_id, generation=generation)
    check_cancel(force=True)
    if exec_handle_id:
        existing = state_cache.load_exec_state(chosen_exec_handle_id)
        if existing is not None:
            _validate_deterministic_exec_state(
                existing,
                exec_handle_id=chosen_exec_handle_id,
                job_id=job_id,
                node_uuid=node_uuid,
                dispatch_id=dispatch_id,
                request_digest=request_digest,
            )
            return ExecHandleData(
                chosen_exec_handle_id,
                existing["process_id"],
                node_uuid,
                job_id,
                existing["started_at_ms"],
            )

    if before_launch is not None:
        before_launch(chosen_exec_handle_id)
    spec_payload = _pop_runtime_launch_spec(
        prep_handle_id,
        secret_env_keys,
    ) or dict(prep.get("spec") or {})
    spec_payload.update(attempt)
    exec_handle_id = chosen_exec_handle_id
    # prepare 与 launch 必须使用不同的节点 operation request_id：两者共用
    # 同一个 id 时，launch 轮询会读到 prepare 遗留的 completed/ready 结果
    # （没有 pid），从而误判「process identity 不确定」并把该 dispatch 写成
    # uncertain 永久禁止重放。exec_handle 本身仍保持 dispatch-<id> 作为执行身份。
    spec_payload["request_id"] = (
        f"{exec_handle_id}-launch" if is_v3_dispatch else exec_handle_id
    )
    launch_payload = _launch_payload(spec_payload)
    reliable_output = False
    if is_v3_dispatch:
        token = _progress_token(exec_handle_id, job_id, "launch")
        if token:
            launch_payload["progress_token"] = token
        _preparation_log(deps, job_id, exec_handle_id, "stdout", 92000000,
                         _prep_record(stage="launch_start"))
    try:
        check_cancel(force=True)
        reliable_output = bool(is_v3_dispatch and generation is not None
            and deps.reliable_output_enabled is not None and deps.reliable_output_enabled(job_id,exec_handle_id,node_uuid))
        if reliable_output:
            if deps.open_reliable_output is None:
                raise VenvDispatchError("durable reliable output intent unavailable")
            deps.open_reliable_output(job_id,exec_handle_id,node_uuid)
            launch_payload["reliable_output"] = True
        check_cancel(force=True)
        launch_result = _dispatch_and_wait(
            deps,
            actor,
            node_uuid,
            NODE_VENV_LAUNCH,
            launch_payload,
            uncertain_after_dispatch_attempt=is_v3_dispatch or before_launch is not None,
            before_poll=check_cancel,
        )
        check_cancel(force=True)
    except Exception as exc:
        if not isinstance(exc, VenvDispatchUncertainError):
            check_cancel(force=True)
            _cleanup_bound_attempt(deps, actor=actor, job_id=job_id, node_uuid=node_uuid,
                                   handle_id=exec_handle_id, generation=generation)
        if is_v3_dispatch:
            if not isinstance(exc, VenvDispatchUncertainError):
                _preparation_log(deps, job_id, exec_handle_id, "stderr", 93000000,
                                 _prep_record(stage="startup_failed", reason=_startup_failure_label(exc)))
                _drop_progress_binding(prep_handle_id, "prepare")
                _drop_progress_binding(exec_handle_id, "launch")
            if generation is None or not isinstance(exc, VenvDispatchUncertainError):
                try:
                    state_cache.delete_prep_state(prep_handle_id)
                except Exception:
                    pass
        raise
    process_id = (
        _extract_v3_process_id(launch_result)
        if is_v3_dispatch
        else _extract_process_id(launch_result)
    )
    if not process_id:
        if is_v3_dispatch or before_launch is not None:
            raise VenvDispatchUncertainError(
                "Venv launch 已接受但 process identity 不确定"
            )
        raise VenvDispatchError(f"venv launch returned no process_id: {launch_result!r}")

    started_at_ms = _now_ms()
    exec_state = {
        "handle_id": exec_handle_id,
        "process_id": process_id,
        "node_uuid": node_uuid,
        "job_id": job_id,
        "project_id": project_id,
        "started_at_ms": started_at_ms,
        # 运行时长上限由 monitor 看门狗执行并跨重启保留，节点侧的时限只是第一道。
        "timeout_seconds": _nonnegative_int(spec_payload.get("timeout_seconds")),
        "actor_context": actor,
        # V3 派发在 Core 提交 allocating -> dispatching 之前就返回调度器。
        # 监控投影保持 preparing，避免抢跑 Core 提交或吞掉后续的 running
        # 信号。
        "last_known_state": "preparing" if is_v3_dispatch else "running",
        "collect_artifacts": spec_payload.get("collect_artifacts") is True,
        **({"preparation_logs_incomplete": True,
            "preparation_log_warning_committed": prep.get("preparation_log_warning_committed") is True}
           if prep.get("preparation_logs_incomplete") is True else {}),
        "reliable_output": reliable_output,
        "exit_code": None,
        "spec": _redact_spec_env(spec_payload, secret_env_keys),
        "secret_env_keys": list(secret_env_keys),
        **attempt,
    }
    if dispatch_id:
        exec_state["dispatch_id"] = dispatch_id
        exec_state["request_digest"] = request_digest
    try:
        state_cache.save_exec_state(exec_handle_id, exec_state)
    except Exception as state_exc:
        if not is_v3_dispatch:
            raise
        try:
            cleanup_result = _dispatch_and_wait(
                deps,
                actor,
                node_uuid,
                NODE_VENV_CLEANUP,
                {
                    "request_id": str(uuid.uuid4()),
                    "job_id": job_id,
                    "retain_artifacts": False,
                    **attempt,
                },
            )
            if attempt and (cleanup_result.get("cleaned") is not True or cleanup_result.get("job_id") != job_id or any(cleanup_result.get(k) != v for k, v in attempt.items())):
                raise VenvDispatchUncertainError("cleanup attempt proof mismatch")
        except Exception as cleanup_exc:
            raise VenvDispatchUncertainError(
                "Venv 已启动但 exec state 与清理结果不确定"
            ) from cleanup_exc
        try:
            state_cache.delete_prep_state(prep_handle_id)
        except Exception:
            pass
        raise VenvDispatchError(
            "Venv exec state 写入失败，进程已清理"
        ) from state_exc
    if not is_v3_dispatch:
        state_cache.delete_prep_state(prep_handle_id)
        add_active_exec(exec_handle_id)
    else:
        try:
            state_cache.delete_prep_state(prep_handle_id)
        except Exception as exc:
            Log.warning(
                f"[training-runner-venv] delete prep state failed "
                f"handle={prep_handle_id}: {exc}"
            )
        try:
            add_active_exec(exec_handle_id)
        except Exception as exc:
            Log.warning(
                f"[training-runner-venv] active exec registry update failed "
                f"handle={exec_handle_id}: {exc}"
            )

    if deps.open_realtime_stream is not None:
        for stream in ("stdout", "stderr"):
            try:
                deps.open_realtime_stream(f"jobs/{job_id}/{stream}", actor)
            except Exception as exc:
                Log.warning(
                    f"[training-runner-venv] realtime stream open failed "
                    f"job={job_id} stream={stream}: {exc}"
                )

    _enable_gpu_sampling_if_available(deps, actor, node_uuid, job_id)

    event_payload = {
        "handle_id": exec_handle_id,
        "job_id": job_id,
        "runner_kind": "venv",
        "state": "running",
        "started_at": started_at_ms // 1000,
        "ts": started_at_ms,
    }
    if not is_v3_dispatch:
        deps.publish_event("runner.exec.state_changed", event_payload)
    return ExecHandleData(exec_handle_id, process_id, node_uuid, job_id, started_at_ms)


def _validate_deterministic_exec_state(
    state: object,
    *,
    exec_handle_id: str,
    job_id: str,
    node_uuid: str,
    dispatch_id: str,
    request_digest: str,
) -> None:
    """严格校验既有 exec state 的每个字段类型与值，证明其属于当前确定性派发。"""
    valid_states = {"running", "paused", "completed", "failed", "killed"}
    if (
        type(state) is not dict
        or type(state.get("handle_id")) is not str
        or state["handle_id"] != exec_handle_id
        or type(state.get("process_id")) is not str
        or not state["process_id"].strip()
        or type(state.get("job_id")) is not str
        or state["job_id"] != job_id
        or type(state.get("node_uuid")) is not str
        or state["node_uuid"] != node_uuid
        or type(state.get("started_at_ms")) is not int
        or state["started_at_ms"] <= 0
        or type(state.get("last_known_state")) is not str
        or state["last_known_state"] not in valid_states
        or type(state.get("dispatch_id")) is not str
        or state["dispatch_id"] != dispatch_id
        or type(state.get("request_digest")) is not str
        or state["request_digest"] != request_digest
    ):
        raise VenvDispatchUncertainError(
            "deterministic exec state 无法证明既有执行身份"
        )


def _secret_env_keys(job) -> tuple[str, ...]:
    """收集需要在 spec 与日志中脱敏的 Secret 环境变量名（含 SM_TRACKING_TOKEN）。"""
    keys = [
        str(ref)
        for ref in (job.secret_refs or ())
        if str(ref).strip()
    ]
    for binding in (job.secret_bindings or ()):
        env_name = str(binding.env_name or '').strip()
        if env_name and env_name not in keys:
            keys.append(env_name)
    if "SM_TRACKING_TOKEN" not in keys:
        keys.append("SM_TRACKING_TOKEN")
    return tuple(keys)


def _store_runtime_launch_spec(handle_id: str, spec_payload: dict, secret_env_keys: tuple[str, ...]) -> None:
    """暂存含原始 Secret 的运行 spec（仅有 Secret 键时），供 launch 取回。"""
    if secret_env_keys:
        _RUNTIME_LAUNCH_SPECS[str(handle_id)] = dict(spec_payload or {})


def _pop_runtime_launch_spec(handle_id: str, secret_env_keys: tuple[str, ...]) -> Optional[dict]:
    """取出并移除暂存的运行 spec；含 Secret 键但暂存缺失时拒绝以脱敏 env 启动。"""
    payload = _RUNTIME_LAUNCH_SPECS.pop(str(handle_id), None)
    if payload is None and secret_env_keys:
        raise VenvDispatchError("runtime Secret payload missing; refusing to launch with redacted env")
    return dict(payload) if isinstance(payload, dict) else None


def _redact_spec_env(spec_payload: dict, secret_env_keys: tuple[str, ...]) -> dict:
    """生成脱敏副本：Secret 环境变量值与预签名 URL 替换为占位符。"""
    redacted = dict(spec_payload or {})
    if "input_file_refs" in redacted:
        redacted["input_file_refs"] = [
            ({**item, "presigned_url": SECRET_REDACTED_VALUE} if "presigned_url" in item else dict(item)) for item in redacted["input_file_refs"]
        ]
    if redacted.get("code_repo_ref"):
        redacted["code_repo_ref"] = {**redacted["code_repo_ref"], "presigned_url": SECRET_REDACTED_VALUE}
    if not secret_env_keys:
        return redacted
    key_set = set(secret_env_keys)
    env = []
    for item in redacted.get("env") or ():
        if not isinstance(item, dict):
            continue
        copied = dict(item)
        if str(copied.get("key") or "") in key_set:
            copied["value"] = SECRET_REDACTED_VALUE
        env.append(copied)
    redacted["env"] = env
    return redacted


def do_signal(exec_handle_id: str, signal: str, deps: LifecycleDeps) -> None:
    """向运行中的训练进程发送 TERM/KILL/PAUSE/RESUME 信号。

    进程已退出（no such process 等）时幂等吸收；PAUSE/RESUME 会把 exec
    state 投影为 paused/running，真实终态由 monitor 探针确认。

    Args:
        exec_handle_id: 执行句柄 ID。
        signal: 信号名（ALLOWED_SIGNALS 之一）。
        deps: 生命周期依赖集合。

    Raises:
        ValueError: signal 不在白名单内时。
        VenvDispatchError: 节点派发失败时（幂等吸收的进程不存在错误除外）。
    """
    from src.plugin_sdk.workload import ALLOWED_SIGNALS
    from . import state_cache

    if signal not in ALLOWED_SIGNALS:
        raise ValueError(f"signal 非法: {signal!r}")
    exec_state = state_cache.load_exec_state(exec_handle_id)
    if exec_state is None:
        return
    last_state = str(exec_state.get("last_known_state") or "")
    if last_state in ("completed", "failed", "killed") and signal in ("TERM", "KILL"):
        return

    actor = dict(exec_state.get("actor_context") or deps.actor_context or {})
    payload = {
        "request_id": str(uuid.uuid4()),
        "job_id": str(exec_state.get("job_id") or ""),
        "pid": _pid_value(str(exec_state.get("process_id") or "")),
        "signal": SIGNAL_TO_NODE_SIGNAL[signal],
    }
    try:
        _dispatch_and_wait(deps, actor, str(exec_state["node_uuid"]), NODE_VENV_SIGNAL, payload)
    except VenvDispatchError as exc:
        msg = str(exc).lower()
        if any(s in msg for s in ("no such process", "not running", "already exited")):
            return
        raise
    if signal == "PAUSE":
        state_cache.update_exec_state(exec_handle_id, last_known_state="paused")
    if signal == "RESUME":
        state_cache.update_exec_state(exec_handle_id, last_known_state="running")


def do_probe(exec_handle_id: str, deps: LifecycleDeps) -> dict:
    """探测训练进程当前状态并把终态写回 exec state。

    未知 handle 视为 killed；已处于终态直接返回缓存。运行中则向节点发
    起 probe 解析真实状态与退出码，并更新完成时间与心跳；probe 失败时
    保留最后已知状态。

    Args:
        exec_handle_id: 执行句柄 ID。
        deps: 生命周期依赖集合。

    Returns:
        含 state/exit_code/last_heartbeat（终态另含 finished_at）的字典。
    """
    from .monitor import _parse_probe_state
    from . import state_cache

    exec_state = state_cache.load_exec_state(exec_handle_id)
    if exec_state is None:
        return {"state": "killed", "exit_code": 137, "last_heartbeat": None}
    last_state = str(exec_state.get("last_known_state") or "running")
    if last_state in ("completed", "failed", "killed"):
        finished_at = exec_state.get("finished_at")
        if type(finished_at) is not int or finished_at <= 0:
            finished_at = None
        return {
            "state": last_state,
            "exit_code": exec_state.get("exit_code"),
            "last_heartbeat": exec_state.get("last_heartbeat_ms"),
            "finished_at": finished_at,
        }

    actor = dict(exec_state.get("actor_context") or deps.actor_context or {})
    payload = {
        "request_id": str(uuid.uuid4()),
        "job_id": str(exec_state.get("job_id") or ""),
        "pid": _pid_value(str(exec_state.get("process_id") or "")),
        **({"handle_id":exec_handle_id} if exec_state.get("reliable_output") is True else {}),
    }
    try:
        probe = _dispatch_and_wait(deps, actor, str(exec_state["node_uuid"]), NODE_VENV_PROBE, payload)
    except VenvDispatchError:
        return {
            "state": last_state,
            "exit_code": None,
            "last_heartbeat": None,
            "finished_at": None,
        }
    state, exit_code = _parse_probe_state(probe or {})
    observed_finished_at = probe.get("finished_at")
    if (
        type(observed_finished_at) in (int, float)
        and math.isfinite(observed_finished_at)
        and observed_finished_at > 0
    ):
        finished_at = int(observed_finished_at)
    else:
        finished_at = exec_state.get("finished_at")
        if type(finished_at) is not int or finished_at <= 0:
            finished_at = None
    state_cache.update_exec_state(
        exec_handle_id,
        last_known_state=state,
        exit_code=exit_code,
        last_heartbeat_ms=probe.get("last_heartbeat_ms") if isinstance(probe, dict) else None,
        finished_at=finished_at,
    )
    return {
        "state": state,
        "exit_code": exit_code,
        "last_heartbeat": probe.get("last_heartbeat_ms"),
        "finished_at": finished_at,
    }


def do_collect_logs(exec_handle_id: str, since_offset: int, deps: LifecycleDeps, *, stream: str = "stdout") -> dict:
    """从插件自有节点输出缓存读取日志。

    Args:
        exec_handle_id: 执行句柄 ID。
        since_offset: 起始字节偏移（非负）。
        deps: 生命周期依赖集合（此路径不直接消费）。
        stream: 日志流（stdout/stderr）。

    Returns:
        含 stream/offset/data 的字典；未知 handle 返回空增量。

    Raises:
        ValueError: since_offset 为负或 stream 非法时。
        VenvDispatchError: exec state 缺少 job_id 时。
    """
    from . import state_cache

    if since_offset < 0:
        raise ValueError("since_offset 必须 >= 0")
    if stream not in ("stdout", "stderr"):
        raise ValueError(f"stream 必须是 stdout/stderr: {stream!r}")
    exec_state = state_cache.load_exec_state(exec_handle_id)
    if exec_state is None:
        return {"stream": stream, "offset": since_offset, "data": b""}
    job_id = str(exec_state.get("job_id") or "")
    if not job_id:
        raise VenvDispatchError("exec state missing job_id")

    del deps
    data = state_cache.read_node_output(exec_handle_id, stream, since_offset)
    if data:
        state_cache.save_log_offset(exec_handle_id, stream, since_offset + len(data))
    return {"stream": stream, "offset": since_offset, "data": data}


def _enable_gpu_sampling_if_available(
    deps: LifecycleDeps,
    actor: dict,
    node_uuid: str,
    job_id: str,
) -> None:
    """训练进程启动成功后确保节点按进程加速器采样已开启（尽力而为）。"""
    if deps.enable_gpu_sampling is None or deps.read_gpu_sampling is None:
        return
    from .gpu_sampling import ensure_sampling_enabled, node_has_other_active_job

    ensure_sampling_enabled(
        actor_context=actor,
        node_uuid=node_uuid,
        job_id=job_id,
        enable=deps.enable_gpu_sampling,
        read_config=deps.read_gpu_sampling,
        is_node_busy=node_has_other_active_job,
    )


def _release_gpu_sampling_if_available(
    deps: LifecycleDeps,
    actor: dict,
    node_uuid: str,
    job_id: str,
) -> None:
    """任务清理后在节点空闲时关闭采样（尽力而为）。"""
    if deps.disable_gpu_sampling is None or not node_uuid:
        return
    from .gpu_sampling import node_has_other_active_job, release_sampling

    release_sampling(
        actor_context=actor,
        node_uuid=node_uuid,
        job_id=job_id,
        disable=deps.disable_gpu_sampling,
        is_node_busy=node_has_other_active_job,
    )


def do_cleanup(exec_handle_id: str, retain_artifacts: bool, deps: LifecycleDeps) -> bool:
    """清理训练执行：移除活跃登记、关闭实时流、派发节点 cleanup 并发布事件。

    节点清理失败时保留 exec state（待补投可靠输出）与错误汇总，并发布
    runner.cleanup.failed；成功则删除状态与日志偏移。

    Args:
        exec_handle_id: 执行句柄 ID。
        retain_artifacts: 是否保留制品（True 时节点侧不删除工作目录）。
        deps: 生命周期依赖集合。

    Returns:
        清理是否全部成功（无 cleanup_errors）。
    """
    from . import state_cache
    from .monitor import remove_active_exec

    exec_state = state_cache.load_exec_state(exec_handle_id)
    if exec_state is None:
        return True
    cleanup_errors: list[str] = []
    try:
        remove_active_exec(exec_handle_id)
    except Exception as exc:
        Log.warning(
            f"[training-runner-venv] remove_active_exec failed "
            f"handle={exec_handle_id}: {exc}"
        )
        cleanup_errors.append(f"remove_active_exec_failed: {exc}")

    job_id = str(exec_state.get("job_id") or "")
    actor = dict(exec_state.get("actor_context") or deps.actor_context or {})
    if deps.close_realtime_stream is not None and job_id:
        for stream in ("stdout", "stderr"):
            try:
                deps.close_realtime_stream(f"jobs/{job_id}/{stream}")
            except Exception as exc:
                Log.warning(
                    f"[training-runner-venv] realtime stream close failed "
                    f"job={job_id} stream={stream}: {exc}"
                )

    payload = {
        "request_id": str(uuid.uuid4()),
        "job_id": str(exec_state.get("job_id") or ""),
        "retain_artifacts": bool(retain_artifacts),
        **_attempt_fields(exec_handle_id, exec_state.get("attempt_generation")),
    }
    try:
        result = _dispatch_and_wait(deps, actor, str(exec_state.get("node_uuid") or ""), NODE_VENV_CLEANUP, payload)
        if payload.get("attempt_id") and (result.get("cleaned") is not True or any(result.get(k) != payload[k] for k in ("job_id", "attempt_id", "attempt_generation"))):
            raise VenvDispatchError("cleanup attempt proof mismatch")
        _apply_cleanup_capture_proof(deps,actor,job_id,str(exec_state.get("node_uuid") or ""),exec_handle_id,result)
    except VenvDispatchError as exc:
        Log.error(
            f"[training-runner-venv] cleanup dispatch failed "
            f"handle={exec_handle_id}: {exc}"
        )
        cleanup_errors.append(f"node_cleanup_failed: {exc}")
    if not cleanup_errors:
        latest = state_cache.load_exec_state(exec_handle_id)
        if latest and latest.get("reliable_output_ack_pending") is True:
            state_cache.save_exec_state(exec_handle_id, {key: latest[key] for key in (
                "handle_id", "job_id", "project_id", "node_uuid", "actor_context", "reliable_output",
                "reliable_output_ack_pending", "reliable_output_final_seq", "attempt_generation", "attempt_id",
            ) if key in latest})
        else:
            state_cache.delete_exec_state(exec_handle_id)
        state_cache.delete_log_offsets(exec_handle_id)

    # 进程已清理，若节点上再无其它任务则关闭按进程加速器采样。
    _release_gpu_sampling_if_available(
        deps, actor, str(exec_state.get("node_uuid") or ""), job_id,
    )

    event_payload = _cleanup_event_payload(
        exec_state,
        exec_handle_id=exec_handle_id,
        retain_artifacts=retain_artifacts,
    )
    if cleanup_errors:
        event_payload.update({
            "error_code": "runner.cleanup_failed",
            "error_summary": "; ".join(cleanup_errors),
        })
        _publish_cleanup_event(deps, "runner.cleanup.failed", event_payload)
    else:
        _publish_cleanup_event(deps, "runner.cleanup.completed", event_payload)
    return not cleanup_errors


def do_replay_cleanup(
    payload: Mapping[str, object],
    deps: LifecycleDeps,
) -> dict[str, object]:
    """按 cleanup failed 事件载荷重放 Venv 清理动作。

    Venv cleanup 失败后 exec state 可能已经被删除，重放动作必须使用
    失败事件中的 job/node/process 标识重新请求节点清理，而不是依赖缓存。
    """
    from . import state_cache
    from .monitor import remove_active_exec

    exec_handle_id = _payload_text(payload, "exec_handle_id") or _payload_text(payload, "handle_id")
    job_id = _payload_text(payload, "job_id")
    project_id = _payload_text(payload, "project_id")
    node_uuid = _payload_text(payload, "node_uuid")
    process_id = _payload_text(payload, "process_id")
    retain_artifacts = _payload_bool(payload, "retain_artifacts")
    actor = {"user_id": int(payload.get("actor_user_id") or 0)}
    cleanup_errors: list[str] = []

    if not job_id or not node_uuid:
        raise VenvDispatchError("cleanup replay requires job_id and node_uuid")

    if exec_handle_id:
        try:
            remove_active_exec(exec_handle_id)
        except Exception as exc:
            Log.warning(
                f"[training-runner-venv] replay remove_active_exec failed "
                f"handle={exec_handle_id}: {exc}"
            )
            cleanup_errors.append(f"remove_active_exec_failed: {exc}")

    if deps.close_realtime_stream is not None:
        for stream in ("stdout", "stderr"):
            try:
                deps.close_realtime_stream(f"jobs/{job_id}/{stream}")
            except Exception as exc:
                Log.warning(
                    f"[training-runner-venv] replay close realtime stream failed "
                    f"job={job_id} stream={stream}: {exc}"
                )

    cleanup_payload = {
        "request_id": str(uuid.uuid4()),
        "job_id": job_id,
        "retain_artifacts": retain_artifacts,
    }
    persisted = state_cache.load_exec_state(exec_handle_id) if exec_handle_id else None
    if persisted is not None:
        if str(persisted.get("job_id") or "") != job_id or str(persisted.get("node_uuid") or "") != node_uuid:
            raise VenvDispatchError("cleanup replay attempt identity mismatch")
        cleanup_payload.update(_attempt_fields(exec_handle_id, persisted.get("attempt_generation")))
    try:
        result = _dispatch_and_wait(deps, actor, node_uuid, NODE_VENV_CLEANUP, cleanup_payload)
        if cleanup_payload.get("attempt_id") and (result.get("cleaned") is not True or any(result.get(k) != cleanup_payload[k] for k in ("job_id", "attempt_id", "attempt_generation"))):
            raise VenvDispatchError("cleanup replay attempt proof mismatch")
        if exec_handle_id:
            _apply_cleanup_capture_proof(deps,actor,job_id,node_uuid,exec_handle_id,result)
    except VenvDispatchError as exc:
        Log.error(
            f"[training-runner-venv] replay cleanup dispatch failed "
            f"handle={exec_handle_id}: {exc}"
        )
        cleanup_errors.append(f"node_cleanup_failed: {exc}")

    if exec_handle_id and not cleanup_errors:
        latest = state_cache.load_exec_state(exec_handle_id)
        if latest and latest.get("reliable_output_ack_pending") is True:
            state_cache.save_exec_state(exec_handle_id, {key: latest[key] for key in (
                "handle_id", "job_id", "project_id", "node_uuid", "actor_context", "reliable_output",
                "reliable_output_ack_pending", "reliable_output_final_seq", "attempt_generation", "attempt_id",
            ) if key in latest})
        else:
            state_cache.delete_exec_state(exec_handle_id)
        state_cache.delete_log_offsets(exec_handle_id)

    event_payload = _cleanup_event_payload(
        {
            "job_id": job_id,
            "project_id": project_id,
            "node_uuid": node_uuid,
            "process_id": process_id,
        },
        exec_handle_id=exec_handle_id or f"cleanup-replay:{job_id}",
        retain_artifacts=retain_artifacts,
    )
    event_payload.update({
        "replayed": True,
        "replay_of_event_id": _payload_text(payload, "cleanup_event_id"),
        "approval_id": _payload_text(payload, "approval_id"),
        "requested_by_user_id": int(payload.get("actor_user_id") or 0),
        "idempotency_key": _payload_text(payload, "idempotency_key"),
    })
    if cleanup_errors:
        event_payload.update({
            "error_code": "runner.cleanup_failed",
            "error_summary": "; ".join(cleanup_errors),
        })
        _publish_cleanup_event(deps, "runner.cleanup.failed", event_payload)
        return {"replayed": False, "event": "runner.cleanup.failed", "errors": list(cleanup_errors)}

    _publish_cleanup_event(deps, "runner.cleanup.completed", event_payload)
    return {"replayed": True, "event": "runner.cleanup.completed", "errors": []}


def _payload_text(payload: Mapping[str, object], key: str) -> str:
    """从 cleanup replay payload 中读取短文本字段。"""
    return str(payload.get(key) or "").strip()


def _payload_bool(payload: Mapping[str, object], key: str) -> bool:
    """从 cleanup replay payload 中读取布尔字段。"""
    value = payload.get(key)
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def _is_transport_level_venv_failure(result: dict, payload_result: object) -> bool:
    """判断节点回包失败是否属于传输级不确定故障。"""
    candidates: list[dict] = []
    if isinstance(result, dict):
        candidates.append(result)
    if isinstance(payload_result, dict):
        candidates.append(payload_result)
        nested = payload_result.get("result")
        if isinstance(nested, dict):
            candidates.append(nested)
    for item in candidates:
        code = item.get("code")
        if isinstance(code, str) and code.strip().upper() in _TRANSPORT_LEVEL_VENV_CODES:
            return True
    message = " ".join(
        str(item.get(key) or "")
        for item in candidates
        for key in ("message", "error")
    ).lower()
    return any(marker in message for marker in _TRANSPORT_LEVEL_FAILURE_MARKERS)


def _extract_nested_rejection_message(payload_result: object) -> str | None:
    """解包 RPC 响应与内层节点动作结果中的确定性拒绝（ok=False）。"""
    if not isinstance(payload_result, dict):
        return None
    if payload_result.get("ok") is False:
        return str(
            payload_result.get("message")
            or payload_result.get("error")
            or payload_result
        )
    for key in ("result", "data"):
        nested = payload_result.get(key)
        if isinstance(nested, dict) and nested is not payload_result and nested.get("ok") is False:
            return str(
                nested.get("message")
                or nested.get("error")
                or payload_result.get("error")
                or payload_result.get("message")
                or nested
            )
    return None


def _extract_failed_reason(result: dict, payload_result: object) -> str:
    """从失败的节点操作结果中提取最具诊断性的错误说明。"""
    if isinstance(result, dict) and result.get("error"):
        return str(result["error"])
    if isinstance(payload_result, dict):
        for key in ("error", "message"):
            if payload_result.get(key):
                return str(payload_result[key])
        nested = payload_result.get("result")
        if isinstance(nested, dict):
            for key in ("message", "error"):
                if nested.get(key):
                    return str(nested[key])
    return str(result)


def _exact_cleanup_payload(action: str, request_id: str, result: dict) -> dict:
    """解码经认证的 HostOps RPC 信封，提取精确 cleanup 回执。"""
    if action not in {NODE_VENV_CLEANUP, NODE_VENV_CANCEL_PREPARE} or "result" not in result:
        return result
    if (result.get("ok") is not True or result.get("plugin_id") != "training-runner-venv"
            or result.get("action") != action or result.get("request_id") != request_id
            or type(result.get("result")) is not dict):
        raise VenvDispatchUncertainError("节点清理回执 RPC 绑定无效")
    return result["result"]


def _dispatch_and_wait(
    deps: LifecycleDeps,
    actor: dict,
    node_uuid: str,
    action: str,
    payload: dict,
    *,
    uncertain_after_dispatch_attempt: bool = False,
    before_poll: Callable[[], None] | None = None,
) -> dict:
    """派发节点 action 并按动作专属超时轮询结果，区分拒绝/不确定/成功。

    优先走 dispatch_node_action 签名通道，缺失时回退 shell 命令通道。
    立即返回的失败按传输级/业务级区分；轮询路径在超时前持续查询节点
    操作结果。uncertain_after_dispatch_attempt 下任何无法确认的失败都
    归为 VenvDispatchUncertainError，禁止调用方自动重放。

    Args:
        deps: 生命周期依赖集合。
        actor: 派发 actor 上下文。
        node_uuid: 目标节点。
        action: 节点 action 名。
        payload: 动作载荷。
        uncertain_after_dispatch_attempt: 派发已发出后失败是否归为不确定。
        before_poll: 每轮轮询前的回调（如取消检查）。

    Returns:
        节点动作结果（cleanup 类动作为解包后的精确回执）。

    Raises:
        VenvDispatchUncertainError: 传输级失败或结果不确定时。
        _VenvDispatchRejectedError: 节点明确拒绝且确认未创建资源时。
        VenvDispatchError: 派发失败、状态异常或超时。
    """
    try:
        if deps.dispatch_node_action is not None:
            dispatched = deps.dispatch_node_action(
                actor,
                node_uuid,
                action,
                payload or {},
            )
        else:
            command = _node_action_command(action, payload or {})
            dispatched = deps.execute_command_on_node(
                node_uuid=node_uuid,
                shell=command,
                base_path="/",
                timeout_seconds=_DISPATCH_TIMEOUT_BY_ACTION.get(
                    action, deps.dispatch_timeout_seconds
                ),
                capture_stdout=True,
                actor_context=actor,
            )
    except Exception as exc:
        if uncertain_after_dispatch_attempt:
            raise VenvDispatchUncertainError(
                f"{action} dispatch 结果不确定"
            ) from exc
        raise
    immediate = _coerce_mapping(dispatched)
    request_id = str(immediate.get("request_id") or immediate.get("handle_id") or "").strip()
    if not request_id:
        rejected = _extract_nested_rejection_message(immediate) if action != NODE_VENV_PROBE else None
        if immediate.get("status") == "failed" or rejected is not None:
            reason = rejected or immediate.get("error") or immediate.get("message") or "节点拒绝执行"
            if uncertain_after_dispatch_attempt and _is_transport_level_venv_failure(immediate, immediate.get("result")):
                raise VenvDispatchUncertainError(f"{action} 传输级失败: {reason}")
            raise _VenvDispatchRejectedError(f"{action} failed: {reason}",
                preparation_logs_incomplete=(action == NODE_VENV_PREPARE and _preparation_logs_incomplete(immediate)))
        return _exact_cleanup_payload(action, str(payload.get("request_id") or ""), immediate)
    wait_seconds = _DISPATCH_TIMEOUT_BY_ACTION.get(
        action, deps.dispatch_timeout_seconds
    )
    deadline = deps.clock() + max(1, int(wait_seconds))
    try:
        while True:
            if before_poll is not None:
                before_poll()
            result = deps.get_node_operation_result(actor, request_id) or {}
            status = str(result.get("status") or "").lower()
            if status == "completed":
                payload_result = (
                    result.get("result")
                    or immediate.get("result")
                    or {}
                )
                if action != NODE_VENV_PROBE:
                    rejected = _extract_nested_rejection_message(payload_result)
                    if rejected is not None:
                        if uncertain_after_dispatch_attempt and _is_transport_level_venv_failure(result, payload_result):
                            raise VenvDispatchUncertainError(
                                f"{action} 传输级失败: {rejected}"
                            )
                        raise _VenvDispatchRejectedError(
                            f"{action} failed: {rejected}",
                            preparation_logs_incomplete=(action == NODE_VENV_PREPARE and _preparation_logs_incomplete(payload_result)),
                        )
                return _exact_cleanup_payload(action, request_id, payload_result) if isinstance(payload_result, dict) else {}
            if status == "failed":
                payload_result = result.get("result")
                reason = _extract_failed_reason(result, payload_result)
                if uncertain_after_dispatch_attempt and _is_transport_level_venv_failure(result, payload_result):
                    raise VenvDispatchUncertainError(
                        f"{action} 传输级失败: {reason}"
                    )
                raise _VenvDispatchRejectedError(
                    f"{action} failed: {reason}",
                    preparation_logs_incomplete=(action == NODE_VENV_PREPARE and _preparation_logs_incomplete(payload_result)),
                )
            if status not in ("pending", "running", ""):
                raise VenvDispatchError(
                    f"{action} unexpected status: {status!r}"
                )
            if deps.clock() >= deadline:
                raise VenvDispatchError(
                    f"{action} timeout after {wait_seconds}s "
                    f"(request_id={request_id})"
                )
            deps.sleep(deps.dispatch_poll_interval_seconds)
    except _VenvDispatchRejectedError:
        raise
    except VenvDispatchUncertainError:
        raise
    except Exception as exc:
        if uncertain_after_dispatch_attempt:
            raise VenvDispatchUncertainError(
                f"{action} request 结果不确定"
            ) from exc
        raise


def _cleanup_event_payload(
    exec_state: dict[str, object],
    *,
    exec_handle_id: str,
    retain_artifacts: bool,
) -> dict[str, object]:
    """构造 Venv cleanup 事件载荷，避免把完整运行 spec 写入事件流。"""
    return {
        "runner_kind": "venv",
        "source_plugin": "training-runner-venv",
        "exec_handle_id": str(exec_handle_id),
        "handle_id": str(exec_handle_id),
        "job_id": str(exec_state.get("job_id") or ""),
        "project_id": str(exec_state.get("project_id") or ""),
        "node_uuid": str(exec_state.get("node_uuid") or ""),
        "process_id": str(exec_state.get("process_id") or ""),
        "retain_artifacts": bool(retain_artifacts),
        "ts": _now_ms(),
    }


def _publish_cleanup_event(
    deps: LifecycleDeps,
    event_name: str,
    payload: dict[str, object],
) -> None:
    """发布 cleanup 事件；发布失败只记日志，不影响资源清理结束。"""
    try:
        deps.publish_event(event_name, payload)
    except Exception as exc:
        Log.warning(
            f"[training-runner-venv] cleanup event publish failed "
            f"event={event_name}: {exc}"
        )


def _node_action_command(action: str, payload: dict) -> str:
    """把节点 action 与载荷序列化为 tenon-node-action shell 命令。"""
    body = json.dumps({"action": action, "payload": payload}, ensure_ascii=False, sort_keys=True)
    return f"tenon-node-action {shlex.quote(body)}"


def _prepare_payload(spec_payload: dict) -> dict:
    """从运行 spec 提取节点 prepare 动作载荷（含 attempt 绑定与输入引用）。"""
    fields = (
        "request_id",
        "job_id",
        "python_version",
        "requirements_url",
        "requirements_sha256",
        "wheelhouse_url",
        "wheelhouse_sha256",
        "venv_archive_url",
        "venv_archive_sha256",
        "cache_key",
        "dataset_version_refs",
    )
    return {
        **({"attempt_id": spec_payload["attempt_id"], "attempt_generation": spec_payload["attempt_generation"]} if spec_payload.get("attempt_id") else {}),
        **({"wheel_files": spec_payload["wheel_files"]} if spec_payload.get("wheel_files") else {}),
        **({"input_file_refs": spec_payload["input_file_refs"]} if spec_payload.get("input_file_refs") else {}),
        **({"code_repo_ref": spec_payload["code_repo_ref"]} if spec_payload.get("code_repo_ref") else {}),
        **{field: spec_payload.get(field, [] if field == "dataset_version_refs" else "") for field in fields},
    }


def _launch_payload(spec_payload: dict) -> dict:
    """从运行 spec 提取节点 launch 动作载荷（含 attempt 绑定与制品收集开关）。"""
    fields = (
        "request_id",
        "job_id",
        "entrypoint",
        "args",
        "env",
        "working_dir",
        "gpu_indices",
        "timeout_seconds",
        "isolation",
        "user_identity",
    )
    return {
        **({"attempt_id": spec_payload["attempt_id"], "attempt_generation": spec_payload["attempt_generation"]} if spec_payload.get("attempt_id") else {}),
        **({"collect_artifacts": True} if spec_payload.get("collect_artifacts") is True else {}),
        # user_identity 缺省是 ""（旧 spec / 关闭持久 home）：空串同样下发，
        # 节点侧把它当「回退旧行为」处理。
        **{field: spec_payload.get(field, [] if field in ("args", "env", "gpu_indices") else "") for field in fields},
    }


def _coerce_mapping(value) -> dict:
    """把任意映射复制为普通 dict；非映射返回空 dict。"""
    if isinstance(value, dict):
        return dict(value)
    if isinstance(value, Mapping):
        return dict(value)
    return {}


def _extract_process_id(result) -> str:
    """从节点动作结果中提取进程标识（pid 字符串，兼容嵌套 result/data）。"""
    if not isinstance(result, dict):
        return ""
    for key in ("process_id", "pid", "process", "id"):
        value = result.get(key)
        if isinstance(value, int) and value > 0:
            return f"pid:{value}"
        if isinstance(value, str) and value.strip():
            return value.strip() if value.startswith("pid:") else f"pid:{value.strip()}"
    for key in ("result", "data"):
        nested = result.get(key)
        if isinstance(nested, dict) and nested is not result:
            process_id = _extract_process_id(nested)
            if process_id:
                return process_id
    return ""


def _extract_v3_process_id(result) -> str:
    """把 V3 process identity 规范化为 ``pid:<positive decimal>``。"""

    def normalize(value: object) -> str:
        """把 int 或 pid 前缀文本规范化为 ``pid:<正十进制>``，非法返回空。"""
        if type(value) is int:
            return f"pid:{value}" if value > 0 else ""
        if type(value) is not str or not value or value != value.strip():
            return ""
        decimal = value[4:] if value.startswith("pid:") else value
        if not decimal or any(character not in "0123456789" for character in decimal):
            return ""
        try:
            pid = int(decimal)
        except ValueError:
            return ""
        return f"pid:{pid}" if pid > 0 else ""

    if type(result) is not dict:
        return ""
    for key in ("process_id", "pid", "process", "id"):
        process_id = normalize(result.get(key))
        if process_id:
            return process_id
    # 节点动作结果可能被宿主再包一层 result/data；进程身份才是唯一的
    # 成功判据，不能因为多一层信封就误判 uncertain 并永久禁止重放。
    for key in ("result", "data"):
        nested = result.get(key)
        if type(nested) is dict and nested is not result:
            process_id = _extract_v3_process_id(nested)
            if process_id:
                return process_id
    return ""


def _pid_value(process_id: str) -> int:
    """把 ``pid:<decimal>`` 字符串解析为非负整数 pid；非法时返回 0。"""
    value = str(process_id or '').strip()
    if value.startswith('pid:'):
        value = value[4:]
    try:
        pid = int(value)
    except (TypeError, ValueError):
        return 0
    return max(pid, 0)


def _as_bytes(value) -> bytes:
    """把任意值安全转为 bytes：None/不可识别类型返回空串，str 按 UTF-8 编码。"""
    if value is None:
        return b""
    if isinstance(value, (bytes, bytearray)):
        return bytes(value)
    if isinstance(value, str):
        return value.encode("utf-8", errors="replace")
    return b""


def _now_ms() -> int:
    """返回当前 Unix 时间的毫秒整数。"""
    return int(time.time() * 1000)


def _nonnegative_int(value: object) -> int:
    """把输入归一为非负整数，非法时返回 0（表示不限制）。"""
    if type(value) is int and value >= 0:
        return value
    return 0


__all__ = [
    "LifecycleDeps",
    "VenvDispatchError",
    "PrepHandleData",
    "ExecHandleData",
    "do_prepare",
    "do_launch",
    "do_signal",
    "do_probe",
    "do_collect_logs",
    "do_cleanup",
    "do_replay_cleanup",
    "NODE_VENV_PREPARE",
    "NODE_VENV_LAUNCH",
    "NODE_VENV_SIGNAL",
    "NODE_VENV_PROBE",
    "NODE_VENV_CLEANUP",
]
