"""工作区能力服务：签发与吊销运行时/推理 capability，并托管其 Secret 材料。

签发以租约与围栏代次为绑定条件，令牌只以摘要入库；吊销后由清理任务异步删除
Secret 材料，另有孤儿清理任务处理未正常收权的残留，两者均按游标分批推进。
"""
from __future__ import annotations

import hashlib
import secrets
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta, timezone
from uuid import UUID

from ..dtos import ActorContext
from ..exceptions import WorkspaceConflictError, WorkspaceForbidden, WorkspaceProtocolError
from ..repositories import WorkspaceCapabilityRepository
from .capability_v3 import WorkspaceCapabilityAuthenticator
from ..capability_contracts import CapabilitySecretClaim, CapabilitySecretIntent


# 运行时租约响应字段白名单、允许的作用域集合，以及允许签发能力的工作区状态集合。
_LEASE_FIELDS = frozenset({
    "workspace_id", "lease_id", "fencing_epoch", "placement_version",
    "active", "expires_at",
})
_ALLOWED_SCOPES = frozenset({
    "git:read", "git:write", "workspace:activity", "training:submit", "inference:use",
})
_ISSUABLE_STATES = frozenset({"queued", "starting", "running", "idle"})


def capability_cleanup_worker(payload: object) -> dict[str, object]:
    """已吊销能力的 Secret 清理 worker 入口，按游标分批推进。

    Args:
        payload: 任务载荷，可含续跑游标 after_id。

    Returns:
        含 completed、failed 与 next_cursor 的结果字典。

    Raises:
        ValueError: 载荷字段非法时抛出。
        WorkspaceConflictError: 本批存在清理失败项时抛出。
    """
    return _run_secret_cleanup(payload, orphan=False)


def capability_orphan_cleanup_worker(payload: object) -> dict[str, object]:
    """孤儿 capability Secret 清理 worker 入口，按游标分批推进。

    Args:
        payload: 任务载荷，可含续跑游标 after_id。

    Returns:
        含 completed、failed 与 next_cursor 的结果字典。

    Raises:
        ValueError: 载荷字段非法时抛出。
        WorkspaceConflictError: 本批存在回收失败项时抛出。
    """
    return _run_secret_cleanup(payload, orphan=True)


def _run_secret_cleanup(payload: object, *, orphan: bool) -> dict[str, object]:
    """执行一轮 Secret 清理，存在续跑游标时再排队下一轮任务。

    Args:
        payload: 任务载荷，允许 after_id 之外的未知字段一律拒绝。
        orphan: True 表示孤儿回收，False 表示已吊销清理。

    Returns:
        含 completed、failed 与 next_cursor 的结果字典。

    Raises:
        ValueError: 载荷类型或字段集合非法时抛出。
        WorkspaceConflictError: 本批存在失败项时抛出。
    """
    if type(payload) is not dict or set(payload) - {'after_id'}:
        raise ValueError('capability cleanup payload is invalid')
    after_id = _uuid(payload['after_id'], 'after_id') if 'after_id' in payload else None
    from ..api._helpers import capability_service, plugin_service

    service = capability_service()
    result = service.cleanup_orphan_secrets(after_id=after_id) if orphan else service.cleanup_revoked_secrets(after_id=after_id)
    task_type = 'training_workspace.capability_orphan_cleanup' if orphan else 'training_workspace.capability_cleanup'
    if result['next_cursor'] is not None:
        plugin_service().host_enqueue_task(
            'default', task_type, {'after_id': result['next_cursor']},
            idempotency_key=f"{task_type}:{int(datetime.now(timezone.utc).timestamp()) // 60}:{result['next_cursor']}",
        )
    if result['failed']:
        raise WorkspaceConflictError('workspace capability cleanup is incomplete')
    return result


def workspace_capability_secret_ref(workspace_id: str, operation_id: str) -> str:
    """构造运行时能力的 SecretRef 位置。

    Args:
        workspace_id: 工作区标识。
        operation_id: 启动操作标识。

    Returns:
        形如 plugin-secret://training-workspace/runtime-capability/workspace-<uuid>-<uuid>-active 的引用。

    Raises:
        ValueError: 标识不是规范 UUID 时抛出。
    """
    normalized = _uuid(workspace_id, "workspace_id")
    operation = _uuid(operation_id, 'operation_id')
    return (
        "plugin-secret://training-workspace/runtime-capability/"
        f"workspace-{normalized}-{operation}-active"
    )


def workspace_inference_capability_secret_ref(workspace_id: str, operation_id: str) -> str:
    """构造推理能力的 SecretRef 位置，与运行时能力使用不同后缀以隔离挂载点。

    Args:
        workspace_id: 工作区标识。
        operation_id: 启动操作标识。

    Returns:
        以 -inference 结尾的能力 SecretRef。

    Raises:
        ValueError: 标识不是规范 UUID 时抛出。
    """
    normalized = _uuid(workspace_id, "workspace_id")
    operation = _uuid(operation_id, 'operation_id')
    return (
        "plugin-secret://training-workspace/runtime-capability/"
        f"workspace-{normalized}-{operation}-inference"
    )


class WorkspaceCapabilityService:
    """仅通过声明式数据网关签发与吊销工作区能力的服务。"""

    def __init__(
        self,
        repository: WorkspaceCapabilityRepository,
        *,
        resolve_runtime_lease: Callable[[str], Mapping[str, object]],
        store_secret: Callable[[CapabilitySecretIntent, str], CapabilitySecretClaim],
        delete_secret: Callable[[CapabilitySecretClaim], None],
        recover_secret: Callable[[CapabilitySecretIntent, datetime], None],
        now: Callable[[], datetime] | None = None,
        token_urlsafe: Callable[[int], str] | None = None,
    ) -> None:
        """绑定能力仓储与 Secret 托管、租约解析等外部依赖。

        Args:
            repository: 能力声明式仓储。
            resolve_runtime_lease: 解析工作区当前运行时租约的回调。
            store_secret: 按意图托管令牌并返回申领结果的回调。
            delete_secret: 删除已申领 Secret 的回调。
            recover_secret: 回收孤儿 Secret 的回调。
            now: 当前时刻回调，缺省取 UTC 当前时间。
            token_urlsafe: 令牌生成回调，缺省取 secrets.token_urlsafe。

        Raises:
            TypeError: 仓储类型不精确或必需依赖不可调用时抛出。
        """
        if type(repository) is not WorkspaceCapabilityRepository:
            raise TypeError("repository must be WorkspaceCapabilityRepository")
        if not all(callable(item) for item in (resolve_runtime_lease, store_secret, delete_secret, recover_secret)):
            raise TypeError("workspace capability dependencies are invalid")
        self._repository = repository
        self._resolve_runtime_lease = resolve_runtime_lease
        self._store_secret = store_secret
        self._delete_secret = delete_secret
        self._recover_secret = recover_secret
        self._now = now or (lambda: datetime.now(timezone.utc))
        self._token_urlsafe = token_urlsafe or secrets.token_urlsafe

    def issue(
        self,
        *,
        project_id: str,
        workspace_id: str,
        user_id: int,
        operation_id: str,
        scopes: tuple[str, ...],
        audience: str = "runtime",
    ) -> dict[str, object]:
        """为指定工作区签发一次能力授权，令牌托管到 Secret 且仅摘要入库。

        运行时与推理两类受众互斥：推理受众只允许 inference:use 单一作用域，
        运行时受众不得包含 inference:use。授权以租约与围栏代次绑定，
        并以「受众 + 工作区 + 租约 + 代次」为幂等键替换此前的活动授权。

        Args:
            project_id: 项目标识。
            workspace_id: 工作区标识。
            user_id: 能力归属的最终用户标识。
            operation_id: 启动操作标识。
            scopes: 请求的作用域元组。
            audience: 受众，限 runtime 与 inference。

        Returns:
            含授权标识、引用、挂载路径、作用域、租约、代次与到期时刻的字典。

        Raises:
            ValueError: 标识、用户、作用域或受众组合非法时抛出。
            WorkspaceForbidden: 工作区不归属该用户时抛出。
            WorkspaceConflictError: 工作区状态不允许签发时抛出。
            WorkspaceProtocolError: 租约响应、最大运行时长或 Secret 申领结果不一致时抛出。
            RuntimeError: 安全令牌生成结果不合规时抛出。
        """
        project_id = _uuid(project_id, "project_id")
        workspace_id = _uuid(workspace_id, "workspace_id")
        operation_id = _uuid(operation_id, 'operation_id')
        if type(user_id) is not int or user_id < 1:
            raise ValueError("user_id is invalid")
        normalized_scopes = _scopes(scopes)
        if audience not in {"runtime", "inference"}:
            raise ValueError("workspace capability audience is invalid")
        if audience == "inference" and normalized_scopes != ("inference:use",):
            raise ValueError("inference capability must have only inference:use")
        if audience == "runtime" and "inference:use" in normalized_scopes:
            raise ValueError("runtime capability must not include inference:use")
        secret_ref_for_audience = (
            workspace_capability_secret_ref(workspace_id, operation_id)
            if audience == "runtime"
            else workspace_inference_capability_secret_ref(workspace_id, operation_id)
        )
        now = _aware(self._now(), "now")
        workspace = self._repository.get_owned_active_workspace(
            project_id=project_id,
            workspace_id=workspace_id,
            owner_user_id=user_id,
        )
        if workspace is None:
            raise WorkspaceForbidden("workspace identity differs")
        if workspace.state not in _ISSUABLE_STATES:
            raise WorkspaceConflictError("workspace runtime is not starting or active")
        lease = _lease(
            self._resolve_runtime_lease(workspace_id),
            workspace_id,
            now,
            allow_acquiring=workspace.state == "starting",
        )
        if not 60 <= workspace.max_runtime_seconds <= 86_400:
            raise WorkspaceProtocolError("workspace max runtime is invalid")
        expires_at = now + timedelta(seconds=workspace.max_runtime_seconds)
        token = self._token_urlsafe(48)
        if (
            type(token) is not str
            or not 43 <= len(token) <= 256
            or any(character.isspace() for character in token)
        ):
            raise RuntimeError("secure workspace capability generation failed")
        intent = CapabilitySecretIntent(
            project_id=project_id, workspace_id=workspace_id, user_id=user_id,
            operation_id=operation_id, lease_id=lease['lease_id'],
            fencing_epoch=lease['fencing_epoch'], scopes=normalized_scopes,
            audience=audience, expires_at=expires_at, now=now,
        )
        intent = self._repository.reserve_secret_intent(intent)
        claim = self._store_secret(intent, token)
        if type(claim) is not CapabilitySecretClaim or claim.secret_ref != secret_ref_for_audience or not now < claim.expires_at == intent.expires_at:
            raise WorkspaceProtocolError('workspace capability Secret claim differs')
        grant, _superseded_refs, _replayed = self._repository.replace_active_grant(
            workspace_id=workspace_id,
            project_id=project_id,
            user_id=user_id,
            operation_id=operation_id,
            scopes=normalized_scopes,
            token_hash=claim.token_hash,
            secret_ref=claim.secret_ref,
            secret_claim_id=claim.claim_id,
            secret_claim_generation=claim.claim_generation,
            lease_id=lease["lease_id"],
            fencing_epoch=lease["fencing_epoch"],
            audience=audience,
            expires_at=claim.expires_at,
            revoked_at=now,
            idempotency_key=(
                f"capability:{audience}:{workspace_id}:{lease['lease_id']}:"
                f"{lease['fencing_epoch']}"
            ),
        )
        return _issued(grant)

    def revoke_workspace(self, workspace_id: str, *, reason: str, code_access_version: int | None = None, lease_id: str | None = None) -> int:
        """吊销工作区的全部活动能力授权，并同步发起一轮 Secret 清理。

        Args:
            workspace_id: 工作区标识。
            reason: 吊销原因，长度 1 至 120 且首尾无空白。
            code_access_version: 触发的代码访问版本号，可选。
            lease_id: 限定只吊销该租约的授权，可选。

        Returns:
            被吊销的授权数量。

        Raises:
            ValueError: 工作区标识或吊销原因非法时抛出。
        """
        workspace_id = _uuid(workspace_id, "workspace_id")
        if type(reason) is not str or reason != reason.strip() or not 1 <= len(reason) <= 120:
            raise ValueError("capability revoke reason is invalid")
        refs = self._repository.revoke_active_grants(
            workspace_id=workspace_id,
            revoked_at=_aware(self._now(), "now"),
            reason=reason,
            code_access_version=code_access_version,
            lease_id=lease_id,
        )
        self.cleanup_revoked_secrets(workspace_id=workspace_id, lease_id=lease_id)
        return len(refs)

    def cleanup_revoked_secrets(self, *, workspace_id: str | None = None, lease_id: str | None = None, after_id: str | None = None) -> dict[str, object]:
        """分批删除已吊销授权对应的 Secret 材料，单条失败不阻断整批。

        Args:
            workspace_id: 限定工作区，可选。
            lease_id: 限定租约，可选。
            after_id: 续跑游标，可选。

        Returns:
            含 completed、failed 与 next_cursor 的结果字典。
        """
        now = _aware(self._now(), 'now')
        batch = self._repository.pending_secret_cleanup(now=now, workspace_id=workspace_id, lease_id=lease_id, after_id=after_id)
        completed = 0
        failed = 0
        for item in batch.items:
            try:
                self._delete_secret(CapabilitySecretClaim(
                    item.secret_ref, item.token_hash, item.claim_id,
                    item.claim_generation, item.expires_at,
                ))
                self._repository.complete_secret_cleanup(item, now=now)
                completed += 1
            except Exception:
                failed += 1
        return {'completed': completed, 'failed': failed, 'next_cursor': batch.next_cursor}

    def cleanup_orphan_secrets(self, *, after_id: str | None = None) -> dict[str, object]:
        """分批回收孤儿 Secret：对每条待清理项的全部意图执行回收后再落完成标记。

        Args:
            after_id: 续跑游标，可选。

        Returns:
            含 completed、failed 与 next_cursor 的结果字典。
        """
        now = _aware(self._now(), 'now')
        batch = self._repository.pending_orphan_cleanup(after_id=after_id)
        completed = failed = 0
        for item in batch.items:
            try:
                for intent in item.intents:
                    self._recover_secret(intent, now)
                completed += int(self._repository.complete_orphan_cleanup(item, now=now))
            except Exception:
                failed += 1
        return {'completed': completed, 'failed': failed, 'next_cursor': batch.next_cursor}

    def authenticate(
        self,
        token: object,
        *,
        project_id: str,
        workspace_id: str,
        required_scope: str,
    ) -> ActorContext:
        """校验能力令牌并返回其归属的最终用户上下文。

        Args:
            token: 客户端提交的 capability 令牌原文。
            project_id: 请求声明的项目标识。
            workspace_id: 请求声明的工作区标识。
            required_scope: 本次调用要求的作用域。

        Returns:
            仅含授权归属用户标识的执行者上下文。

        Raises:
            WorkspaceForbidden: 令牌、归属、作用域、有效期或租约校验失败时抛出。
        """
        return WorkspaceCapabilityAuthenticator(
            self._repository,
            resolve_runtime_lease=self._resolve_runtime_lease,
            now=self._now,
        ).authenticate(
            token,
            project_id=project_id,
            workspace_id=workspace_id,
            required_scope=required_scope,
        )

    def authenticate_inference(self, token: object) -> dict[str, object]:
        """从 capability 自身推导受限推理身份，避免由数据面声称项目归属。

        Args:
            token: 客户端提交的 capability 令牌原文。

        Returns:
            含执行者上下文、工作区标识、项目标识与归属用户的字典。

        Raises:
            WorkspaceForbidden: 令牌格式非法、不是纯推理能力或校验失败时抛出。
        """
        if (
            type(token) is not str
            or not 43 <= len(token) <= 256
            or any(character.isspace() for character in token)
        ):
            raise WorkspaceForbidden("workspace capability is invalid")
        digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
        grant = self._repository.get_active_grant_by_token_hash(digest)
        if grant is None or grant.scopes != ("inference:use",) or not grant.secret_ref.endswith("-inference"):
            raise WorkspaceForbidden("workspace capability is invalid")
        actor = self.authenticate(
            token,
            project_id=grant.project_id,
            workspace_id=grant.workspace_id,
            required_scope="inference:use",
        )
        return {
            "actor": actor,
            "workspace_id": grant.workspace_id,
            "project_id": grant.project_id,
            "owner_user_id": grant.user_id,
        }


def _issued(grant) -> dict[str, object]:
    """把能力授权记录投影为下发给节点的签发结果，按引用后缀决定挂载路径。

    Args:
        grant: 能力授权记录。

    Returns:
        含授权标识、引用、挂载路径、作用域、租约、代次与到期时刻的字典。
    """
    return {
        "grant_id": grant.grant_id,
        "secret_ref": grant.secret_ref,
        "mount_path": (
            "/run/secrets/workspace-inference-capability"
            if grant.secret_ref.endswith("-inference")
            else "/run/secrets/workspace-capability"
        ),
        "scopes": list(grant.scopes),
        "lease_id": grant.lease_id,
        "fencing_epoch": grant.fencing_epoch,
        "expires_at": grant.expires_at,
    }


def _lease(
    value: object,
    workspace_id: str,
    now: datetime,
    *,
    allow_acquiring: bool = False,
) -> dict[str, object]:
    """校验运行时租约响应，允许工作区处于 starting 时租约尚未激活。

    Args:
        value: 控制面返回的租约响应。
        workspace_id: 期望的工作区标识。
        now: 当前时刻，用于过期判定。
        allow_acquiring: 是否接受未激活的租约。

    Returns:
        规范化后的租约字典。

    Raises:
        WorkspaceProtocolError: 字段集合、工作区归属或版本字段非法时抛出。
        WorkspaceForbidden: 租约未激活或已过期时抛出。
    """
    if not isinstance(value, Mapping) or set(value) != _LEASE_FIELDS:
        raise WorkspaceProtocolError("runtime lease response fields are invalid")
    result = dict(value)
    if result["workspace_id"] != workspace_id:
        raise WorkspaceProtocolError("runtime lease workspace differs")
    if result["lease_id"] is None or (result["active"] is not True and not allow_acquiring):
        raise WorkspaceForbidden("workspace runtime lease is inactive")
    result["lease_id"] = _uuid(result["lease_id"], "lease_id")
    for field in ("fencing_epoch", "placement_version"):
        if type(result[field]) is not int or result[field] < 1:
            raise WorkspaceProtocolError("runtime lease version is invalid")
    if _aware(result["expires_at"], "lease expiry") <= now:
        raise WorkspaceForbidden("workspace runtime lease has expired")
    return result


def _scopes(value: object) -> tuple[str, ...]:
    """校验作用域集合非空、不重复、不超过 8 项且全部在允许集合内。

    Args:
        value: 待校验的作用域元组。

    Returns:
        去重并排序后的作用域元组。

    Raises:
        ValueError: 类型、数量或取值不合法时抛出。
    """
    if type(value) is not tuple or not value or len(value) > 8:
        raise ValueError("workspace capability scopes are invalid")
    result = tuple(sorted(set(value)))
    if len(result) != len(value) or any(item not in _ALLOWED_SCOPES for item in result):
        raise ValueError("workspace capability scopes are invalid")
    return result


def _uuid(value: object, field: str) -> str:
    """把入参规范化为小写规范 UUID 字符串。

    Args:
        value: 待校验的原始值。
        field: 用于错误信息的字段名。

    Returns:
        规范化后的 UUID 字符串。

    Raises:
        ValueError: 不是字符串、无法解析或大小写不规范时抛出。
    """
    if type(value) is not str:
        raise ValueError(f"{field} must be a UUID")
    try:
        normalized = str(UUID(value))
    except (AttributeError, TypeError, ValueError) as exc:
        raise ValueError(f"{field} must be a UUID") from exc
    if normalized != value:
        raise ValueError(f"{field} must be canonical")
    return normalized


def _aware(value: object, field: str) -> datetime:
    """把入参统一为 UTC 带时区的 datetime。

    Args:
        value: datetime 实例或可解析的时间字符串。
        field: 用于错误信息的字段名。

    Returns:
        转换到 UTC 的 datetime。

    Raises:
        WorkspaceProtocolError: 类型不符、字符串无法解析或不含时区偏移时抛出。
    """
    if type(value) is datetime and value.tzinfo is not None and value.utcoffset() is not None:
        return value.astimezone(timezone.utc)
    if type(value) is str and value == value.strip():
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError as exc:
            raise WorkspaceProtocolError(f"{field} is invalid") from exc
        if parsed.tzinfo is not None and parsed.utcoffset() is not None:
            return parsed.astimezone(timezone.utc)
    raise WorkspaceProtocolError(f"{field} is invalid")


__all__ = [
    "WorkspaceCapabilityService", "workspace_capability_secret_ref",
    "workspace_inference_capability_secret_ref",
]
