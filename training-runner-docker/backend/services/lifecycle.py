"""lifecycle — prepare/launch/signal/probe/cleanup 业务编排。

模式：纯函数 + 注入 seam。运行时由 TrainingRunnerDocker (BasePlugin 实例)
通过 ``LifecycleDeps`` 把 host_* 方法绑成回调注入；测试中用 Mock 替换。

签名映射（signal）：
- TERM → docker container:stop  (graceful, 10s; 为 30s 事件处理预算保留回传余量)
- KILL → docker container:kill
- PAUSE → docker container:pause
- RESUME → docker container:unpause

幂等性：
- ``signal`` 对已停容器返回 success（捕获 docker 端 "No such container" /
  "container not running"）
- ``cleanup`` 重复调用安全（state 不存在直接 return）
"""
from __future__ import annotations

import time
import uuid
from dataclasses import dataclass
from typing import Callable, Mapping, Optional

from src.plugin_sdk import Log


# 节点端 docker 操作 resource/operation 对照（见 apps/node_manager/api/docker_manager.py ALLOWED_OPERATIONS）
DOCKER_OP_CREATE = ("container", "create")
DOCKER_OP_START = ("container", "start")
DOCKER_OP_STOP = ("container", "stop")
DOCKER_OP_KILL = ("container", "kill")
DOCKER_OP_PAUSE = ("container", "pause")
DOCKER_OP_UNPAUSE = ("container", "unpause")
DOCKER_OP_REMOVE = ("container", "remove")
DOCKER_OP_INSPECT = ("container", "inspect")
DOCKER_OP_LOGS = ("container", "logs")
# 容器资源用量采集（只读）；节点端为 stream=False 的单次快照。
DOCKER_OP_STATS = ("container", "stats")
DOCKER_OP_IMAGE_INSPECT = ("image", "inspect")
DOCKER_OP_WORKSPACE_REMOVE = ("workspace", "remove")

SIGNAL_TO_DOCKER_OP = {
    "TERM": DOCKER_OP_STOP,
    "KILL": DOCKER_OP_KILL,
    "PAUSE": DOCKER_OP_PAUSE,
    "RESUME": DOCKER_OP_UNPAUSE,
}

# 节点 result 缓存的 polling
DEFAULT_DISPATCH_TIMEOUT_SECONDS = 30
DEFAULT_DISPATCH_POLL_INTERVAL_SECONDS = 0.5
# 节点回包里代表「结果无法确认」的失败码/文案。命中这些时 dispatch 必须判
# uncertain：请求可能已在节点上执行完，只是回执丢了。
_TRANSPORT_LEVEL_DOCKER_CODES = frozenset({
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
SECRET_REDACTED_VALUE = "[REDACTED_SECRET]"
_RUNTIME_LAUNCH_SPECS: dict[str, dict] = {}


@dataclass
class LifecycleDeps:
    """运行时需要的全部外部能力（host port 回调）。"""

    actor_context: dict
    """调度器派发事件中的 actor_context（job 提交者）"""

    dispatch_docker_action: Callable[[dict, str, str, str, dict], dict]
    """host_dispatch_docker_action(actor, node_uuid, resource, operation, payload) -> {request_id, ...}"""

    get_node_operation_result: Callable[[dict, str], dict]
    """host_get_node_operation_result(actor, request_id) -> {status, result}"""

    publish_event: Callable[[str, dict], None]
    """host_publish_event(event_name, payload)"""

    open_realtime_stream: Optional[Callable[[str, object], object]] = None
    """host_open_realtime_stream(stream_id_local, owner_actor) — 可选"""

    # host_close_realtime_stream(stream_id_local) — 可选
    close_realtime_stream: Optional[Callable[[str], None]] = None

    # host_dispatch_node_action(actor, node_uuid, action, payload) — 节点签名 action 派发（可选）
    dispatch_node_action: Optional[Callable[[dict, str, str, dict], dict]] = None

    # —— 可选的按进程加速器采样控制（节点级，增强能力） ——
    enable_gpu_sampling: Optional[Callable[..., None]] = None
    """host_enable_per_process_gpu(actor, node_uuid, **kwargs)"""

    disable_gpu_sampling: Optional[Callable[[dict, str], None]] = None
    """host_disable_per_process_gpu(actor, node_uuid)"""

    read_gpu_sampling: Optional[Callable[[dict, str], object]] = None
    """host_get_per_process_gpu_config(actor, node_uuid)"""

    # 节点结果 polling 的总超时秒数。
    dispatch_timeout_seconds: int = DEFAULT_DISPATCH_TIMEOUT_SECONDS

    # 节点结果 polling 的间隔秒数。
    dispatch_poll_interval_seconds: float = DEFAULT_DISPATCH_POLL_INTERVAL_SECONDS

    # polling 间隔休眠函数（测试注入用）。
    sleep: Callable[[float], None] = time.sleep

    # 单调时钟函数（测试注入用）。
    clock: Callable[[], float] = time.monotonic

    write_audit: Optional[Callable[[str, str, str], None]] = None
    """host_write_audit(action_id, module, content) — 审计写入（可选）。

    该插件在 hooks.py 声明了 6 个 ``runner.docker.*`` 审计动作，但历史上
    只声明不写入（审计列表永远空）。生命周期的四个写操作点（prepare/
    launch/signal/cleanup）、状态转换与日志刷盘经此回调落审计。回调必须
    吞掉自身异常（审计失败不得影响训练容器生命周期），由调用方保证。
    """

    # 经 training-core 存储 prepare/launch 阶段日志（job_id, handle, stream, offset, text）。
    publish_preparation_log: Optional[Callable[[str, str, str, int, str], None]] = None

    def audit(self, action_id: str, detail: str) -> None:
        """写一条 runner.docker.* 审计（回调缺失时静默跳过）。

        Args:
            action_id: 已声明的审计动作 id（如 runner.docker.launch）。
            detail: 审计正文（只写指纹级信息，不落命令原文/凭据）。
        """

        if self.write_audit is None:
            return
        self.write_audit(action_id, "TrainingRunnerDocker", detail)


def _preparation_log(deps: LifecycleDeps, job_id: str, handle: str,
                     stream: str, offset: int, stage: str) -> None:
    """尽力发布一条 prepare/launch 阶段日志；回调缺失或失败时静默跳过。"""
    if deps.publish_preparation_log is None:
        return
    try:
        deps.publish_preparation_log(job_id, handle, stream, offset,
                                     '[TENON_PREP_V1] {"stage":"' + stage + '"}')
    except Exception as exc:
        Log.warning(f"[training-runner-docker] preparation log unavailable: {type(exc).__name__}")


class DockerDispatchError(RuntimeError):
    """节点 docker 操作派发失败/超时。"""


class DockerDispatchUncertainError(DockerDispatchError):
    """外部资源可能仍存在，调用方不得自动重放 dispatch。"""


class _DockerDispatchRejectedError(DockerDispatchError):
    """节点明确拒绝请求，且确认未创建目标资源。"""


def do_prepare(
    job,
    allocation,
    deps: LifecycleDeps,
    *,
    handle_id: str | None = None,
    dispatch_id: str = "",
    request_digest: str = "",
    attempt_generation: int = 1,
) -> "PrepHandleData":
    """构建 Docker 运行 spec 并持久化 prepare 状态，返回 prep 句柄。

    先构建 spec（digest 固定镜像时先在节点上验证可拉取），再把 spec
    与脱敏后的密钥环境变量键写入 Redis prep state；含密钥或输入引用的
    spec 原文同时暂存到进程内 _RUNTIME_LAUNCH_SPECS，供 launch 阶段取
    用。V3 派发场景会额外记录 dispatch_id 与请求摘要。

    Args:
        job: 训练任务对象（job_id/project_id/secret_refs 等）。
        allocation: 资源分配结果（含节点选择）。
        deps: 生命周期依赖集合。
        handle_id: 指定的 prep 句柄 ID；缺省自动生成 UUID。
        dispatch_id: 正式 V3 派发 ID（非空时走派发校验路径）。
        request_digest: 派发请求摘要。
        attempt_generation: 尝试代际（重试时递增）。

    Returns:
        含 handle_id 与 node_uuid 的 PrepHandleData。

    Raises:
        Exception: spec 构建、digest 验证、状态保存或事件发布失败时
            （已写入的状态会按路径尽力回滚）。
    """
    from .docker_spec import build_docker_run_spec
    from . import state_cache

    try:
        spec = build_docker_run_spec(job, allocation)
    except Exception as exc:
        _log_prepare_stage_failure("build_spec", exc)
        raise

    # 镜像 digest 预派发验证：确认节点上可拉取该 digest
    if spec.image_pinned_by_digest:
        try:
            _verify_image_digest_on_node(spec, deps)
        except Exception as exc:
            _log_prepare_stage_failure("verify_image", exc)
            raise

    handle_id = str(handle_id or uuid.uuid4())
    spec_payload = spec.to_node_payload()
    secret_env_keys = _secret_env_keys(job)
    _store_runtime_launch_spec(handle_id, spec_payload, secret_env_keys)
    prep_state = {
        "job_id": job.job_id,
        "project_id": job.project_id,
        "node_uuid": spec.node_uuid,
        "spec": _redact_spec_env(spec_payload, secret_env_keys),
        "secret_env_keys": list(secret_env_keys),
        "actor_context": dict(deps.actor_context or {}),
        "created_at_ms": int(time.time() * 1000),
        **({"gang_id": spec.gang_id} if spec.gang_id else {}),
    }
    if dispatch_id:
        prep_state["dispatch_id"] = str(dispatch_id)
        prep_state["request_digest"] = str(request_digest)
        prep_state["attempt_generation"] = attempt_generation
    try:
        state_cache.save_prep_state(handle_id, prep_state)
    except Exception as exc:
        _log_prepare_stage_failure("save_prep_state", exc)
        if dispatch_id:
            _RUNTIME_LAUNCH_SPECS.pop(handle_id, None)
        raise
    event_payload = {
        "handle_id": handle_id,
        "job_id": job.job_id,
        "runner_kind": "docker",
        "state": "preparing",
        "ts": int(time.time() * 1000),
    }
    if spec.gang_id:
        pass
    elif not dispatch_id:
        deps.publish_event("runner.exec.state_changed", event_payload)
    else:
        try:
            deps.publish_event("runner.exec.state_changed", event_payload)
        except Exception as exc:
            _log_prepare_stage_failure("publish_preparing", exc)
            _pop_runtime_launch_spec(handle_id, secret_env_keys)
            state_cache.delete_prep_state(handle_id)
            raise
    deps.audit("runner.docker.prepare", f"job={job.job_id} node={spec.node_uuid} handle={handle_id}")
    return PrepHandleData(handle_id=handle_id, node_uuid=spec.node_uuid)


def _log_prepare_stage_failure(stage: str, exc: Exception) -> None:
    """只记录固定阶段和异常类型，不记录可能含密钥的 spec/异常文本。"""
    Log.error(
        f"[training-runner-docker] prepare stage failed "
        f"stage={stage} error={type(exc).__name__}"
    )


@dataclass(frozen=True)
class PrepHandleData:
    """prepare 阶段产物句柄：Redis prep state 的键与目标节点。"""

    handle_id: str
    node_uuid: str


@dataclass(frozen=True)
class ExecHandleData:
    """已启动容器和公开服务端口的不可变句柄。"""

    handle_id: str
    container_id: str
    node_uuid: str
    job_id: str
    started_at_ms: int
    service_endpoints: tuple[dict[str, object], ...] = ()


def do_launch(
    prep_handle_id: str,
    deps: LifecycleDeps,
    *,
    exec_handle_id: str | None = None,
    before_launch: Callable[[str], None] | None = None,
) -> ExecHandleData:
    """读取 prep state 并在节点上创建、启动容器，返回执行句柄。

    流程：加载 prep state → 校验正式 V3 派发身份 → 节点 create →
    （单任务正式派发）先持久化 launch_phase=created 的临时身份 →
    节点 start → 写 exec state 并清理 prep state。exec state 已存在
    时做确定性校验并直接返回既有句柄（幂等重入）。

    Args:
        prep_handle_id: prepare 阶段返回的句柄 ID。
        deps: 生命周期依赖集合。
        exec_handle_id: 正式 V3 派发要求的执行句柄 ID（形如
            dispatch-<32 位十六进制>，必须与 prep 中的 dispatch_id
            一致）。
        before_launch: create 前的回调（用于记录派发证据）。

    Returns:
        含容器身份与公开服务端点的 ExecHandleData。

    Raises:
        DockerDispatchError: prep state 不存在、派发身份非法或创建失败。
        DockerDispatchUncertainError: 结果不确定（可能已建出容器），
            调用方不得自动重放。
    """
    from . import state_cache

    prep = state_cache.load_prep_state(prep_handle_id)
    if prep is None:
        raise DockerDispatchError(f"prep handle not found: {prep_handle_id}")

    node_uuid = str(prep["node_uuid"])
    job_id = str(prep["job_id"])
    project_id = str(prep["project_id"])
    secret_env_keys = tuple(str(k) for k in (prep.get("secret_env_keys") or ()))
    actor = dict(prep.get("actor_context") or deps.actor_context or {})
    dispatch_id = str(prep.get("dispatch_id") or "")
    request_digest = str(prep.get("request_digest") or "")
    generation=prep.get("attempt_generation",1)
    if type(generation) is not int or not 1<=generation<=2**53-1:
        raise DockerDispatchError("invalid formal Docker generation")
    if (type(exec_handle_id) is not str or len(exec_handle_id)!=73
            or not exec_handle_id.startswith("dispatch-")
            or any(c not in "0123456789abcdef" for c in exec_handle_id[9:])
            or exec_handle_id!="dispatch-"+dispatch_id):
        raise DockerDispatchError("Docker 新任务必须通过正式 V3 派发")
    is_v3_dispatch = True
    formal_singleton=not prep.get("gang_id")
    chosen_exec_handle_id = exec_handle_id
    if exec_handle_id:
        existing = state_cache.load_exec_state(chosen_exec_handle_id)
        if existing is not None:
            if formal_singleton and existing.get("launch_phase") in {"created","start_uncertain"}:
                raise DockerDispatchUncertainError("Docker start evidence requires signed recovery")
            _validate_deterministic_exec_state(
                existing,
                exec_handle_id=chosen_exec_handle_id,
                job_id=job_id,
                node_uuid=node_uuid,
                dispatch_id=dispatch_id,
                request_digest=request_digest,
            )
            return ExecHandleData(
                handle_id=chosen_exec_handle_id,
                container_id=existing["container_id"],
                node_uuid=node_uuid,
                job_id=job_id,
                started_at_ms=existing["started_at_ms"],
                service_endpoints=tuple(existing.get("service_endpoints") or ()),
            )
    if before_launch is not None:
        before_launch(chosen_exec_handle_id)
    spec_payload = _pop_runtime_launch_spec(
        prep_handle_id,
        secret_env_keys,
    ) or dict(prep.get("spec") or {})

    if is_v3_dispatch and not prep.get("gang_id"):
        spec_payload = dict(spec_payload)
        labels = dict(spec_payload.get("labels") or {})
        labels["sm.training.exec_handle_id"] = chosen_exec_handle_id
        labels["sm.training.attempt_generation"] = str(generation)
        spec_payload["labels"] = labels
        if spec_payload.get("guarded_input_refs"):
            spec_payload["guarded_input_binding"] = {
                "node_uuid":node_uuid, "job_id":job_id, "project_id":prep["project_id"],
                "exec_handle_id":chosen_exec_handle_id, "attempt_generation":generation,
            }

    code_requested = bool(spec_payload.get("code_repo_ref"))
    if formal_singleton:
        _preparation_log(deps, job_id, chosen_exec_handle_id, "stdout", 1_000_000,
                         "docker_code_requested" if code_requested else "docker_container_requested")
    try:
        create_resp = _dispatch_and_wait(
            deps,
            actor,
            node_uuid,
            DOCKER_OP_CREATE,
            spec_payload,
            uncertain_after_dispatch_attempt=is_v3_dispatch or before_launch is not None,
        )
    except Exception as exc:
        if formal_singleton:
            _preparation_log(deps, job_id, chosen_exec_handle_id, "stderr", 18_000_000,
                             "docker_prepare_unconfirmed")
            # 业务拒绝之前可能已发生真实的工作区准备；尚未返回 create 后
            # 清理成功或零帧证据，不能当作确定性失败。
            raise DockerDispatchUncertainError("Docker formal create and cleanup unconfirmed") from exc
        if exec_handle_id is not None:
            try:
                state_cache.delete_prep_state(prep_handle_id)
            except Exception:
                pass
        raise
    container_id = (
        _extract_v3_container_id(create_resp)
        if is_v3_dispatch
        else _extract_container_id(create_resp)
    )
    if not container_id:
        if formal_singleton:
            _preparation_log(deps, job_id, chosen_exec_handle_id, "stderr", 18_000_000,
                             "docker_prepare_unconfirmed")
        if is_v3_dispatch or before_launch is not None:
            raise DockerDispatchUncertainError(
                "Docker create 已接受但 container identity 不确定"
            )
        raise DockerDispatchError(
            f"docker create returned no container_id: {create_resp!r}"
        )

    if formal_singleton:
        _preparation_log(deps, job_id, chosen_exec_handle_id, "stdout", 16_000_000,
                         "docker_code_ready" if code_requested else "docker_container_ready")
        # 发起 start 前先写入精确的临时身份：即使共享缓存暂时不可用，
        # 节点标签仍持久保留该身份。
        provisional = {
            "handle_id":chosen_exec_handle_id,"container_id":container_id,"node_uuid":node_uuid,
            "job_id":job_id,"project_id":project_id,"started_at_ms":0,
            "timeout_seconds":_nonnegative_int(spec_payload.get("timeout_seconds")),
            "actor_context":actor,"last_known_state":"preparing","exit_code":None,
            "spec":_redact_spec_env(spec_payload,secret_env_keys),"secret_env_keys":list(secret_env_keys),
            "service_endpoints":[],"collect_artifacts":"outputs" in spec_payload.get("managed_workspace",{}).get("writable_directories",()),
            "dispatch_id":dispatch_id,"request_digest":request_digest,"launch_phase":"created","attempt_generation":generation,
        }
        try:
            state_cache.save_exec_state(chosen_exec_handle_id,provisional)
        except Exception as exc:
            raise DockerDispatchUncertainError("Docker 已创建，启动前身份持久化未确认") from exc

    # start：旧 gang 容器创建成功后启动失败时沿用历史补偿；单节点保留证据。
    # 一个孤儿容器：cleanup 路径只对 state_cache 中已记录的 exec_handle 生效，
    # 但 exec state 在启动成功后才写入。
    try:
        start_resp = _dispatch_and_wait(
            deps, actor, node_uuid, DOCKER_OP_START,
            {"container": container_id, "container_id": container_id},
            uncertain_after_dispatch_attempt=formal_singleton,
        )
    except Exception as exc:
        if formal_singleton:
            try:state_cache.update_exec_state(chosen_exec_handle_id,launch_phase="start_uncertain")
            except Exception:pass
            raise DockerDispatchUncertainError("Docker start 结果不确定，保留实际容器和日志") from exc
        try:
            _dispatch_and_wait(
                deps, actor, node_uuid, DOCKER_OP_REMOVE,
                {"container": container_id, "container_id": container_id, "force": True},
            )
        except Exception as cleanup_exc:
            if is_v3_dispatch or before_launch is not None:
                raise DockerDispatchUncertainError(
                    "Docker start 失败且容器清理结果不确定"
                ) from cleanup_exc
            if not isinstance(cleanup_exc, DockerDispatchError):
                raise
            Log.error(
                f"[training-runner-docker] rollback docker rm failed after "
                f"start error container={container_id}"
            )
        if is_v3_dispatch:
            try:
                state_cache.delete_prep_state(prep_handle_id)
            except Exception:
                pass
        raise

    exec_handle_id = chosen_exec_handle_id
    started_at_ms = int(time.time() * 1000)
    service_endpoints = _resolve_service_endpoints(spec_payload, start_resp)
    exec_state = {
        "handle_id": exec_handle_id,
        "container_id": container_id,
        "node_uuid": node_uuid,
        "job_id": job_id,
        "project_id": project_id,
        "started_at_ms": started_at_ms,
        # 运行时长上限由 monitor 看门狗执行并跨重启保留。
        "timeout_seconds": _nonnegative_int(spec_payload.get("timeout_seconds")),
        "actor_context": actor,
        # V3 派发在 Core 提交 allocating -> dispatching 之前就返回调度器。
        # monitor 投影保持 preparing，其首次轮询要在同步派发 API 返回且
        # 调度器已提交/ACK 派发之后才发布 running。
        "last_known_state": "preparing" if is_v3_dispatch else "running",
        "exit_code": None,
        "spec": _redact_spec_env(spec_payload, secret_env_keys),
        "secret_env_keys": list(secret_env_keys),
        "service_endpoints": list(service_endpoints),
        "collect_artifacts": "outputs" in spec_payload.get("managed_workspace", {}).get("writable_directories", ()),
        **({"launch_phase":"started","attempt_generation":generation} if formal_singleton else {}),
        **({"gang_id": prep["gang_id"]} if prep.get("gang_id") else {}),
    }
    if dispatch_id:
        exec_state["dispatch_id"] = dispatch_id
        exec_state["request_digest"] = request_digest
    try:
        state_cache.save_exec_state(exec_handle_id, exec_state)
    except Exception as state_exc:
        if formal_singleton:
            # start 已执行或返回不确定结果；内核日志与工作区可能含用户
            # 数据，绝不能删除。
            raise DockerDispatchUncertainError("Docker 已启动，最终执行状态持久化未确认") from state_exc
        if not is_v3_dispatch:
            raise
        try:
            _dispatch_and_wait(
                deps,
                actor,
                node_uuid,
                DOCKER_OP_REMOVE,
                {
                    "container": container_id,
                    "container_id": container_id,
                    "force": True,
                },
            )
        except Exception as cleanup_exc:
            raise DockerDispatchUncertainError(
                "Docker 已启动但 exec state 与清理结果不确定"
            ) from cleanup_exc
        try:
            state_cache.delete_prep_state(prep_handle_id)
        except Exception:
            pass
        raise DockerDispatchError(
            "Docker exec state 写入失败，容器已清理"
        ) from state_exc
    if not is_v3_dispatch:
        state_cache.delete_prep_state(prep_handle_id)
    else:
        try:
            state_cache.delete_prep_state(prep_handle_id)
        except Exception as exc:
            Log.warning(
                f"[training-runner-docker] delete prep state failed "
                f"handle={prep_handle_id}: {exc}"
            )

    # 单任务可靠日志通道在 Core 执行注册之后才加入活跃集合并启动采集；
    # 既有 gang 路径保持不变。
    if prep.get("gang_id"):
        from .monitor import add_active_exec
        try:
            add_active_exec(exec_handle_id)
        except Exception as exc:
            Log.warning(f"[training-runner-docker] add gang exec failed handle={exec_handle_id}: {type(exc).__name__}")

    # 实时流（可选）
    if deps.open_realtime_stream is not None:
        try:
            deps.open_realtime_stream(f"jobs/{job_id}/stdout", actor)
            deps.open_realtime_stream(f"jobs/{job_id}/stderr", actor)
        except Exception as exc:
            # 实时流是辅助；失败不影响 launch
            Log.warning(f"[training-runner-docker] open realtime stream failed job={job_id}: {exc}")

    _enable_gpu_sampling_if_available(
        deps, actor, node_uuid, job_id,
    )

    event_payload = {
        "handle_id": exec_handle_id,
        "job_id": job_id,
        "runner_kind": "docker",
        "state": "running",
        "node_uuid": node_uuid,
        "service_endpoints": list(service_endpoints),
        "started_at": started_at_ms // 1000,
        "ts": started_at_ms,
    }
    if not is_v3_dispatch:
        deps.publish_event("runner.exec.state_changed", event_payload)

    deps.audit(
        "runner.docker.launch",
        f"handle={exec_handle_id} job={job_id} node={node_uuid} container={container_id[:12]}",
    )
    return ExecHandleData(
        handle_id=exec_handle_id,
        container_id=container_id,
        node_uuid=node_uuid,
        job_id=job_id,
        started_at_ms=started_at_ms,
        service_endpoints=service_endpoints,
    )


def _validate_deterministic_exec_state(
    state: object,
    *,
    exec_handle_id: str,
    job_id: str,
    node_uuid: str,
    dispatch_id: str,
    request_digest: str,
) -> None:
    """校验既有 exec state 能证明本次派发的确定性执行身份。

    Args:
        state: Redis 中已存在的 exec state。
        exec_handle_id: 期望的执行句柄 ID。
        job_id: 期望的任务 ID。
        node_uuid: 期望的节点 UUID。
        dispatch_id: 期望的派发 ID。
        request_digest: 期望的请求摘要。

    Raises:
        DockerDispatchUncertainError: 任一字段缺失或与期望不符时。
    """
    valid_states = {"preparing", "running", "paused", "completed", "failed", "killed"}
    if (
        type(state) is not dict
        or type(state.get("handle_id")) is not str
        or state["handle_id"] != exec_handle_id
        or type(state.get("container_id")) is not str
        or not state["container_id"].strip()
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
        or type(state.get("service_endpoints")) is not list
    ):
        raise DockerDispatchUncertainError(
            "deterministic exec state 无法证明既有执行身份"
        )


def _secret_env_keys(job) -> tuple[str, ...]:
    """收集任务引用的全部密钥环境变量名（含 tracking token 兜底）。"""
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
    """把含密钥或输入引用的原始 spec 暂存到进程内表，供 launch 阶段取用。"""
    if secret_env_keys or spec_payload.get("input_file_refs"):
        _RUNTIME_LAUNCH_SPECS[str(handle_id)] = dict(spec_payload or {})


def _pop_runtime_launch_spec(handle_id: str, secret_env_keys: tuple[str, ...]) -> Optional[dict]:
    """取出并移除进程内暂存的原始 spec；缺失且含密钥时拒绝启动。"""
    payload = _RUNTIME_LAUNCH_SPECS.pop(str(handle_id), None)
    if payload is None and secret_env_keys:
        raise DockerDispatchError("runtime Secret payload missing; refusing to launch with redacted env")
    return dict(payload) if isinstance(payload, dict) else None


def _redact_spec_env(spec_payload: dict, secret_env_keys: tuple[str, ...]) -> dict:
    """生成脱敏 spec 副本：密钥环境变量值与预签名 URL 替换为占位符。"""
    redacted = dict(spec_payload or {})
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
    dataset_refs = []
    for raw_ref in redacted.get("dataset_version_refs") or ():
        ref = dict(raw_ref)
        files = []
        for raw_file in ref.get("files") or ():
            item = dict(raw_file)
            if item.get("presigned_url"):
                item["presigned_url"] = SECRET_REDACTED_VALUE
            files.append(item)
        ref["files"] = files
        dataset_refs.append(ref)
    redacted["dataset_version_refs"] = dataset_refs
    if "input_file_refs" in redacted:
        redacted["input_file_refs"] = [
            {**item, "presigned_url": SECRET_REDACTED_VALUE} for item in redacted["input_file_refs"]
        ]
    return redacted


def do_signal(exec_handle_id: str, signal: str, deps: LifecycleDeps) -> None:
    """向运行中的容器发送 TERM/KILL/PAUSE/RESUME 信号。

    信号映射：TERM → stop（10s 优雅停止）、KILL → kill、PAUSE → pause、
    RESUME → unpause。对已停容器与未知 handle 幂等返回；PAUSE 会把 exec
    state 投影为 paused，TERM/KILL 只是请求，真实终态由 monitor 探针确认。

    Args:
        exec_handle_id: 执行句柄 ID。
        signal: 信号名（ALLOWED_SIGNALS 之一）。
        deps: 生命周期依赖集合。

    Raises:
        ValueError: signal 不在白名单内时。
        DockerDispatchError: 节点派发失败时（幂等吸收的容器不存在错误
            除外）。
    """
    from src.plugin_sdk.workload import ALLOWED_SIGNALS

    from . import state_cache

    if signal not in ALLOWED_SIGNALS:
        raise ValueError(f"signal 非法: {signal!r}")

    exec_state = state_cache.load_exec_state(exec_handle_id)
    if exec_state is None:
        # 幂等：未知 handle 静默返回（cleanup 后 signal）
        return
    last_state = str(exec_state.get("last_known_state") or "")
    if last_state in ("completed", "failed", "killed") and signal in ("TERM", "KILL"):
        return  # 容器已终止；signal 是 no-op

    node_uuid = str(exec_state["node_uuid"])
    container_id = str(exec_state["container_id"])
    actor = dict(exec_state.get("actor_context") or deps.actor_context or {})

    resource, operation = SIGNAL_TO_DOCKER_OP[signal]
    payload = {"container": container_id, "container_id": container_id}
    if signal == "TERM":
        payload["timeout"] = 10  # 必须小于 EventBus 30s handler 总预算

    try:
        _dispatch_and_wait(deps, actor, node_uuid, (resource, operation), payload)
    except DockerDispatchError as exc:
        msg = str(exc).lower()
        # 幂等吸收
        if any(s in msg for s in ("no such container", "not running", "is not running")):
            return
        raise

    # PAUSE/RESUME 不视作 terminal；TERM/KILL 也只是请求，真终态等 monitor 探针
    if signal == "PAUSE":
        state_cache.update_exec_state(exec_handle_id, last_known_state="paused")

    deps.audit(
        "runner.docker.signal",
        f"handle={exec_handle_id} container={container_id[:12]} signal={signal}",
    )


def do_probe(exec_handle_id: str, deps: LifecycleDeps) -> dict:
    """探测容器当前状态并把终态写回 exec state。

    先读 Redis 缓存：未知 handle 视为 killed；已处于终态直接返回缓存。
    运行中则向节点发起 inspect 解析真实状态与退出码，终态时计算完成
    时间并更新缓存；inspect 失败时保留最后已知状态。

    Args:
        exec_handle_id: 执行句柄 ID。
        deps: 生命周期依赖集合。

    Returns:
        含 state/exit_code/last_heartbeat（终态另含 finished_at）的字典。
    """
    from .monitor import MonitorContext, _container_finished_at, _parse_inspect_state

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

    node_uuid = str(exec_state["node_uuid"])
    container_id = str(exec_state["container_id"])
    actor = dict(exec_state.get("actor_context") or deps.actor_context or {})

    try:
        inspect = _dispatch_and_wait(
            deps, actor, node_uuid, DOCKER_OP_INSPECT,
            {"container": container_id, "container_id": container_id},
        )
    except DockerDispatchError:
        return {
            "state": last_state,
            "exit_code": None,
            "last_heartbeat": None,
            "finished_at": None,
        }

    state, exit_code = _parse_inspect_state(inspect or {})
    finished_at = None
    if state in {"completed", "failed", "killed"}:
        finished_at = _container_finished_at(
            inspect or {},
            MonitorContext(
                job_id=str(exec_state.get("job_id") or ""),
                handle_id=exec_handle_id,
                node_uuid=node_uuid,
                container_id=container_id,
                started_at_ms=int(exec_state.get("started_at_ms") or 0),
            ),
        )
    state_cache.update_exec_state(
        exec_handle_id,
        last_known_state=state,
        exit_code=exit_code,
        finished_at=finished_at,
    )
    return {
        "state": state,
        "exit_code": exit_code,
        "last_heartbeat": None,
        "finished_at": finished_at,
    }


def do_collect_logs(
    exec_handle_id: str,
    since_offset: int,
    deps: LifecycleDeps,
    *,
    stream: str = "stdout",
) -> dict:
    """按字节偏移从节点拉取容器日志增量。

    直接经节点 logs 动作读取（节点端按 since/byte offset 语义），返回
    数据统一转为 bytes；节点不可达或 handle 未知时返回空增量。正式 V3
    单任务派发的日志只允许来自持久化的 Core 历史，不走此路径。

    Args:
        exec_handle_id: 执行句柄 ID。
        since_offset: 起始字节偏移（非负）。
        deps: 生命周期依赖集合。
        stream: 日志流，stdout 或 stderr。

    Returns:
        含 stream/offset/data 的字典，data 为 bytes。

    Raises:
        ValueError: since_offset 为负或 stream 非法时。
        DockerDispatchError: 正式单任务日志来源不合法时。
    """
    from . import state_cache

    if since_offset < 0:
        raise ValueError("since_offset 必须 >= 0")
    if stream not in ("stdout", "stderr"):
        raise ValueError(f"stream 必须是 stdout/stderr: {stream!r}")

    exec_state = state_cache.load_exec_state(exec_handle_id)
    if exec_state is None:
        return {"stream": stream, "offset": since_offset, "data": b""}

    if str(exec_handle_id).startswith("dispatch-") and not exec_state.get("gang_id"):
        raise DockerDispatchError("Formal Docker logs are available only from durable Core history")
    node_uuid = str(exec_state["node_uuid"])
    container_id = str(exec_state["container_id"])
    actor = dict(exec_state.get("actor_context") or deps.actor_context or {})

    payload = {
        "container": container_id,
        "container_id": container_id,
        "stream": stream,
        "since_offset": int(since_offset),
    }
    try:
        result = _dispatch_and_wait(deps, actor, node_uuid, DOCKER_OP_LOGS, payload)
    except DockerDispatchError:
        return {"stream": stream, "offset": since_offset, "data": b""}

    data = (result or {}).get("data") if isinstance(result, dict) else None
    if isinstance(data, str):
        data = data.encode("utf-8", errors="replace")
    if not isinstance(data, (bytes, bytearray)):
        data = b""
    return {"stream": stream, "offset": since_offset, "data": bytes(data)}


def _enable_gpu_sampling_if_available(
    deps: LifecycleDeps,
    actor: dict,
    node_uuid: str,
    job_id: str,
) -> None:
    """容器启动成功后确保节点按进程加速器采样已开启（尽力而为）。"""
    if deps.enable_gpu_sampling is None and deps.read_gpu_sampling is None:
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
    """清理执行句柄对应的容器、工作目录与缓存状态。

    幂等：exec state 不存在直接成功。正式 V3 单任务派发会先走可靠日志
    采集关闭/释放确认，再按固定顺序清理——移出活跃集合 → 关实时流 →
    强制删容器 → 释放 guarded 制品计划 → 删除节点工作目录 → 清缓存；
    正式任务强制不保留产物，清理错误累积后随事件与审计体现，失败时
    保留 state 供后续重放。

    Args:
        exec_handle_id: 执行句柄 ID。
        retain_artifacts: 是否保留节点工作区产物（正式任务强制 False）。
        deps: 生命周期依赖集合。

    Returns:
        全部清理步骤成功返回 True，存在失败返回 False。
    """
    from . import state_cache
    from .docker_spec import workspace_id
    from .monitor import remove_active_exec

    exec_state = state_cache.load_exec_state(exec_handle_id)
    if exec_state is None:
        # 幂等：无 state，nothing to do
        return True

    job_id = str(exec_state.get("job_id") or "")
    node_uuid = str(exec_state.get("node_uuid") or "")
    container_id = str(exec_state.get("container_id") or "")
    actor = dict(exec_state.get("actor_context") or deps.actor_context or {})
    cleanup_errors: list[str] = []
    formal = str(exec_handle_id).startswith("dispatch-") and not exec_state.get("gang_id")
    if formal:
        retain_artifacts=False

    retain_late_logs=exec_state.get("reliable_log_delivery_pending") is True
    if str(exec_handle_id).startswith("dispatch-") and not exec_state.get("gang_id"):
        if exec_state.get("reliable_log_resources_released") is True:
            return True
        if deps.dispatch_node_action is None:
            raise DockerDispatchError("signed Docker capture control unavailable")
        from .reliable_log_control import command, capture_state
        # 采集本身尚未关闭时绝不能移除 Docker 日志历史。
        if (exec_state.get("reliable_log_capture_released") is not True
                and exec_state.get("reliable_log_capture_closed") is not True):
            result=command(deps.dispatch_node_action,deps.get_node_operation_result,exec_state,"follow")
            closed,done,_=capture_state(result)
            if not closed:
                raise DockerDispatchError("Docker capture not durably closed")
            if done:
                released=command(deps.dispatch_node_action,deps.get_node_operation_result,exec_state,"follow_stop")
                if released.get("released") is not True:
                    raise DockerDispatchError("Docker capture release unconfirmed")
                state_cache.update_exec_state(exec_handle_id,reliable_log_capture_released=True)
            else:
                # 排空已确认；加密日志与脱敏上下文独立保留，常规资源
                # 回收照常进行。
                retain_late_logs=True
                state_cache.update_exec_state(exec_handle_id,reliable_log_capture_closed=True,
                    reliable_log_delivery_pending=True)

    # 清理顺序：移出活跃集合 → 关 realtime 流 → 删容器 → 清理节点工作目录 → 删缓存。
    # 从活跃集合移除，停止后续 monitor tick
    try:
        remove_active_exec(exec_handle_id)
    except Exception as exc:
        Log.warning(f"[training-runner-docker] remove_active_exec failed handle={exec_handle_id}: {exc}")
        cleanup_errors.append(f"remove_active_exec_failed: {exc}")

    # 关 realtime 流（best effort）
    if deps.close_realtime_stream is not None and job_id and not exec_state.get("gang_id"):
        for ch in ("stdout", "stderr"):
            try:
                deps.close_realtime_stream(f"jobs/{job_id}/{ch}")
            except Exception as exc:
                Log.warning(f"[training-runner-docker] close realtime stream failed job={job_id} stream={ch}: {exc}")

    container_removed=exec_state.get("docker_container_removed") is True
    if container_id and node_uuid and not container_removed:
        try:
            _dispatch_and_wait(
                deps, actor, node_uuid, DOCKER_OP_REMOVE,
                {"container": container_id, "container_id": container_id, "force": True},
            )
            container_removed=True
        except DockerDispatchError as exc:
            # 容器已不在了也算成功
            Log.error(
                f"[training-runner-docker] docker rm failed during cleanup "
                f"handle={exec_handle_id} container={container_id}: {exc}"
            )
            if not _is_missing_container_error(exc):
                cleanup_errors.append(f"docker_remove_failed: {exc}")
            else:
                container_removed=True
        if formal and container_removed:
            state_cache.update_exec_state(exec_handle_id,docker_container_removed=True)
    if formal and not container_removed:
        cleanup_errors.append("formal_docker_container_removal_unconfirmed")

    if (str(exec_handle_id).startswith("dispatch-") and not exec_state.get("gang_id")
            and (exec_state.get("collect_artifacts") is True or (exec_state.get("spec") or {}).get("guarded_input_refs"))
            and exec_state.get("artifact_plan_released") is not True and container_removed):
        try:
            from .guarded_artifact_delivery import release_metadata
            # 仅在 Docker NotFound 之后执行精确的已认证宿主释放。
            release_metadata(deps.dispatch_node_action,exec_state)
            state_cache.update_exec_state(exec_handle_id,artifact_plan_released=True,artifact_plan_release_pending=False)
        except Exception as exc:
            cleanup_errors.append(f"guarded_artifact_plan_release_failed:{type(exc).__name__}")
            state_cache.update_exec_state(exec_handle_id,artifact_plan_release_pending=True)

    if str(exec_handle_id).startswith("dispatch-") and not exec_state.get("gang_id") and not cleanup_errors and not retain_late_logs:
        # 首次 stop 已验证 ACK 并写入释放回执。精确删除容器后的第二次
        # 幂等调用只回收绑定元数据，节点重启后同样生效。
        try:
            from .reliable_log_control import command
            command(deps.dispatch_node_action, deps.get_node_operation_result, exec_state, "follow_stop")
        except Exception as exc:
            Log.warning(f"[training-runner-docker] release metadata cleanup deferred: {type(exc).__name__}")

    # 节点本地工作目录清理（仅当 retain_artifacts=False）
    if (not retain_artifacts) and job_id and node_uuid and (not formal or container_removed):
        try:
            _execute_workspace_cleanup(
                deps, actor, node_uuid, workspace_id(job_id, exec_state.get("gang_id", ""), node_uuid),
            )
        except Exception as exc:
            Log.error(f"[training-runner-docker] local workspace cleanup failed job={job_id}: {exc}")
            cleanup_errors.append(f"workspace_cleanup_failed: {exc}")

    if retain_late_logs:
        state_cache.update_exec_state(exec_handle_id,reliable_log_delivery_pending=True,reliable_log_resources_released=not cleanup_errors)
    elif cleanup_errors and formal:
        state_cache.update_exec_state(exec_handle_id,formal_cleanup_pending=True)
    else:
        state_cache.delete_exec_state(exec_handle_id)
    state_cache.delete_log_offsets(exec_handle_id)

    # 容器已移除，若节点上再无其它任务则关闭按进程加速器采样。
    _release_gpu_sampling_if_available(deps, actor, node_uuid, job_id)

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

    deps.audit(
        "runner.docker.cleanup",
        (
            f"handle={exec_handle_id} job={job_id} container={(container_id or '')[:12]} "
            f"retain_artifacts={retain_artifacts} failed={len(cleanup_errors)}"
        ),
    )
    return not cleanup_errors


def do_replay_cleanup(
    payload: Mapping[str, object],
    deps: LifecycleDeps,
) -> dict[str, object]:
    """按 cleanup failed 事件载荷重放 Docker 清理动作。

    cleanup 失败后 exec state 可能已经被删除，因此管理员重放不能依赖
    Redis 中的 exec handle；只能使用失败事件中已脱敏的 job/node/container
    标识重新执行容器删除和工作目录清理。
    """
    from . import state_cache
    from .monitor import remove_active_exec

    exec_handle_id = _payload_text(payload, "exec_handle_id") or _payload_text(payload, "handle_id")
    job_id = _payload_text(payload, "job_id")
    project_id = _payload_text(payload, "project_id")
    node_uuid = _payload_text(payload, "node_uuid")
    container_id = _payload_text(payload, "container_id")
    retain_artifacts = _payload_bool(payload, "retain_artifacts")
    actor = {"user_id": int(payload.get("actor_user_id") or 0)}
    cleanup_errors: list[str] = []

    if not job_id or not node_uuid:
        raise DockerDispatchError("cleanup replay requires job_id and node_uuid")

    # 手动重放不能丢弃新保留的日志投递身份。旧的 cleanup 事件（无新可靠
    # 状态）沿用此前已批准的行为。
    retained=state_cache.load_exec_state(exec_handle_id) if exec_handle_id else None
    if retained and str(exec_handle_id).startswith("dispatch-") and not retained.get("gang_id"):
        if (retained.get("job_id")!=job_id or retained.get("project_id")!=project_id
                or retained.get("node_uuid")!=node_uuid or retained.get("container_id")!=container_id):
            raise DockerDispatchError("formal Docker cleanup replay scope mismatch")
        # 恢复既有的签名采集/元数据状态；绝不用管理员提供的载荷绕过
        # 正式清理围栏。
        cleaned=do_cleanup(exec_handle_id,False,deps)
        return {"replayed":cleaned,"event":"runner.cleanup.completed" if cleaned else "runner.cleanup.failed",
                "errors":[] if cleaned else ["formal cleanup proof pending"]}
    if retained and retained.get("reliable_log_delivery_pending") is True:
        raise DockerDispatchError("reliable Docker log delivery pending; use scoped cleanup recovery")
    if str(exec_handle_id).startswith("dispatch-") and not retained:
        # 仅凭旧事件无法证明 V8 正式绑定或同任务后续受管工作区可安全
        # 删除，不做盲目回退。
        raise DockerDispatchError("formal Docker cleanup execution proof unavailable")

    if exec_handle_id:
        try:
            remove_active_exec(exec_handle_id)
        except Exception as exc:
            Log.warning(
                f"[training-runner-docker] replay remove_active_exec failed "
                f"handle={exec_handle_id}: {exc}"
            )
            cleanup_errors.append(f"remove_active_exec_failed: {exc}")

    if deps.close_realtime_stream is not None:
        for ch in ("stdout", "stderr"):
            try:
                deps.close_realtime_stream(f"jobs/{job_id}/{ch}")
            except Exception as exc:
                Log.warning(
                    f"[training-runner-docker] replay close realtime stream failed "
                    f"job={job_id} stream={ch}: {exc}"
                )

    if container_id:
        try:
            _dispatch_and_wait(
                deps,
                actor,
                node_uuid,
                DOCKER_OP_REMOVE,
                {"container": container_id, "container_id": container_id, "force": True},
            )
        except DockerDispatchError as exc:
            Log.error(
                f"[training-runner-docker] replay docker rm failed "
                f"handle={exec_handle_id} container={container_id}: {exc}"
            )
            if not _is_missing_container_error(exc):
                cleanup_errors.append(f"docker_remove_failed: {exc}")

    if not retain_artifacts:
        try:
            _execute_workspace_cleanup(deps, actor, node_uuid, job_id)
        except Exception as exc:
            Log.error(
                f"[training-runner-docker] replay workspace cleanup failed "
                f"job={job_id}: {exc}"
            )
            cleanup_errors.append(f"workspace_cleanup_failed: {exc}")

    if exec_handle_id:
        state_cache.delete_exec_state(exec_handle_id)
        state_cache.delete_log_offsets(exec_handle_id)

    event_payload = _cleanup_event_payload(
        {
            "job_id": job_id,
            "project_id": project_id,
            "node_uuid": node_uuid,
            "container_id": container_id,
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


def _sanitize_job_id_for_path(job_id: str) -> str:
    """清洗 job_id 使其可安全用于文件系统路径。

    必须与 docker_spec._build_mounts 的 sanitize 逻辑一致，
    否则 rm 路径与 mount 路径不匹配会导致宿主目录泄漏（C4 修复）。
    """
    from .docker_spec import sanitize_workspace_id

    return sanitize_workspace_id(job_id)


def _execute_workspace_cleanup(
    deps: LifecycleDeps,
    actor: dict,
    node_uuid: str,
    job_id: str,
) -> None:
    """通过受控 Docker 工作区动作删除节点目录，并等待成功终态。"""
    _dispatch_and_wait(
        deps,
        actor,
        node_uuid,
        DOCKER_OP_WORKSPACE_REMOVE,
        {"workspace_id": _sanitize_job_id_for_path(job_id)},
    )


def _cleanup_event_payload(
    exec_state: dict[str, object],
    *,
    exec_handle_id: str,
    retain_artifacts: bool,
) -> dict[str, object]:
    """构造 Docker cleanup 事件载荷，避免泄漏运行时敏感 spec。"""
    return {
        "runner_kind": "docker",
        "source_plugin": "training-runner-docker",
        "exec_handle_id": str(exec_handle_id),
        "handle_id": str(exec_handle_id),
        "job_id": str(exec_state.get("job_id") or ""),
        "project_id": str(exec_state.get("project_id") or ""),
        "node_uuid": str(exec_state.get("node_uuid") or ""),
        "container_id": str(exec_state.get("container_id") or ""),
        "retain_artifacts": bool(retain_artifacts),
        "ts": int(time.time() * 1000),
    }


def _publish_cleanup_event(
    deps: LifecycleDeps,
    event_name: str,
    payload: dict[str, object],
) -> None:
    """发布 cleanup 事件；发布失败只能记日志，不能反向破坏清理幂等性。"""
    try:
        deps.publish_event(event_name, payload)
    except Exception as exc:
        Log.warning(
            f"[training-runner-docker] cleanup event publish failed "
            f"event={event_name}: {exc}"
        )


def _is_missing_container_error(exc: DockerDispatchError) -> bool:
    """判断 Docker 删除失败是否属于幂等的容器不存在场景。"""
    message = str(exc).lower()
    return any(
        marker in message
        for marker in (
            "no such container",
            "not found",
            "does not exist",
            "already removed",
        )
    )


# 节点 dispatch 同步等待 helper

def _is_transport_level_docker_failure(payload_result: dict) -> bool:
    """判断节点回包失败是否属于「结果无法确认」的传输级失败。

    这类失败不能当作确定性拒绝：请求可能已经在节点上执行完，只是回执丢了
    （节点断连、限流、超时）。调用方必须按 uncertain 处理，禁止自动重放。

    Args:
        payload_result: 节点 ``docker:<resource>:<operation>:result`` 的载荷。

    Returns:
        命中传输级失败证据时为 True。
    """
    code = payload_result.get("code")
    if isinstance(code, str) and code.strip().upper() in _TRANSPORT_LEVEL_DOCKER_CODES:
        return True
    message = " ".join(
        str(payload_result.get(key) or "") for key in ("message", "error")
    ).lower()
    return any(marker in message for marker in _TRANSPORT_LEVEL_FAILURE_MARKERS)


def _dispatch_and_wait(
    deps: LifecycleDeps,
    actor: dict,
    node_uuid: str,
    op: tuple[str, str],
    payload: dict,
    *,
    uncertain_after_dispatch_attempt: bool = False,
) -> dict:
    """同步派发节点 Docker 操作并轮询结果直至终态。

    调用 host_dispatch_docker_action 取得 request_id 后，在超时预算内
    轮询 get_node_operation_result；节点明确业务拒绝抛
    _DockerDispatchRejectedError，传输级失败（断连/限流/超时）以及派发
    后无法证明未执行的情况在 uncertain 标志下抛
    DockerDispatchUncertainError，其余未知结果保守判不确定。

    Args:
        deps: 生命周期依赖集合。
        actor: 操作主体上下文。
        node_uuid: 目标节点 UUID。
        op: (resource, operation) 二元组。
        payload: 操作载荷。
        uncertain_after_dispatch_attempt: 为 True 时，派发后无法证明节点
            未执行的操作一律判不确定。

    Returns:
        节点操作结果载荷字典。

    Raises:
        DockerDispatchUncertainError: 结果不确定时。
        _DockerDispatchRejectedError: 节点明确拒绝时。
        DockerDispatchError: 派发失败、超时或状态异常时。
    """
    resource, operation = op
    try:
        dispatched = deps.dispatch_docker_action(
            actor,
            node_uuid,
            resource,
            operation,
            payload or {},
        )
    except Exception as exc:
        Log.error(
            f"[training-runner-docker] docker port failed "
            f"stage=dispatch operation={resource}.{operation} "
            f"error={type(exc).__name__}"
        )
        if uncertain_after_dispatch_attempt:
            raise DockerDispatchUncertainError(
                f"docker {resource}.{operation} dispatch 结果不确定"
            ) from exc
        raise
    if not isinstance(dispatched, dict):
        if uncertain_after_dispatch_attempt:
            raise DockerDispatchUncertainError(
                f"docker {resource}.{operation} dispatch 返回类型不确定"
            )
        raise DockerDispatchError(
            f"docker dispatch returned non-dict: {type(dispatched).__name__}"
        )
    request_id = str(dispatched.get("request_id") or "").strip()
    if not request_id:
        if uncertain_after_dispatch_attempt:
            raise DockerDispatchUncertainError(
                f"docker {resource}.{operation} dispatch request_id 不确定"
            )
        raise DockerDispatchError("docker dispatch missing request_id")

    deadline = deps.clock() + max(1, int(deps.dispatch_timeout_seconds))
    try:
        while True:
            try:
                result = deps.get_node_operation_result(actor, request_id) or {}
            except Exception as exc:
                permission_reason = _permission_failure_reason(exc)
                Log.error(
                    f"[training-runner-docker] docker port failed "
                    f"stage=result operation={resource}.{operation} "
                    f"error={type(exc).__name__} reason={permission_reason}"
                )
                raise
            status = str(result.get("status") or "").lower()
            if status in ("completed", "failed"):
                payload_result = result.get("result")
                if not isinstance(payload_result, dict):
                    payload_result = {}
                # 节点回包有两层 ok：顶层 status 与内层 result.ok。宿主端口把
                # 内层 ok=false 投影成顶层 status="failed"（见
                # HostOpsPortAdapter.get_node_operation_result），这里两种都要
                # 当作失败，并保留 message —— 丢掉它会让现场只剩
                # 「unexpected status」。
                inner_payload = payload_result.get("result")
                inner_rejected = (
                    isinstance(inner_payload, dict)
                    and inner_payload.get("ok") is False
                )
                if status == "failed" or payload_result.get("ok") is False or inner_rejected:
                    reason = (
                        (
                            (inner_payload.get("message") or inner_payload.get("error"))
                            if isinstance(inner_payload, dict)
                            else None
                        )
                        or payload_result.get("message")
                        or payload_result.get("error")
                        or result.get("error")
                        or payload_result
                    )
                    # 并非所有失败都是「确定性拒绝」：节点断连、请求超时这类
                    # 传输级失败发生时，create 很可能已经在节点上建出了容器。
                    # 把它们当拒绝会让上层按「可安全重试」处理，重试再建一次
                    # → 孤儿容器 + GPU 双占（实测 7 个孤儿容器）。只有节点
                    # 明确给出的业务拒绝才能确认没有残留资源。
                    if (
                        _is_transport_level_docker_failure(result)
                        or _is_transport_level_docker_failure(payload_result)
                        or (isinstance(inner_payload, dict) and _is_transport_level_docker_failure(inner_payload))
                    ):
                        raise DockerDispatchUncertainError(
                            f"docker {resource}.{operation} 传输级失败: {reason}"
                        )
                    raise _DockerDispatchRejectedError(
                        f"docker {resource}.{operation} failed: {reason}"
                    )
                return payload_result
            if status not in ("pending", ""):
                raise DockerDispatchError(
                    f"docker {resource}.{operation} unexpected status: {status!r}"
                )
            if deps.clock() >= deadline:
                raise DockerDispatchError(
                    f"docker {resource}.{operation} timeout after "
                    f"{deps.dispatch_timeout_seconds}s (request_id={request_id})"
                )
            deps.sleep(deps.dispatch_poll_interval_seconds)
    except _DockerDispatchRejectedError:
        raise
    except DockerDispatchUncertainError:
        raise
    except Exception as exc:
        # 未知异常：先把现场留下再判不确定，否则只剩一句「结果不确定」。
        # 注意超时/非法 status 也走这里——create 请求发出后我们无法证明
        # 节点没有建出容器，保守判 uncertain 是正确的（见
        # test_v3_docker_create_timeout_after_request_id_is_uncertain）。
        # 真正的「确定性失败」由 _DockerDispatchRejectedError 分支承担。
        Log.error(
            f"[training-runner-docker] docker wait failed "
            f"operation={resource}.{operation} error={type(exc).__name__} "
            f"detail={str(exc)[:240]}"
        )
        if uncertain_after_dispatch_attempt:
            raise DockerDispatchUncertainError(
                f"docker {resource}.{operation} request 结果不确定 "
                f"({type(exc).__name__})"
            ) from exc
        raise


def _permission_failure_reason(exc: Exception) -> str:
    """把已知权限错误映射成固定诊断码，避免把 request id 或载荷写入日志。"""
    if not isinstance(exc, PermissionError):
        return "not_permission_error"
    message = str(exc)
    if message == "缺少权限: node.command":
        return "sdk_node_command_missing"
    if message.startswith("越权读取命令输出 handle_id="):
        return "node_result_owner_mismatch"
    if message.startswith("actor 无权访问节点:"):
        return "node_actor_scope_denied"
    return "unknown_permission_denied"


def _extract_container_id(create_resp) -> str:
    """从 create 响应中尽力提取容器 ID（兼容顶层与 data 包装）。"""
    if not isinstance(create_resp, dict):
        return ""
    for key in ("container_id", "id", "Id", "container"):
        v = create_resp.get(key)
        if isinstance(v, str) and v.strip():
            return v.strip()
    data = create_resp.get("data")
    if isinstance(data, dict):
        for key in ("container_id", "id", "Id", "container"):
            v = data.get(key)
            if isinstance(v, str) and v.strip():
                return v.strip()
    return ""


def _extract_v3_container_id(create_resp) -> str:
    """提取 V3 Docker identity；拒绝会污染状态/日志的非安全 token。"""

    def normalize(value: object) -> str:
        """校验容器 ID 为长度受限的安全 token，非法返回空串。"""
        if (
            type(value) is not str
            or not value
            or value != value.strip()
            or len(value) > 128
        ):
            return ""
        allowed = (
            "abcdefghijklmnopqrstuvwxyz"
            "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
            "0123456789"
            "._:-"
        )
        if any(character not in allowed for character in value):
            return ""
        return value

    if type(create_resp) is not dict:
        return ""
    for key in ("container_id", "id", "Id", "container"):
        identity = normalize(create_resp.get(key))
        if identity:
            return identity
    data = create_resp.get("data")
    if type(data) is dict:
        for key in ("container_id", "id", "Id", "container"):
            identity = normalize(data.get(key))
            if identity:
                return identity
    return ""


def _resolve_service_endpoints(
    spec_payload: dict,
    start_response: dict,
) -> tuple[dict[str, object], ...]:
    """把 Docker 启动响应中的动态宿主端口映射回公开服务契约。"""
    raw_definitions = spec_payload.get("service_endpoints") or ()
    if not isinstance(raw_definitions, (list, tuple)):
        return ()
    response_data = start_response.get("data") if isinstance(start_response, dict) else None
    if not isinstance(response_data, dict):
        response_data = start_response if isinstance(start_response, dict) else {}
    raw_ports = response_data.get("ports") or response_data.get("Ports") or {}
    if not isinstance(raw_ports, dict):
        raw_ports = {}

    resolved: list[dict[str, object]] = []
    for raw_definition in raw_definitions:
        if not isinstance(raw_definition, dict):
            continue
        try:
            container_port = int(raw_definition.get("container_port") or 0)
        except (TypeError, ValueError):
            continue
        bindings = raw_ports.get(f"{container_port}/tcp") or ()
        if not isinstance(bindings, (list, tuple)) or not bindings:
            continue
        binding = bindings[0]
        if not isinstance(binding, dict):
            continue
        try:
            host_port = int(binding.get("HostPort") or binding.get("host_port") or 0)
        except (TypeError, ValueError):
            continue
        if host_port < 1 or host_port > 65535:
            continue
        resolved.append({
            "name": str(raw_definition.get("name") or ""),
            "protocol": str(raw_definition.get("protocol") or ""),
            "container_port": container_port,
            "host_port": host_port,
            "base_path": str(raw_definition.get("base_path") or "/"),
        })
    return tuple(resolved)


def _verify_image_digest_on_node(spec, deps: LifecycleDeps) -> None:
    """派发 docker:image:inspect，确认镜像 digest 在目标节点可拉取。"""
    actor = dict(deps.actor_context or {})
    try:
        _dispatch_and_wait(
            deps, actor, spec.node_uuid, DOCKER_OP_IMAGE_INSPECT,
            {"image": spec.image},
        )
    except DockerDispatchError as exc:
        raise DockerDispatchError(
            f"image digest {spec.image} no longer pullable on node {spec.node_uuid}: {exc}"
        ) from exc


def _nonnegative_int(value: object) -> int:
    """把输入归一为非负整数，非法时返回 0（表示不限制）。"""
    if type(value) is int and value >= 0:
        return value
    return 0


__all__ = [
    "LifecycleDeps",
    "DockerDispatchError",
    "PrepHandleData",
    "ExecHandleData",
    "do_prepare",
    "do_launch",
    "do_signal",
    "do_probe",
    "do_collect_logs",
    "do_cleanup",
    "do_replay_cleanup",
    "SIGNAL_TO_DOCKER_OP",
    "DOCKER_OP_CREATE",
    "DOCKER_OP_START",
    "DOCKER_OP_STOP",
    "DOCKER_OP_KILL",
    "DOCKER_OP_PAUSE",
    "DOCKER_OP_UNPAUSE",
    "DOCKER_OP_REMOVE",
    "DOCKER_OP_INSPECT",
    "DOCKER_OP_LOGS",
    "DOCKER_OP_IMAGE_INSPECT",
]
