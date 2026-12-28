"""工作区 Runtime 操作服务：启动/停止/删除编排、租约续期与扩展清单装配。"""

from __future__ import annotations

import re
import uuid
import json
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
from urllib.parse import urlsplit, urlunsplit
from urllib.parse import unquote

from src.plugin_sdk.errors import PluginConflictError, PluginError
from src.plugin_sdk.time import ensure_aware_datetime

from ..exceptions import (
    WorkspaceCodeAccessPending,
    WorkspaceConflictError,
    WorkspaceProtocolError,
    WorkspaceRuntimeStartUnavailable,
)
from ..repositories import WorkspaceRuntimeOperationRepository
from ..repositories.lifecycle import _stop_hash, _stop_workspace_identity, _stop_binding_identity
from ..storage import referenced_usage_matches_backend
from ..repositories.runtime_start_cleanup import WorkspaceRuntimeStartCleanupRepository, RuntimeStartCancellation
from .capability import (
    workspace_capability_secret_ref,
    workspace_inference_capability_secret_ref,
)
from .image_rollout import WorkspaceImageRolloutService
from .lifecycle import WorkspaceLifecycleService
from .runtime_defaults import validate_runtime_defaults
from .storage_accounting import WorkspaceStorageAccountingService


_TASK_FIELDS = frozenset({"operation_id", "workspace_id", "kind", "workspace_version"})
_RENEWAL_TASK_FIELDS = frozenset({"workspace_id", "lease_id", "placement_version", "binding_version"})
_POOL_FIELDS = frozenset({
    "id", "name", "target_kind", "storage_mode", "architectures", "health", "draining", "available",
})
_BINDING_FIELDS = frozenset({
    "workspace_id", "placement_id", "lease_id", "fencing_epoch", "placement_version", "state", "expires_at",
})
_STOPPED_BINDING_FIELDS = _BINDING_FIELDS | {"forced_with_unsaved_risk"}
_LEASE_FIELDS = frozenset({
    "workspace_id", "lease_id", "fencing_epoch", "placement_version", "active", "expires_at",
})
_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
_EXTENSION_OBJECT_PREFIX = "minio-object://training-workspace/"
_EXTENSION_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}\.[a-z0-9][a-z0-9-]{0,63}$")
_EXTENSION_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_EXTENSION_VERSION = re.compile(r"^\d+\.\d+\.\d+$")
_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")
_EXTENSION_POLICY_MODES = frozenset({"default", "allow", "deny"})
# This plugin-owned manifest remains within Runtime Control's generic opaque
# environment-value envelope.  Do not import the host contract from a sandboxed
# backend service: the runtime parser is the cross-boundary enforcement point.
_EXTENSION_MANIFEST_MAX_BYTES = 60_000


def _extension_policy_descriptors(policy: Mapping[str, object]) -> tuple[tuple[dict[str, object], str], ...]:
    """归一化持久化的扩展策略，同时保持旧版列表策略有效。

    新的策略写入方可能持久化带 ``mode``/``policy`` 字段的描述符列表，
    也可能持久化带 ``default``、``allow``、``deny`` 列表的映射。仓储
    刻意原样返回 JSON 值，因此这个边界也是未知 mode 与畸形描述符
    在到达 Runtime 之前被拒绝的地方。
    """
    raw = policy.get("extensions_json")
    grouped: list[tuple[object, object]] = []
    if isinstance(raw, list):
        grouped = [(item, None) for item in raw]
    elif isinstance(raw, Mapping):
        for mode in ("default", "allow", "deny"):
            values = raw.get(mode, [])
            if not isinstance(values, list):
                raise WorkspaceProtocolError("workspace extension policy is invalid")
            grouped.extend((item, mode) for item in values)
    else:
        raise WorkspaceProtocolError("workspace extension policy is invalid")
    if len(grouped) > 96:
        raise WorkspaceProtocolError("workspace extension policy is too large")

    normalized: dict[str, tuple[dict[str, object], str]] = {}
    priority = {"default": 1, "allow": 2, "deny": 3}
    for value, grouped_mode in grouped:
        if not isinstance(value, Mapping):
            raise WorkspaceProtocolError("workspace extension policy is invalid")
        descriptor = dict(value)
        explicit_mode = descriptor.get("mode", descriptor.get("policy", grouped_mode or "default"))
        if type(explicit_mode) is not str or explicit_mode not in _EXTENSION_POLICY_MODES:
            raise WorkspaceProtocolError("workspace extension policy mode is invalid")
        extension_id = descriptor.get("extension_id")
        version = descriptor.get("version")
        digest = descriptor.get("sha256")
        capabilities = descriptor.get("capabilities")
        if (
            type(extension_id) is not str or _EXTENSION_ID.fullmatch(extension_id) is None
            or type(version) is not str or _EXTENSION_VERSION.fullmatch(version) is None
            or type(digest) is not str or _EXTENSION_SHA256.fullmatch(digest) is None
            or not isinstance(capabilities, list) or not capabilities
            or any(type(item) is not str for item in capabilities)
            or type(descriptor.get("artifact_ref")) is not str
            or type(descriptor.get("signature_ref")) is not str
        ):
            raise WorkspaceProtocolError("workspace extension policy is invalid")
        descriptor.pop("mode", None)
        descriptor.pop("policy", None)
        previous = normalized.get(extension_id)
        current = (descriptor, explicit_mode)
        if previous is None:
            normalized[extension_id] = current
            continue
        old_descriptor, old_mode = previous
        identity = ("version", "sha256", "artifact_ref", "signature_ref")
        if any(old_descriptor.get(key) != descriptor.get(key) for key in identity):
            raise WorkspaceConflictError("workspace extension policy conflicts with itself")
        if priority[explicit_mode] > priority[old_mode]:
            normalized[extension_id] = current
    return tuple(normalized[key] for key in sorted(normalized))


def _inference_models(
    values: object,
    *,
    workspace_id: str,
) -> dict[str, str] | None:
    """把推理 provider 目录编译为 Broker sidecar 注入环境变量。"""
    if not isinstance(values, tuple):
        raise WorkspaceProtocolError("workspace inference provider catalog is invalid")
    if not _UUID.fullmatch(workspace_id):
        raise WorkspaceProtocolError("workspace inference workspace id is invalid")
    # 运行时永远连接同网络的 Broker sidecar；管理员配置的 endpoint 是控制
    # 面启用开关，绝不能把外部 provider 地址或凭据注入 code-server。
    scoped_endpoint = f"http://sm-inference-broker:8181/v1/workspaces/{workspace_id}"
    models: list[dict[str, object]] = []
    egress_hosts: set[str] = set()
    api_type = {
        "openai_chat": ("chat-completions", "chat/completions"),
        "openai_responses": ("responses", "responses"),
        "anthropic_messages": ("messages", "messages"),
    }
    for provider in values:
        if not isinstance(provider, Mapping):
            raise WorkspaceProtocolError("workspace inference provider catalog is invalid")
        protocol = provider.get("protocol")
        configured_models = provider.get("models_json")
        base_url = provider.get("base_url")
        parsed = urlsplit(base_url) if isinstance(base_url, str) else None
        if (
            protocol not in api_type
            or not isinstance(configured_models, list)
            or parsed is None
            or parsed.scheme != "https"
            or not parsed.hostname
            or parsed.port not in {None, 443}
        ):
            raise WorkspaceProtocolError("workspace inference provider catalog is invalid")
        egress_hosts.add(parsed.hostname.lower())
        protocol_type, endpoint_suffix = api_type[protocol]
        for model in configured_models:
            if type(model) is not str or not model or len(model) > 128:
                raise WorkspaceProtocolError("workspace inference model catalog is invalid")
            # VS Code's Custom Endpoint provider keeps models without explicit
            # capacity metadata out of the Chat picker.  These conservative
            # bounds are transport metadata only; provider-side request and
            # response limits remain the authoritative enforcement point.
            models.append({
                "id": model, "name": model,
                "url": f"{scoped_endpoint}/{endpoint_suffix}",
                # This catalog is consumed only by the immutable managed
                # extension. It deliberately does not advertise Custom
                # Endpoint streaming/tool support that the extension does not
                # implement.
                "apiType": protocol_type,
                "maxInputTokens": 32768, "maxOutputTokens": 8192,
            })
    if not models:
        return None
    if len(models) > 64 or len({str(item["id"]) for item in models}) != len(models):
        raise WorkspaceProtocolError("workspace inference model catalog is invalid")
    encoded = json.dumps(models, separators=(",", ":"), sort_keys=True)
    if len(encoded) > 1800:
        raise WorkspaceProtocolError("workspace inference model catalog is too large")
    return {
        "SM_WORKSPACE_INFERENCE_ENDPOINT": scoped_endpoint,
        "SM_WORKSPACE_INFERENCE_MODELS_JSON": encoded,
        "SM_WORKSPACE_INFERENCE_EGRESS_HOSTS": ",".join(sorted(egress_hosts)),
    }


def _runtime_panel_origin(value: object) -> str:
    """只返回归一化后的 Panel origin，供 Runtime 环境注入。

    ``validate_runtime_defaults`` 在模板准入时执行策略/白名单校验。
    这个辅助函数也保持防御性，因为它的结果跨越 Panel 到 Runtime 的
    信任边界并被注入容器环境。
    """
    raw = str(value or "").strip().rstrip("/")
    parsed = urlsplit(raw)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
    ):
        raise WorkspaceProtocolError("Workspace Runtime template Panel URL is invalid")
    try:
        port = parsed.port
    except ValueError as exc:
        raise WorkspaceProtocolError("Workspace Runtime template Panel URL is invalid") from exc
    if parsed.scheme != "http" or port is not None:
        return raw
    hostname = parsed.hostname
    if not hostname:
        raise WorkspaceProtocolError("Workspace Runtime template Panel URL is invalid")
    host = f"[{hostname}]" if ":" in hostname else hostname
    return urlunsplit((parsed.scheme, f"{host}:80", parsed.path, parsed.query, parsed.fragment)).rstrip("/")


class WorkspaceRuntimeOperationService:
    """工作区 Runtime 操作服务：启动、停止、删除的完整编排与状态机推进。"""

    def __init__(
        self,
        repository: WorkspaceRuntimeOperationRepository,
        *,
        lifecycle: WorkspaceLifecycleService,
        image_rollout: WorkspaceImageRolloutService,
        list_runtime_pools: Callable[[dict[str, object]], object],
        resolve_runtime_lease: Callable[[str], object],
        resolve_runtime_absence: Callable[[str], object],
        prepare_runtime: Callable[[dict[str, object]], object],
        start_runtime: Callable[[dict[str, object]], object],
        stop_runtime: Callable[[dict[str, object]], object],
        cancel_runtime_start: Callable[[dict[str, object]], object],
        capability_service,
        start_cleanup_repository: WorkspaceRuntimeStartCleanupRepository,
        delete_volume: Callable[[dict[str, object]], object] | None = None,
        reclaim_private_points: Callable[[dict[str, object]], None] | None = None,
        revoke_deploy_key: Callable[[dict[str, object]], object] | None = None,
        revoke_legacy_credential: Callable[[dict[str, object]], object] | None = None,
        delete_secret: Callable[[str, str], object] | None = None,
        now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
        storage_accounting: WorkspaceStorageAccountingService | None = None,
        presign_extension_artifact: Callable[[str], object] | None = None,
        extension_artifact_is_verified: Callable[[str], bool] | None = None,
        require_code_access: Callable[[str, int], int] | None = None,
        require_code_policy: Callable[[str, int], None] | None = None,
        resolve_runtime_placement: Callable[[str], object] | None = None,
        choose_runtime_target: Callable[[dict[str, object]], object] | None = None,
    ) -> None:
        """绑定仓储、生命周期/镜像/能力服务与 Runtime Control 回调。"""
        if type(repository) is not WorkspaceRuntimeOperationRepository:
            raise TypeError("repository must be WorkspaceRuntimeOperationRepository")
        if type(lifecycle) is not WorkspaceLifecycleService:
            raise TypeError("lifecycle must be WorkspaceLifecycleService")
        if type(image_rollout) is not WorkspaceImageRolloutService:
            raise TypeError("image_rollout must be WorkspaceImageRolloutService")
        callbacks = (list_runtime_pools, resolve_runtime_lease, resolve_runtime_absence, prepare_runtime, start_runtime, stop_runtime, cancel_runtime_start, now)
        if any(not callable(callback) for callback in callbacks):
            raise TypeError("workspace runtime operation callback is invalid")
        self._repository = repository
        self._lifecycle = lifecycle
        self._image_rollout = image_rollout
        self._list_pools = list_runtime_pools
        self._resolve_lease = resolve_runtime_lease
        self._resolve_placement = resolve_runtime_placement
        self._choose_target = choose_runtime_target
        self._resolve_absence = resolve_runtime_absence
        self._prepare_runtime = prepare_runtime
        self._start_runtime = start_runtime
        self._stop_runtime = stop_runtime
        self._cancel_runtime_start = cancel_runtime_start
        self._delete_volume = delete_volume
        self._reclaim_private_points = reclaim_private_points
        self._revoke_deploy_key = revoke_deploy_key
        self._revoke_legacy_credential = revoke_legacy_credential
        self._delete_secret = delete_secret
        self._capabilities = capability_service
        if type(start_cleanup_repository) is not WorkspaceRuntimeStartCleanupRepository:
            raise TypeError('runtime start cleanup repository is invalid')
        self._start_cleanup = start_cleanup_repository
        self._now = now
        if (
            storage_accounting is not None
            and type(storage_accounting) is not WorkspaceStorageAccountingService
        ):
            raise TypeError(
                "storage_accounting must be WorkspaceStorageAccountingService"
            )
        self._storage_accounting = storage_accounting
        if presign_extension_artifact is not None and not callable(presign_extension_artifact):
            raise TypeError("workspace extension presign callback is invalid")
        self._presign_extension_artifact = presign_extension_artifact
        self._extension_artifact_is_verified = extension_artifact_is_verified
        if require_code_access is not None and not callable(require_code_access):
            raise TypeError('project code access resolver is invalid')
        self._require_code_access = require_code_access
        self._require_code_policy = require_code_policy

    def _clock(self) -> datetime:
        """读取时钟并归一为 UTC 时间。"""
        value = self._now()
        if not isinstance(value, datetime):
            raise WorkspaceProtocolError("workspace runtime clock invalid")
        return ensure_aware_datetime(value).astimezone(timezone.utc)

    def process(self, payload: object) -> dict[str, object]:
        """按任务 kind 分派启动/停止/删除处理；启动不可用走失败结算路径。"""
        data = _task(payload)
        try:
            return {"start": self._start, "stop": self._stop, "delete": self._delete}[data["kind"]](data)
        except WorkspaceRuntimeStartUnavailable as error:
            if data['kind'] != 'start':
                raise
            # Only pre-reservation placement outcomes enter this path. Preserve the ordinary start failure cleanup.
            return self._lifecycle.fail_operation(operation_id=data['operation_id'], workspace_id=data['workspace_id'],
                error_code=error.failure['code'], error_message=error.message, error_details=error.failure['details'])

    def _facts(self, data: Mapping[str, object]):
        """读取工作区与操作事实并把底层异常翻译为协议/冲突错误。"""
        try:
            return self._repository.facts(
                workspace_id=data["workspace_id"], operation_id=data["operation_id"], kind=data["kind"]
            )
        except TypeError as error:
            raise WorkspaceProtocolError(str(error)) from error
        except (LookupError, PluginError, ValueError) as error:
            raise WorkspaceConflictError(str(error)) from error

    def _require_workspace_code_policy(self, workspace_id: str, access_version: int) -> None:
        """校验工作区代码访问策略已应用；瞬态未收敛时转为可重试错误。

        策略由成员同步任务异步应用（create 后可能尚未落账），start 与成员
        同步之间存在竞态窗口。窗口内的校验失败是瞬态 in-progress，不是终态
        冲突：转为 retryable 错误让 worker 重入队退避，直至同步任务收敛；
        直接终态失败会把可自愈的等待变成用户可见的 failed 工作区。
        """
        if self._require_code_policy is None:
            raise WorkspaceConflictError('workspace code access policy is unavailable')
        try:
            self._require_code_policy(workspace_id, access_version)
        except WorkspaceCodeAccessPending as error:
            raise PluginConflictError(
                message=str(error),
                retryable=True,
                retry_after=5,
            ) from error

    def _start(self, data: dict[str, object]) -> dict[str, object]:
        """启动编排：校验代码访问与存储可写、解析放置、准备镜像、签发能力并启动 Runtime。"""
        workspace, operation = self._facts(data)
        if operation["state"] == "succeeded":
            return {"workspace": workspace, "operation": operation}
        if operation['state'] not in {'pending', 'running'}:
            raise WorkspaceConflictError('workspace start operation is no longer active')
        if self._require_code_access is None:
            raise WorkspaceConflictError('project code access is unavailable')
        access_version = self._require_code_access(workspace['project_id'], workspace['owner_user_id'])
        self._require_workspace_code_policy(workspace['id'], access_version)
        recovery = (operation.get("request_json", {}).get("storage_recovery") is True
                    and workspace.get("storage_recovery_mode") is True)
        facts = None
        if self._storage_accounting is not None and not recovery:
            facts = self._storage_accounting.volume_facts(
                workspace_id=workspace["id"],
                project_id=workspace["project_id"],
            )
            if facts is None or facts.owner_user_id != workspace["owner_user_id"]:
                raise WorkspaceConflictError(
                    "workspace storage accounting facts are unavailable"
                )
            actor_user_id = operation.get("actor_user_id")
            if type(actor_user_id) is not int or actor_user_id < 1:
                raise WorkspaceConflictError(
                    "workspace operation actor is unavailable"
                )
            self._storage_accounting.assert_writable(
                facts,
                actor={
                    "user_id": actor_user_id,
                    "username": f"user-{actor_user_id}",
                    "is_superuser": False,
                },
                allow_pristine=True,
                allow_stale_volume_recheck=True,
            )
        self._lifecycle.begin_operation(
            operation_id=data["operation_id"], workspace_id=data["workspace_id"],
            expected_version=data["workspace_version"],
        )
        workspace, operation = self._facts(data)
        if workspace["state"] != "starting" or workspace["version"] < data["workspace_version"] + 1:
            raise WorkspaceConflictError("workspace start state differs")
        pool = self._pool(
            workspace,
            require_available=not self._repository.has_resumable_start_binding(
                workspace=workspace, operation=operation
            ),
        )
        architecture = None
        preferred_digest = None
        if self._resolve_placement is not None:
            placement = self._resolve_placement(workspace["id"])
            placement_fields = {"workspace_id", "pool_id", "architecture", "disk_hard_quota"}
            storage_fields = {"storage_backend", "disk_quota_metric", "storage_backend_verified_at"}
            if (not isinstance(placement, Mapping) or set(placement) not in (placement_fields, placement_fields | storage_fields)
                    or placement["workspace_id"] != workspace["id"]
                    or (placement["architecture"] is None) != (placement["pool_id"] is None)
                    or placement["pool_id"] not in (None, workspace["runtime_pool_id"])):
                raise WorkspaceProtocolError("Workspace Runtime placement differs")
            if placement["disk_hard_quota"] is not None and type(placement["disk_hard_quota"]) is not bool:
                raise WorkspaceProtocolError("Workspace Runtime storage capacity capability is invalid")
            if "storage_backend" in placement:
                backend, metric = placement["storage_backend"], placement["disk_quota_metric"]
                if (backend not in ("named", "loop_ext4", "zfs_dataset")
                        or metric != ("referenced_bytes" if backend == "zfs_dataset" else "logical_bytes")
                        or type(placement["storage_backend_verified_at"]) is not int or placement["storage_backend_verified_at"] < 1
                        or (backend == "named" and placement["disk_hard_quota"] is not False)):
                    raise WorkspaceProtocolError("Workspace Runtime disk quota metric is invalid")
                if (not recovery and facts is not None and backend == "zfs_dataset"
                        and (facts.physical_bytes >= facts.disk_bytes or (facts.generation > 0
                            and not referenced_usage_matches_backend(facts.measured_at, placement["storage_backend_verified_at"])))):
                    raise WorkspaceConflictError("ZFS dataset referenced storage capacity requires a current measurement")
            architecture = placement["architecture"]
            if architecture is not None and architecture not in {"x86_64", "arm64", "loongarch64"}:
                raise WorkspaceProtocolError("Workspace Runtime placement architecture is invalid")
        if architecture is None and self._choose_target is not None:
            available = self._image_rollout.start_candidates(workspace, operation, tuple(pool["architectures"]))
            if available is not None:
                chosen = self._choose_target({"pool_id": pool["id"], "storage_mode": pool["storage_mode"], **available})
                if isinstance(chosen, Mapping) and set(chosen) == {'architecture', 'image_digest', 'failure'} and chosen['architecture'] is None and chosen['image_digest'] is None:
                    raise WorkspaceRuntimeStartUnavailable(chosen['failure'])
                if (not isinstance(chosen, Mapping) or set(chosen) != {"architecture", "image_digest"}
                        or dict(chosen) not in available["candidates"]):
                    raise WorkspaceConflictError("没有可用架构和足够资源的工作区节点")
                architecture, preferred_digest = chosen["architecture"], chosen["image_digest"]
        self._image_rollout.resolve_for_start(
            workspace["id"], operation_id=operation["id"],
            pool_architectures=tuple(pool["architectures"]), placement_architecture=architecture,
            preferred_digest=preferred_digest,
        )
        workspace, operation = self._facts(data)
        spec = self._runtime_spec(workspace, pool, operation_id=operation['id'])
        request = {
            "pool_id": workspace["runtime_pool_id"],
            "request_id": operation["id"],
            "idempotency_key": f"workspace-runtime-start:{operation['id']}",
            "spec": spec,
        }
        self._start_cleanup.reserve(operation_id=operation['id'], workspace_id=workspace['id'])
        try:
            prepared_raw = self._prepare_runtime({**request, "diagnose": True})
        except PluginConflictError as error:
            if error.retryable and error.code == "RUNTIME_IMAGE_PREPARATION_PENDING":
                self._start_cleanup.set_image_preparation_pending(operation_id=operation['id'],
                    workspace_id=workspace['id'], pending=True, now=self._clock())
            raise
        if isinstance(operation.get('result_json'), Mapping) and operation['result_json'].get('image_preparation_started_at'):
            self._start_cleanup.set_image_preparation_pending(operation_id=operation['id'],
                workspace_id=workspace['id'], pending=False, now=self._clock())
        if isinstance(prepared_raw, Mapping) and set(prepared_raw) == {'failure'}:
            raise WorkspaceRuntimeStartUnavailable(prepared_raw['failure'])
        prepared = _binding_summary(prepared_raw, workspace_id=workspace["id"], states={"acquiring", "active"})
        if operation.get("env_revision_id") and self._resolve_placement is not None:
            actual = self._resolve_placement(workspace["id"])
            if (not isinstance(actual, Mapping) or actual.get("architecture") != operation.get("arch")
                    or actual.get("workspace_id") != workspace["id"] or actual.get("pool_id") != pool["id"]):
                raise WorkspaceConflictError("实际工作区架构与固定环境版本不一致")
        self._assert_current_start(data, prepared)
        self._repository.sync_binding(
            workspace=workspace, operation=operation, pool=pool, summary=prepared, now=self._clock()
        )
        self._assert_current_start(data, prepared)
        if not recovery:
            self._issue_start_capabilities(workspace, operation, prepared)
        started = _binding_summary(
            self._start_runtime(dict(request)), workspace_id=workspace["id"], states={"active"}
        )
        if any(started[field] != prepared[field] for field in (
            "lease_id", "fencing_epoch", "placement_id", "placement_version"
        )):
            raise WorkspaceProtocolError("started Runtime binding differs from preparation")
        self._repository.sync_binding(
            workspace=workspace, operation=operation, pool=pool, summary=started, now=self._clock()
        )
        self._assert_current_start(data, started)
        if not recovery:
            self._finalize_deploy_key_migration(workspace, operation)
        workspace, operation = self._facts(data)
        return self._lifecycle.complete_start(
            operation_id=operation["id"], workspace_id=workspace["id"],
            expected_version=workspace["version"], result={"runtime_ready": True},
        )

    def _issue_start_capabilities(self, workspace: Mapping[str, object], operation: Mapping[str, object],
                                  prepared: Mapping[str, object]) -> None:
        """正常 IDE 会话才签发 Git、训练和推理能力。"""
        capability = self._capabilities.issue(
            project_id=workspace["project_id"], workspace_id=workspace["id"],
            user_id=workspace["owner_user_id"],
            operation_id=operation['id'],
            scopes=("git:read", "git:write", "workspace:activity", "training:submit"),
        )
        if (
            not isinstance(capability, Mapping)
            or capability.get("secret_ref") != workspace_capability_secret_ref(workspace["id"], operation['id'])
            or capability.get("lease_id") != prepared["lease_id"]
            or capability.get("fencing_epoch") != prepared["fencing_epoch"]
        ):
            raise WorkspaceProtocolError("workspace capability binding differs")
        inference_capability = self._capabilities.issue(
            project_id=workspace["project_id"], workspace_id=workspace["id"],
            user_id=workspace["owner_user_id"], scopes=("inference:use",),
            audience="inference",
            operation_id=operation['id'],
        )
        if (
            not isinstance(inference_capability, Mapping)
            or inference_capability.get("secret_ref")
            != workspace_inference_capability_secret_ref(workspace["id"], operation['id'])
            or inference_capability.get("lease_id") != prepared["lease_id"]
            or inference_capability.get("fencing_epoch") != prepared["fencing_epoch"]
        ):
            raise WorkspaceProtocolError("workspace inference capability binding differs")

    def _assert_current_start(self, data: dict[str, object], runtime: dict[str, object]) -> None:
        """复查启动是否仍有效；被取代时吊销能力并取消启动清理。"""
        try:
            workspace, operation = self._facts(data)
            version = self._require_code_access(workspace['project_id'], workspace['owner_user_id'])
            self._require_workspace_code_policy(workspace['id'], version)
            if operation['state'] == 'succeeded' and workspace['state'] in {'running', 'idle'} and workspace['desired_state'] == 'running':
                return
            if operation['state'] != 'running' or workspace['state'] != 'starting' or workspace['desired_state'] != 'running':
                raise WorkspaceConflictError('workspace start was superseded')
        except Exception:
            try:
                self._capabilities.revoke_workspace(str(data['workspace_id']), reason='workspace_start_superseded', lease_id=runtime['lease_id'])
            finally:
                cancelled = RuntimeStartCancellation.parse(self._cancel_runtime_start({
                    'workspace_id': data['workspace_id'], 'request_id': data['operation_id'],
                    'idempotency_key': f"workspace-runtime-start:{data['operation_id']}",
                }), workspace_id=str(data['workspace_id']), operation_id=str(data['operation_id']))
                if cancelled.lease_id is not None and (cancelled.lease_id != runtime['lease_id'] or cancelled.fencing_epoch != runtime['fencing_epoch']):
                    raise WorkspaceProtocolError('superseded Runtime cleanup identity differs')
            raise

    def _stop(self, data: dict[str, object]) -> dict[str, object]:
        """停止编排：校验租约与检查点、取消残留启动、停止 Runtime 并吊销能力。"""
        workspace, operation = self._facts(data)
        if operation["state"] == "succeeded" or (
            operation["state"] == "failed" and operation.get("error_code") == "runtime_stop_save_blocked"
        ):
            return {"workspace": workspace, "operation": operation}
        self._lifecycle.begin_operation(
            operation_id=data["operation_id"], workspace_id=data["workspace_id"],
            expected_version=data["workspace_version"],
        )
        workspace, operation = self._facts(data)
        binding = self._repository.binding(workspace["id"])
        lease = _lease_resolution(self._resolve_lease(workspace['id']), workspace['id'])
        request = operation.get('request_json')
        fence = request.get('stop_fence') if isinstance(request, Mapping) else None
        result = operation.get('result_json')
        stored = result.get('runtime_stop_binding') if isinstance(result, Mapping) else None
        authority_hash = request.get('stop_intent_authority_hash') if isinstance(request, Mapping) else None
        if authority_hash is not None:
            if lease['active']:
                authority = _stop_hash([lease['lease_id'], lease['fencing_epoch'], lease['placement_version']])
            elif isinstance(stored, Mapping):
                authority = _stop_hash([stored.get('lease_id'), stored.get('fencing_epoch'), stored.get('placement_version')])
            else:
                raise WorkspaceConflictError('confirmed stop lease is no longer active')
            if authority != authority_hash:
                raise WorkspaceConflictError('confirmed stop lease differs')
        if fence is not None:
            if (not isinstance(fence, Mapping) or fence.get('schema') != 1
                    or operation.get('state') != 'running' or workspace.get('state') != 'stopping'
                    or workspace.get('desired_state') != 'stopped' or binding is None
                    or fence.get('workspace') != _stop_workspace_identity(workspace['id'], workspace)):
                raise WorkspaceConflictError('stop operation lifecycle differs')
            if binding.get('runtime_state') == 'active':
                identity = [binding.get('id'), *(binding.get(field) for field in ('workspace_id', 'pool_id',
                    'placement_id', 'runtime_operation_id', 'runtime_state'))]
                if (fence.get('binding') != _stop_hash(identity) or fence.get('lease') != _stop_hash([
                    binding.get('lease_id'), binding.get('placement_version')])):
                    raise WorkspaceConflictError('stop operation resource binding differs')
            elif not (binding.get('runtime_state') == 'released' and binding.get('lease_id') is None
                    and binding.get('runtime_operation_id') is None and stored is not None and not lease['active']
                    and fence.get('binding_identity') == _stop_binding_identity(binding['id'], binding)):
                raise WorkspaceConflictError('stop operation resource binding differs')
            if lease['active'] and fence.get('lease') != _stop_hash([lease['lease_id'], lease['placement_version']]):
                raise WorkspaceConflictError('stop operation Runtime lease differs')
        if lease['active'] and binding is not None and binding.get('lease_id') is not None and lease['lease_id'] != binding['lease_id']:
            raise WorkspaceConflictError('workspace Runtime lease differs')
        # A lost response after a fenced stop is replayed through the original stop command,
        # never through a new start-cancellation command. Runtime Control returns the old lease receipt.
        replay_checkpoint = fence is not None and stored is not None and not lease['active']
        if not replay_checkpoint and (binding is None or binding.get('lease_id') is None or binding.get('runtime_state') != 'active' or not lease['active']):
            target = self._repository.start_target(workspace['id'], binding)
            if target is None:
                if lease['active'] or workspace.get('last_started_at') is not None:
                    raise WorkspaceConflictError('workspace Runtime start history is unavailable')
                self._assert_runtime_absent(workspace['id'])
                risk = False
            else:
                cancelled = RuntimeStartCancellation.parse(self._cancel_runtime_start({
                    'workspace_id': workspace['id'], 'request_id': target,
                    'idempotency_key': f'workspace-runtime-start:{target}',
                }), workspace_id=workspace['id'], operation_id=target)
                if binding is not None and binding.get('lease_id') is not None and cancelled.lease_id != binding['lease_id']:
                    raise WorkspaceProtocolError('cancelled Runtime identity differs')
                if cancelled.lease_id is not None:
                    self._capabilities.revoke_workspace(workspace['id'], reason='workspace_stopped', lease_id=cancelled.lease_id)
                if cancelled.state != 'cancelled':
                    raise WorkspaceConflictError('workspace Runtime cleanup is pending')
                remaining = _lease_resolution(self._resolve_lease(workspace['id']), workspace['id'])
                if remaining['active']:
                    raise WorkspaceConflictError('workspace Runtime still has an active lease')
                self._assert_runtime_absent(workspace['id'])
                risk = cancelled.forced_with_unsaved_risk
            workspace, operation = self._facts(data)
            return self._lifecycle.complete_stop(
                operation_id=operation['id'], workspace_id=workspace['id'], expected_version=workspace['version'],
                result={'runtime_absent': True, 'forced_with_unsaved_risk': risk},
            )
        if replay_checkpoint:
            checkpoint = _stop_binding(stored, workspace['id'], stored.get('lease_id') if isinstance(stored, Mapping) else '')
            if fence.get('lease') != _stop_hash([checkpoint['lease_id'], checkpoint['placement_version']]):
                raise WorkspaceProtocolError('stop checkpoint identity differs')
        else:
            checkpoint = self._checkpoint_stop_binding(workspace, operation, binding)
            if fence is not None and any(checkpoint[field] != lease[field] for field in ('lease_id', 'fencing_epoch', 'placement_version')):
                raise WorkspaceConflictError('stop Runtime checkpoint differs')
        reason = str((operation.get("request_json") or {}).get("reason") or "user_requested")
        if isinstance(request, Mapping) and request.get('stop_allow_unsaved') is True:
            if reason != 'user_requested' or type(operation.get('actor_user_id')) is not int or operation['actor_user_id'] < 1 or not authority_hash:
                raise WorkspaceProtocolError('confirmed stop is missing its user intent')
            reason = 'user_confirmed'
        if reason == 'membership_changed':
            reason = 'security_update'
        elif reason == 'storage_recovery_ready':
            if not workspace.get("storage_recovery_mode"):
                raise WorkspaceConflictError("storage recovery session is unavailable")
            reason = 'user_requested'
        stop_result = self._stop_runtime({
            "request_id": operation["id"],
            "idempotency_key": f"workspace-runtime-stop:{operation['id']}",
            "workspace_id": workspace["id"],
            "lease_id": checkpoint["lease_id"],
            "fencing_epoch": checkpoint["fencing_epoch"],
            "placement_version": checkpoint["placement_version"],
            "grace_seconds": 30,
            "reason": reason,
        })
        if isinstance(stop_result, Mapping) and stop_result.get("error_code") == "runtime_stop_save_blocked":
            if reason not in {"user_requested", "idle_timeout"}:
                raise WorkspaceProtocolError("resource-enforced stop cannot be cancelled")
            blocked = _stopped_binding_summary(
                {k: v for k, v in stop_result.items() if k != "error_code"},
                workspace_id=workspace["id"], states={"running"},
            )
            live = _lease_summary(self._resolve_lease(workspace["id"]), workspace["id"])
            if blocked["forced_with_unsaved_risk"] or any(
                blocked[field] != checkpoint[field] or live[field] != checkpoint[field]
                for field in ("lease_id", "fencing_epoch", "placement_version")
            ):
                raise WorkspaceProtocolError("save-blocked Runtime identity differs")
            return self._lifecycle.reject_save_blocked_stop(
                operation_id=operation["id"], workspace_id=workspace["id"],
                checkpoint=checkpoint,
            )
        stopped = _stopped_binding_summary(
            stop_result, workspace_id=workspace["id"], states={"stopped"},
        )
        if any(stopped[field] != checkpoint[field] for field in (
            "lease_id", "fencing_epoch", "placement_version"
        )):
            raise WorkspaceProtocolError("stopped Runtime binding differs")
        self._assert_runtime_absent(workspace['id'])
        self._capabilities.revoke_workspace(workspace["id"], reason="workspace_stopped",
            **({'lease_id': checkpoint['lease_id']} if fence is not None else {}))
        workspace, operation = self._facts(data)
        return self._lifecycle.complete_stop(
            operation_id=operation["id"], workspace_id=workspace["id"],
            expected_version=workspace["version"],
            result={
                "runtime_absent": True,
                "forced_with_unsaved_risk": stopped["forced_with_unsaved_risk"],
            },
        )

    def _delete(self, data: dict[str, object]) -> dict[str, object]:
        """删除编排：吊销 Git 凭据、回收私有快照点后删除卷并结算。"""
        workspace, operation = self._facts(data)
        if operation["state"] == "succeeded":
            return {"workspace": workspace, "operation": operation}
        self._lifecycle.begin_operation(
            operation_id=data["operation_id"], workspace_id=data["workspace_id"],
            expected_version=data["workspace_version"],
        )
        workspace, operation = self._facts(data)
        if workspace["state"] != "deleting" or workspace["desired_state"] != "deleted":
            raise WorkspaceConflictError("workspace delete state differs")
        if "approved_project_delete" in (operation.get("request_json") or {}):
            from .project_delete import verify_delete_operation
            verify_delete_operation(workspace, operation)
        if self._delete_volume is None:
            raise WorkspaceProtocolError("workspace volume deletion is unavailable")
        if self._revoke_deploy_key is None or self._delete_secret is None:
            raise WorkspaceProtocolError("workspace deploy key cleanup is unavailable")
        self._assert_runtime_absent(workspace['id'])
        if int(workspace.get("storage_usage_generation") or 0) > 0:
            if self._resolve_placement is None:
                raise WorkspaceProtocolError("measured workspace native placement is unavailable")
            placement = self._resolve_placement(workspace["id"])
            if (not isinstance(placement, Mapping) or placement.get("workspace_id") != workspace["id"]
                    or placement.get("pool_id") is None or placement.get("pool_id") != workspace["runtime_pool_id"]):
                raise WorkspaceProtocolError("measured workspace native placement differs")
        # 先吊销 Git 凭据、后删卷：吊销是异步的（等待 SCM outbox 排空，
        # 调度粒度数十秒），期间本操作按 retryable 冲突持续退避重试。若先删卷，
        # 每次重试都会重调 volume.delete 并重复消耗其速率预算（10 次/60s），
        # 瞬态的吊销等待会被放大成速率限制死锁；密钥回收本身幂等且不受该预算约束。
        self._delete_deploy_keys(workspace, operation)
        if "approved_project_delete" in (operation.get("request_json") or {}):
            from .project_delete import reclaim_recovery_points
            reclaim_recovery_points(workspace, operation)
        elif self._reclaim_private_points is not None:
            self._reclaim_private_points(workspace)
        deleted = self._delete_volume({
            "schema_version": 1, "workspace_id": workspace["id"],
            "volume_ref": workspace["volume_ref"],
            "idempotency_key": f"workspace-runtime-delete:{operation['id']}",
        })
        if (
            not isinstance(deleted, Mapping)
            or set(deleted) != {"workspace_id", "volume_ref", "deleted"}
            or deleted["workspace_id"] != workspace["id"]
            or deleted["volume_ref"] != workspace["volume_ref"]
            or deleted["deleted"] is not True
        ):
            raise WorkspaceProtocolError("workspace volume deletion result is invalid")
        return self._lifecycle.complete_delete(
            operation_id=operation["id"], workspace_id=workspace["id"],
            expected_version=workspace["version"], result={"volume_deleted": True},
        )

    def _delete_deploy_keys(self, workspace, operation) -> None:
        """撤销已创建或创建中的 Git 密钥并确认回收完成。"""
        try:
            git = self._repository.begin_git_key_cleanup(workspace)
        except (LookupError, PluginError, TypeError, ValueError) as error:
            raise WorkspaceConflictError(str(error)) from error
        if git.get('deploy_key_state') not in {'pending', 'active', 'verified', 'revoking', 'revoked'}:
            raise WorkspaceProtocolError('workspace key state is invalid')
        pending = False
        failure = None
        revoke_actor = operation["actor_user_id"]
        if revoke_actor == 0 and (operation.get("request_json") or {}).get("reason") == "workspace_expired":
            revoke_actor = workspace["owner_user_id"]
        for purpose in ('interactive_git', 'training_snapshot'):
            try:
                response = self._revoke_deploy_key({
                    'actor': {'user_id': revoke_actor}, 'project_id': workspace['project_id'],
                    'code_repository_id': git['code_repository_id'], 'consumer_resource_id': workspace['id'],
                    'purpose': purpose, 'reason': 'workspace deleted',
                    'access': 'write' if purpose == 'interactive_git' else 'read',
                    'public_key': str(git.get('interactive_public_key' if purpose == 'interactive_git' else 'snapshot_public_key') or ''),
                    'idempotency_key': f"workspace-deploy-key-delete:{operation['id']}:{purpose}",
                })
                fields = {'grant_id', 'code_repository_id', 'consumer_resource_id', 'purpose',
                    'access', 'fingerprint', 'state', 'ssh_known_hosts'}
                if type(response) is not dict or set(response) != fields or (
                    response['code_repository_id'], response['consumer_resource_id'], response['purpose'], response['access'],
                ) != (git['code_repository_id'], workspace['id'], purpose, 'write' if purpose == 'interactive_git' else 'read') or response['state'] not in {'revoking', 'revoked'}:
                    raise WorkspaceProtocolError('SCM deploy key revoke response is invalid')
                if type(response['grant_id']) is not str or str(uuid.UUID(response['grant_id'])) != response['grant_id']:
                    raise WorkspaceProtocolError('SCM deploy key revoke identity is invalid')
                pending = pending or response['state'] == 'revoking'
            except Exception as error:
                if failure is None:
                    failure = error
        for secret_ref, suffix in (
            (git.get('interactive_private_key_secret_ref'), 'interactive'),
            (git.get('snapshot_private_key_secret_ref'), 'snapshot'),
            (git.get('ssh_known_hosts_secret_ref'), 'known-hosts'),
        ):
            try:
                if not secret_ref and git.get('deploy_key_state') == 'pending':
                    epoch = git.get('repository_version')
                    if type(epoch) is not int or epoch < 1:
                        raise WorkspaceProtocolError('workspace key material version is invalid')
                    secret_ref = f"plugin-secret://training-workspace/workspace-git/{workspace['id']}-{epoch}-{suffix}"
                parsed = urlsplit(str(secret_ref or ''))
                parts = tuple(unquote(part) for part in parsed.path.split('/') if part)
                if parsed.scheme != 'plugin-secret' or parsed.netloc != 'training-workspace' or parsed.query or parsed.fragment or len(parts) != 2 or parts[0] != 'workspace-git' or re.fullmatch(
                    re.escape(workspace['id']) + r'(?:-[1-9][0-9]*)?-' + re.escape(suffix), parts[1],
                ) is None:
                    raise WorkspaceProtocolError('workspace deploy key SecretRef is invalid')
                if self._delete_secret(parts[0], parts[1]) is not True:
                    raise WorkspaceProtocolError('workspace deploy key Secret is still active')
            except Exception as error:
                if failure is None:
                    failure = error
        if failure is not None:
            raise failure
        if pending:
            # 吊销是异步的（SCM 返回 revoking）；这是瞬态 in-progress，不是
            # 终态冲突。抛出可重试错误，让 worker 退避重试直至吊销确认完成，
            # 避免在吊销尚未落地时把删除操作终态失败。
            raise PluginConflictError(
                message='workspace deploy key revocation is pending',
                retryable=True,
                retry_after=2,
            )

    def _finalize_deploy_key_migration(self, workspace, operation) -> None:
        """完成 deploy key 迁移：吊销旧 OAuth 凭据并标记密钥已验证。"""
        try:
            migration = self._repository.deploy_key_migration_facts(
                workspace_id=workspace["id"],
                project_id=workspace["project_id"],
            )
        except (LookupError, PluginError, TypeError, ValueError) as error:
            raise WorkspaceConflictError(str(error)) from error
        if migration["deploy_key_state"] == "verified":
            return
        if migration["deploy_key_state"] != "active":
            raise WorkspaceConflictError("Workspace deploy key is not active")
        grants = migration["legacy_grants"]
        if grants and self._revoke_legacy_credential is None:
            raise WorkspaceProtocolError(
                "legacy Workspace OAuth revoke service is unavailable"
            )
        for grant in grants:
            response = self._revoke_legacy_credential({
                "actor": {"user_id": operation["actor_user_id"]},
                "project_id": workspace["project_id"],
                "workspace_id": workspace["id"],
                "grant_id": grant["provider_grant_id"],
                "fencing_epoch": grant["fencing_epoch"],
                "reason": "workspace migrated to SSH deploy keys",
            })
            if (
                not isinstance(response, Mapping)
                or response.get("grant_id") != grant["provider_grant_id"]
                or response.get("revoked") is not True
            ):
                raise WorkspaceProtocolError(
                    "legacy Workspace OAuth revoke response is invalid"
                )
            self._repository.mark_legacy_credential_revoked(
                grant_id=grant["id"],
                expected_version=grant["version"],
                now=self._clock(),
            )
        self._repository.mark_deploy_key_verified(
            binding_id=migration["binding_id"],
            workspace_id=workspace["id"],
            expected_version=migration["binding_version"],
        )

    def _assert_runtime_absent(self, workspace_id: str) -> None:
        """断言 Runtime 已确认消失；start 租约排空窗口内为瞬态等待。

        start 失败后租约由 start 清理任务或 TTL 排空，窗口内（秒级到分钟级）
        absence 检查会返回 not confirmed。这是可自愈的等待而非终态冲突：
        转为 retryable 错误让 worker 沿 defer 链重入队直至租约排空；
        普通冲突异常不进入 defer 链，会把可自愈的等待变成终态 failed，
        用户请求的 stop/delete 永久卡在 failed 且无人重驱。
        """
        result = self._resolve_absence(workspace_id)
        if type(result) is not dict or set(result) != {'workspace_id', 'absent'} or result['workspace_id'] != workspace_id or type(result['absent']) is not bool:
            raise WorkspaceProtocolError('Runtime absence response is invalid')
        if result['absent'] is not True:
            raise PluginConflictError(
                message='workspace Runtime absence is not confirmed',
                retryable=True,
                retry_after=5,
            )

    def _checkpoint_stop_binding(self, workspace, operation, binding) -> dict[str, object]:
        """获取或创建停止检查点：优先用已存检查点，否则按当前租约落账。"""
        result = operation.get("result_json")
        checkpoint = dict(result).get("runtime_stop_binding") if isinstance(result, Mapping) else None
        if checkpoint is not None:
            return _stop_binding(checkpoint, workspace["id"], binding["lease_id"])
        lease = _lease_summary(self._resolve_lease(workspace["id"]), workspace["id"])
        if (
            lease["active"] is not True
            or lease["lease_id"] != binding["lease_id"]
            or lease["placement_version"] != binding["placement_version"]
        ):
            raise WorkspaceConflictError("workspace Runtime lease differs")
        checkpoint = {
            "lease_id": lease["lease_id"], "fencing_epoch": lease["fencing_epoch"],
            "placement_version": lease["placement_version"],
        }
        stored = self._repository.checkpoint_stop_binding(
            operation_id=operation["id"], checkpoint=checkpoint
        )
        return _stop_binding(stored, workspace["id"], binding["lease_id"])

    def _pool(self, workspace, *, require_available: bool = True) -> dict[str, object]:
        """按工作区绑定解析 Runtime Pool 并校验可用性。"""
        raw = self._list_pools({
            "user_id": workspace["owner_user_id"],
            "username": f"user-{workspace['owner_user_id']}",
            "is_superuser": False,
        })
        if not isinstance(raw, (tuple, list)):
            raise WorkspaceProtocolError("Runtime Pool catalog must be a list")
        matches = [dict(value) for value in raw if (
            isinstance(value, Mapping) and set(value) == _POOL_FIELDS and value["id"] == workspace["runtime_pool_id"]
        )]
        if len(matches) != 1:
            if require_available and not matches:
                raise WorkspaceRuntimeStartUnavailable({'code': 'runtime_pool_missing', 'details': {}})
            raise WorkspaceConflictError("Workspace Runtime Pool is unavailable")
        pool = matches[0]
        if type(pool['available']) is not bool or type(pool['draining']) is not bool or type(pool['health']) is not str:
            raise WorkspaceProtocolError('Workspace Runtime Pool availability is invalid')
        if require_available:
            if pool['draining'] is True:
                raise WorkspaceRuntimeStartUnavailable({'code': 'runtime_pool_draining', 'details': {}})
            if pool['health'] != 'healthy':
                raise WorkspaceRuntimeStartUnavailable({'code': 'runtime_pool_down', 'details': {}})
            # "available" is an advisory 1-unit capacity probe, not configuration health. The exact
            # resource request and atomic prepare are the authority for this workspace.
        return pool

    def _runtime_spec(self, workspace, pool: Mapping[str, object], *, operation_id: str) -> dict[str, object]:
        """构建完整 Runtime spec：资源、卷、网络白名单、Secret 挂载与环境变量。"""
        try:
            facts = self._repository.runtime_spec_facts(workspace, operation_id=operation_id)
        except (LookupError, PluginError, TypeError, ValueError) as error:
            raise WorkspaceConflictError(str(error)) from error
        template, reservation, git = facts["template"], facts["reservation"], facts["git"]
        snapshot = facts.get("resource_snapshot", {})
        recovery = snapshot.get("storage_recovery") is True
        if snapshot and any(reservation.get(field) != snapshot.get(field) for field in (
                ("cpu_millicores", "memory_bytes") if recovery else ("cpu_millicores", "memory_bytes", "disk_bytes"))):
            raise WorkspaceConflictError("Workspace Runtime resources differ from the frozen environment")
        _template(template, pool, built_digest=facts.get("built_digest"))
        if recovery:
            return self._storage_recovery_spec(workspace, pool, template, reservation, snapshot)
        if (
            reservation.get("released_at") is not None
            or not str(git.get("ssh_clone_url") or "")
            or not str(git.get("default_branch") or "")
            or git.get("deploy_key_state") not in {"active", "verified"}
            or not str(git.get("interactive_private_key_secret_ref") or "")
            or not str(git.get("ssh_known_hosts_secret_ref") or "")
        ):
            raise WorkspaceConflictError("Workspace Runtime template, reservation or Git binding is unavailable")
        defaults = dict(template["runtime_defaults_json"])
        # 出口白名单必须覆盖 panel 自己注入 spec 的 Git 远端
        # （SM_WORKSPACE_GIT_REMOTE_URL）。模板通常只声明 panel/回环端点；
        # 若远端 host:port 不在白名单内，spec 与自身网络策略矛盾，网关会
        # 以「Git remote URL 无效」拒绝整个 start。远端取自已验证的 SCM
        # 绑定（deploy key active），并入不会把出口扩大到任何未受信端点。
        network = dict(defaults["network"])
        https_remote = str(git.get("https_clone_url") or "")
        remotes = (str(git["ssh_clone_url"]), https_remote)
        for remote_url in remotes:
            remote = urlsplit(remote_url)
            if remote.scheme not in {"ssh", "https"} or not remote.hostname:
                continue
            if remote.scheme == "https":
                from .git_http_protocol import clone_target
                try:
                    clone_target(remote_url)
                except ValueError as error:
                    raise WorkspaceProtocolError("Workspace Git HTTPS remote is invalid") from error
            remote_host = remote.hostname.lower()
            remote_port = remote.port or (22 if remote.scheme == "ssh" else 443)
            hosts = list(network["allowed_hosts"])
            ports = list(network["allowed_ports"])
            if remote_host not in hosts:
                if len(hosts) >= 128:
                    raise WorkspaceProtocolError("Workspace Runtime network allowlist is full")
                hosts.append(remote_host)
            if remote_port not in ports:
                if len(ports) >= 128:
                    raise WorkspaceProtocolError("Workspace Runtime network allowlist is full")
                ports.append(remote_port)
            network["allowed_hosts"] = hosts
            network["allowed_ports"] = ports
        memory_max = reservation["memory_bytes"]
        disk_max = reservation["disk_bytes"]
        inode_max = reservation["disk_inodes"]
        capability_ref = workspace_capability_secret_ref(workspace["id"], operation_id)
        inference_capability_ref = workspace_inference_capability_secret_ref(workspace["id"], operation_id)
        secret_files = [{
            "secret_ref": capability_ref, "mount_path": "/run/secrets/workspace-capability", "mode": 0o400,
        }, {
            "secret_ref": inference_capability_ref, "mount_path": "/run/secrets/workspace-inference-capability", "mode": 0o400,
        }, {
            "secret_ref": git["interactive_private_key_secret_ref"],
            "mount_path": "/run/secrets/workspace-git/id_ed25519",
            "mode": 0o400,
        }, {
            "secret_ref": git["ssh_known_hosts_secret_ref"],
            "mount_path": "/run/secrets/workspace-git/known_hosts",
            "mode": 0o400,
        }]
        panel_ca = str(defaults.get("panel_ca_secret_ref") or "")
        if panel_ca:
            secret_files.append({
                "secret_ref": panel_ca, "mount_path": "/run/secrets/panel-public-ca.pem", "mode": 0o400,
            })
        panel_url = _runtime_panel_origin(defaults["panel_public_url"])
        # 中央代理认证由宿主按真实 Runtime lease 签发，不使用工作区/用户 API token。
        if urlsplit(panel_url).scheme == "https" and network["dns_policy"] == "allowlist":
            secret_files.append({"secret_ref": f"resource-secret://package-proxy/{operation_id}",
                                 "mount_path": "/run/secrets/workspace-pip-netrc", "mode": 0o400})
        checkout_commit = str(
            git.get("last_push_commit") or git.get("initial_commit") or ""
        )
        plugin_environment = {
            "SM_WORKSPACE_GIT_REPOSITORY_ID": str(git["code_repository_id"]),
            "SM_WORKSPACE_GIT_DEFAULT_BRANCH": git["default_branch"],
            "SM_WORKSPACE_GIT_REMOTE_URL": git["ssh_clone_url"],
            "SM_WORKSPACE_GIT_AUTHOR_NAME": (
                f"Tenon User {workspace['owner_user_id']}"
            ),
            "SM_WORKSPACE_GIT_AUTHOR_EMAIL": (
                f"user-{workspace['owner_user_id']}@users.noreply.localhost"
            ),
        }
        if snapshot:
            plugin_environment["SM_WORKSPACE_ENVIRONMENT_MANAGED"] = "1"
        if https_remote.startswith("https://"):
            plugin_environment["SM_WORKSPACE_GIT_HTTPS_REMOTE_URL"] = https_remote
        if defaults.get("git_ssh_broker") is True:
            plugin_environment["SM_WORKSPACE_GIT_SSH_BROKER"] = "1"
        if checkout_commit:
            if re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", checkout_commit, flags=re.IGNORECASE) is None:
                raise WorkspaceConflictError("Workspace Git checkout commit is invalid")
            plugin_environment["SM_WORKSPACE_GIT_CHECKOUT_COMMIT"] = checkout_commit.lower()
        inference_models = _inference_models(
            facts["inference_providers"],
            workspace_id=workspace["id"],
        )
        if inference_models is not None:
            plugin_environment.update(inference_models)
        # 仅向 code-server 扩展提供项目 UUID，以便它把用户带回受同源
        # 权限保护的工作区控制页；不携带用户令牌或任何可直接停止 Runtime 的
        # 凭证。最终停止仍须由 Panel 的正常权限与确认流程处理。
        # Workspace project_id is the validated training-core Project primary
        # key: creation/access use training.project.list and
        # training.project.access before this immutable runtime spec is built.
        # The code-server extension may therefore open the same project's
        # training UI, but this identifier never grants runtime control.
        plugin_environment["SM_WORKSPACE_PROJECT_ID"] = str(workspace["project_id"])
        # Separate, signed capability; never expand the template host×port set.
        if network["dns_policy"] == "allowlist":
            plugin_environment["SM_WORKSPACE_PUBLIC_WEB_EGRESS"] = "1"
        if self._presign_extension_artifact is not None:
            extension_environment, extension_secrets = self._extension_environment(
                workspace=workspace,
                allowed_hosts=tuple(network["allowed_hosts"]),
                allowed_ports=tuple(network["allowed_ports"]),
            )
            plugin_environment.update(extension_environment)
            secret_files.extend(extension_secrets)
        return {
            "schema_version": 2,
            "workspace_id": workspace["id"], "owner_user_id": workspace["owner_user_id"],
            "project_id": workspace["project_id"], "image_digest": template["image_digest"],
            "resources": {
                "cpu_millicores": reservation["cpu_millicores"], "cpu_weight": defaults["cpu_weight"],
                "memory_high_bytes": memory_max * defaults["memory_high_percent"] // 100,
                "memory_max_bytes": memory_max, "memory_swap_max_bytes": defaults["memory_swap_max_bytes"],
                "pids_max": defaults["pids_max"], "nofile_max": defaults["nofile_max"],
                "max_runtime_seconds": workspace["max_runtime_seconds"],
            },
            "volume": {
                "volume_ref": workspace["volume_ref"], "storage_mode": pool["storage_mode"],
                "bytes_logical_limit": disk_max,
                "inodes_logical_limit": inode_max,
                "single_file_bytes": min(defaults["single_file_bytes"], disk_max), "tmpfs_bytes": min(defaults["tmpfs_bytes"], disk_max),
                "uid": defaults["uid"], "gid": defaults["gid"],
            },
            "io": dict(defaults["io"]), "network": network,
            "secret_files": secret_files,
            "environment": {
                "SM_PANEL_PUBLIC_URL": panel_url,
                "SM_RUNTIME_IDLE_TIMEOUT_SECONDS": str(snapshot.get("idle_timeout_seconds", workspace["idle_timeout_seconds"])),
            },
            "plugin_environment": plugin_environment,
            "container_port": defaults["container_port"],
            "base_path": "/",
            "image_pull_policy": "if_not_present" if facts.get("built_digest") else defaults["image_pull_policy"],
        }

    @staticmethod
    def _storage_recovery_spec(workspace: Mapping[str, object], pool: Mapping[str, object],
                               template: Mapping[str, object], reservation: Mapping[str, object],
                               snapshot: Mapping[str, object]) -> dict[str, object]:
        """受限恢复使用原卷容量，无 Git 凭据、无外网且无普通 IDE 能力。"""
        if reservation.get("released_at") is not None:
            raise WorkspaceConflictError("workspace storage reservation is unavailable")
        defaults = dict(template["runtime_defaults_json"])
        memory = snapshot["memory_bytes"]
        disk = snapshot["disk_bytes"]
        target = snapshot["desired_disk_bytes"]
        return {
            "schema_version": 2, "workspace_id": workspace["id"], "owner_user_id": workspace["owner_user_id"],
            "project_id": workspace["project_id"], "image_digest": template["image_digest"],
            "resources": {"cpu_millicores": snapshot["cpu_millicores"], "cpu_weight": defaults["cpu_weight"],
                          "memory_high_bytes": memory * defaults["memory_high_percent"] // 100,
                          "memory_max_bytes": memory, "memory_swap_max_bytes": defaults["memory_swap_max_bytes"],
                          "pids_max": defaults["pids_max"], "nofile_max": defaults["nofile_max"],
                          "max_runtime_seconds": workspace["max_runtime_seconds"]},
            "volume": {"volume_ref": workspace["volume_ref"], "storage_mode": pool["storage_mode"],
                       "bytes_logical_limit": disk, "inodes_logical_limit": reservation["disk_inodes"],
                       "single_file_bytes": min(defaults["single_file_bytes"], disk), "tmpfs_bytes": min(defaults["tmpfs_bytes"], disk),
                       "uid": defaults["uid"], "gid": defaults["gid"]},
            "io": dict(defaults["io"]), "network": {**defaults["network"], "dns_policy": "deny_all",
                                                       "allowed_hosts": [], "allowed_ports": []},
            "secret_files": [], "environment": {"SM_RUNTIME_IDLE_TIMEOUT_SECONDS": str(snapshot["idle_timeout_seconds"])},
            "plugin_environment": {"SM_WORKSPACE_RECOVERY_LIMIT_BYTES": str(target)},
            "container_port": defaults["container_port"], "base_path": "/",
            "image_pull_policy": defaults["image_pull_policy"],
        }

    def _extension_environment(
        self,
        *,
        workspace: Mapping[str, object],
        allowed_hosts: tuple[object, ...],
        allowed_ports: tuple[object, ...],
    ) -> tuple[dict[str, str], list[dict[str, object]]]:
        """按策略与安装记录构建受管扩展清单环境变量与公钥挂载。"""
        facts = self._repository.extension_runtime_facts(workspace)
        project_id = workspace["project_id"]
        policy = next((item for item in facts["policies"] if item.get("project_id") == project_id), None)
        policy = policy or next((item for item in facts["policies"] if item.get("project_id") is None), None)
        policy_entries = _extension_policy_descriptors(policy) if policy is not None else ()
        desired_states = {"desired", "requested", "pending_restart", "applied"}
        requested = [
            item for item in facts["installations"]
            if isinstance(item, Mapping) and item.get("state") in desired_states
        ]
        by_id = {descriptor["extension_id"]: (descriptor, mode) for descriptor, mode in policy_entries}
        installation_by_id: dict[str, Mapping[str, object]] = {}
        for installation in requested:
            extension_id = installation.get("extension_id")
            if type(extension_id) is not str or extension_id in installation_by_id:
                raise WorkspaceConflictError("workspace extension installation is invalid")
            installation_by_id[extension_id] = installation

        identity_keys = ("extension_id", "version", "sha256", "artifact_ref", "signature_ref")
        selected: list[tuple[dict[str, object], Mapping[str, object] | None]] = []
        for extension_id, (descriptor, mode) in by_id.items():
            if mode == "deny":
                continue
            installation = installation_by_id.get(extension_id)
            if mode == "allow":
                # An allow entry is not an installation request.  A stale
                # desired row is intentionally omitted so a later atomic
                # target-set switch deterministically removes its old VSIX.
                if installation is None or any(
                    installation.get(key) != descriptor.get(key) for key in identity_keys
                ):
                    continue
                selected.append((descriptor, installation))
            else:
                selected.append((descriptor, None))

        if len(selected) > 32:
            raise WorkspaceProtocolError("workspace extension manifest is invalid")
        sources = tuple(facts["sources"])
        entries: list[dict[str, str]] = []
        secret_files: list[dict[str, object]] = []
        mounted_sources: set[str] = set()
        for descriptor, installation in selected:
            source = self._extension_source(sources, descriptor)
            source_name = str(source["name"])
            if source_name not in mounted_sources:
                if len(mounted_sources) >= 8:
                    raise WorkspaceProtocolError("workspace extension source count is too large")
                secret_ref = source.get("public_key_ref")
                if type(secret_ref) is not str or not secret_ref.startswith("plugin-secret://training-workspace/"):
                    raise WorkspaceProtocolError("workspace extension public key reference is invalid")
                secret_files.append({
                    "secret_ref": secret_ref,
                    "mount_path": f"/run/secrets/workspace-extension-keys/{source_name}.pem",
                    "mode": 0o400,
                })
                mounted_sources.add(source_name)
            if self._extension_artifact_is_verified is None:
                raise WorkspaceProtocolError("workspace extension verifier is unavailable")
            sha256 = descriptor.get("sha256")
            version = descriptor.get("version")
            if type(sha256) is not str or _EXTENSION_SHA256.fullmatch(sha256) is None or type(version) is not str:
                raise WorkspaceProtocolError("workspace extension manifest is invalid")
            artifact_key = f"managed-extensions/{source_name}/{sha256}.vsix"
            signature_key = f"managed-extensions/{source_name}/{sha256}.sig"
            if not (
                self._extension_artifact_is_verified(artifact_key)
                and self._extension_artifact_is_verified(signature_key)
            ):
                raise WorkspaceConflictError("workspace extension has not been verified")
            artifact_url = self._presigned_extension_url(artifact_key, allowed_hosts, allowed_ports)
            signature_url = self._presigned_extension_url(signature_key, allowed_hosts, allowed_ports)
            entries.append({
                "extension_id": str(descriptor["extension_id"]), "version": version,
                "sha256": sha256, "artifact_url": artifact_url, "signature_url": signature_url,
                "public_key_path": f"/run/secrets/workspace-extension-keys/{source_name}.pem",
            })
            if installation is not None:
                entries[-1]["installation_id"] = str(installation["id"])
        revision = 0 if policy is None else policy.get("revision", 0)
        if type(revision) is not int or revision < 0:
            raise WorkspaceProtocolError("workspace extension policy revision is invalid")
        # The revision is carried only by opt-in installation entries.  The
        # runtime contract intentionally has no second extension-specific env
        # field; an empty/default-only target needs no row-state settlement.
        if revision:
            for entry in entries:
                if "installation_id" in entry:
                    entry["manifest_revision"] = str(revision)
        encoded = json.dumps(entries, separators=(",", ":"), sort_keys=True)
        if len(encoded.encode("utf-8")) > _EXTENSION_MANIFEST_MAX_BYTES:
            raise WorkspaceProtocolError("workspace extension manifest is too large")
        return {"SM_WORKSPACE_EXTENSION_MANIFEST_JSON": encoded}, secret_files

    @staticmethod
    def _extension_source(sources: tuple[dict[str, object], ...], descriptor: Mapping[str, object]) -> dict[str, object]:
        """按制品/签名引用前缀唯一匹配扩展发布源。"""
        artifact_ref = descriptor.get("artifact_ref")
        signature_ref = descriptor.get("signature_ref")
        if type(artifact_ref) is not str or type(signature_ref) is not str:
            raise WorkspaceProtocolError("workspace extension reference is invalid")
        matches = [
            source for source in sources
            if (
                type(source.get("artifact_prefix")) is str
                and artifact_ref.startswith(f"{source['artifact_prefix']}/")
                and signature_ref.startswith(f"{source['artifact_prefix']}/")
            )
        ]
        if len(matches) != 1:
            raise WorkspaceConflictError("workspace extension source is unavailable")
        return matches[0]

    @staticmethod
    def _extension_object_key(reference: object) -> str:
        """从受管对象引用提取对象 key 并拒绝路径穿越。"""
        if type(reference) is not str or not reference.startswith(_EXTENSION_OBJECT_PREFIX):
            raise WorkspaceProtocolError("workspace extension object reference is invalid")
        key = reference[len(_EXTENSION_OBJECT_PREFIX):]
        if not key or key.startswith("/") or any(part in {"", ".", ".."} for part in key.split("/")):
            raise WorkspaceProtocolError("workspace extension object reference is invalid")
        return key

    def _presigned_extension_url(self, key: str, allowed_hosts: tuple[object, ...], allowed_ports: tuple[object, ...]) -> str:
        """签发扩展制品预签名 URL 并校验落在出口策略内。"""
        value = self._presign_extension_artifact(key)
        if type(value) is not str:
            raise WorkspaceProtocolError("workspace extension download URL is invalid")
        parsed = urlsplit(value)
        try:
            port = parsed.port
        except ValueError as error:
            raise WorkspaceProtocolError("workspace extension download URL is invalid") from error
        effective_port = port or 443
        if (
            parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
            or parsed.fragment or parsed.hostname.lower() not in allowed_hosts
            or effective_port not in allowed_ports
        ):
            raise WorkspaceProtocolError("workspace extension download URL is outside egress policy")
        return value


class WorkspaceRuntimeRenewalService:
    """工作区 Runtime 租约续期服务：校验绑定与租约一致后续期。"""

    def __init__(
        self,
        repository: WorkspaceRuntimeOperationRepository,
        *,
        resolve_runtime_lease: Callable[[str], object],
        renew_runtime: Callable[[dict[str, object]], object],
        now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ) -> None:
        """绑定仓储、租约解析与续期回调。"""
        if type(repository) is not WorkspaceRuntimeOperationRepository:
            raise TypeError("repository must be WorkspaceRuntimeOperationRepository")
        self._repository = repository
        self._resolve_lease = resolve_runtime_lease
        self._renew_runtime = renew_runtime
        self._now = now

    def process(self, payload: object) -> dict[str, object]:
        """处理一条续期任务：校验绑定/租约/版本一致后调用续期并落账。"""
        data = _renewal_task(payload)
        try:
            workspace, binding = self._repository.renewal_facts(workspace_id=data["workspace_id"])
        except (LookupError, PluginError, TypeError, ValueError) as error:
            raise WorkspaceConflictError(str(error)) from error
        if (
            workspace["state"] not in {"running", "idle"}
            or workspace["desired_state"] != "running"
            or binding["runtime_state"] != "active"
            or binding["lease_id"] != data["lease_id"]
            or binding["placement_version"] != data["placement_version"]
        ):
            raise WorkspaceConflictError("workspace Runtime renewal binding is unavailable")
        lease = _lease_summary(self._resolve_lease(data["workspace_id"]), data["workspace_id"])
        if lease["lease_id"] != data["lease_id"] or lease["placement_version"] != data["placement_version"]:
            raise WorkspaceConflictError("workspace Runtime renewal lease differs")
        if binding["sync_version"] > data["binding_version"]:
            return self._result(data, lease["expires_at"], state="already_renewed")
        if binding["sync_version"] != data["binding_version"]:
            raise WorkspaceConflictError("workspace Runtime renewal version differs")
        renewed = _binding_summary(
            self._renew_runtime({
                "workspace_id": data["workspace_id"], "lease_id": data["lease_id"],
                "fencing_epoch": lease["fencing_epoch"], "placement_version": data["placement_version"],
            }),
            workspace_id=data["workspace_id"], states={"active"},
        )
        if (
            renewed["lease_id"] != data["lease_id"]
            or renewed["fencing_epoch"] != lease["fencing_epoch"]
            or renewed["placement_version"] != data["placement_version"]
            or binding["placement_id"] != renewed["placement_id"]
        ):
            raise WorkspaceProtocolError("renewed Runtime binding differs")
        now = self._now()
        if not isinstance(now, datetime):
            raise WorkspaceProtocolError("runtime renewal clock invalid")
        changed = self._repository.complete_renewal(
            workspace_id=data["workspace_id"], lease_id=data["lease_id"],
            placement_version=data["placement_version"], expected_version=data["binding_version"],
            now=ensure_aware_datetime(now).astimezone(timezone.utc),
        )
        return self._result(data, renewed["expires_at"], state="renewed" if changed else "already_renewed")

    @staticmethod
    def _result(data, expires_at, *, state):
        """构造续期结果响应并校验过期时间。"""
        if type(expires_at) is not str or not expires_at:
            raise WorkspaceProtocolError("Runtime renewal expiry is invalid")
        return {"workspace_id": data["workspace_id"], "lease_id": data["lease_id"], "state": state, "expires_at": expires_at}


class WorkspaceRuntimeRenewalDispatchService:
    """续期任务派发服务：批量取出待续期任务并派发。"""

    def __init__(self, repository: WorkspaceRuntimeOperationRepository, *, dispatch_renewal):
        """绑定仓储与派发回调。"""
        if type(repository) is not WorkspaceRuntimeOperationRepository:
            raise TypeError("repository must be WorkspaceRuntimeOperationRepository")
        if not callable(dispatch_renewal):
            raise TypeError("dispatch_renewal must be callable")
        self._repository = repository
        self._dispatch = dispatch_renewal

    def run(self, *, limit: int = 1000) -> int:
        """批量派发续期任务，返回派发条数。"""
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError("renewal dispatch limit must be between 1 and 1000")
        rows = self._repository.renewal_tasks(limit=limit)
        for row in rows:
            self._dispatch(dict(row))
        return len(rows)


def _task(value: object) -> dict[str, object]:
    """校验并归一化 Runtime 操作任务字段。"""
    if not isinstance(value, Mapping) or set(value) != _TASK_FIELDS:
        raise WorkspaceProtocolError("runtime task fields are invalid")
    result = dict(value)
    result["operation_id"] = _uuid(result["operation_id"], "operation_id")
    result["workspace_id"] = _uuid(result["workspace_id"], "workspace_id")
    if result["kind"] not in {"start", "stop", "delete"}:
        raise WorkspaceProtocolError("runtime operation kind is invalid")
    if type(result["workspace_version"]) is not int or result["workspace_version"] < 1:
        raise WorkspaceProtocolError("runtime workspace version is invalid")
    return result


def _renewal_task(value: object) -> dict[str, object]:
    """校验并归一化续期任务字段。"""
    if not isinstance(value, Mapping) or set(value) != _RENEWAL_TASK_FIELDS:
        raise WorkspaceProtocolError("runtime renewal task fields are invalid")
    result = dict(value)
    result["workspace_id"] = _uuid(result["workspace_id"], "workspace_id")
    result["lease_id"] = _uuid(result["lease_id"], "lease_id")
    for field in ("placement_version", "binding_version"):
        if type(result[field]) is not int or result[field] < 1:
            raise WorkspaceProtocolError(f"runtime renewal {field} is invalid")
    return result


def _template(template: Mapping[str, object], pool: Mapping[str, object], *, built_digest: str | None = None) -> None:
    """校验模板可启动：滚动状态、漏洞状态、摘要与出处完整性。"""
    if template.get("rollout_state") not in {"canary", "active", "deprecated"}:
        raise WorkspaceConflictError("Workspace Runtime template is not startable")
    if template.get("vulnerability_state") != "clean":
        raise WorkspaceConflictError("Workspace Runtime template vulnerability state rejects start")
    if not _DIGEST.fullmatch(str(template.get("image_digest"))) or not _DIGEST.fullmatch(str(template.get("extension_digest"))):
        raise WorkspaceProtocolError("Workspace Runtime template digest is invalid")
    if built_digest is not None and built_digest != template["image_digest"]:
        raise WorkspaceConflictError("工作区镜像与发布时的摘要不一致")
    if not template.get("sbom_ref") or (built_digest is None and not template.get("signature_ref")):
        raise WorkspaceProtocolError("Workspace Runtime template provenance is incomplete")
    architectures = template.get("architectures_json")
    if type(architectures) is not list or not architectures or not set(architectures).intersection(pool["architectures"]):
        raise WorkspaceConflictError("Workspace Runtime template architecture is unavailable")
    validate_runtime_defaults(template.get("runtime_defaults_json"))


def _binding_summary(value: object, *, workspace_id: str, states: set[str]) -> dict[str, object]:
    """校验并归一化 Runtime 绑定响应。"""
    if not isinstance(value, Mapping) or set(value) != _BINDING_FIELDS:
        raise WorkspaceProtocolError("Runtime binding response fields are invalid")
    result = dict(value)
    if result["workspace_id"] != workspace_id or result["state"] not in states:
        raise WorkspaceProtocolError("Runtime binding response identity is invalid")
    for field in ("placement_id", "lease_id"):
        result[field] = _uuid(result[field], field)
    for field in ("fencing_epoch", "placement_version"):
        if type(result[field]) is not int or result[field] < 1:
            raise WorkspaceProtocolError("Runtime binding response version is invalid")
    if type(result["expires_at"]) is not str or not result["expires_at"]:
        raise WorkspaceProtocolError("Runtime binding response expiry is invalid")
    return result


def _stopped_binding_summary(value: object, *, workspace_id: str, states: set[str]) -> dict[str, object]:
    """校验停止响应并附加未保存风险标志。"""
    if not isinstance(value, Mapping) or set(value) != _STOPPED_BINDING_FIELDS:
        raise WorkspaceProtocolError("Runtime stop response fields are invalid")
    result = dict(value)
    risk = result.pop("forced_with_unsaved_risk")
    if type(risk) is not bool:
        raise WorkspaceProtocolError("Runtime stop risk status is invalid")
    normalized = _binding_summary(result, workspace_id=workspace_id, states=states)
    normalized["forced_with_unsaved_risk"] = risk
    return normalized


def _lease_summary(value: object, workspace_id: str) -> dict[str, object]:
    """解析租约并要求处于激活状态。"""
    result = _lease_resolution(value, workspace_id)
    if result['active'] is not True:
        raise WorkspaceConflictError("Workspace Runtime lease is inactive")
    return result


def _lease_resolution(value: object, workspace_id: str) -> dict[str, object]:
    """校验并归一化租约响应；非激活租约要求零值字段。"""
    if not isinstance(value, Mapping) or set(value) != _LEASE_FIELDS:
        raise WorkspaceProtocolError("Runtime lease response fields are invalid")
    result = dict(value)
    if result['workspace_id'] != workspace_id or type(result['active']) is not bool:
        raise WorkspaceProtocolError('Runtime lease identity is invalid')
    if result['active'] is False:
        if result['lease_id'] is not None or type(result['fencing_epoch']) is not int or result['fencing_epoch'] != 0 or type(result['placement_version']) is not int or result['placement_version'] != 0 or result['expires_at'] is not None:
            raise WorkspaceProtocolError('inactive Runtime lease state is invalid')
        return result
    result["lease_id"] = _uuid(result["lease_id"], "lease_id")
    for field in ("fencing_epoch", "placement_version"):
        if type(result[field]) is not int or result[field] < 1:
            raise WorkspaceProtocolError("Runtime lease version is invalid")
    return result


def _stop_binding(value: object, workspace_id: str, lease_id: str) -> dict[str, object]:
    """校验停止检查点与租约身份一致。"""
    if not isinstance(value, Mapping) or set(value) != {"lease_id", "fencing_epoch", "placement_version"}:
        raise WorkspaceProtocolError("Runtime stop checkpoint is invalid")
    result = dict(value)
    if _uuid(result["lease_id"], "lease_id") != lease_id:
        raise WorkspaceConflictError("Runtime stop checkpoint lease differs")
    for field in ("fencing_epoch", "placement_version"):
        if type(result[field]) is not int or result[field] < 1:
            raise WorkspaceProtocolError("Runtime stop checkpoint version is invalid")
    return result


def _uuid(value: object, field: str) -> str:
    """校验 UUID 字段必须为规范形式并返回归一化值。"""
    try:
        normalized = str(uuid.UUID(str(value)))
    except (AttributeError, TypeError, ValueError) as exc:
        raise WorkspaceProtocolError(f"{field} must be a UUID") from exc
    if normalized != value:
        raise WorkspaceProtocolError(f"{field} must be canonical")
    return normalized


__all__ = [
    "WorkspaceRuntimeOperationService", "WorkspaceRuntimeRenewalDispatchService", "WorkspaceRuntimeRenewalService",
]
