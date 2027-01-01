"""Venv Runner 的 Scheduler V3 dispatch 适配器。"""

from __future__ import annotations

import re

from src.plugin_sdk import Log
from src.plugin_sdk.runner_dispatch import (
    DispatchExecutor,
    RunnerDispatchCompensatedError,
    RunnerDispatchInProgressError,
    RunnerDispatchUncertainError,
    RunnerDispatchValidationError,
    dispatch_runner_envelope_v3 as dispatch_exact_envelope,
)
from src.plugin_sdk.workload import RunnerDispatchReceipt

from . import state_cache


RUNNER_KIND = "venv"
RUNNER_PLUGIN_ID = "training-runner-venv"


class RunnerEntrypointMissingError(RunnerDispatchCompensatedError):
    """工作区入口或虚拟环境命令不存在。"""


class RunnerLaunchArgumentError(RunnerDispatchValidationError):
    """启动参数无效。"""


class RunnerDependencyMissingError(RunnerDispatchCompensatedError):
    """启动依赖缺失。"""


class RunnerQuotaConflictError(RunnerDispatchCompensatedError):
    """已有配额卷不能调整到请求的容量。"""


class RunnerQuotaUnavailableError(RunnerDispatchCompensatedError):
    """节点无法执行工作目录容量限制。"""


class RunnerIsolationAccountUnavailableError(RunnerDispatchCompensatedError):
    """节点无法为本次执行创建隔离账户。"""


_VALIDATION_ERROR_MARKERS = (
    "训练启动参数无效",
    "环境准备参数无效",
    "payload 解析失败",
    "must be a safe relative path",
    "entrypoint 无法解析",
    "entrypoint 不能为空",
    "args must be a string array",
    "env key is invalid",
    "working_dir 含不安全路径片段",
    "working_dir must be a safe relative path",
)
_CREDENTIAL_PATTERNS = (
    re.compile(r"(?i)\bBearer\s+\S+"),
    re.compile(r"(?i)\b(?:X-Amz-Signature|X-Amz-Credential|X-Amz-Security-Token)=[^&\s\"']+"),
    re.compile(r"(?i)\b(?:token|password|passwd|secret|apikey|api_key|sig|signature)=[^&\s\"']+"),
    re.compile(r"(https?://[^\s?\"']+)\?[^\s\"']+"),
)


def _is_validation_error_text(text: str) -> bool:
    """判断异常文本是否命中已知启动参数/环境准备校验错误标记。"""
    return any(marker in text for marker in _VALIDATION_ERROR_MARKERS)


def _safe_error_detail(exc: BaseException, redactions: tuple[str, ...] = ()) -> str:
    """生成脱敏后的异常摘要：替换已知密钥、凭据形态与查询串并截断。"""
    text = str(exc or "").strip()
    for secret in redactions:
        if isinstance(secret, str) and secret and secret in text:
            text = text.replace(secret, "[REDACTED]")
    text = _CREDENTIAL_PATTERNS[0].sub("Bearer [REDACTED]", text)
    text = _CREDENTIAL_PATTERNS[1].sub("[REDACTED_QUERY]", text)
    text = _CREDENTIAL_PATTERNS[2].sub("[REDACTED_SECRET]", text)
    text = _CREDENTIAL_PATTERNS[3].sub(r"\1?[REDACTED]", text)
    cleaned = "".join(
        " " if (ord(ch) < 32 or 127 <= ord(ch) <= 159) else ch
        for ch in text
    ).strip()
    return cleaned[:240]


def _default_dispatch_executor(**kwargs) -> RunnerDispatchReceipt:
    """Venv 默认派发执行器：prepare → launch → 返回冻结回执。

    按序完成取消检查、制品扩容量探测、密钥与 tracking 环境变量注入、
    guarded 输入暂存与代码镜像绑定、prepare 状态持久化，随后 launch；
    各阶段失败按可补偿/不确定/参数错误分类映射为 SDK 派发异常，异常
    文本一律经 _safe_error_detail 脱敏。

    Args:
        **kwargs: SDK 派发框架注入的 plugin/request/dispatch_id/
            request_digest 等关键字参数。

    Returns:
        含执行身份的 RunnerDispatchReceipt。

    Raises:
        RunnerDispatchUncertainError: prepare/launch 结果不确定时。
        RunnerDispatchCompensatedError: 已补偿清理的确定性失败时。
        RunnerLaunchArgumentError: 启动参数无效时。
        RunnerEntrypointMissingError: 训练入口缺失时。
        RunnerDependencyMissingError: 启动依赖缺失时。
        RunnerQuotaConflictError: 配额卷容量不兼容时。
        RunnerQuotaUnavailableError: 节点无法执行容量限制时。
        RunnerIsolationAccountUnavailableError: 隔离账户不可创建时。
    """
    plugin = kwargs["plugin"]
    request = kwargs["request"]
    dispatch_id = kwargs["dispatch_id"]
    request_digest = kwargs["request_digest"]
    job_payload = request["job_spec"]
    allocation_payload = request["allocation"]
    actor = request["actor_context"]

    from ..event_handlers import (
        _build_lifecycle_deps,
        _coerce_dtos,
        _cleanup_compensated_redactions,
        _inject_secret_env_vars,
        _inject_tracking_env_vars,
        _persist_secret_redactions,
    )
    from .lifecycle import (
        VenvDispatchError,
        VenvDispatchUncertainError,
        _cancel_check,
        do_launch,
        do_prepare,
    )

    deterministic_handle = f"dispatch-{dispatch_id}"
    generation = request["queue_entry_version"]
    redactions: tuple[str, ...] = ()
    try:
        deps = _build_lifecycle_deps(plugin, actor)
        check_cancel=_cancel_check(deps, actor=actor, job_id=str(job_payload["job_id"]),
            node_uuid=allocation_payload["assignments"][0]["node_uuid"],
            handle_id=deterministic_handle, generation=generation)
        check_cancel(force=True)
        if any(item.get("mode") in ("files", "directory") for item in
               (job_payload.get("repro_bundle") or {}).get("artifact_outputs", [])):
            from .guarded_artifact_collection import probe_expansion
            probe_expansion(plugin,deps,actor,allocation_payload["assignments"][0]["node_uuid"],
                            deterministic_handle+"-artifact-probe")
        job_payload, secret_redactions = _inject_secret_env_vars(
            plugin,
            job_payload,
        )
        redactions = tuple(secret_redactions)
        job_payload, tracking_redactions = _inject_tracking_env_vars(
            plugin,
            job_payload,
            runner_kind=RUNNER_KIND,
            runner_exec_handle=deterministic_handle,
            node_uuid=allocation_payload["assignments"][0]["node_uuid"],
            attempt_generation=generation,
        )
        redactions = tuple(secret_redactions) + tuple(tracking_redactions)
        repro = job_payload.get("repro_bundle") or {}
        artifact_redactions = ()
        # 代码镜像与制品输入是两条独立诉求：只绑定了代码镜像（没有声明任何
        # 制品）的任务同样必须拿到 code_repo_ref，否则节点工作区里没有源码，
        # 但 launch 已经按 ``workspace/train.py`` 解析出可执行路径，任务会以
        # FileNotFoundError 失败。因此这里以「是否需要交付」为准，而不是只看
        # 制品声明。
        needs_code_delivery = bool(
            (job_payload.get("code_repo_ref") or {}).get("snapshot_id")
        )
        if repro.get("artifact_inputs") or repro.get("artifact_outputs") or needs_code_delivery:
            response = plugin.call_plugin_api("training-core", "training.artifacts.inputs",
                job_id=job_payload["job_id"], exec_handle_id=deterministic_handle,
                node_uuid=allocation_payload["assignments"][0]["node_uuid"])
            files = response["files"]
            job_payload = {**job_payload, "repro_bundle": {**repro, "input_file_refs": files}}
            artifact_redactions = tuple(item["presigned_url"] for item in files if "presigned_url" in item)
            if any(item.get('transfer_protocol')=='guarded_chunk_v1' for item in files):
                from .guarded_input_sender import stage_guarded_inputs
                from .lifecycle import _cleanup_bound_attempt
                project_id=str(job_payload['project_id'])
                if response.get('project_id')!=project_id:
                    raise VenvDispatchError('输入产物项目绑定不匹配')
                try:
                    stage_guarded_inputs(plugin,actor,RUNNER_PLUGIN_ID,job_id=job_payload['job_id'],project_id=project_id,
                        node_uuid=allocation_payload['assignments'][0]['node_uuid'],exec_handle_id=deterministic_handle,
                        attempt_generation=generation,files=files,check_cancel=check_cancel)
                except VenvDispatchUncertainError:
                    raise
                except Exception as exc:
                    _cleanup_bound_attempt(deps,actor=actor,job_id=str(job_payload['job_id']),
                        node_uuid=allocation_payload['assignments'][0]['node_uuid'],handle_id=deterministic_handle,generation=generation)
                    raise VenvDispatchError('输入产物安全交付失败') from None
            if response.get("code_repo_ref"):
                job_payload["code_repo_ref"] = response["code_repo_ref"]
                artifact_redactions += (response["code_repo_ref"]["presigned_url"],)
        redactions = tuple(secret_redactions) + tuple(tracking_redactions) + artifact_redactions
        job, allocation = _coerce_dtos(job_payload, allocation_payload)
        _persist_secret_redactions(plugin, deterministic_handle, redactions)
        prep = do_prepare(
            job,
            allocation,
            deps,
            handle_id=deterministic_handle,
            dispatch_id=dispatch_id,
            request_digest=request_digest,
            attempt_generation=generation,
        )
    except VenvDispatchUncertainError as exc:
        detail = _safe_error_detail(exc, redactions)
        Log.warning(f"[training-runner-venv] prepare 结果不确定 job={job_payload.get('job_id')} handle={deterministic_handle}: {detail}")
        raise RunnerDispatchUncertainError("Venv prepare 状态不确定，节点可能仍在准备环境") from None
    except Exception as exc:
        # prepare 失败发生在任何外部执行资源创建之前，按可补偿处理；但必须记录
        # 并保留脱敏后的原因，避免密钥进入日志或异常文本。
        safe_detail = _safe_error_detail(exc, redactions)
        Log.error(
            f"[training-runner-venv] prepare 失败 job={job_payload.get('job_id')} "
            f"handle={deterministic_handle}: {type(exc).__name__}: {safe_detail}"
        )
        _cleanup_compensated_redactions(plugin, deterministic_handle)
        if isinstance(exc, VenvDispatchError) and "节点缺少 CAP_SYS_ADMIN" in str(exc):
            raise RunnerQuotaUnavailableError("节点无法挂载磁盘配额卷") from None
        if isinstance(exc, ValueError) or (
            isinstance(exc, VenvDispatchError) and _is_validation_error_text(str(exc))
        ):
            raise RunnerLaunchArgumentError(safe_detail or "训练启动参数无效") from None
        raise RunnerDispatchCompensatedError("Venv dispatch 已补偿失败") from None

    try:
        execution = do_launch(
            prep.handle_id,
            deps,
            exec_handle_id=deterministic_handle,
        )
    except VenvDispatchUncertainError as exc:
        detail = _safe_error_detail(exc, redactions)
        Log.warning(
            f"[training-runner-venv] launch 结果不确定 job={job.job_id} "
            f"handle={deterministic_handle}: {detail}"
        )
        raise RunnerDispatchUncertainError(
            f"Venv dispatch 不确定: {detail}" if detail else "Venv dispatch 不确定"
        ) from None
    except VenvDispatchError as exc:
        detail = _safe_error_detail(exc, redactions)
        Log.warning(
            f"[training-runner-venv] launch 明确失败 job={job.job_id} "
            f"handle={deterministic_handle}: {detail}"
        )
        _cleanup_compensated_redactions(plugin, deterministic_handle)
        if "节点无权创建 Venv 隔离账户" in str(exc) or "创建系统账户失败: 需要以 root/Administrator 运行" in str(exc):
            raise RunnerIsolationAccountUnavailableError("节点无权创建 Venv 隔离账户") from None
        if "节点缺少 CAP_SYS_ADMIN" in str(exc):
            raise RunnerQuotaUnavailableError("节点无法挂载磁盘配额卷") from None
        if any(marker in str(exc) for marker in (
            "配额卷不支持自动缩容", "配额卷不支持自动扩容", "扩容需要节点安装 e2fsprogs",
            "已有配额卷的容量不可在线修改",
        )):
            raise RunnerQuotaConflictError("已有配额卷与请求容量不兼容") from None
        if "FileNotFoundError: workspace/" in str(exc) or "训练入口文件不存在" in str(exc):
            raise RunnerEntrypointMissingError("训练入口文件不存在") from None
        if _is_validation_error_text(str(exc)):
            raise RunnerLaunchArgumentError(detail or "训练启动参数无效") from None
        if "ModuleNotFoundError:" in str(exc):
            raise RunnerDependencyMissingError("训练启动依赖缺失") from None
        raise RunnerDispatchCompensatedError("Venv dispatch 已补偿失败") from None
    except Exception as exc:
        # 未预期异常同样可能留下已启动的进程，仍按「不确定」处理；记录脱敏摘要。
        detail = _safe_error_detail(exc, redactions)
        Log.error(
            f"[training-runner-venv] launch 未预期异常 job={job.job_id} "
            f"handle={deterministic_handle}: {type(exc).__name__}: {detail}"
        )
        raise RunnerDispatchUncertainError("Venv dispatch 不确定") from None
    return RunnerDispatchReceipt(
        dispatch_id=dispatch_id,
        job_id=job.job_id,
        runner_kind=RUNNER_KIND,
        runner_plugin_id=RUNNER_PLUGIN_ID,
        exec_handle_id=execution.handle_id,
        node_uuid=execution.node_uuid,
        resource_id=execution.process_id,
    )


_dispatch_executor: DispatchExecutor = _default_dispatch_executor


def configure_dispatch_executor(executor: DispatchExecutor | None) -> None:
    """测试 seam：注入自定义派发执行器；None 恢复默认执行器。"""
    global _dispatch_executor
    _dispatch_executor = _default_dispatch_executor if executor is None else executor


def reset_dispatch_executor() -> None:
    """恢复默认派发执行器（测试收尾用）。"""
    configure_dispatch_executor(None)


def _recover_receipt_from_exec_state(
    *,
    request: dict,
    dispatch_id: str,
    request_digest: str,
    reconcile: bool = False,
) -> RunnerDispatchReceipt | None:
    """从确定性 exec state 恢复派发回执；身份不完整时判不确定。

    Args:
        request: 派发请求字典。
        dispatch_id: 64 位派发 ID。
        request_digest: 请求摘要。

    Returns:
        exec state 存在且身份完整时返回回执，否则返回 None。

    Raises:
        RunnerDispatchUncertainError: state 存在但无法证明执行身份时。
    """
    exec_handle_id = f"dispatch-{dispatch_id}"
    state = state_cache.load_exec_state(exec_handle_id)
    if state is None:
        return None
    valid_states = {"running", "paused", "completed", "failed", "killed"}
    if reconcile:
        valid_states.add("preparing")
        if (type(state) is not dict or state.get("project_id") != request["job_spec"]["project_id"]
                or state.get("attempt_id") != exec_handle_id
                or type(state.get("attempt_generation")) is not int
                or state["attempt_generation"] != request["queue_entry_version"]):
            raise RunnerDispatchUncertainError("Venv 执行尝试与派发身份不一致")
    if (
        type(state) is not dict
        or type(state.get("handle_id")) is not str
        or state["handle_id"] != exec_handle_id
        or type(state.get("process_id")) is not str
        or not state["process_id"].strip()
        or type(state.get("node_uuid")) is not str
        or state["node_uuid"] != request["allocation"]["assignments"][0]["node_uuid"]
        or type(state.get("job_id")) is not str
        or state["job_id"] != request["job_id"]
        or type(state.get("started_at_ms")) is not int
        or state["started_at_ms"] <= 0
        or type(state.get("last_known_state")) is not str
        or state["last_known_state"] not in valid_states
        or state.get("dispatch_id") != dispatch_id
        or state.get("request_digest") != request_digest
        or state.get("actor_context") != request["actor_context"]
    ):
        raise RunnerDispatchUncertainError(
            "Venv deterministic exec state 无法证明既有执行身份"
        )
    return RunnerDispatchReceipt(
        dispatch_id=dispatch_id,
        job_id=request["job_id"],
        runner_kind=RUNNER_KIND,
        runner_plugin_id=RUNNER_PLUGIN_ID,
        exec_handle_id=exec_handle_id,
        node_uuid=state["node_uuid"],
        resource_id=state["process_id"],
    )


def _compensate_unregistered_execution(plugin, payload, receipt: RunnerDispatchReceipt) -> bool:
    """补偿清理未登记到 Core 的执行：节点清理 + 缓存与脱敏上下文回收。

    Args:
        plugin: 插件服务对象。
        payload: 派发请求载荷。
        receipt: 已派发的回执。

    Returns:
        节点清理确认且全部本地状态回收成功返回 True，否则 False。
    """
    from ..event_handlers import _build_lifecycle_deps, _cleanup_compensated_redactions
    from .lifecycle import NODE_VENV_CLEANUP, _attempt_fields, _dispatch_and_wait

    actor = dict(payload.get("actor_context") or {})
    try:
        deps = _build_lifecycle_deps(plugin, actor)
        attempt = _attempt_fields(receipt.exec_handle_id, payload.get("queue_entry_version"))
        cleanup = _dispatch_and_wait(
            deps, actor, receipt.node_uuid, NODE_VENV_CLEANUP,
            {
                "request_id": receipt.exec_handle_id,
                "job_id": receipt.job_id,
                "retain_artifacts": False,
                **attempt,
            },
        )
        if attempt and (cleanup.get("cleaned") is not True or cleanup.get("job_id") != receipt.job_id or any(cleanup.get(k) != v for k, v in attempt.items())):
            return False
        state_cache.remove_active_exec(receipt.exec_handle_id)
        state_cache.delete_exec_state(receipt.exec_handle_id)
        state_cache.delete_log_offsets(receipt.exec_handle_id)
        state_cache.delete_dispatch_state(receipt.dispatch_id)
        _cleanup_compensated_redactions(plugin, receipt.exec_handle_id)
    except Exception:
        return False
    return True


def _confirm_registered_execution(plugin, receipt: RunnerDispatchReceipt) -> bool | None:
    """向 Core 查询执行登记状态，核验回执与持久记录是否一致。

    Returns:
        一致返回 True，明确未登记返回 False，查询失败或记录不完整
        返回 None（无法确认）。
    """
    try:
        persisted = plugin.call_plugin_api(
            "training-core", "training.runner.execution.get",
            job_id=receipt.job_id,
            exec_handle_id=receipt.exec_handle_id,
        )
    except Exception:
        return None
    if persisted is None:
        return False
    if type(persisted) is not dict:
        return None
    return (
        persisted.get("job_id") == receipt.job_id
        and persisted.get("exec_handle_id") == receipt.exec_handle_id
        and persisted.get("resource_id") == receipt.resource_id
        and persisted.get("node_uuid") == receipt.node_uuid
        and persisted.get("runner_kind") == RUNNER_KIND
        and persisted.get("runner_plugin_id") == RUNNER_PLUGIN_ID
    ) or None


def dispatch_runner_envelope_v3(
    plugin: object,
    payload: object,
    *,
    trusted_caller_plugin_id: object | None = None,
    invocation_actor_user_id: object | None = None,
    reconcile_only: bool = False,
) -> RunnerDispatchReceipt:
    """Scheduler V3 派发入口：幂等信封校验、执行与 Core 登记。

    委托 SDK 的 dispatch_exact_envelope 完成调用方核验、派发状态认领、
    执行与回执恢复；随后向 training-core 登记执行。登记失败时按
    「已确认 / 已补偿 / 不确定」三态收敛，登记响应无效同样处理。

    Args:
        plugin: 插件服务对象。
        payload: 派发信封载荷。
        trusted_caller_plugin_id: 可信调用方插件 ID；缺省从运行时取。
        invocation_actor_user_id: 最终用户 ID；缺省从运行时取。

    Returns:
        冻结的 RunnerDispatchReceipt。

    Raises:
        RunnerDispatchCompensatedError: 登记失败且进程已补偿清理时。
        RunnerDispatchUncertainError: 登记与补偿状态不确定时。
    """
    from ..event_handlers import _coerce_dtos
    from src.plugin_sdk.runtime import (
        get_actor_user_id,
        get_caller_plugin_id,
    )

    if trusted_caller_plugin_id is None:
        trusted_caller_plugin_id = get_caller_plugin_id()
    if invocation_actor_user_id is None:
        invocation_actor_user_id = get_actor_user_id(default=None)

    from src.plugin_sdk.schedule_demand import wake_schedule_demand
    if trusted_caller_plugin_id == "training-core":
        wake_schedule_demand()

    receipt = dispatch_exact_envelope(
        plugin,
        payload,
        runner_kind=RUNNER_KIND,
        runner_plugin_id=RUNNER_PLUGIN_ID,
        expected_caller_plugin_id="training-core",
        trusted_caller_plugin_id=trusted_caller_plugin_id,
        invocation_actor_user_id=invocation_actor_user_id,
        coerce_dtos=_coerce_dtos,
        claim_state=state_cache.claim_dispatch_state,
        load_state=state_cache.load_dispatch_state,
        save_state=state_cache.save_dispatch_state,
        delete_state=state_cache.delete_dispatch_state,
        executor=_dispatch_executor,
        recover_receipt=_recover_receipt_from_exec_state,
        reconcile_only=reconcile_only,
        recover_uncertain_receipt=(
            (lambda **kwargs: _recover_receipt_from_exec_state(reconcile=True, **kwargs))
            if reconcile_only else None
        ),
    )
    if reconcile_only:
        return receipt
    try:
        cached = state_cache.load_exec_state(receipt.exec_handle_id)
        started = (cached or {}).get("started_at_ms")
        started_kwargs = (
            {"started_at_ts": started // 1000}
            if type(started) is int and started >= 1000
            else {}
        )
        registered = plugin.call_plugin_api(
            "training-core",
            "training.runner.execution.register",
            job_id=receipt.job_id,
            exec_handle_id=receipt.exec_handle_id,
            resource_id=receipt.resource_id,
            node_uuid=receipt.node_uuid,
            runner_kind=RUNNER_KIND,
            project_id=payload["job_spec"]["project_id"],
            attempt_generation=payload["queue_entry_version"],
            **started_kwargs,
        )
    except Exception:
        confirmed = _confirm_registered_execution(plugin, receipt)
        if confirmed is True:
            return receipt
        if confirmed is False and _compensate_unregistered_execution(plugin, payload, receipt):
            raise RunnerDispatchCompensatedError(
                "Venv execution 登记失败，进程已补偿清理"
            ) from None
        raise RunnerDispatchUncertainError("Venv execution 登记与补偿状态不确定") from None
    finally:
        wake_schedule_demand()
    if type(registered) is not dict or registered.get("runner_resource_id") != receipt.resource_id:
        confirmed = _confirm_registered_execution(plugin, receipt)
        if confirmed is True:
            return receipt
        if confirmed is False and _compensate_unregistered_execution(plugin, payload, receipt):
            raise RunnerDispatchCompensatedError(
                "Venv execution 登记响应无效，进程已补偿清理"
            )
        raise RunnerDispatchUncertainError("Venv execution 登记响应与补偿状态不确定")
    return receipt


__all__ = (
    "RunnerDispatchCompensatedError",
    "RunnerDispatchInProgressError",
    "RunnerDispatchUncertainError",
    "configure_dispatch_executor",
    "dispatch_runner_envelope_v3",
    "reset_dispatch_executor",
)
