"""Docker Runner 的 Scheduler V3 dispatch 适配器。"""

from __future__ import annotations

from contextlib import nullcontext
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


RUNNER_KIND = "docker"
RUNNER_PLUGIN_ID = "training-runner-docker"


class RunnerLaunchArgumentError(RunnerDispatchValidationError):
    """Docker 启动参数或构建规格校验失败。"""


_CREDENTIAL_PATTERNS = (
    re.compile(r"(?i)\bBearer\s+\S+"),
    re.compile(r"(?i)\b(?:X-Amz-Signature|X-Amz-Credential|X-Amz-Security-Token)=[^&\s\"']+"),
    re.compile(r"(?i)\b(?:token|password|passwd|secret|apikey|api_key|sig|signature)=[^&\s\"']+"),
    re.compile(r"(https?://[^\s?\"']+)\?[^\s\"']+"),
)


def _scrub_error_detail(exc: BaseException, redactions: tuple[str, ...] = ()) -> str:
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


def _log_dispatch_failure(*, phase: str, dispatch_id: str, exc: Exception) -> None:
    """记录可诊断但不携带请求载荷的派发错误。"""
    detail = str(exc) if isinstance(exc, RuntimeError) else ""
    suffix = f": {detail[:240]}" if detail else ""
    Log.error(
        f"[training-runner-docker] dispatch failed phase={phase} "
        f"dispatch_id={dispatch_id} error={type(exc).__name__}{suffix}"
    )


def _default_dispatch_executor(**kwargs) -> RunnerDispatchReceipt:
    plugin = kwargs["plugin"]
    try:
        sdk_context = plugin.ctx
    except (AttributeError, RuntimeError):
        sdk_context = None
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
        _inject_code_snapshot_ref,
        _inject_secret_env_vars,
        _inject_tracking_env_vars,
        _persist_secret_redactions,
    )
    from .lifecycle import (
        DockerDispatchError,
        DockerDispatchUncertainError,
        do_launch,
        do_prepare,
    )

    deterministic_handle = f"dispatch-{dispatch_id}"
    prepare_stage = "secret_env"
    redactions: tuple[str, ...] = ()
    try:
        assignment = allocation_payload["assignments"][0]
        rendezvous = assignment["rendezvous"]
        if rendezvous is not None:
            prepare_stage = "gang_member_identity"
            member = plugin.call_plugin_api(
                "training-core", "training.runner.execution.get",
                job_id=job_payload["job_id"], exec_handle_id=deterministic_handle,
            )
            if (type(member) is not dict or member.get("gang_id") != rendezvous["gang_id"]
                    or member.get("node_uuid") != assignment["node_uuid"]
                    or member.get("project_id") != job_payload["project_id"]
                    or member.get("actor_context", {}).get("user_id") != actor["user_id"]):
                raise ValueError("分布式成员与已登记的任务身份不匹配")
            if member["resource_id"]:
                return RunnerDispatchReceipt(
                    dispatch_id=dispatch_id, job_id=job_payload["job_id"], runner_kind=RUNNER_KIND,
                    runner_plugin_id=RUNNER_PLUGIN_ID, exec_handle_id=deterministic_handle,
                    node_uuid=assignment["node_uuid"], resource_id=member["resource_id"],
                )
        prepare_stage = "secret_env"
        job_payload, secret_redactions = _inject_secret_env_vars(
            plugin,
            job_payload,
        )
        prepare_stage = "tracking_env"
        job_payload, tracking_redactions = _inject_tracking_env_vars(
            plugin,
            job_payload,
            runner_kind=RUNNER_KIND,
        )
        prepare_stage = "code_snapshot"
        job_payload, code_redactions = _inject_code_snapshot_ref(
            plugin,
            job_payload,
        )
        repro = job_payload.get("repro_bundle") or {}
        artifact_redactions = ()
        # 只绑定了代码镜像（未声明任何制品）的任务同样必须拿到 code_repo_ref，
        # 否则容器内没有源码，但入口按 ``workspace/train.py`` 解析，任务必然失败。
        needs_code_delivery = bool(
            (job_payload.get("code_repo_ref") or {}).get("snapshot_id")
        )
        if repro.get("artifact_inputs") or needs_code_delivery:
            reply = plugin.call_plugin_api("training-core", "training.artifacts.inputs",
                job_id=job_payload["job_id"], exec_handle_id=deterministic_handle,
                node_uuid=allocation_payload["assignments"][0]["node_uuid"])
            files = reply["files"]
            job_payload = {**job_payload, "repro_bundle": {**repro, "input_file_refs": files}}
            artifact_redactions = tuple(item["presigned_url"] for item in files)
            if reply.get("code_repo_ref"):
                job_payload["code_repo_ref"] = reply["code_repo_ref"]
                artifact_redactions += (reply["code_repo_ref"]["presigned_url"],)
        prepare_stage = "coerce_dtos"
        from src.plugin_sdk.runtime import bind_context

        with bind_context(sdk_context) if sdk_context is not None else nullcontext():
            job, allocation = _coerce_dtos(job_payload, allocation_payload)
            prepare_stage = "lifecycle_deps"
            deps = _build_lifecycle_deps(plugin, actor)
            redactions = (
                tuple(secret_redactions)
                + tuple(tracking_redactions)
                + tuple(code_redactions)
                + artifact_redactions
            )
            _persist_secret_redactions(plugin, deterministic_handle, redactions)
            prepare_stage = "lifecycle_prepare"
            prep = do_prepare(
                job,
                allocation,
                deps,
                handle_id=deterministic_handle,
                dispatch_id=dispatch_id,
                request_digest=request_digest,
            )
    except Exception as exc:
        _log_dispatch_failure(
            phase=f"prepare.{prepare_stage}",
            dispatch_id=dispatch_id,
            exc=exc,
        )
        _cleanup_compensated_redactions(plugin, deterministic_handle)
        if isinstance(exc, ValueError):
            raise RunnerLaunchArgumentError("Docker 启动参数无效") from None
        raise RunnerDispatchCompensatedError("Docker dispatch 已补偿失败") from None

    try:
        from src.plugin_sdk.runtime import bind_context

        with bind_context(sdk_context) if sdk_context is not None else nullcontext():
            execution = do_launch(
                prep.handle_id,
                deps,
                exec_handle_id=deterministic_handle,
            )
    except DockerDispatchUncertainError as exc:
        _log_dispatch_failure(
            phase="launch_uncertain",
            dispatch_id=dispatch_id,
            exc=exc,
        )
        detail = _scrub_error_detail(exc, redactions)
        raise RunnerDispatchUncertainError(
            f"Docker dispatch 不确定: {detail}" if detail else "Docker dispatch 不确定"
        ) from None
    except DockerDispatchError as exc:
        _log_dispatch_failure(
            phase="launch_compensated",
            dispatch_id=dispatch_id,
            exc=exc,
        )
        _cleanup_compensated_redactions(plugin, deterministic_handle)
        raise RunnerDispatchCompensatedError("Docker dispatch 已补偿失败") from None
    except Exception as exc:
        _log_dispatch_failure(
            phase="launch_unexpected",
            dispatch_id=dispatch_id,
            exc=exc,
        )
        raise RunnerDispatchUncertainError("Docker dispatch 不确定") from None
    return RunnerDispatchReceipt(
        dispatch_id=dispatch_id,
        job_id=job.job_id,
        runner_kind=RUNNER_KIND,
        runner_plugin_id=RUNNER_PLUGIN_ID,
        exec_handle_id=execution.handle_id,
        node_uuid=execution.node_uuid,
        resource_id=execution.container_id,
    )


_dispatch_executor: DispatchExecutor = _default_dispatch_executor


def configure_dispatch_executor(executor: DispatchExecutor | None) -> None:
    global _dispatch_executor
    _dispatch_executor = _default_dispatch_executor if executor is None else executor


def reset_dispatch_executor() -> None:
    configure_dispatch_executor(None)


def _recover_receipt_from_exec_state(
    *,
    request: dict,
    dispatch_id: str,
    request_digest: str,
) -> RunnerDispatchReceipt | None:
    exec_handle_id = f"dispatch-{dispatch_id}"
    state = state_cache.load_exec_state(exec_handle_id)
    if state is None:
        return None
    valid_states = {"preparing", "running", "paused", "completed", "failed", "killed"}
    if (
        type(state) is not dict
        or type(state.get("handle_id")) is not str
        or state["handle_id"] != exec_handle_id
        or type(state.get("container_id")) is not str
        or not state["container_id"].strip()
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
            "Docker deterministic exec state 无法证明既有执行身份"
        )
    return RunnerDispatchReceipt(
        dispatch_id=dispatch_id,
        job_id=request["job_id"],
        runner_kind=RUNNER_KIND,
        runner_plugin_id=RUNNER_PLUGIN_ID,
        exec_handle_id=exec_handle_id,
        node_uuid=state["node_uuid"],
        resource_id=state["container_id"],
    )


def _compensate_unregistered_execution(plugin, payload, receipt: RunnerDispatchReceipt) -> bool:
    from ..event_handlers import _build_lifecycle_deps, _cleanup_compensated_redactions
    from .lifecycle import (
        DOCKER_OP_REMOVE,
        DockerDispatchError,
        _dispatch_and_wait,
        _is_missing_container_error,
    )

    actor = dict(payload.get("actor_context") or {})
    try:
        deps = _build_lifecycle_deps(plugin, actor)
        try:
            _dispatch_and_wait(
                deps, actor, receipt.node_uuid, DOCKER_OP_REMOVE,
                {
                    "container": receipt.resource_id,
                    "container_id": receipt.resource_id,
                    "force": True,
                },
            )
        except DockerDispatchError as exc:
            if not _is_missing_container_error(exc):
                raise
        state_cache.remove_active_exec(receipt.exec_handle_id)
        state_cache.delete_exec_state(receipt.exec_handle_id)
        state_cache.delete_log_offsets(receipt.exec_handle_id)
        state_cache.delete_dispatch_state(receipt.dispatch_id)
        _cleanup_compensated_redactions(plugin, receipt.exec_handle_id)
    except Exception as exc:
        _log_dispatch_failure(
            phase="register_execution_compensation",
            dispatch_id=receipt.dispatch_id,
            exc=exc,
        )
        return False
    return True


def _confirm_registered_execution(plugin, receipt: RunnerDispatchReceipt) -> bool | None:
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
    if persisted.get("state") == "planned" and persisted.get("resource_id") == "":
        return False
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
) -> RunnerDispatchReceipt:
    from ..event_handlers import _coerce_dtos
    from src.plugin_sdk.runtime import (
        get_actor_user_id,
        get_caller_plugin_id,
    )

    if trusted_caller_plugin_id is None:
        trusted_caller_plugin_id = get_caller_plugin_id()
    if invocation_actor_user_id is None:
        invocation_actor_user_id = get_actor_user_id(default=None)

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
    )
    try:
        registered = plugin.call_plugin_api(
            "training-core",
            "training.runner.execution.register",
            job_id=receipt.job_id,
            exec_handle_id=receipt.exec_handle_id,
            resource_id=receipt.resource_id,
            node_uuid=receipt.node_uuid,
            runner_kind=RUNNER_KIND,
        )
    except Exception as exc:
        _log_dispatch_failure(
            phase="register_execution",
            dispatch_id=receipt.dispatch_id,
            exc=exc,
        )
        confirmed = _confirm_registered_execution(plugin, receipt)
        if confirmed is True:
            return receipt
        if confirmed is False and _compensate_unregistered_execution(plugin, payload, receipt):
            raise RunnerDispatchCompensatedError(
                "Docker execution 登记失败，容器已补偿清理"
            ) from None
        raise RunnerDispatchUncertainError("Docker execution 登记与补偿状态不确定") from None
    if type(registered) is not dict or registered.get("runner_resource_id") != receipt.resource_id:
        confirmed = _confirm_registered_execution(plugin, receipt)
        if confirmed is True:
            return receipt
        if confirmed is False and _compensate_unregistered_execution(plugin, payload, receipt):
            raise RunnerDispatchCompensatedError(
                "Docker execution 登记响应无效，容器已补偿清理"
            )
        raise RunnerDispatchUncertainError("Docker execution 登记响应与补偿状态不确定")
    return receipt


__all__ = (
    "RunnerDispatchCompensatedError",
    "RunnerDispatchInProgressError",
    "RunnerDispatchUncertainError",
    "configure_dispatch_executor",
    "dispatch_runner_envelope_v3",
    "reset_dispatch_executor",
)
