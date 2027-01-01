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
    """清洗异常文本用于日志：按已知脱敏值与凭据模式替换，去控制字符并限长。

    Args:
        exc: 待清洗的异常。
        redactions: 已知敏感值列表（如预签名 URL）。

    Returns:
        不超过 240 字符的脱敏文本。
    """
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


_DISPATCH_LOG_CODES = {
    "prepare.secret_env": "secret_provider_error",
    "prepare.tracking_env": "tracking_provider_error",
    "prepare.code_snapshot": "snapshot_provider_error",
    "prepare.artifact_expansion_probe": "artifact_node_capability_error",
    "prepare.open_reliable_output": "reliable_output_open_error",
    "prepare.guarded_artifact_input": "guarded_input_stage_error",
}
_SAFE_DISPATCH_LOG_MESSAGES = frozenset({
    "Docker formal create and cleanup unconfirmed",
    "Docker start 结果不确定，保留实际容器和日志",
    "Docker 已创建，启动前身份持久化未确认",
    "Docker 已启动，最终执行状态持久化未确认",
    "Docker create 已接受但 container identity 不确定",
})


def _log_dispatch_failure(*, phase: str, dispatch_id: str, exc: Exception, redactions=()) -> None:
    """记录固定格式的诊断日志，不回显 provider 提供的异常载荷。

    仅当异常为单字符串参数且在安全消息白名单内时才附带清洗后的细节。

    Args:
        phase: 失败阶段名。
        dispatch_id: 派发 ID。
        exc: 失败异常。
        redactions: 已知敏感值列表。
    """
    code = _DISPATCH_LOG_CODES.get(phase, "dispatch_stage_error")
    detail = (_scrub_error_detail(exc, redactions) if len(exc.args)==1 and type(exc.args[0]) is str
              and exc.args[0] in _SAFE_DISPATCH_LOG_MESSAGES else "")
    suffix = f": {detail}" if detail else ""
    Log.error(
        f"[training-runner-docker] dispatch failed phase={phase} "
        f"dispatch_id={dispatch_id} error={type(exc).__name__} code={code}{suffix}"
    )


def _abort_staged_inputs(plugin,actor,*,job_id,project_id,node_uuid,handle,generation=1):
    """中止已暂存的 guarded 输入：经节点准入锁确认后封存未启动的日志捕获。

    逐级核验节点 RPC 回执与中止凭证（plugin/action/request_id/代际/闭合
    标志）；确认无容器、无工作区并持久化关闭栅栏后，才调用 Core 封存
    final_sequence=-1 的零帧捕获。

    Raises:
        RuntimeError: 中止或封存未被确认时。
    """
    request_id=handle+"-input-abort"
    action="plugin:training-runner-docker:stage_input_abort"
    payload={"request_id":request_id,"job_id":job_id,"project_id":project_id,
             "node_uuid":node_uuid,"exec_handle_id":handle,"attempt_generation":generation}
    response=plugin.host_dispatch_node_action(actor,node_uuid,action,payload)
    rpc=response.get("result") if isinstance(response,dict) else None
    proof=rpc.get("result") if isinstance(rpc,dict) else None
    if (not isinstance(response,dict) or response.get("status")!="completed" or response.get("action")!=action
            or response.get("request_id")!=request_id or not isinstance(rpc,dict) or rpc.get("ok") is not True
            or rpc.get("plugin_id")!="training-runner-docker" or rpc.get("action")!=action
            or rpc.get("request_id")!=request_id or not isinstance(proof,dict) or proof.get("closed") is not True
            or proof.get("job_id")!=job_id or proof.get("exec_handle_id")!=handle
            or type(proof.get("attempt_generation")) is not int or proof["attempt_generation"]!=generation):
        raise RuntimeError("guarded Docker input abort unconfirmed")
    # 节点准入锁证明不存在容器与工作区，并已持久化关闭的尝试栅栏。
    # 此时才可以封存这个从未启动的日志捕获。
    sealed=plugin.call_plugin_api("training-core","training.logs.seal_output",job_id,
        exec_handle_id=handle,node_uuid=node_uuid,final_sequence=-1,capture_incomplete=False,ack_sequence=-1)
    if (not isinstance(sealed,dict) or sealed.get("sealed") is not True
            or sealed.get("final_sequence")!=-1 or sealed.get("ack_global_seq")!=-1
            or sealed.get("terminal_ack_sequence")!=-1):
        raise RuntimeError("guarded Docker pre-create capture seal unconfirmed")

def _default_dispatch_executor(**kwargs) -> RunnerDispatchReceipt:
    """默认派发执行器：prepare → launch 两阶段编排 V3 Docker 执行。

    按阶段推进：制品展开探测、Gang 成员身份核验、Secret/Tracking/代码
    快照注入、DTO 归一、生命周期 prepare、可靠日志游标建立、guarded
    输入暂存；随后 do_launch 启动容器并返回冻结回执。失败路径按阶段
    映射为参数错误、补偿错误或不确定错误，并做状态与脱敏清理。

    Args:
        **kwargs: SDK 传入的 plugin/request/dispatch_id/request_digest 等。

    Returns:
        RunnerDispatchReceipt 冻结回执。

    Raises:
        RunnerLaunchArgumentError: 启动参数或构建规格非法时。
        RunnerDispatchCompensatedError: 已安全补偿的失败。
        RunnerDispatchUncertainError: 状态不确定、需人工对账时。
    """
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
    generation=request.get("queue_entry_version")
    if type(generation) is not int or not 1<=generation<=2**53-1:
        raise RunnerLaunchArgumentError("invalid Docker queue generation")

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
        if any(item.get("mode") in ("files", "directory") for item in
               (job_payload.get("repro_bundle") or {}).get("artifact_outputs", [])):
            prepare_stage = "artifact_expansion_probe"
            from .guarded_artifact_delivery import probe_expansion
            probe_expansion(plugin,actor,assignment["node_uuid"],deterministic_handle+"-artifact-probe")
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
            **({"runner_exec_handle": deterministic_handle, "node_uuid": assignment["node_uuid"],
                "attempt_generation": generation} if rendezvous is None else {}),
        )
        prepare_stage = "code_snapshot"
        job_payload, code_redactions = _inject_code_snapshot_ref(
            plugin,
            job_payload,
        )
        repro = job_payload.get("repro_bundle") or {}
        artifact_redactions = ()
        guarded_inputs = []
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
            if type(files) is not list:
                raise ValueError("artifact input descriptor unavailable")
            guarded_inputs = [item for item in files if item.get("transfer_protocol") == "guarded_chunk_v1"]
            legacy_inputs = [item for item in files if item.get("transfer_protocol") != "guarded_chunk_v1"]
            if guarded_inputs and (rendezvous is not None or reply.get("project_id") != job_payload["project_id"]):
                raise ValueError("guarded artifact inputs require an exact singleton dispatch/project binding")
            job_payload = {**job_payload, "repro_bundle": {**repro, "input_file_refs": legacy_inputs,
                "guarded_input_refs": guarded_inputs}}
            artifact_redactions = tuple(item["presigned_url"] for item in legacy_inputs)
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
                attempt_generation=generation,
            )
            if rendezvous is None:
                prepare_stage = "open_reliable_output"
                # Core 已在 ensure_dispatch 期间持久化绑定了精确的单例 V3 意图。
                # 容器创建前先建立日志游标。
                opened=plugin.call_plugin_api("training-core","training.logs.open_reliable_output",
                    job.job_id,exec_handle_id=deterministic_handle,node_uuid=assignment["node_uuid"])
                if (not isinstance(opened,dict) or opened.get("opened") is not True
                        or opened.get("job_id")!=job.job_id or opened.get("exec_handle_id")!=deterministic_handle
                        or opened.get("node_uuid")!=assignment["node_uuid"]
                        or type(opened.get("cursor_id")) is not str
                        or type(opened.get("next_sequence")) is not int or opened["next_sequence"]<0):
                    raise RuntimeError("Docker reliable capture intent not confirmed")
            if guarded_inputs:
                prepare_stage = "guarded_artifact_input"
                from .guarded_input_sender import stage_guarded_inputs
                stage_guarded_inputs(plugin, actor, "training-runner-docker",
                    job_id=job.job_id, project_id=job.project_id, node_uuid=assignment["node_uuid"],
                    exec_handle_id=deterministic_handle, attempt_generation=generation, files=guarded_inputs)
    except Exception as exc:
        _log_dispatch_failure(
            phase=f"prepare.{prepare_stage}",
            dispatch_id=dispatch_id,
            exc=exc,
            redactions=redactions,
        )
        if prepare_stage in ("open_reliable_output","guarded_artifact_input"):
            from .lifecycle import _RUNTIME_LAUNCH_SPECS
            _RUNTIME_LAUNCH_SPECS.pop(deterministic_handle,None)
            state_cache.delete_prep_state(deterministic_handle)
        _cleanup_compensated_redactions(plugin, deterministic_handle)
        if prepare_stage == "guarded_artifact_input":
            # 签名暂存请求可能在传输超时后实际已成功；
            # 只有拿到精确的节点墓碑与 Core 零帧封存后才可释放。
            try:
                _abort_staged_inputs(plugin,actor,job_id=job.job_id,project_id=job.project_id,
                    node_uuid=assignment["node_uuid"],handle=deterministic_handle,generation=generation)
            except Exception:
                raise RunnerDispatchUncertainError("Docker guarded input staging incomplete; reconciliation required") from None
            raise RunnerDispatchCompensatedError("Docker guarded input staging safely aborted") from None
        if isinstance(exc, ValueError):
            if prepare_stage == "artifact_expansion_probe":
                from .guarded_artifact_delivery import EXPANSION_UPGRADE_REQUIRED, EXPANSION_PLATFORM_UNSUPPORTED
                safe_detail=str(exc) if str(exc) in {EXPANSION_UPGRADE_REQUIRED,EXPANSION_PLATFORM_UNSUPPORTED} else EXPANSION_UPGRADE_REQUIRED
                raise RunnerLaunchArgumentError(safe_detail) from None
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
            redactions=redactions,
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
            redactions=redactions,
        )
        _cleanup_compensated_redactions(plugin, deterministic_handle)
        raise RunnerDispatchCompensatedError("Docker dispatch 已补偿失败") from None
    except Exception as exc:
        _log_dispatch_failure(
            phase="launch_unexpected",
            dispatch_id=dispatch_id,
            exc=exc,
            redactions=redactions,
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
    """替换默认派发执行器（测试注入）；传 None 恢复默认实现。"""
    global _dispatch_executor
    _dispatch_executor = _default_dispatch_executor if executor is None else executor


def reset_dispatch_executor() -> None:
    """恢复默认派发执行器。"""
    configure_dispatch_executor(None)


def _recover_receipt_from_exec_state(
    *,
    request: dict,
    dispatch_id: str,
    request_digest: str,
) -> RunnerDispatchReceipt | None:
    """从确定性执行态恢复派发回执；身份字段不完整或不匹配时拒绝。

    launch_phase 为 created/start_uncertain 时无法证明启动完成，返回
    None；其余状态严格校验句柄、容器、节点、任务、代际与摘要一致。

    Args:
        request: V3 派发请求。
        dispatch_id: 派发 ID。
        request_digest: 请求摘要。

    Returns:
        恢复的回执；不可恢复时返回 None。

    Raises:
        RunnerDispatchUncertainError: 执行态存在但无法证明身份时。
    """
    exec_handle_id = f"dispatch-{dispatch_id}"
    state = state_cache.load_exec_state(exec_handle_id)
    if state is None or state.get("launch_phase") in {"created","start_uncertain"}:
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


def _recover_formal_launch(plugin,*,request,dispatch_id,request_digest):
    """仅对账已存在的精确单例启动并恢复执行态；绝不启动或创建任何执行。

    要求 Core 已持久化打开当前捕获意图，且经节点 launch_probe 凭证
    证明容器已启动、身份与请求逐项匹配后，重建执行态并返回回执。

    Args:
        plugin: 插件服务对象。
        request: V3 派发请求（必须是无 rendezvous 的单节点单例）。
        dispatch_id: 派发 ID。
        request_digest: 请求摘要。

    Returns:
        恢复的回执；任何条件不满足或探测不确定时返回 None。
    """
    from uuid import uuid4
    from .lifecycle import _nonnegative_int
    allocation=request["allocation"]["assignments"]
    if len(allocation)!=1 or allocation[0].get("rendezvous") is not None:
        return None
    job=request["job_id"];node=allocation[0]["node_uuid"];handle="dispatch-"+dispatch_id
    project=request["job_spec"]["project_id"]
    generation=request.get("queue_entry_version")
    if type(generation) is not int or not 1<=generation<=2**53-1:return None
    # 专用恢复路径严格禁止创建：原派发必须已经打开
    # 当前精确的持久捕获意图。
    try:
        opened=plugin.call_plugin_api("training-core","training.logs.existing_output_scope",job,
            exec_handle_id=handle,node_uuid=node,project_id=project)
        if (not isinstance(opened,dict) or opened.get("exists") is not True or opened.get("job_id")!=job
                or opened.get("exec_handle_id")!=handle or opened.get("node_uuid")!=node
                or type(opened.get("cursor_id")) is not str or type(opened.get("next_sequence")) is not int
                or opened["next_sequence"]<0):
            return None
        state=state_cache.load_exec_state(handle)
        prep=state_cache.load_prep_state(handle)
        if state is not None and (state.get("job_id")!=job or state.get("project_id")!=project
                or state.get("node_uuid")!=node or state.get("dispatch_id")!=dispatch_id
                or state.get("request_digest")!=request_digest or state.get("actor_context")!=request["actor_context"]
                or state.get("attempt_generation")!=generation):
            return None
        if prep is not None and (prep.get("job_id")!=job or prep.get("project_id")!=project
                or prep.get("node_uuid")!=node or prep.get("dispatch_id")!=dispatch_id
                or prep.get("request_digest")!=request_digest or prep.get("actor_context")!=request["actor_context"]
                or prep.get("attempt_generation")!=generation):
            return None
        expected=(state or {}).get("container_id","")
        if type(expected) is not str or expected and re.fullmatch("[0-9a-f]{64}",expected) is None:
            return None
        request_id=uuid4().hex;action="plugin:training-runner-docker:launch_probe"
        payload={"request_id":request_id,"job_id":job,"project_id":project,"node_uuid":node,"exec_handle_id":handle,"container_id":expected,"attempt_generation":generation}
        response=plugin.host_dispatch_node_action(request["actor_context"],node,action,payload)
        rpc=response.get("result") if isinstance(response,dict) else None
        proof=rpc.get("result") if isinstance(rpc,dict) else None
        if (not isinstance(response,dict) or response.get("status")!="completed" or response.get("action")!=action
                or response.get("request_id")!=request_id or not isinstance(rpc,dict) or rpc.get("ok") is not True
                or rpc.get("plugin_id")!=RUNNER_PLUGIN_ID or rpc.get("action")!=action or rpc.get("request_id")!=request_id
                or not isinstance(proof,dict) or proof.get("started") is not True
                or proof.get("job_id")!=job or proof.get("project_id")!=project or proof.get("node_uuid")!=node
                or proof.get("exec_handle_id")!=handle or proof.get("attempt_generation")!=generation or proof.get("state") not in {"running","paused","exited","dead"}
                or type(proof.get("container_id")) is not str or re.fullmatch("[0-9a-f]{64}",proof["container_id"]) is None
                or expected and proof["container_id"]!=expected or type(proof.get("started_at_ms")) is not int
                or proof["started_at_ms"]<=0):
            return None
        repro=request["job_spec"].get("repro_bundle") or {}
        spec=(state or {}).get("spec") or (prep or {}).get("spec") or {
            "managed_workspace":{"writable_directories":["outputs"] if repro.get("artifact_outputs") else []},
            # 仅作保守的清理标记：绝不用于启动。
            "guarded_input_refs":[True] if repro.get("artifact_inputs") else []}
        recovered={**(state or {}),"handle_id":handle,"container_id":proof["container_id"],"node_uuid":node,
            "job_id":job,"project_id":project,"started_at_ms":proof["started_at_ms"],
            "timeout_seconds":_nonnegative_int((state or {}).get("timeout_seconds",spec.get("timeout_seconds",request["job_spec"].get("timeout_seconds")))),
            "actor_context":request["actor_context"],"last_known_state":"preparing","exit_code":None,
            "spec":spec,"secret_env_keys":list((state or {}).get("secret_env_keys") or (prep or {}).get("secret_env_keys") or ()),
            "service_endpoints":list((state or {}).get("service_endpoints") or ()),
            "collect_artifacts":bool(repro.get("artifact_outputs") or (state or {}).get("collect_artifacts")),
            "dispatch_id":dispatch_id,"request_digest":request_digest,"launch_phase":"started","attempt_generation":generation}
        state_cache.save_exec_state(handle,recovered)
        return _recover_receipt_from_exec_state(request=request,dispatch_id=dispatch_id,request_digest=request_digest)
    except Exception:
        # 探测或元数据写入不确定时，不做任何通用重放或清理。
        return None


def _compensate_unregistered_execution(plugin, payload, receipt: RunnerDispatchReceipt) -> bool:
    """登记失败时的补偿清理：强制移除容器并清除本地状态缓存。

    已确认启动的单例执行持有持久日志/制品意图，Core 登记失败
    不构成销毁其执行的理由（返回 False）。

    Args:
        plugin: 插件服务对象。
        payload: 原始派发载荷。
        receipt: 已签发的派发回执。

    Returns:
        补偿清理成功返回 True。
    """
    assignments=(payload.get("allocation") or {}).get("assignments") or []
    if len(assignments)==1 and assignments[0].get("rendezvous") is None:
        # 已确认启动的单例执行持有持久日志/制品意图。
        # Core 登记失败绝不能成为销毁其执行的理由。
        return False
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
    """向 Core 核验执行登记结果。

    Args:
        plugin: 插件服务对象。
        receipt: 派发回执。

    Returns:
        True 已登记且身份匹配；False 明确未登记；None 查询失败或
        身份不一致（不确定）。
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


def _activate_registered_follow(plugin,receipt):
    """登记确认后激活执行监控与日志跟随（失败仅告警延迟）。

    持久 Core 登记确认后才开启主动恢复与捕获；有界轮换策略在
    该短窗口内丢失前缀时按 fail-closed 处理。

    Args:
        plugin: 插件服务对象。
        receipt: 派发回执。
    """
    from ..event_handlers import _build_lifecycle_deps
    from .monitor import add_active_exec
    from .reliable_log_control import command
    execution=state_cache.load_exec_state(receipt.exec_handle_id)
    if not execution or execution.get("gang_id") or execution.get("last_known_state") in ("completed","failed","killed"):
        return
    if (execution.get("container_id")!=receipt.resource_id or execution.get("node_uuid")!=receipt.node_uuid
            or execution.get("job_id")!=receipt.job_id):
        raise RunnerDispatchUncertainError("Docker follow activation identity mismatch")
    # 持久 Core 登记确认后才激活主动恢复与捕获。
    # 有界轮换策略在该短窗口内丢失前缀时按 fail-closed 处理。
    try:
        add_active_exec(receipt.exec_handle_id)
        deps=_build_lifecycle_deps(plugin,execution.get("actor_context") or {})
        if deps.dispatch_node_action is not None:
            command(deps.dispatch_node_action,deps.get_node_operation_result,execution,"follow")
    except Exception as exc:
        Log.warning(f"[training-runner-docker] registered capture activation deferred handle={receipt.exec_handle_id} error={type(exc).__name__}")

def dispatch_runner_envelope_v3(
    plugin: object,
    payload: object,
    *,
    trusted_caller_plugin_id: object | None = None,
    invocation_actor_user_id: object | None = None,
    reconcile_only: bool = False,
) -> RunnerDispatchReceipt:
    """派发 V3 Docker 执行信封并向 Core 登记执行。

    先经 SDK 的精确信封派发（幂等声明、状态缓存与回执恢复），成功后
    调用 training.runner.execution.register 登记；登记异常时按核验
    结果三分：已登记则激活跟随、未登记则补偿清理、不确定则上抛。

    Args:
        plugin: 插件服务对象。
        payload: V3 执行信封。
        trusted_caller_plugin_id: 可信调用方插件 ID，缺省取当前调用链。
        invocation_actor_user_id: 调用方最终用户 ID，缺省取当前上下文。
        reconcile_only: 仅对账模式，不启动执行。

    Returns:
        RunnerDispatchReceipt 冻结回执。

    Raises:
        RunnerDispatchCompensatedError: 登记失败且补偿清理完成时。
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
        recover_uncertain_receipt=lambda **kw:_recover_formal_launch(plugin,**kw),
        reconcile_only=reconcile_only,
    )
    try:
        cached=state_cache.load_exec_state(receipt.exec_handle_id)
        started=(cached or {}).get("started_at_ms")
        started_kwargs={"started_at_ts":started//1000} if type(started) is int and started>=1000 else {}
        registered = plugin.call_plugin_api(
            "training-core",
            "training.runner.execution.register",
            job_id=receipt.job_id,
            exec_handle_id=receipt.exec_handle_id,
            resource_id=receipt.resource_id,
            node_uuid=receipt.node_uuid,
            runner_kind=RUNNER_KIND,
            **({"project_id": payload["job_spec"]["project_id"],
                "attempt_generation": payload["queue_entry_version"]}
               if payload["allocation"]["assignments"][0]["rendezvous"] is None else {}),
            **started_kwargs,
        )
    except Exception as exc:
        _log_dispatch_failure(
            phase="register_execution",
            dispatch_id=receipt.dispatch_id,
            exc=exc,
        )
        confirmed = _confirm_registered_execution(plugin, receipt)
        if confirmed is True:
            _activate_registered_follow(plugin,receipt)
            return receipt
        if confirmed is False and _compensate_unregistered_execution(plugin, payload, receipt):
            raise RunnerDispatchCompensatedError(
                "Docker execution 登记失败，容器已补偿清理"
            ) from None
        raise RunnerDispatchUncertainError("Docker execution 登记与补偿状态不确定") from None
    finally:
        wake_schedule_demand()
    if type(registered) is not dict or registered.get("runner_resource_id") != receipt.resource_id:
        confirmed = _confirm_registered_execution(plugin, receipt)
        if confirmed is True:
            _activate_registered_follow(plugin,receipt)
            return receipt
        if confirmed is False and _compensate_unregistered_execution(plugin, payload, receipt):
            raise RunnerDispatchCompensatedError(
                "Docker execution 登记响应无效，容器已补偿清理"
            )
        raise RunnerDispatchUncertainError("Docker execution 登记响应与补偿状态不确定")
    _activate_registered_follow(plugin,receipt)
    return receipt


__all__ = (
    "RunnerDispatchCompensatedError",
    "RunnerDispatchInProgressError",
    "RunnerDispatchUncertainError",
    "configure_dispatch_executor",
    "dispatch_runner_envelope_v3",
    "reset_dispatch_executor",
)
