"""项目 Secret 元数据服务：元数据落库，密文由宿主 Secret 能力托管。

本服务只保存 Secret 的名称、描述、掩码值与宿主引用等元数据；真实密文
通过依赖注入的宿主 claim/resolve/delete 能力存取，永不落本插件数据库。
创建与轮换都带幂等键与 claim token，宿主引用身份不匹配或落库失败时
回收已 claim 的密文，保证两侧状态一致。
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Callable, Mapping, Sequence
from urllib.parse import urlsplit

from src.plugin_sdk import Log
from src.plugin_sdk.data import DataClient, DataFilter, DataQuery
from src.plugin_sdk.errors import PluginConflictError

from ..dtos import ActorContext
from ..exceptions import Conflict, IDORError, NotFound, ValidationError
from ..models import JobEnvNamespace
from ..repositories.project_access import ProjectAccessRepository
from ..repositories.project_authorization import ProjectAuthorizationRepository
from ..repositories.project_secrets import (
    ProjectSecretDraft,
    ProjectSecretRecord,
    ProjectSecretRepository,
)


_SECRET_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,160}$")
_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
_SENSITIVE_ENV_KEY_RE = re.compile(
    r"(TOKEN|SECRET|PASSWORD|PASSWD|API[_-]?KEY|ACCESS[_-]?KEY|PRIVATE[_-]?KEY|CREDENTIAL|AUTH)",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class SecretClaim:
    """宿主 Secret claim 结果：引用、掩码值与 claim 身份凭据。"""

    secret_ref: str
    masked_value: str
    claim_token: str
    claim_id: str
    claim_generation: int
    created: bool


@dataclass(frozen=True, slots=True)
class ProjectSecretDependencies:
    """宿主 Secret 能力的注入集合：claim/删除/删除引用/解析/审计/时钟。"""

    claim: Callable[..., object]
    delete_claim: Callable[[str, str, str, str, int], object]
    delete: Callable[[str, str], object]
    resolve: Callable[[str, str], object]
    audit: Callable[[str, ActorContext, str, str], None]
    now: Callable[[], datetime]


def _name(value: object) -> str:
    """规范化并校验 Secret 名称（字母/数字/点/下划线/短横线，1-160 位）。"""
    result = str(value or "").strip()
    if not _SECRET_NAME_RE.fullmatch(result):
        raise ValidationError("Secret 名称只能包含字母、数字、点、下划线和短横线，长度 1-160")
    return result


def _namespace(project_id: str) -> str:
    """项目 Secret 的宿主命名空间标识（按项目隔离）。"""
    return f"project-{project_id}"


def _host_claim_token(idempotency_key: str) -> str:
    """由幂等键派生稳定的宿主 claim token（SHA-256 前缀形式）。"""
    return 'claim-' + hashlib.sha256(idempotency_key.encode('utf-8')).hexdigest()


def _claim(value: object) -> SecretClaim:
    """把宿主 claim 返回（对象或 dict）严格校验并规范化为 SecretClaim。

    Raises:
        ValidationError: 任一字段缺失或类型非法时。
    """
    if type(value) is dict:
        reference = value.get("reference")
        reference_values = reference if type(reference) is dict else value
        source = value
        secret_ref = reference_values.get("secret_ref")
        masked_value = reference_values.get("masked_value")
        claim_token = source.get("claim_token")
        claim_id = source.get("claim_id")
        claim_generation = source.get("claim_generation")
        created = source.get("created")
    else:
        reference = value.reference
        secret_ref = reference.secret_ref
        masked_value = reference.masked_value
        claim_token = value.claim_token
        claim_id = value.claim_id
        claim_generation = value.claim_generation
        created = value.created
    if (
        type(secret_ref) is not str or not secret_ref
        or type(masked_value) is not str or not masked_value
        or type(claim_token) is not str or not claim_token
        or type(claim_id) is not str or not claim_id
        or type(claim_generation) is not int or claim_generation < 1
        or type(created) is not bool
    ):
        raise ValidationError("Secret Host claim 返回无效")
    return SecretClaim(
        secret_ref=secret_ref,
        masked_value=masked_value[:120],
        claim_token=claim_token,
        claim_id=claim_id,
        claim_generation=claim_generation,
        created=created,
    )


def _secret_location(secret_ref: str, *, project_id: str) -> tuple[str, str]:
    """解析宿主引用 URI，校验命名空间归属与名称合法性后返回 (namespace, key)。

    Raises:
        ValidationError: 引用格式非法或不属于本项目命名空间时。
    """
    parsed = urlsplit(secret_ref)
    parts = tuple(part for part in parsed.path.split("/") if part)
    expected_namespace = _namespace(project_id)
    if (
        parsed.scheme != "plugin-secret" or parsed.netloc != "training-core"
        or len(parts) != 2 or parts[0] != expected_namespace
        or not _SECRET_NAME_RE.fullmatch(parts[1])
    ):
        raise ValidationError("Secret 宿主引用无效")
    return parts[0], parts[1]


def _response(row: ProjectSecretRecord) -> dict[str, object]:
    """把 Secret 记录序列化为对外响应字典（不含任何宿主 claim 凭据）。"""
    return {
        "id": row.id,
        "project_id": row.project_id,
        "name": row.name,
        "description": row.description,
        "host_secret_ref": row.host_secret_ref,
        "masked_value": row.masked_value,
        "metadata": dict(row.metadata),
        "expires_at": row.expires_at.isoformat() if row.expires_at else None,
        "revoked_at": row.revoked_at.isoformat() if row.revoked_at else None,
        "last_used_at": row.last_used_at.isoformat() if row.last_used_at else None,
        "created_by_id": row.created_by_id,
        "updated_by_id": row.updated_by_id,
        "created_at": row.created_at.isoformat(),
        "updated_at": row.updated_at.isoformat(),
        "version": row.version,
    }


class ProjectSecretV3Service:
    """项目 Secret 元数据的读写服务：列表/创建/轮换/吊销/解析。

    所有写操作要求项目管理员权限，读操作要求项目成员身份；密文本身
    始终经宿主能力存取，本服务只维护元数据与宿主引用的一致性。
    """

    __slots__ = ("__data", "__dependencies", "__repository")

    def __init__(self, data: DataClient, dependencies: ProjectSecretDependencies) -> None:
        """构造服务并校验注入类型（精确 DataClient 与依赖集合）。"""
        if type(data) is not DataClient:
            raise TypeError("data 必须是精确 DataClient")
        if type(dependencies) is not ProjectSecretDependencies:
            raise TypeError("dependencies 必须是精确 ProjectSecretDependencies")
        self.__data = data
        self.__dependencies = dependencies
        self.__repository = ProjectSecretRepository(data)

    def _require_project(self, project_id: str) -> None:
        """校验项目存在，不存在时抛 NotFound。"""
        page = self.__data.repository("Project").list(DataQuery(
            filters=(DataFilter("id", "eq", project_id),), page_size=1,
        ))
        if page.total != 1 or len(page.records) != 1:
            raise NotFound("项目不存在")

    def _require_member(self, actor: ActorContext, project_id: str) -> None:
        """要求操作者为项目成员（超管与服务调用方放行）。"""
        if type(actor) is not ActorContext or actor.is_anonymous:
            raise IDORError("未授权")
        self._require_project(project_id)
        if actor.is_superuser or actor._is_service:
            return
        try:
            ProjectAccessRepository(self.__data).require_member(project_id, user_id=actor.user_id)
        except PermissionError as exc:
            raise IDORError("不是项目成员") from exc

    def _require_admin(self, actor: ActorContext, project_id: str) -> None:
        """要求操作者为项目管理员（超管放行）。"""
        if type(actor) is not ActorContext or actor.is_anonymous:
            raise IDORError("未授权")
        self._require_project(project_id)
        if actor.is_superuser:
            return
        try:
            ProjectAuthorizationRepository(self.__data).require_admin(
                project_id, user_id=actor.user_id,
            )
        except PermissionError as exc:
            raise IDORError("需要项目管理员权限") from exc

    def list(self, actor: ActorContext, project_id: str, *, include_revoked: bool = False):
        """列出项目内 Secret 元数据；include_revoked 控制是否含已吊销项。"""
        self._require_member(actor, project_id)
        return {"items": [
            _response(row)
            for row in self.__repository.list_for_project(
                project_id, include_revoked=include_revoked,
            )
        ]}

    def create(
        self,
        actor: ActorContext,
        project_id: str,
        *,
        name: str,
        value: str,
        idempotency_key: str,
        description: str = "",
        metadata: Mapping[str, object] | None = None,
        expires_at: datetime | None = None,
    ) -> dict[str, object]:
        """创建项目 Secret：宿主 claim 密文后写入元数据（幂等）。

        Args:
            actor: 操作者上下文，必须为项目管理员。
            project_id: 项目 UUID。
            name: Secret 名称（1-160 位安全字符）。
            value: 明文值，仅送宿主 claim，不落库。
            idempotency_key: 幂等键（8-128 位），重复提交返回同一结果。
            description: 描述（截断至 500 字符）。
            metadata: 附加元数据字典。
            expires_at: 过期时间；None 表示永不过期。

        Returns:
            Secret 元数据响应字典。

        Raises:
            ValidationError: 参数非法或宿主 claim 身份不匹配。
            Conflict: 名称或幂等键已被不同请求占用。
        """
        self._require_admin(actor, project_id)
        return self._create_claimed(
            actor,
            project_id,
            name=name,
            value=value,
            idempotency_key=idempotency_key,
            description=description,
            metadata=metadata,
            expires_at=expires_at,
        )

    def _create_claimed(
        self,
        actor: ActorContext,
        project_id: str,
        *,
        name: str,
        value: str,
        idempotency_key: str,
        description: str,
        metadata: Mapping[str, object] | None,
        expires_at: datetime | None,
    ) -> dict[str, object]:
        """执行带宿主 claim 的创建：先 claim 密文，再落元数据，失败回收 claim。"""
        normalized_name = _name(name)
        if type(value) is not str or not value:
            raise ValidationError("Secret 值不能为空")
        key = str(idempotency_key or "").strip()
        if not 8 <= len(key) <= 128:
            raise ValidationError("idempotency_key 长度必须在 8 到 128 之间")
        normalized_metadata = dict(metadata or {})
        namespace = _namespace(project_id)
        claim_token = _host_claim_token(key)
        try:
            claimed = _claim(self.__dependencies.claim(
                namespace,
                normalized_name,
                value,
                claim_token,
                metadata={**normalized_metadata, "project_id": project_id, "name": normalized_name},
                expires_at=expires_at,
            ))
        except PluginConflictError as exc:
            raise Conflict("Secret 名称或幂等键已被不同请求使用") from exc
        except ValueError as exc:
            raise ValidationError("Secret 值或宿主引用参数无效") from exc
        expected_ref = f"plugin-secret://training-core/{namespace}/{normalized_name}"
        if claimed.secret_ref != expected_ref or claimed.claim_token != claim_token:
            if claimed.created:
                self.__dependencies.delete_claim(
                    namespace, normalized_name, claimed.claim_token,
                    claimed.claim_id, claimed.claim_generation,
                )
            raise ValidationError("Secret Host claim 身份不匹配")
        try:
            row = self.__repository.create(ProjectSecretDraft(
                project_id=project_id,
                name=normalized_name,
                description=str(description or "")[:500],
                host_secret_ref=claimed.secret_ref,
                host_claim_token=claimed.claim_token,
                host_claim_id=claimed.claim_id,
                host_claim_generation=claimed.claim_generation,
                masked_value=claimed.masked_value,
                metadata=normalized_metadata,
                expires_at=expires_at,
                created_by_id=actor.user_id,
                idempotency_key=key,
            ))
        except Exception:
            if claimed.created:
                self.__dependencies.delete_claim(
                    namespace, normalized_name, claimed.claim_token,
                    claimed.claim_id, claimed.claim_generation,
                )
            raise
        if row.name != normalized_name or row.project_id != project_id:
            raise Conflict("Secret 幂等键已绑定不同项目或名称")
        if row.created:
            self.__dependencies.audit("training.secret.created", actor, project_id, normalized_name)
        return _response(row)

    def create_runtime(
        self,
        *,
        project_id: str,
        name: str,
        value: str,
        expires_at: datetime | None,
        actor_user_id: int,
        idempotency_key: str,
    ) -> str:
        """供 training-workspace 运行时以服务对象身份创建托管 Secret。

        Returns:
            规范化后的 Secret 名称。

        Raises:
            ValidationError: actor_user_id 非法或 claim 失败。
        """
        if type(actor_user_id) is not int or actor_user_id <= 0:
            raise ValidationError("actor_user_id 无效")
        self._require_project(project_id)
        actor = ActorContext(
            user_id=actor_user_id,
            username="workspace-runtime",
            service_caller_plugin_id="training-workspace",
            _is_service=True,
        )
        self._create_claimed(
            actor,
            project_id,
            name=name,
            value=value,
            idempotency_key=idempotency_key,
            description="Workspace runtime credential",
            metadata={"managed_by": "training-core.workspace"},
            expires_at=expires_at,
        )
        return _name(name)

    def update_metadata(
        self,
        actor: ActorContext,
        project_id: str,
        secret_id: str,
        *,
        description: str | None = None,
        metadata: Mapping[str, object] | None = None,
        expires_at: datetime | None | object = ...,
    ) -> dict[str, object]:
        """更新 Secret 的描述/元数据/过期时间（不可延长有效期）。

        expires_at 缺省（...）表示不修改；只能缩短或清空有效期，
        延长必须走 rotate。

        Raises:
            NotFound: Secret 不存在。
            Conflict: Secret 已吊销。
            ValidationError: expires_at 非法或试图延长有效期。
        """
        self._require_admin(actor, project_id)
        current = self.__repository.get_for_project(project_id, secret_id)
        if current is None:
            raise NotFound("Secret 不存在")
        if current.revoked_at is not None:
            raise Conflict("Secret 已吊销")
        changes: dict[str, object] = {"updated_by_id": actor.user_id}
        if description is not None:
            changes["description"] = str(description or "")[:500]
        if metadata is not None:
            changes["metadata_json"] = dict(metadata)
        if expires_at is not ...:
            if expires_at is not None and (type(expires_at) is not datetime or expires_at.tzinfo is None):
                raise ValidationError("expires_at 必须是时区时间")
            if current.expires_at is not None and (
                expires_at is None or expires_at > current.expires_at
            ):
                raise ValidationError("延长 Secret 有效期必须通过 rotate")
            changes["expires_at"] = expires_at
        if len(changes) == 1:
            return _response(current)
        updated = self.__repository.update(current, changes)
        self.__dependencies.audit("training.secret.updated", actor, project_id, current.name)
        return _response(updated)

    def rotate(
        self,
        actor: ActorContext,
        project_id: str,
        secret_id: str,
        *,
        value: str,
        idempotency_key: str,
        expires_at: datetime | None | object = ...,
    ) -> dict[str, object]:
        """轮换 Secret 值：claim 新密文、更新元数据并清理旧密文。

        物理 key 为 ``rotation-<sha256(secret_id:idempotency_key)>``，
        与新值一一对应；旧引用在更新成功后尽力删除（失败仅告警）。

        Raises:
            NotFound: Secret 不存在。
            Conflict: Secret 已吊销或幂等键被不同请求占用。
            ValidationError: 参数非法或宿主 claim 身份不匹配。
        """
        self._require_admin(actor, project_id)
        if type(value) is not str or not value:
            raise ValidationError("Secret 值不能为空")
        key = str(idempotency_key or "").strip()
        if not 8 <= len(key) <= 128:
            raise ValidationError("idempotency_key 长度必须在 8 到 128 之间")
        current = self.__repository.get_for_project(project_id, secret_id)
        if current is None:
            raise NotFound("Secret 不存在")
        if current.revoked_at is not None:
            raise Conflict("Secret 已吊销")
        new_expiry = current.expires_at if expires_at is ... else expires_at
        physical_key = "rotation-" + hashlib.sha256(
            f"{secret_id}:{key}".encode("utf-8")
        ).hexdigest()
        namespace = _namespace(project_id)
        claim_token = _host_claim_token(key)
        try:
            claimed = _claim(self.__dependencies.claim(
                namespace,
                physical_key,
                value,
                claim_token,
                metadata={**dict(current.metadata), "project_id": project_id, "name": current.name},
                expires_at=new_expiry,
            ))
        except PluginConflictError as exc:
            raise Conflict("Secret 轮换幂等键已被不同请求使用") from exc
        except ValueError as exc:
            raise ValidationError("Secret 值或宿主引用参数无效") from exc
        expected_ref = f"plugin-secret://training-core/{namespace}/{physical_key}"
        if claimed.secret_ref != expected_ref or claimed.claim_token != claim_token:
            if claimed.created:
                self.__dependencies.delete_claim(
                    namespace, physical_key, claimed.claim_token,
                    claimed.claim_id, claimed.claim_generation,
                )
            raise ValidationError("Secret 轮换 Host claim 身份不匹配")
        try:
            updated = self.__repository.update(current, {
                "host_secret_ref": claimed.secret_ref,
                "host_claim_token": claimed.claim_token,
                "host_claim_id": claimed.claim_id,
                "host_claim_generation": claimed.claim_generation,
                "masked_value": claimed.masked_value,
                "expires_at": new_expiry,
                "revoked_at": None,
                "updated_by_id": actor.user_id,
            })
        except Exception:
            if claimed.created:
                self.__dependencies.delete_claim(
                    namespace, physical_key, claimed.claim_token,
                    claimed.claim_id, claimed.claim_generation,
                )
            raise
        old_namespace, old_key = _secret_location(current.host_secret_ref, project_id=project_id)
        if (old_namespace, old_key) != (namespace, physical_key):
            try:
                if (
                    current.host_claim_token and current.host_claim_id
                    and current.host_claim_generation > 0
                ):
                    self.__dependencies.delete_claim(
                        old_namespace, old_key, current.host_claim_token,
                        current.host_claim_id, current.host_claim_generation,
                    )
                else:
                    self.__dependencies.delete(old_namespace, old_key)
            except Exception as exc:
                Log.warning(f"[training-core/secrets] 旧 Secret 清理失败: {type(exc).__name__}")
        self.__dependencies.audit("training.secret.rotated", actor, project_id, current.name)
        return _response(updated)

    def delete(self, actor: ActorContext, project_id: str, secret_id: str) -> dict[str, object]:
        """吊销并删除 Secret：标记 revoked_at 后清理宿主密文（尽力而为）。"""
        self._require_admin(actor, project_id)
        current = self.__repository.get_for_project(project_id, secret_id)
        if current is None:
            raise NotFound("Secret 不存在")
        if current.revoked_at is not None:
            return {"deleted": False, "secret_id": secret_id}
        revoked = self.__repository.update(current, {
            "revoked_at": self.__dependencies.now(), "updated_by_id": actor.user_id,
        })
        namespace, key = _secret_location(revoked.host_secret_ref, project_id=project_id)
        try:
            if (
                revoked.host_claim_token and revoked.host_claim_id
                and revoked.host_claim_generation > 0
            ):
                self.__dependencies.delete_claim(
                    namespace, key, revoked.host_claim_token,
                    revoked.host_claim_id, revoked.host_claim_generation,
                )
            else:
                self.__dependencies.delete(namespace, key)
        except Exception as exc:
            Log.warning(f"[training-core/secrets] 已吊销 Secret 清理失败: {type(exc).__name__}")
        self.__dependencies.audit("training.secret.deleted", actor, project_id, current.name)
        return {"deleted": True, "secret_id": secret_id}

    def delete_runtime(self, *, project_id: str, name: str, actor_user_id: int) -> None:
        """供 training-workspace 运行时吊销其托管的运行时 Secret（幂等）。"""
        if type(actor_user_id) is not int or actor_user_id <= 0:
            raise ValidationError("actor_user_id 无效")
        self._require_project(project_id)
        current = self.__repository.get_by_name(project_id, _name(name))
        if current is None or current.revoked_at is not None:
            return
        actor = ActorContext(user_id=actor_user_id, username="workspace-runtime", is_superuser=True)
        self.delete(actor, project_id, current.id)

    def _resolve_value(self, row: ProjectSecretRecord) -> str:
        """经宿主能力解析单条记录的真实密文值。"""
        namespace, key = _secret_location(row.host_secret_ref, project_id=row.project_id)
        result = self.__dependencies.resolve(namespace, key)
        value = result.get("value") if isinstance(result, Mapping) else result.value
        if type(value) is not str or not value:
            raise ValidationError(f"Secret {row.name} 解析结果为空")
        return value

    def resolve_runtime_value(self, *, project_id: str, name: str) -> str:
        """供运行时按名称解析唯一有效 Secret 的明文值，并记录使用时间。"""
        self._require_project(project_id)
        normalized_name = _name(name)
        rows = self.__repository.active_by_names(
            project_id, (normalized_name,), now=self.__dependencies.now(),
        )
        if len(rows) != 1:
            raise NotFound("运行时 Secret 不存在或已失效")
        current = rows[0]
        value = self._resolve_value(current)
        self.__repository.update(current, {"last_used_at": self.__dependencies.now(), "updated_by_id": current.updated_by_id})
        return value

    def resolve_for_job(self, job_id: str, *, caller_plugin_id: str) -> dict[str, object]:
        """供受信任 Runner 解析任务全部 Secret 引用（直连 + 绑定）。

        仅 training-runner-docker / training-runner-venv 可调用；
        终态任务拒绝解析。返回项含环境变量名与明文值，另附脱敏值列表。

        Raises:
            IDORError: 调用方不是受信任 Runner。
            NotFound: 任务或任一 Secret 不存在/已吊销。
            Conflict: 任务处于终态。
        """
        if caller_plugin_id not in {"training-runner-docker", "training-runner-venv"}:
            raise IDORError("只有受信任 Runner 可解析任务 Secret")
        job = self.__repository.get_job(job_id)
        if job is None:
            raise NotFound("训练任务不存在")
        if job.state in {"completed", "failed", "cancelled", "preempted"}:
            raise Conflict("终态任务不能解析 Secret")
        actor = ActorContext(
            user_id=0, username=caller_plugin_id,
            service_caller_plugin_id=caller_plugin_id, _is_service=True,
        )
        direct_names = self.validate_refs(actor, job.project_id, job.secret_refs)
        bindings = self.validate_bindings(actor, job.project_id, job.secret_bindings)
        names = tuple(dict.fromkeys(
            direct_names + tuple(item["secret_ref"] for item in bindings)
        ))
        if not names:
            return {"items": [], "redaction_values": []}
        rows = self.__repository.active_by_names(
            job.project_id, names, now=self.__dependencies.now(),
        )
        rows_by_name = {row.name: row for row in rows}
        missing = [name for name in names if name not in rows_by_name]
        if missing:
            raise NotFound(f"Secret 不存在或已吊销: {', '.join(missing)}")
        values = {name: self._resolve_value(rows_by_name[name]) for name in names}
        used_at = self.__dependencies.now()
        for name in names:
            row = rows_by_name[name]
            self.__repository.update(row, {
                "last_used_at": used_at, "updated_by_id": row.updated_by_id,
            })
        self.__dependencies.audit("training.secret.used", actor, job.project_id, ",".join(names))
        items = [
            {"name": name, "env_name": name, "value": values[name]}
            for name in direct_names
        ]
        items.extend({
            "name": binding["secret_ref"],
            "env_name": binding["env_name"],
            "value": values[binding["secret_ref"]],
        } for binding in bindings)
        return {
            "items": items,
            "redaction_values": [values[name] for name in names],
            "used_at": used_at.isoformat(),
        }

    def validate_refs(
        self, actor: ActorContext, project_id: str, secret_refs: Sequence[str],
    ) -> tuple[str, ...]:
        """校验 Secret 名称列表全部有效（项目成员身份 + 存在且未吊销）。

        Returns:
            去重后的规范化名称元组。

        Raises:
            NotFound: 任一名称不存在或已吊销。
        """
        self._require_member(actor, project_id)
        names = tuple(dict.fromkeys(_name(item) for item in tuple(secret_refs or ())))
        if not names:
            return ()
        rows = self.__repository.active_by_names(
            project_id, names, now=self.__dependencies.now(),
        )
        found = {row.name for row in rows}
        missing = [name for name in names if name not in found]
        if missing:
            raise NotFound(f"Secret 不存在或已吊销: {', '.join(missing)}")
        return names

    def validate_bindings(
        self, actor: ActorContext, project_id: str, secret_bindings: object,
    ) -> tuple[dict[str, str], ...]:
        """校验 Secret→环境变量绑定：字段、环境变量名合法性、保留前缀与重复。

        Returns:
            规范化后的绑定元组（仅 env_name 与 secret_ref 两键）。

        Raises:
            ValidationError: 元素字段非法、环境变量名不合法/重复或占用平台保留前缀。
        """
        normalized: list[dict[str, str]] = []
        env_names: set[str] = set()
        secret_names: list[str] = []
        for raw in tuple(secret_bindings or ()):
            if not isinstance(raw, Mapping) or set(raw) != {"env_name", "secret_ref"}:
                raise ValidationError("secret_bindings 元素字段无效")
            env_name = str(raw["env_name"] or "").strip()
            secret_name = _name(raw["secret_ref"])
            if not _ENV_NAME_RE.fullmatch(env_name) or env_name in env_names:
                raise ValidationError("secret_bindings.env_name 非法或重复")
            if JobEnvNamespace.is_platform_owned(env_name):
                raise ValidationError(
                    f"Secret 不能绑定到系统保留前缀 {JobEnvNamespace.RESERVED_PREFIX} 的环境变量: {env_name}"
                )
            env_names.add(env_name)
            secret_names.append(secret_name)
            normalized.append({"env_name": env_name, "secret_ref": secret_name})
        if secret_names:
            self.validate_refs(actor, project_id, tuple(secret_names))
        return tuple(normalized)

    @staticmethod
    def reject_sensitive_env_vars(env_vars: Mapping[str, object]) -> None:
        """拒绝在 env_vars 中出现疑似凭据的环境变量名（须改用 Secret 引用）。"""
        for key in dict(env_vars or {}):
            if _SENSITIVE_ENV_KEY_RE.search(str(key or "")):
                raise ValidationError(
                    f"敏感环境变量 {key} 必须通过项目 Secret 引用，不能写入 env_vars"
                )


__all__ = ("ProjectSecretDependencies", "ProjectSecretV3Service", "SecretClaim")
