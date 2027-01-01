"""声明式数据的训练任务提交编排。"""

from __future__ import annotations

from ..artifact_delivery import parse_artifact_outputs, parse_resolved_artifact_inputs
from ..serializers import parse_compute_request

from dataclasses import dataclass, replace
from typing import Callable, Mapping, Sequence

from src.plugin_sdk.data import DataClient
from src.plugin_sdk.errors import PluginValidationError
from src.plugin_sdk.time import system_now

from ..dtos import ActorContext, SubmissionResult
from ..exceptions import IDORError, NotFound, ValidationError
from ..models import JobEnvNamespace, JobState, SubmittedVia
from ..repositories.code_snapshot_reads import CodeSnapshotReadRepository
from ..repositories.checkpoint_visibility import CheckpointVisibilityRepository
from ..repositories.dataset_version_reads import DatasetVersionReadRepository
from ..repositories.env_preset_version_reads import EnvPresetVersionReadRepository
from ..repositories.experiment_reads import ExperimentReadRepository
from ..repositories.project_access import ProjectAccessRepository
from ..repositories.submission import (
    SubmissionUnitOfWork, SubmissionWrite, SubmittedJobRecord,
)
from . import _common as _C
from .dataset_consumption import (
    assert_environment_requirement,
    merge_consumption_profile_args,
    resolve_consumption_profile,
)
from .submission_contracts import JobSpec


_LINEAGE_KINDS = frozenset({"original", "retry", "clone"})
_HASH_LENGTH = 64
# venv 运行环境无条件放行的系统变量，须始终是 Runner 强制允许列表的子集。
_VENV_UNCONDITIONAL_ENV_NAMES = frozenset({
    "PATH", "PYTHONPATH", "HOME", "TMPDIR", "CUDA_VISIBLE_DEVICES", "CUDA_DEVICE_ORDER",
})


@dataclass(frozen=True, slots=True)
class SubmissionDependencies:
    """提交服务的外部依赖注入集合（校验、发布与代码快照解析回调）。"""

    reject_sensitive_env_vars: Callable[[Mapping[str, object]], None]
    validate_secret_refs: Callable[[ActorContext, str, Sequence[str]], tuple[str, ...]]
    validate_secret_bindings: Callable[
        [ActorContext, str, Sequence[Mapping[str, str]]], tuple[dict[str, str], ...]
    ]
    publish: Callable[[dict[str, object]], None]
    default_snapshot: Callable[[ActorContext, str], str | None] | None = None
    selected_snapshot: Callable[[ActorContext, str, dict[str, str]], str] | None = None


@dataclass(frozen=True, slots=True)
class PreparedSubmission:
    """已准备好的提交：待落库的 SubmissionWrite 与 outbox 载荷。"""

    write: SubmissionWrite
    outbox_payload: Mapping[str, object]


def _normalize_service_endpoints(
    raw_endpoints: Sequence[Mapping[str, object]],
) -> tuple[dict[str, object], ...]:
    """归一化服务端口声明为 Runner 可用的端点字典元组。"""
    from src.plugin_sdk.workload import ServiceEndpointForRunner

    normalized: list[dict[str, object]] = []
    for raw_endpoint in raw_endpoints or ():
        if type(raw_endpoint) is not dict:
            raise ValidationError("service_endpoints 元素必须是对象")
        try:
            endpoint = ServiceEndpointForRunner(
                name=str(raw_endpoint.get("name") or ""),
                protocol=str(raw_endpoint.get("protocol") or ""),
                container_port=int(raw_endpoint.get("container_port") or 0),
                base_path=str(raw_endpoint.get("base_path") or "/"),
            )
        except (TypeError, ValueError) as exc:
            raise ValidationError(str(exc)) from exc
        normalized.append({
            "name": endpoint.name,
            "protocol": endpoint.protocol,
            "container_port": endpoint.container_port,
            "base_path": endpoint.base_path,
        })
    return tuple(normalized)


def _validate_spec(actor: ActorContext, spec: JobSpec) -> None:
    """全面校验提交规格：身份、血缘、重试、GPU、节点约束与幂等键。

    Raises:
        IDORError: 提交者未授权。
        ValidationError: 任一字段校验失败。
        TypeError: spec 不是精确 JobSpec。
    """
    if type(actor) is not ActorContext or actor.is_anonymous:
        raise IDORError("未授权的提交者")
    if type(spec) is not JobSpec:
        raise TypeError("spec 必须是精确 JobSpec")
    if spec.submitted_via not in SubmittedVia.ALL:
        raise ValidationError(f"submitted_via 只能是 {sorted(SubmittedVia.ALL)}")
    if spec.lineage_kind not in _LINEAGE_KINDS:
        raise ValidationError(f"lineage_kind 只能是 {sorted(_LINEAGE_KINDS)}")
    if spec.code_git_ref is not None and (
            type(spec.code_git_ref) is not dict or set(spec.code_git_ref) != {"repository_id", "commit_sha"}
            or spec.code_snapshot_id or spec.parent_job_id or spec.source_workspace_id
            or spec.submitted_via != SubmittedVia.HUMAN or actor._is_service):
        raise ValidationError("只能选择一个代码来源")
    if type(spec.retry_attempt) is not int or spec.retry_attempt < 0:
        raise ValidationError("retry_attempt 不能为负数")
    if type(spec.auto_retry_max_attempts) is not int or not 0 <= spec.auto_retry_max_attempts <= 10:
        raise ValidationError("auto_retry_max_attempts 必须在 0 到 10 之间")
    if type(spec.auto_retry_backoff_seconds) is not int or not 0 <= spec.auto_retry_backoff_seconds <= 86400:
        raise ValidationError("auto_retry_backoff_seconds 必须在 0 到 86400 之间")
    if spec.auto_retry_enabled and spec.auto_retry_max_attempts <= 0:
        raise ValidationError("启用自动重试时 auto_retry_max_attempts 必须大于 0")
    if set(spec.auto_retry_failure_types) - {"infrastructure"}:
        raise ValidationError("自动重试仅支持 infrastructure 失败类型")
    # 重试与克隆沿用原任务的环境变量，不因历史任务含保留前缀变量而无法再次提交。
    if spec.lineage_kind == "original":
        reserved_env_names = sorted(
            str(name) for name in spec.env_vars if JobEnvNamespace.is_reserved(str(name))
        )
        if reserved_env_names:
            raise ValidationError(
                f"环境变量名不能使用系统保留前缀 {JobEnvNamespace.RESERVED_PREFIX}："
                + "、".join(reserved_env_names)
            )
    if spec.submitted_via == SubmittedVia.AGENT and not spec.max_runtime_seconds:
        raise ValidationError("Agent 提交的任务必须设置 max_runtime_seconds")
    if type(spec.max_runtime_seconds) is not int or not 0 <= spec.max_runtime_seconds <= 604800:
        raise ValidationError("max_runtime_seconds 必须在 0 到 604800 之间")
    gpu_request = spec.gpu_request if type(spec.gpu_request) is dict else {}
    gpu_kind = gpu_request.get("kind") or "gpu"
    gpu_count = gpu_request.get("count")
    if type(gpu_count) is not int or not 1 <= gpu_count <= 500:
        raise ValidationError("gpu_request.count 必须在 1 到 500 之间")
    if gpu_kind == "cpu" and gpu_count != 1:
        raise ValidationError("CPU 任务 gpu_request.count 必须为 1")
    nodes = spec.node_constraint.get("node_uuids", [])
    if (
        type(nodes) is not list
        or len(nodes) > 500
        or any(type(node) is not str or not node or len(node) > 64 or node != node.strip() for node in nodes)
        or len(nodes) != len(set(nodes))
    ):
        raise ValidationError("node_constraint.node_uuids 必须是唯一节点标识列表")
    if len(nodes) > 1 and gpu_kind == "cpu":
        raise ValidationError("CPU 任务只支持单节点")
    if len(nodes) > 8:
        raise ValidationError("分布式网络预检最多支持 8 个节点")
    gpu_counts = spec.node_constraint.get("gpu_counts")
    if "gpu_counts" in spec.node_constraint and (
        gpu_kind != "gpu"
        or len(nodes) < 2
        or type(gpu_counts) is not dict
        or set(gpu_counts) != set(nodes)
        or any(type(count) is not int or not 1 <= count <= 500 for count in gpu_counts.values())
        or sum(gpu_counts.values()) > 500
    ):
        raise ValidationError("node_constraint.gpu_counts 必须为每个指定节点配置有效卡数")
    if gpu_counts is None and gpu_kind == "gpu" and gpu_count * len(nodes) > 500:
        raise ValidationError("任务总 GPU 卡数不能超过 500")
    if "compute" in spec.node_constraint:
        parse_compute_request(spec.node_constraint["compute"])
    key = str(spec.idempotency_key or "").strip()
    if not 1 <= len(key) <= 128:
        raise ValidationError("idempotency_key 必填且不能超过 128 字符")


def _resolve_plugin_for_job_naming():
    """取插件实例用于入队命名任务；不可用时返回 None。

    命名是可选增强，取不到插件不应让提交失败。
    """
    try:
        from .. import _get_plugin

        return _get_plugin()
    except Exception:
        return None


def _resolve_job_name(spec: JobSpec) -> tuple[str, str]:
    """确定任务的展示名与来源。

    用户填了就原样用并标记为 ``user``（后续 AI 不得覆盖）；否则先落一个
    「入口脚本 · 提交时间」占位名并标记为 ``auto``，提交完成后由 worker 用
    LLM 依据代码提交与数据上下文改写。

    Args:
        spec: 已归一化的提交规格。

    Returns:
        ``(名称, 来源)``；来源为 ``user`` 或 ``auto``。
    """
    explicit = str(spec.name or '').strip()
    if explicit:
        return explicit[:200], 'user'
    entry = str(spec.entrypoint or '').strip().rsplit('/', 1)[-1] or 'job'
    stamp = system_now().strftime('%Y-%m-%d %H:%M')
    return f'{entry} · {stamp}'[:200], 'auto'


def _snapshot_descriptor(record) -> dict[str, str]:
    """校验代码快照完整性并提取描述符字典。"""
    if (
        len(record.content_hash) != _HASH_LENGTH
        or any(char not in "0123456789abcdef" for char in record.content_hash)
        or not record.object_key
    ):
        raise ValidationError("项目代码不完整")
    return {
        "snapshot_id": record.id,
        "object_key": record.object_key,
        "content_hash": record.content_hash,
        "archive_format": record.archive_format,
        "commit_sha": record.commit_sha,
    }


class SubmissionV3Service:
    """训练任务提交服务：prepare 校验组装，submit 落库并发布。"""

    __slots__ = ("__data", "__dependencies")

    def __init__(self, data: DataClient, dependencies: SubmissionDependencies) -> None:
        """保存数据客户端与依赖集合；均须为精确类型。"""
        if type(data) is not DataClient:
            raise TypeError("data 必须是精确 DataClient")
        if type(dependencies) is not SubmissionDependencies:
            raise TypeError("dependencies 必须是精确 SubmissionDependencies")
        self.__data = data
        self.__dependencies = dependencies

    def submit(self, actor: ActorContext, spec: JobSpec) -> SubmissionResult:
        """一步式提交：准备、落库并完成结算。"""
        prepared = self.prepare(actor, spec)
        submitted = SubmissionUnitOfWork(self.__data).submit(prepared.write)
        return self.complete(prepared, submitted)

    def prepare(self, actor: ActorContext, spec: JobSpec) -> PreparedSubmission:
        """校验并组装一次提交。

        Args:
            actor: 提交者上下文。
            spec: 提交规格。

        Returns:
            待落库的 PreparedSubmission（含 outbox 载荷）。

        Raises:
            IDORError/NotFound/ValidationError: 权限、资源或参数校验失败。
        """
        _validate_spec(actor, spec)
        dependencies = self.__dependencies
        dependencies.reject_sensitive_env_vars(spec.env_vars)
        service_endpoints = _normalize_service_endpoints(spec.service_endpoints)

        if not actor.is_superuser:
            try:
                ProjectAccessRepository(self.__data).require_member(
                    spec.project_id, user_id=actor.user_id,
                )
            except PermissionError as exc:
                raise IDORError("当前用户不是该项目成员") from exc

        secret_refs = dependencies.validate_secret_refs(actor, spec.project_id, spec.secret_refs)
        secret_bindings = dependencies.validate_secret_bindings(
            actor, spec.project_id, spec.secret_bindings,
        )
        bound_env_names = {item["env_name"] for item in secret_bindings}
        conflicts = bound_env_names.intersection(str(key) for key in spec.env_vars)
        conflicts.update(bound_env_names.intersection(secret_refs))
        if conflicts:
            raise ValidationError(f"Secret 环境变量绑定冲突: {sorted(conflicts)}")
        if spec.resume_checkpoint_id:
            CheckpointVisibilityRepository(self.__data).require_visible(
                actor, spec.resume_checkpoint_id, project_id=spec.project_id,
            )

        env_version = EnvPresetVersionReadRepository(self.__data).get_for_project(
            spec.project_id, spec.env_preset_version_id,
        )
        if env_version is None:
            raise NotFound("环境预设版本不存在")
        env_spec = dict(env_version.spec_json)
        runner_kind = str(env_spec.get("kind") or env_version.kind or "docker").strip().lower()
        if runner_kind == "venv":
            from .wheelhouse import require_ready_dependencies

            isolation = env_spec.get("isolation") or {}
            allowed = isolation.get("env_allowlist", []) if isinstance(isolation, Mapping) else None
            if not isinstance(allowed, (list, tuple)) or not all(isinstance(name, str) for name in allowed):
                raise ValidationError("venv 环境变量允许列表无效")
            # SM_ 前缀变量不参与对账：超参数由 Runner 并入允许列表，其余保留前缀
            # 变量本就不会进入运行环境。
            blocked = {
                str(name) for name in spec.env_vars
                if not str(name).startswith(JobEnvNamespace.RESERVED_PREFIX)
            }.difference(allowed, _VENV_UNCONDITIONAL_ENV_NAMES)
            if blocked:
                raise ValidationError("请先在 venv 环境预设中允许以下变量：" + "、".join(sorted(blocked)))
            try:
                require_ready_dependencies(env_version.id, env_spec)
            except PluginValidationError as exc:
                raise ValidationError(exc.message) from exc
        if len(spec.node_constraint.get("node_uuids", ())) > 1:
            if runner_kind != "docker":
                raise ValidationError("多节点任务需要 Docker 运行环境")
            if spec.inputs or spec.outputs or spec.service_endpoints:
                raise ValidationError("多节点任务暂不支持配置产物交付或服务端口")
        compute = spec.node_constraint.get("compute")
        if compute and runner_kind not in {"docker", "venv"}:
            raise ValidationError("当前运行环境不支持 CPU 和内存限额")
        if compute and runner_kind == "venv" and (
            compute.get("cpu_cores", 0) > 32 or compute.get("memory_gib", 0) > 1024
        ):
            raise ValidationError("Venv 任务每节点最多支持 32 vCPU 和 1024 GiB 内存")
        if compute:
            from ..repositories.project_management import ProjectManagementRepository
            from .project import enforce_user_pool_resource_limits

            user_pool = ProjectManagementRepository(self.__data).user_pool(actor.user_id)
            if user_pool is not None:
                enforce_user_pool_resource_limits(
                    user_pool,
                    node_constraint={
                        **({"cpu_cores": compute["cpu_cores"], "memory_gb": compute["memory_gib"]}
                           if "cpu_cores" in compute else {}),
                        "storage_gib": compute.get("storage_gib", spec.node_constraint.get("storage_gib", spec.node_constraint.get("storage_gb", 20))),
                        "cpu_model": compute.get("cpu_model") or user_pool.cpu_model,
                        "cpu_architecture": compute.get("cpu_architecture"),
                    },
                    runner_kind=runner_kind,
                )
                if user_pool.cpu_model and not compute.get("cpu_model"):
                    spec = replace(spec, node_constraint={
                        **spec.node_constraint,
                        "compute": {**compute, "cpu_model": user_pool.cpu_model},
                    })
        datasets = (
            DatasetVersionReadRepository(self.__data).require_for_project(
                spec.project_id, list(spec.dataset_version_ids),
            )
            if spec.dataset_version_ids
            else ()
        )

        effective_spec = spec
        if spec.dataset_consumption_profile_id:
            # 消费 profile 描述「如何读取数据集」，未选数据集时它无从生效；
            # 放行会让任务带着空输入进入运行期，只能由训练脚本报错退出。
            if not spec.dataset_version_ids:
                raise ValidationError(
                    "选择数据集消费模板时必须至少选择一个数据集版本",
                    code="training.dataset_required",
                )
            profile = resolve_consumption_profile(
                self.__data,
                actor,
                spec.dataset_consumption_profile_id,
                project_id=spec.project_id,
                dataset_version_ids=spec.dataset_version_ids,
            )
            assert_environment_requirement(env_version, profile.environment_requirement)
            effective_spec = replace(
                spec,
                entrypoint=profile.entrypoint,
                args=merge_consumption_profile_args(profile.args, spec.args),
            )
        from ..serializers import validate_entrypoint
        command = effective_spec.entrypoint
        if not isinstance(command, str) or not command.strip():
            raise ValidationError("entrypoint 不能为空")
        validate_entrypoint(command, "entrypoint")
        from .dataset_command import bind_dataset_command
        # Validate using the authorized immutable selected versions. Keep
        # effective_spec (and all audit/retry fields) as the literal user command.
        bind_dataset_command(command, effective_spec.args, datasets)

        if ExperimentReadRepository(self.__data).get_for_project(
            spec.project_id, spec.experiment_id,
        ) is None:
            raise NotFound("实验不存在或不属于该项目")

        budget_runtime = _C.resolve_budget_runtime_seconds(effective_spec.max_runtime_seconds)
        estimated = _C.compute_estimated_gpu_hours(
            _C.effective_gpu_count(effective_spec.gpu_request, effective_spec.node_constraint),
            budget_runtime,
        )
        explicit_digest = effective_spec.repro_bundle_input.get("image_digest")
        image_digest = str(explicit_digest or env_spec.get("image_digest") or "")
        dataset_hashes = [dataset.content_hash for dataset in datasets]
        digest_env_vars = dict(effective_spec.env_vars)
        if secret_refs:
            digest_env_vars["__secret_refs__"] = list(secret_refs)
        if secret_bindings:
            digest_env_vars["__secret_bindings__"] = list(secret_bindings)

        code_snapshot: dict[str, str] = {}
        copies = CodeSnapshotReadRepository(self.__data)
        if effective_spec.code_git_ref is not None:
            if dependencies.selected_snapshot is None:
                raise ValidationError("项目代码暂不可用")
            snapshot_id = dependencies.selected_snapshot(actor, effective_spec.project_id, effective_spec.code_git_ref)
            effective_spec = replace(effective_spec, code_snapshot_id=snapshot_id)
        if (dependencies.default_snapshot and not effective_spec.code_snapshot_id
                and not effective_spec.parent_job_id and not effective_spec.source_workspace_id
                and effective_spec.submitted_via == SubmittedVia.HUMAN and not actor._is_service):
            snapshot_id = dependencies.default_snapshot(actor, effective_spec.project_id)
            if snapshot_id:
                effective_spec = replace(effective_spec, code_snapshot_id=snapshot_id)
        if effective_spec.code_snapshot_id:
            snapshot = copies.get_ready_for_project(
                effective_spec.project_id, effective_spec.code_snapshot_id,
            )
            if snapshot is None:
                raise NotFound("项目代码不可用")
        elif effective_spec.parent_job_id or effective_spec.source_workspace_id:
            snapshot = None
        else:
            snapshot = copies.project_code(effective_spec.project_id)
            if snapshot is not None:
                if snapshot.status in {"pending", "running"}:
                    raise ValidationError("项目代码正在准备，请稍后提交")
                if snapshot.status != "ready":
                    raise ValidationError("项目代码暂不可用")
                effective_spec = replace(effective_spec, code_snapshot_id=snapshot.id)
        if snapshot is not None:
            code_snapshot = _snapshot_descriptor(snapshot)

        repro_bundle: dict[str, object] = {
            "git_commit_sha": code_snapshot.get("commit_sha")
            or str(effective_spec.repro_bundle_input.get("git_commit_sha") or ""),
            "image_digest_at_submit": image_digest,
            "dataset_hashes": dataset_hashes,
            "seed": int(effective_spec.repro_bundle_input.get("seed", 0)),
            "env_digest": _C.compute_env_digest(
                digest_env_vars, effective_spec.args, image_digest, dataset_hashes,
            ),
            "secret_refs": list(secret_refs),
            "plugin_versions": {"training-core": "0.1.0"},
        }
        if effective_spec.dataset_consumption_profile_id:
            repro_bundle["dataset_consumption_profile_id"] = (
                effective_spec.dataset_consumption_profile_id
            )
        if code_snapshot:
            repro_bundle["code_snapshot"] = code_snapshot
        if effective_spec.outputs:
            repro_bundle["artifact_outputs"] = [
                item.to_payload() for item in parse_artifact_outputs([item.to_payload() for item in effective_spec.outputs])
            ]
        if effective_spec.inputs:
            repro_bundle["artifact_inputs"] = [
                item.to_payload() for item in parse_resolved_artifact_inputs([item.to_payload() for item in effective_spec.inputs])
            ]

        resolved_name, name_source = _resolve_job_name(effective_spec)
        outbox_payload: dict[str, object] = {
            "project_id": effective_spec.project_id,
            "experiment_id": effective_spec.experiment_id,
            "name_source": name_source,
            "submitted_by_user_id": actor.user_id,
            "submitted_via": effective_spec.submitted_via,
            "source_workspace_id": effective_spec.source_workspace_id or "",
            "parent_job_id": effective_spec.parent_job_id or "",
            "derived_from_job_id": effective_spec.derived_from_job_id or "",
            "clone_source_job_id": effective_spec.clone_source_job_id or "",
            "retry_attempt": effective_spec.retry_attempt,
            "lineage_kind": effective_spec.lineage_kind,
            "auto_retry_enabled": effective_spec.auto_retry_enabled,
            "auto_retry_max_attempts": effective_spec.auto_retry_max_attempts,
            "auto_retry_backoff_seconds": effective_spec.auto_retry_backoff_seconds,
            "auto_retry_failure_types": list(effective_spec.auto_retry_failure_types),
            "resume_checkpoint_id": effective_spec.resume_checkpoint_id or "",
            "estimated_gpu_hours": str(estimated),
            "reserved_gpu_hours": str(estimated),
            "gpu_request": dict(effective_spec.gpu_request),
            "secret_refs": list(secret_refs),
            "secret_bindings": list(secret_bindings),
            "service_endpoints": list(service_endpoints),
            "priority": effective_spec.priority,
            "state": JobState.QUEUED,
        }
        job_values: dict[str, object] = {
            "experiment_id": effective_spec.experiment_id,
            "project_id": effective_spec.project_id,
            "name": resolved_name,
            "name_source": name_source,
            "submitted_by_user_id": actor.user_id,
            "submitted_via": effective_spec.submitted_via,
            "agent_session_id": effective_spec.agent_session_id or "",
            "parent_job_id": effective_spec.parent_job_id,
            "derived_from_job_id": effective_spec.derived_from_job_id,
            "clone_source_job_id": effective_spec.clone_source_job_id,
            "retry_attempt": effective_spec.retry_attempt,
            "lineage_kind": effective_spec.lineage_kind,
            "auto_retry_enabled": effective_spec.auto_retry_enabled,
            "auto_retry_max_attempts": effective_spec.auto_retry_max_attempts,
            "auto_retry_backoff_seconds": effective_spec.auto_retry_backoff_seconds,
            "auto_retry_failure_types_json": list(effective_spec.auto_retry_failure_types),
            "auto_retry_exhausted_at": None,
            "auto_retry_handled_at": None,
            "failure_type": "",
            "failure_reason": "",
            "resume_checkpoint_id": effective_spec.resume_checkpoint_id,
            "state": JobState.QUEUED,
            "priority": effective_spec.priority,
            "gpu_request_json": dict(effective_spec.gpu_request),
            "node_constraint_json": dict(effective_spec.node_constraint),
            "estimated_gpu_hours": estimated,
            "reserved_gpu_hours": estimated,
            "actual_gpu_hours": None,
            "max_runtime_seconds": effective_spec.max_runtime_seconds,
            "env_preset_version_id": effective_spec.env_preset_version_id,
            "code_snapshot_id": effective_spec.code_snapshot_id,
            "source_workspace_id": effective_spec.source_workspace_id,
            "dataset_version_ids_json": list(effective_spec.dataset_version_ids),
            "entrypoint": effective_spec.entrypoint,
            "args_json": list(effective_spec.args),
            "env_vars_json": dict(effective_spec.env_vars),
            "secret_refs_json": list(secret_refs),
            "secret_bindings_json": list(secret_bindings),
            "service_endpoints_json": list(service_endpoints),
            "working_dir": effective_spec.working_dir,
            "timeout_seconds": effective_spec.timeout_seconds,
            "repro_bundle_json": repro_bundle,
            "assigned_node_uuids_json": [],
            "assigned_gpu_alloc_ids_json": [],
            "runner_exec_handle": "",
            "runner_kind": "",
        }
        return PreparedSubmission(write=SubmissionWrite(
            project_id=effective_spec.project_id,
            submitted_by_user_id=actor.user_id,
            estimated_gpu_hours=estimated,
            runner_kind=runner_kind,
            node_constraint=effective_spec.node_constraint,
            job_values=job_values,
            outbox_payload=outbox_payload,
            idempotency_key=str(effective_spec.idempotency_key),
            automatic_code_ref=(
                str(spec.repro_bundle_input.get("git_commit_sha") or "")
                if not spec.code_snapshot_id and spec.code_git_ref is None and snapshot is not None else None
            ),
        ), outbox_payload=outbox_payload)

    def complete(
        self, prepared: PreparedSubmission, submitted: SubmittedJobRecord,
    ) -> SubmissionResult:
        """提交完成：发布 outbox 载荷并返回提交结果。"""
        if type(prepared) is not PreparedSubmission or type(submitted) is not SubmittedJobRecord:
            raise TypeError("提交完成参数无效")
        committed_payload = {**prepared.outbox_payload, "job_id": submitted.id}
        if not submitted.replayed:
            self.__dependencies.publish(committed_payload)
            # 用户没填名字时，入队一次 LLM 命名；失败只保留占位名，不影响任务。
            if str(prepared.outbox_payload.get("name_source") or "auto") == "auto":
                from .job_naming import schedule_job_name_generation

                plugin = _resolve_plugin_for_job_naming()
                if plugin is not None:
                    schedule_job_name_generation(plugin, submitted.id)
        return SubmissionResult(
            job_id=submitted.id,
            state=submitted.state,
            reserved_gpu_hours=submitted.reserved_gpu_hours,
            estimated_gpu_hours=submitted.estimated_gpu_hours,
            repro_bundle=dict(submitted.repro_bundle),
            submitted_at=submitted.submitted_at,
            idempotency_replay=submitted.replayed,
        )


__all__ = ("PreparedSubmission", "SubmissionDependencies", "SubmissionV3Service")
