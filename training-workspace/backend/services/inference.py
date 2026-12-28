"""Workspace 受管推理与受控扩展的控制面服务。

本服务故意没有 HTTP client：Django 只签发/记录控制面事实，实际模型流量由
运行时 Broker 持有短期能力凭据后转发。这样流式推理不会占住 Panel 请求线程。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from hashlib import sha256
from typing import Callable, Mapping
from uuid import UUID
import re

from ..dtos import ActorContext
from ..exceptions import (
    WorkspaceConflictError,
    WorkspaceForbidden,
    WorkspaceNotFound,
    WorkspaceProtocolError,
    WorkspaceValidationError,
)
from .inference_contract import ExtensionArtifactSpec, parse_extension_artifact, parse_inference_provider


_EXTENSION_POLICY_MODES = frozenset({"default", "allow", "deny"})


def _uuid(value: object, field: str) -> str:
    """校验字段值是规范形式的 UUID 字符串。

    Args:
        value: 待校验的值。
        field: 字段名，用于错误信息定位。

    Returns:
        规范形式的 UUID 字符串。

    Raises:
        WorkspaceValidationError: 值非字符串、不是 UUID 或未采用规范形式时抛出。
    """
    if type(value) is not str:
        raise WorkspaceValidationError(f"{field} is invalid")
    try:
        normalized = str(UUID(value))
    except (TypeError, ValueError, AttributeError) as error:
        raise WorkspaceValidationError(f"{field} is invalid") from error
    if normalized != value:
        raise WorkspaceValidationError(f"{field} is invalid")
    return normalized


def _idempotency_key(value: object) -> str:
    """校验幂等键是长度有界的非空字符串。"""
    if type(value) is not str or not 1 <= len(value) <= 160:
        raise WorkspaceValidationError("idempotency_key is invalid")
    return value


def _model_id(value: object) -> str:
    """校验模型标识无空白与控制字符且长度有界。"""
    if type(value) is not str or not value or len(value) > 128:
        raise WorkspaceValidationError("model_id is invalid")
    if any(character.isspace() or ord(character) < 33 for character in value):
        raise WorkspaceValidationError("model_id is invalid")
    return value


def _api_key(value: object) -> str:
    """校验 API 密钥是长度有界且无首尾空白的字符串。"""
    if type(value) is not str or not 8 <= len(value) <= 2048 or value != value.strip():
        raise WorkspaceValidationError("api_key is invalid")
    return value


def _extension_source(value: object) -> tuple[str, str, str]:
    """校验扩展来源记录的名称、制品前缀与公钥引用。

    Args:
        value: 待校验的来源映射，字段集合必须完全匹配。

    Returns:
        (名称, 去尾斜杠的制品前缀, 公钥 SecretRef) 三元组。

    Raises:
        WorkspaceValidationError: 字段集合、名称形态、前缀或公钥引用非法时抛出。
    """
    if not isinstance(value, Mapping) or set(value) != {"name", "artifact_prefix", "public_key_ref"}:
        raise WorkspaceValidationError("extension source fields are invalid")
    name, prefix, key_ref = value["name"], value["artifact_prefix"], value["public_key_ref"]
    if type(name) is not str or re.fullmatch(r"[a-z][a-z0-9-]{1,62}", name) is None:
        raise WorkspaceValidationError("extension source name is invalid")
    if type(prefix) is not str or not prefix.startswith("minio-object://training-workspace/") or len(prefix) > 480 or any(token in prefix for token in ("?", "#", "..")):
        raise WorkspaceValidationError("extension source artifact_prefix is invalid")
    if type(key_ref) is not str or not key_ref.startswith("plugin-secret://training-workspace/") or len(key_ref) > 500:
        raise WorkspaceValidationError("extension source public_key_ref is invalid")
    return name, prefix.rstrip("/"), key_ref


def _admin(actor: ActorContext) -> None:
    """要求操作者是系统超级管理员。

    Raises:
        WorkspaceForbidden: 操作者不是超级管理员时抛出。
    """
    if not actor.is_superuser:
        raise WorkspaceForbidden("system administrator is required")


class WorkspaceInferenceService:
    """工作区受管推理与受控扩展的控制面服务。"""

    __slots__ = ("__repository", "__store_secret", "__delete_secret", "__now", "__enqueue")

    def __init__(
        self,
        repository,
        *,
        store_secret: Callable[[str, str], str],
        delete_secret: Callable[[str], object],
        enqueue: Callable[[str, dict[str, object], str], None],
        now: Callable[[], datetime] | None = None,
    ) -> None:
        """注入仓储、Secret 存取、任务入队与时钟回调。

        Args:
            repository: 推理领域的仓储对象。
            store_secret: 写入密钥并返回 SecretRef 的回调。
            delete_secret: 删除密钥的回调。
            enqueue: 把任务投递到工作队列的回调。
            now: 返回当前时间的可调用对象，缺省取 UTC 当前时间。
        """
        self.__repository = repository
        self.__store_secret = store_secret
        self.__delete_secret = delete_secret
        self.__enqueue = enqueue
        self.__now = now or (lambda: datetime.now(timezone.utc))

    def create_provider(self, actor: ActorContext, *, value: object, idempotency_key: object) -> dict[str, object]:
        """登记一个推理提供方，初始状态为 disabled。

        Args:
            actor: 操作者上下文，必须是系统管理员。
            value: 提供方描述映射。
            idempotency_key: 幂等键。

        Returns:
            创建的提供方记录。

        Raises:
            WorkspaceForbidden: 操作者不是管理员时抛出。
            WorkspaceValidationError: 描述或幂等键非法时抛出。
        """
        _admin(actor)
        try:
            spec = parse_inference_provider(value)
        except ValueError as error:
            raise WorkspaceValidationError(str(error)) from error
        key = _idempotency_key(idempotency_key)
        return self.__repository.create_provider({
            "name": spec.name, "protocol": spec.protocol, "base_url": spec.base_url,
            "egress_policy": spec.egress_policy, "state": "disabled",
            "timeout_seconds": spec.timeout_seconds, "max_concurrency": spec.max_concurrency,
            "max_request_bytes": spec.max_request_bytes, "max_response_bytes": spec.max_response_bytes,
            "max_stream_seconds": spec.max_stream_seconds, "models_json": list(spec.models),
            "pricing_json": dict(spec.pricing),
        }, key)

    def list_providers(self, actor: ActorContext) -> tuple[dict[str, object], ...]:
        """列出推理提供方；非管理员只能看到已启用的条目。"""
        return self.__repository.list_providers(active_only=not actor.is_superuser)

    def list_sessions(self, actor: ActorContext, *, workspace: Mapping[str, object]) -> tuple[dict[str, object], ...]:
        """列出某工作区的推理会话，非管理员须为工作区所有者。"""
        if workspace.get("owner_user_id") != actor.user_id and not actor.is_superuser:
            raise WorkspaceForbidden("workspace access denied")
        return self.__repository.list_sessions(
            workspace_id=_uuid(workspace.get("id"), "workspace_id"),
            owner_user_id=None if actor.is_superuser else actor.user_id,
        )

    def list_usage(self, actor: ActorContext, *, workspace: Mapping[str, object]) -> tuple[dict[str, object], ...]:
        """列出某工作区的推理用量记录，非管理员须为工作区所有者。"""
        if workspace.get("owner_user_id") != actor.user_id and not actor.is_superuser:
            raise WorkspaceForbidden("workspace access denied")
        return self.__repository.list_usage(
            workspace_id=_uuid(workspace.get("id"), "workspace_id"),
            owner_user_id=None if actor.is_superuser else actor.user_id,
        )

    def list_all_sessions(self, actor: ActorContext) -> tuple[dict[str, object], ...]:
        """跨工作区列出全部推理会话，仅限管理员。"""
        _admin(actor)
        return self.__repository.list_all_sessions()

    def list_all_usage(self, actor: ActorContext) -> tuple[dict[str, object], ...]:
        """跨工作区列出全部推理用量，仅限管理员。"""
        _admin(actor)
        return self.__repository.list_all_usage()

    def list_installations(self, actor: ActorContext, *, workspace: Mapping[str, object]) -> tuple[dict[str, object], ...]:
        """列出某工作区的扩展安装记录，非管理员须为工作区所有者。"""
        if workspace.get("owner_user_id") != actor.user_id and not actor.is_superuser:
            raise WorkspaceForbidden("workspace access denied")
        return self.__repository.list_installations(workspace_id=_uuid(workspace.get("id"), "workspace_id"))

    def update_provider(self, actor: ActorContext, *, provider_id: object, value: object, state: object, expected_version: object) -> dict[str, object]:
        """按乐观版本号更新提供方配置与启用状态。

        Args:
            actor: 操作者上下文，必须是系统管理员。
            provider_id: 提供方标识。
            value: 新的提供方描述映射。
            state: 目标状态，取 disabled 或 active。
            expected_version: 期望的当前版本号。

        Returns:
            更新后的提供方记录。

        Raises:
            WorkspaceForbidden: 操作者不是管理员时抛出。
            WorkspaceValidationError: 标识、版本号、描述或状态非法时抛出。
            WorkspaceNotFound: 提供方不存在时抛出。
            WorkspaceConflictError: 版本号不匹配导致并发冲突时抛出。
        """
        _admin(actor)
        normalized_id = _uuid(provider_id, "provider_id")
        if type(expected_version) is not int or expected_version < 1:
            raise WorkspaceValidationError("expected_version is invalid")
        try:
            spec = parse_inference_provider(value)
        except ValueError as error:
            raise WorkspaceValidationError(str(error)) from error
        if state not in {"disabled", "active"}:
            raise WorkspaceValidationError("provider state is invalid")
        try:
            return self.__repository.update_provider(normalized_id, {
                "name": spec.name, "protocol": spec.protocol, "base_url": spec.base_url,
                "egress_policy": spec.egress_policy, "timeout_seconds": spec.timeout_seconds,
                "max_concurrency": spec.max_concurrency, "max_request_bytes": spec.max_request_bytes,
                "max_response_bytes": spec.max_response_bytes, "max_stream_seconds": spec.max_stream_seconds,
                "models_json": list(spec.models), "pricing_json": dict(spec.pricing), "state": state,
            }, expected_version)
        except LookupError as error:
            raise WorkspaceNotFound("inference provider not found") from error
        except RuntimeError as error:
            raise WorkspaceConflictError("inference provider changed") from error

    def save_credential(self, actor: ActorContext, *, provider_id: object, api_key: object, idempotency_key: object, platform: bool) -> dict[str, object]:
        """为提供方保存 API 密钥，平台密钥需管理员权限。

        Args:
            actor: 操作者上下文；platform 为 True 时必须是管理员。
            provider_id: 提供方标识。
            api_key: 待保存的密钥明文，只经 SecretPort 落库。
            idempotency_key: 幂等键，决定 SecretRef 的可审计命名。
            platform: 为 True 时登记为公司平台密钥，否则登记为个人 BYOK。

        Returns:
            凭据元数据，已剔除 secret_ref 字段。

        Raises:
            WorkspaceForbidden: 平台密钥且操作者不是管理员时抛出。
            WorkspaceValidationError: 标识、幂等键或密钥形态非法时抛出。
            WorkspaceConflictError: 幂等键命中但归属不一致时抛出。
        """
        normalized_provider = _uuid(provider_id, "provider_id")
        key = _idempotency_key(idempotency_key)
        if platform:
            _admin(actor)
            owner_kind, owner_user_id = "platform", None
        else:
            owner_kind, owner_user_id = "user", actor.user_id
        existing = self.__repository.get_credential_by_idempotency(key)
        if existing is not None:
            if (
                existing.get("provider_id") != normalized_provider
                or existing.get("owner_kind") != owner_kind
                or existing.get("owner_user_id") != owner_user_id
            ):
                raise WorkspaceConflictError("inference credential idempotency conflict")
            existing.pop("secret_ref", None)
            return existing
        secret_ref = self.__store_secret(
            # SecretPort 的键是单一标识符而非路径。这里把归属信息保留在键里
            # 以便审计，同时只使用宿主托管 SecretPort 可接受的字符。
            f"inference.{owner_kind}.{normalized_provider}.{sha256(key.encode()).hexdigest()[:24]}",
            _api_key(api_key),
        )
        if type(secret_ref) is not str or not secret_ref.startswith("plugin-secret://training-workspace/"):
            raise WorkspaceValidationError("inference credential SecretRef is invalid")
        try:
            result = self.__repository.create_credential({
                "provider_id": normalized_provider, "owner_kind": owner_kind, "owner_user_id": owner_user_id,
                "secret_ref": secret_ref, "state": "active", "key_version": 1,
            }, key)
        except Exception:
            self.__delete_secret(secret_ref)
            raise
        result.pop("secret_ref", None)
        return result

    def add_pool_member(self, actor: ActorContext, *, provider_id: object, credential_id: object, priority: object, max_concurrency: object, rpm_limit: object, tpm_limit: object, idempotency_key: object) -> dict[str, object]:
        """把一条平台凭据编入提供方的调度池并设定限额。

        Args:
            actor: 操作者上下文，必须是系统管理员。
            provider_id: 提供方标识。
            credential_id: 平台凭据标识。
            priority: 调度优先级。
            max_concurrency: 该成员的最大并发数。
            rpm_limit: 每分钟请求数上限。
            tpm_limit: 每分钟 token 数上限。
            idempotency_key: 幂等键。

        Returns:
            创建的池成员记录。

        Raises:
            WorkspaceForbidden: 操作者不是管理员时抛出。
            WorkspaceValidationError: 限额、标识非法或凭据不是启用的平台凭据时抛出。
        """
        _admin(actor)
        if any(type(item) is not int or item < 0 for item in (priority, rpm_limit, tpm_limit)) or type(max_concurrency) is not int or max_concurrency < 1:
            raise WorkspaceValidationError("pool limits are invalid")
        provider = _uuid(provider_id, "provider_id")
        credential = _uuid(credential_id, "credential_id")
        rows = self.__repository.list_credentials(provider_id=provider, owner_user_id=None, platform_only=True)
        if not any(item["id"] == credential and item.get("state") == "active" for item in rows):
            raise WorkspaceValidationError("pool credential must be an active platform credential")
        return self.__repository.create_pool_member({
            "provider_id": provider, "credential_id": credential, "priority": priority,
            "max_concurrency": max_concurrency, "rpm_limit": rpm_limit, "tpm_limit": tpm_limit,
            "state": "active",
        }, _idempotency_key(idempotency_key))

    def open_session(self, actor: ActorContext, *, workspace: Mapping[str, object], provider_id: object, credential_source: object, model_id: object, idempotency_key: object) -> dict[str, object]:
        """为工作区开启一个推理会话并绑定具体凭据。

        Args:
            actor: 操作者上下文，须为工作区所有者或管理员。
            workspace: 工作区记录。
            provider_id: 提供方标识。
            credential_source: 凭据来源，取 platform 或 user。
            model_id: 模型标识。
            idempotency_key: 幂等键。

        Returns:
            会话记录，附 pool_member_id 字段。

        Raises:
            WorkspaceForbidden: 工作区访问被拒时抛出。
            WorkspaceValidationError: 来源、标识或模型非法时抛出。
            WorkspaceConflictError: 提供方或模型不可用、无可用凭据时抛出。
        """
        provider = _uuid(provider_id, "provider_id")
        model = _model_id(model_id)
        if credential_source not in {"platform", "user"}:
            raise WorkspaceValidationError("credential_source is invalid")
        workspace_id = _uuid(workspace.get("id"), "workspace_id")
        project_id = _uuid(workspace.get("project_id"), "project_id")
        if workspace.get("owner_user_id") != actor.user_id and not actor.is_superuser:
            raise WorkspaceForbidden("workspace access denied")
        provider_record = self.__repository.get_provider(provider)
        if (
            provider_record is None
            or provider_record.get("state") != "active"
            or model not in provider_record.get("models_json", [])
        ):
            raise WorkspaceConflictError("inference provider or model is unavailable")
        if credential_source == "user":
            candidates = self.__repository.list_credentials(provider_id=provider, owner_user_id=actor.user_id, platform_only=False)
            candidates = tuple(item for item in candidates if self.__credential_is_available(item, "user", actor.user_id))
            pool_member_id = None
        else:
            candidates = self.__repository.list_credentials(provider_id=provider, owner_user_id=None, platform_only=True)
            candidates = tuple(item for item in candidates if self.__credential_is_available(item, "platform", None))
            pool = self.__repository.list_pool_members(provider)
            active_pool = tuple(item for item in pool if self.__pool_member_is_available(item) and item.get("credential_id") in {candidate["id"] for candidate in candidates})
            if not active_pool:
                raise WorkspaceConflictError("no active platform inference credential")
            selected = active_pool[0]
            pool_member_id = selected["id"]
            candidates = tuple(item for item in candidates if item["id"] == selected["credential_id"])
        if not candidates:
            raise WorkspaceConflictError("no active inference credential")
        credential = candidates[-1]
        session = self.__repository.create_session({
            "workspace_id": workspace_id, "project_id": project_id, "owner_user_id": actor.user_id,
            "provider_id": provider, "credential_id": credential["id"],
            "credential_source": credential_source, "model_id": model, "state": "active",
        }, _idempotency_key(idempotency_key))
        session["pool_member_id"] = pool_member_id
        return session

    def enqueue_run(self, actor: ActorContext, *, session: Mapping[str, object], request_hash: object, idempotency_key: object) -> dict[str, object]:
        """预留一次运行槽位并投递派发任务。

        Args:
            actor: 操作者上下文，须为会话所有者或管理员。
            session: 会话记录。
            request_hash: 请求内容的 64 位十六进制摘要。
            idempotency_key: 幂等键。

        Returns:
            预留的运行记录。

        Raises:
            WorkspaceForbidden: 会话访问被拒时抛出。
            WorkspaceValidationError: 请求摘要或幂等键非法时抛出。
        """
        if session.get("owner_user_id") != actor.user_id and not actor.is_superuser:
            raise WorkspaceForbidden("inference session access denied")
        if type(request_hash) is not str or len(request_hash) != 64 or any(c not in "0123456789abcdef" for c in request_hash):
            raise WorkspaceValidationError("request_hash is invalid")
        run = self.__reserve_session_run(
            actor=actor, session=session, request_hash=request_hash,
            idempotency_key=idempotency_key,
        )
        self.__enqueue("training_workspace.inference.dispatch", {"run_id": run["id"]}, f"inference-run:{run['id']}")
        return run

    def admit_run(
        self,
        actor: ActorContext,
        *,
        workspace: Mapping[str, object],
        protocol: object,
        model_id: object,
        request_hash: object,
        idempotency_key: object,
    ) -> dict[str, object]:
        """为 Broker 签发一次性 admission。

        工作区默认使用管理员统一配置的平台池。用户保存个人 BYOK 后，必须先
        通过工作区会话 API 显式选择 ``user``；已选择的来源不可用时会失败，
        绝不静默切换到另一来源。

        Args:
            actor: 操作者上下文，须为工作区所有者或管理员。
            workspace: 工作区记录。
            protocol: 推理协议标识。
            model_id: 模型标识。
            request_hash: 请求内容的 64 位十六进制摘要。
            idempotency_key: 幂等键。

        Returns:
            供 Broker 使用的 admission 载荷，含短期过期的 SecretRef 与限额。

        Raises:
            WorkspaceForbidden: 工作区访问被拒时抛出。
            WorkspaceValidationError: 协议、模型、请求摘要或幂等键非法时抛出。
            WorkspaceConflictError: 提供方或模型不可用、凭据来源不可用或
                无可用平台/个人凭据时抛出。
            WorkspaceProtocolError: 凭据 SecretRef 形态非法时抛出。
        """
        if workspace.get("owner_user_id") != actor.user_id and not actor.is_superuser:
            raise WorkspaceForbidden("workspace access denied")
        model = _model_id(model_id)
        if protocol not in {"openai_chat", "openai_responses", "anthropic_messages"}:
            raise WorkspaceValidationError("inference protocol is invalid")
        active = tuple(
            item for item in self.__repository.list_providers(active_only=True)
            if item.get("protocol") == protocol and model in item.get("models_json", [])
        )
        if len(active) != 1:
            raise WorkspaceConflictError("inference provider or model is unavailable")
        provider = active[0]
        workspace_id = _uuid(workspace.get("id"), "workspace_id")
        existing = self.__repository.active_session(
            workspace_id=workspace_id, owner_user_id=actor.user_id,
            provider_id=str(provider["id"]), model_id=model, credential_source=None,
        )
        credential_source = str(existing.get("credential_source")) if existing is not None else "platform"
        if credential_source not in {"platform", "user"}:
            raise WorkspaceConflictError("inference session source is unavailable")
        session = existing or self.open_session(
            actor, workspace=workspace, provider_id=provider["id"],
            credential_source=credential_source, model_id=model,
            idempotency_key=(
                f"inference-{credential_source}-session:{workspace_id}:{provider['id']}:"
                f"{sha256(model.encode()).hexdigest()[:24]}"
            ),
        )
        if existing is not None and credential_source == "platform":
            pool = self.__repository.list_pool_members(str(provider["id"]))
            credentials = self.__repository.list_credentials(
                provider_id=str(provider["id"]), owner_user_id=None, platform_only=True,
            )
            available = {
                item["id"]: item for item in credentials
                if self.__credential_is_available(item, "platform", None)
            }
            selected = next(
                (
                    item for item in pool
                    if self.__pool_member_is_available(item)
                    and item.get("credential_id") == session.get("credential_id")
                    and item.get("credential_id") in available
                ),
                None,
            )
            if selected is None:
                raise WorkspaceConflictError("no active platform inference credential")
            session = {**session, "pool_member_id": selected["id"]}
        elif existing is not None:
            credentials = tuple(
                item for item in self.__repository.list_credentials(
                    provider_id=str(provider["id"]), owner_user_id=actor.user_id,
                    platform_only=False,
                )
                if self.__credential_is_available(item, "user", actor.user_id)
            )
            if not credentials:
                raise WorkspaceConflictError("selected user inference credential is unavailable")
            credential = credentials[-1]
            if session.get("credential_id") != credential.get("id"):
                try:
                    session = self.__repository.update_session(
                        str(session["id"]),
                        {"credential_id": credential["id"], "last_activity_at": self.__now()},
                        int(session["version"]),
                    )
                except RuntimeError as error:
                    raise WorkspaceConflictError("inference session changed") from error
        run = self.__reserve_session_run(
            actor=actor, session=session, request_hash=request_hash,
            idempotency_key=idempotency_key,
        )
        credential = next(
            item for item in self.__repository.list_credentials(
                provider_id=str(provider["id"]),
                owner_user_id=(actor.user_id if credential_source == "user" else None),
                platform_only=(credential_source == "platform"),
            ) if item.get("id") == session.get("credential_id")
        )
        credential_ref = credential.get("secret_ref")
        if (
            type(credential_ref) is not str
            or not credential_ref.startswith("plugin-secret://training-workspace/workspace-inference/")
        ):
            raise WorkspaceProtocolError("inference credential SecretRef is invalid")
        payload = {
            "run_id": run["id"], "provider_id": provider["id"],
            "credential_source": credential_source,
            "protocol": provider["protocol"], "base_url": provider["base_url"],
            "egress_policy": provider["egress_policy"],
            "model_id": model,
            # 直接转发宿主创建出的 SecretRef。若改用幂等键重新构造，会静默
            # 偏离 SecretPort 的键语法规则，同时破坏平台密钥与个人 BYOK。
            "credential_ref": credential_ref,
            "max_request_bytes": provider["max_request_bytes"],
            "max_response_bytes": provider["max_response_bytes"],
            "max_stream_seconds": provider["max_stream_seconds"],
            "expires_at": (self.__now().replace(microsecond=0) + timedelta(seconds=120)).isoformat(),
        }
        # 中转模式（可选）：provider 的 pricing_json 配置了
        # `relay_provider_key`（指向宿主 LLMProvider）时，admission 改发
        # 宿主中转——上游凭据明文不出宿主。中转地址由宿主系统服务签发票据
        # 时下发（LLM_RELAY_BASE_URL），这里只声明意图；未配置
        # relay_provider_key 时保持直连行为，插件测试不受影响。
        pricing = provider.get("pricing_json")
        relay_key = ""
        if isinstance(pricing, Mapping):
            relay_key = str(pricing.get("relay_provider_key") or "").strip()
        if relay_key:
            payload["relay_provider_key"] = relay_key
        return payload

    def __credential_is_available(
        self,
        credential: Mapping[str, object],
        owner_kind: str,
        owner_user_id: int | None,
    ) -> bool:
        """判断凭据归属匹配、状态启用且尚未过期。"""
        if credential.get("owner_kind") != owner_kind or credential.get("owner_user_id") != owner_user_id:
            return False
        if credential.get("state") != "active" or credential.get("revoked_at") is not None:
            return False
        expires_at = credential.get("expires_at")
        return not isinstance(expires_at, datetime) or expires_at > self.__now()

    def __pool_member_is_available(self, member: Mapping[str, object]) -> bool:
        """判断池成员处于启用状态且冷却期已结束。"""
        if member.get("state") != "active":
            return False
        cooldown_until = member.get("cooldown_until")
        return not isinstance(cooldown_until, datetime) or cooldown_until <= self.__now()

    def admit_platform_run(
        self,
        actor: ActorContext,
        *,
        workspace: Mapping[str, object],
        protocol: object,
        model_id: object,
        request_hash: object,
        idempotency_key: object,
    ) -> dict[str, object]:
        """兼容旧内部调用；新 Broker 一律使用 ``admit_run``。

        Args:
            actor: 操作者上下文，须为工作区所有者或管理员。
            workspace: 工作区记录。
            protocol: 推理协议标识。
            model_id: 模型标识。
            request_hash: 请求内容的 64 位十六进制摘要。
            idempotency_key: 幂等键。

        Returns:
            供 Broker 使用的 admission 载荷。

        Raises:
            WorkspaceForbidden: 工作区访问被拒时抛出。
            WorkspaceValidationError: 协议、模型、请求摘要或幂等键非法时抛出。
            WorkspaceConflictError: 提供方或凭据不可用时抛出。
            WorkspaceProtocolError: 凭据 SecretRef 形态非法时抛出。
        """
        return self.admit_run(
            actor, workspace=workspace, protocol=protocol, model_id=model_id,
            request_hash=request_hash, idempotency_key=idempotency_key,
        )

    def settle_admitted_run(self, *, run_id: object, usage: object, outcome: object) -> dict[str, object]:
        """按运行标识结算用量与结局。

        Args:
            run_id: 运行标识。
            usage: 用量映射。
            outcome: 结局标识，取 completed、timeout、client_disconnect、
                upstream_error、response_limit 或 usage_invalid。

        Returns:
            结算后的运行记录。

        Raises:
            WorkspaceValidationError: 用量或结局非法时抛出。
            WorkspaceNotFound: 运行不存在时抛出。
        """
        normalized_run = _uuid(run_id, "run_id")
        if not isinstance(usage, Mapping):
            raise WorkspaceValidationError("inference usage is invalid")
        normalized_usage = {str(key): value for key, value in usage.items()}
        if outcome not in {"completed", "timeout", "client_disconnect", "upstream_error", "response_limit", "usage_invalid"}:
            raise WorkspaceValidationError("inference outcome is invalid")
        try:
            return self.__repository.settle_run(
                run_id=normalized_run, usage=normalized_usage, outcome=outcome,
                now=self.__now(),
            )
        except LookupError as error:
            raise WorkspaceNotFound("inference run not found") from error

    def settle_capability_run(
        self,
        actor: ActorContext,
        *,
        workspace_id: object,
        run_id: object,
        usage: object,
        outcome: object,
    ) -> dict[str, object]:
        """按最终用户身份结算运行，先校验工作区与所有者归属。

        Args:
            actor: 操作者上下文，须为运行所有者。
            workspace_id: 工作区标识。
            run_id: 运行标识。
            usage: 用量映射。
            outcome: 结局标识。

        Returns:
            结算后的运行记录。

        Raises:
            WorkspaceNotFound: 运行不存在时抛出。
            WorkspaceForbidden: 工作区或所有者不匹配时抛出。
            WorkspaceValidationError: 用量或结局非法时抛出。
        """
        normalized_workspace = _uuid(workspace_id, "workspace_id")
        normalized_run = _uuid(run_id, "run_id")
        try:
            run, _reservation = self.__repository.run_with_reservation(normalized_run)
        except LookupError as error:
            raise WorkspaceNotFound("inference run not found") from error
        if (
            run.get("workspace_id") != normalized_workspace
            or run.get("owner_user_id") != actor.user_id
        ):
            raise WorkspaceForbidden("inference run access denied")
        return self.settle_admitted_run(run_id=normalized_run, usage=usage, outcome=outcome)

    def settle_runtime_broker_run(
        self,
        *,
        workspace_id: object,
        run_id: object,
        usage: object,
        outcome: object,
    ) -> dict[str, object]:
        """结算仅接受已由 Runtime Agent 认证并绑定的 Broker 事件。

        Broker 私有 socket 已验证 peer UID、lease/fencing/nonce/deadline，Agent
        到 Panel 的运行时事件再经节点签名验证。因此结算不应持久化或重放
        Workspace capability；只需将已保留的 run 与可信 workspace binding
        交叉校验。

        Args:
            workspace_id: 工作区标识。
            run_id: 运行标识。
            usage: 用量映射。
            outcome: 结局标识。

        Returns:
            结算后的运行记录。

        Raises:
            WorkspaceNotFound: 运行不存在时抛出。
            WorkspaceForbidden: 运行所属工作区不匹配时抛出。
            WorkspaceValidationError: 用量或结局非法时抛出。
        """
        normalized_workspace = _uuid(workspace_id, "workspace_id")
        normalized_run = _uuid(run_id, "run_id")
        try:
            run, _reservation = self.__repository.run_with_reservation(normalized_run)
        except LookupError as error:
            raise WorkspaceNotFound("inference run not found") from error
        if run.get("workspace_id") != normalized_workspace:
            raise WorkspaceForbidden("inference run workspace differs")
        return self.settle_admitted_run(
            run_id=normalized_run,
            usage=usage,
            outcome=outcome,
        )

    def __reserve_session_run(
        self,
        *, actor: ActorContext, session: Mapping[str, object], request_hash: object,
        idempotency_key: object,
    ) -> dict[str, object]:
        """在会话下预留一次运行槽位，带租约与幂等键。

        Args:
            actor: 操作者上下文，须为会话所有者或管理员。
            session: 会话记录。
            request_hash: 请求内容的 64 位十六进制摘要。
            idempotency_key: 幂等键。

        Returns:
            预留的运行记录。

        Raises:
            WorkspaceForbidden: 会话访问被拒时抛出。
            WorkspaceValidationError: 请求摘要或幂等键非法时抛出。
            WorkspaceConflictError: 提供方不可用或队列已满时抛出。
        """
        if session.get("owner_user_id") != actor.user_id and not actor.is_superuser:
            raise WorkspaceForbidden("inference session access denied")
        if type(request_hash) is not str or len(request_hash) != 64 or any(c not in "0123456789abcdef" for c in request_hash):
            raise WorkspaceValidationError("request_hash is invalid")
        now = self.__now()
        pool_member_id = session.get("pool_member_id")
        try:
            run = self.__repository.reserve_run({
                "session_id": _uuid(session.get("id"), "session_id"), "workspace_id": _uuid(session.get("workspace_id"), "workspace_id"),
                "project_id": _uuid(session.get("project_id"), "project_id"), "owner_user_id": actor.user_id,
                "provider_id": _uuid(session.get("provider_id"), "provider_id"), "credential_id": _uuid(session.get("credential_id"), "credential_id"),
                "pool_member_id": _uuid(pool_member_id, "pool_member_id") if pool_member_id else None,
                "model_id": _model_id(session.get("model_id")), "state": "queued", "request_hash": request_hash,
                "idempotency_key": _idempotency_key(idempotency_key), "attempt": 1,
            }, now=now, lease_seconds=120)
        except LookupError as error:
            raise WorkspaceConflictError("inference provider is unavailable") from error
        except RuntimeError as error:
            raise WorkspaceConflictError("inference queue is full") from error
        return run

    def set_extension_policy(self, actor: ActorContext, *, project_id: object, extensions: object, idempotency_key: object) -> dict[str, object]:
        """写入项目级或全局扩展策略，并派发对账任务。

        Args:
            actor: 操作者上下文，必须是系统管理员。
            project_id: 项目标识；为 None 表示全局策略。
            extensions: 扩展策略条目，可为列表或按模式分组的映射。
            idempotency_key: 幂等键。

        Returns:
            写入后的策略记录。

        Raises:
            WorkspaceForbidden: 操作者不是管理员时抛出。
            WorkspaceValidationError: 项目标识、策略条目非法，或制品位置不在
                任何已启用来源之下时抛出。
        """
        _admin(actor)
        if project_id is not None:
            _uuid(project_id, "project_id")
        try:
            parsed = _policy_entries(extensions)
        except ValueError as error:
            raise WorkspaceValidationError(str(error)) from error
        active_prefixes = tuple(str(item["artifact_prefix"]).rstrip("/") for item in self.__repository.list_sources(active_only=True))
        # 策略不能凭空指定管理员已注册并签名来源之外的对象存储位置。
        if not active_prefixes or any(
            not any(
                item.artifact_ref.startswith(prefix + "/")
                and item.signature_ref.startswith(prefix + "/")
                for prefix in active_prefixes
            )
            for item, _mode in parsed
        ):
            raise WorkspaceValidationError("extension artifact is outside an active source")
        result = self.__repository.upsert_policy({
            "project_id": project_id, "revision": 1, "state": "active",
            "extensions_json": [dict(_artifact(item), mode=mode) for item, mode in parsed],
        }, _idempotency_key(idempotency_key))
        self.__enqueue(
            "training_workspace.extension.reconcile",
            {"policy_id": result["id"]},
            f"workspace-extension-policy:{result['id']}:{result['revision']}",
        )
        return result

    def create_extension_source(self, actor: ActorContext, *, value: object, idempotency_key: object) -> dict[str, object]:
        """注册一个受信的扩展来源（制品前缀与签名公钥引用）。

        Args:
            actor: 操作者上下文，必须是系统管理员。
            value: 来源描述映射。
            idempotency_key: 幂等键。

        Returns:
            创建的来源记录。

        Raises:
            WorkspaceForbidden: 操作者不是管理员时抛出。
            WorkspaceValidationError: 来源字段或幂等键非法时抛出。
        """
        _admin(actor)
        name, prefix, key_ref = _extension_source(value)
        return self.__repository.create_source({
            "name": name, "artifact_prefix": prefix, "public_key_ref": key_ref,
            "state": "active", "version": 1,
        }, _idempotency_key(idempotency_key))

    def list_extension_sources(self, actor: ActorContext) -> tuple[dict[str, object], ...]:
        """列出扩展来源的只读投影，不含制品位置与密钥引用。"""
        _admin(actor)
        summaries: list[dict[str, object]] = []
        for source in self.__repository.list_sources(active_only=False):
            name = source.get("name")
            state = source.get("state")
            version = source.get("version")
            if (
                type(name) is not str
                or type(state) is not str
                or type(version) is not int
            ):
                raise WorkspaceValidationError("extension source record is invalid")
            # 此端点是管理页面的只读投影：不把制品位置、SecretRef 或内部
            # UUID 送到浏览器。新源须由受控部署注册，不能由 HTTP 参数伪造。
            summaries.append({"name": name, "state": state, "version": version})
        return tuple(summaries)

    def list_pool_members(self, actor: ActorContext, *, provider_id: object) -> tuple[dict[str, object], ...]:
        """列出某提供方的调度池成员。"""
        _admin(actor)
        return self.__repository.list_pool_members(_uuid(provider_id, "provider_id"))

    def list_platform_credentials(
        self,
        actor: ActorContext,
        *,
        provider_id: object | None = None,
    ) -> tuple[dict[str, object], ...]:
        """返回可编入公司池的凭据元数据，绝不返回 SecretRef 或密钥。

        Args:
            actor: 操作者上下文，必须是系统管理员。
            provider_id: 可选的提供方过滤标识。

        Returns:
            已剔除 secret_ref 与 idempotency_key 的平台凭据元组。

        Raises:
            WorkspaceForbidden: 操作者不是管理员时抛出。
        """
        _admin(actor)
        normalized_provider = (
            None if provider_id is None else _uuid(provider_id, "provider_id")
        )
        result: list[dict[str, object]] = []
        for item in self.__repository.list_credentials(
            provider_id=normalized_provider,
            owner_user_id=None,
            platform_only=True,
        ):
            safe = dict(item)
            safe.pop("secret_ref", None)
            safe.pop("idempotency_key", None)
            result.append(safe)
        return tuple(result)

    def list_user_credentials(
        self,
        actor: ActorContext,
        *,
        provider_id: object | None = None,
    ) -> tuple[dict[str, object], ...]:
        """返回当前用户的个人 BYOK 凭据元数据，不含 SecretRef 与密钥。"""
        normalized_provider = None if provider_id is None else _uuid(provider_id, "provider_id")
        result: list[dict[str, object]] = []
        for item in self.__repository.list_credentials(
            provider_id=normalized_provider,
            owner_user_id=actor.user_id,
            platform_only=False,
        ):
            safe = dict(item)
            safe.pop("secret_ref", None)
            safe.pop("idempotency_key", None)
            result.append(safe)
        return tuple(result)

    def revoke_user_credential(self, actor: ActorContext, *, credential_id: object, expected_version: object) -> dict[str, object]:
        """撤销当前用户的个人凭据并清理其密钥。

        Args:
            actor: 操作者上下文，凭据必须属于该用户。
            credential_id: 凭据标识。
            expected_version: 期望的凭据版本号。

        Returns:
            已剔除 secret_ref 与 idempotency_key 的凭据元数据。

        Raises:
            WorkspaceValidationError: 标识或版本号非法时抛出。
            WorkspaceNotFound: 凭据不存在时抛出。
            WorkspaceConflictError: 版本号不匹配导致并发冲突时抛出。
        """
        credential = _uuid(credential_id, "credential_id")
        if type(expected_version) is not int or expected_version < 1:
            raise WorkspaceValidationError("credential version is invalid")
        current = next((item for item in self.__repository.list_credentials(provider_id=None, owner_user_id=actor.user_id, platform_only=False) if item.get("id") == credential), None)
        if current is None:
            raise WorkspaceNotFound("inference credential not found")
        result = current
        if current.get("state") == "active":
            try:
                result = self.__repository.update_credential(
                    credential,
                    {"state": "revoked", "revoked_at": self.__now()},
                    expected_version,
                )
            except RuntimeError as error:
                raise WorkspaceConflictError("inference credential changed") from error
        secret_ref = result.get("secret_ref")
        if isinstance(secret_ref, str) and secret_ref:
            # 保留 SecretRef 直到删除成功。这样数据库更新先成功而 SecretPort
            # 暂时不可用时，重复 DELETE 仍能安全重试，而不会形成不可清理的
            # 已撤销孤儿密钥。
            self.__delete_secret(secret_ref)
            try:
                result = self.__repository.update_credential(
                    credential,
                    {"secret_ref": ""},
                    int(result["version"]),
                )
            except RuntimeError:
                # Secret 已删除但 CAS 竞争只会留下不可用的引用；下一次幂等
                # DELETE 会再次尝试清理并收敛元数据。
                pass
        result = dict(result)
        result.pop("secret_ref", None)
        result.pop("idempotency_key", None)
        return result

    def list_extension_policies(self, actor: ActorContext) -> tuple[dict[str, object], ...]:
        """列出全部扩展策略记录。"""
        _admin(actor)
        return self.__repository.list_policies()

    def list_allowed_extensions(self, actor: ActorContext, *, project_id: object) -> tuple[dict[str, object], ...]:
        """列出项目实际可用的扩展，项目策略优先于全局策略。

        Args:
            actor: 操作者上下文。
            project_id: 项目标识。

        Returns:
            模式为 default 或 allow 的扩展描述元组；无策略时为空元组。
        """
        normalized_project = _uuid(project_id, "project_id")
        policies = self.__repository.list_policies()
        policy = next((item for item in policies if item.get("project_id") == normalized_project and item.get("state") == "active"), None)
        policy = policy or next((item for item in policies if item.get("project_id") is None and item.get("state") == "active"), None)
        if policy is None:
            return ()
        return tuple(
            dict(_artifact(descriptor), mode=mode)
            for descriptor, mode in _policy_entries(policy.get("extensions_json"))
            if mode in {"default", "allow"}
        )

    def request_extension(self, actor: ActorContext, *, workspace: Mapping[str, object], extension: object, idempotency_key: object) -> dict[str, object]:
        """按策略校验后登记一次扩展安装请求并派发对账任务。

        Args:
            actor: 操作者上下文，须为工作区所有者或管理员。
            workspace: 工作区记录。
            extension: 扩展制品描述映射。
            idempotency_key: 幂等键。

        Returns:
            创建的扩展安装记录。

        Raises:
            WorkspaceForbidden: 工作区访问被拒或扩展未被策略允许时抛出。
            WorkspaceValidationError: 制品描述或幂等键非法时抛出。
        """
        if workspace.get("owner_user_id") != actor.user_id and not actor.is_superuser:
            raise WorkspaceForbidden("workspace access denied")
        try:
            artifact = parse_extension_artifact(extension)
        except ValueError as error:
            raise WorkspaceValidationError(str(error)) from error
        project_id = _uuid(workspace.get("project_id"), "project_id")
        policies = self.__repository.list_policies()
        policy = next((item for item in policies if item.get("project_id") == project_id and item.get("state") == "active"), None)
        policy = policy or next((item for item in policies if item.get("project_id") is None and item.get("state") == "active"), None)
        policy_entries = () if policy is None else _policy_entries(policy.get("extensions_json"))
        selected_mode = next(
            (mode for descriptor, mode in policy_entries if _artifact(descriptor) == _artifact(artifact)),
            None,
        )
        if selected_mode not in {"default", "allow"}:
            raise WorkspaceForbidden("extension is not allowed by policy")
        result = self.__repository.create_installation({
            "workspace_id": _uuid(workspace.get("id"), "workspace_id"), "project_id": project_id,
            "requested_by_user_id": actor.user_id, "extension_id": artifact.extension_id,
            "version": artifact.version, "sha256": artifact.sha256, "artifact_ref": artifact.artifact_ref,
            "signature_ref": artifact.signature_ref,
            "policy_revision": policy["revision"], "state": "requested", "error_code": "",
            "version_lock": 1,
        }, _idempotency_key(idempotency_key))
        self.__enqueue(
            "training_workspace.extension.reconcile",
            {"installation_id": result["id"]},
            f"workspace-extension:{result['id']}:{result['version_lock']}",
        )
        return result


def _artifact(value: ExtensionArtifactSpec) -> dict[str, object]:
    """把制品描述符投影为可比较的字典，能力集合按序排列。"""
    return {"extension_id": value.extension_id, "version": value.version, "sha256": value.sha256, "artifact_ref": value.artifact_ref, "signature_ref": value.signature_ref, "capabilities": sorted(value.capabilities)}


def _policy_entries(value: object) -> tuple[tuple[ExtensionArtifactSpec, str], ...]:
    """把 default/allow/deny 三种 API 输入形态归一为显式的制品描述符。

    Args:
        value: 扩展策略条目，可为制品列表或按模式分组的映射。

    Returns:
        (制品描述符, 模式) 元组构成的有序元组；同一扩展 ID 重复时保留优先级
        更高的模式。

    Raises:
        ValueError: 条目结构、模式、制品描述或自相矛盾的重复条目非法时抛出。
    """
    grouped: list[tuple[object, str | None]]
    if isinstance(value, list):
        grouped = [(item, None) for item in value]
    elif isinstance(value, Mapping) and set(value) <= _EXTENSION_POLICY_MODES:
        grouped = []
        for mode in ("default", "allow", "deny"):
            items = value.get(mode, [])
            if not isinstance(items, list):
                raise ValueError("extensions are invalid")
            grouped.extend((item, mode) for item in items)
    else:
        raise ValueError("extensions are invalid")
    if len(grouped) > 96:
        raise ValueError("extensions are invalid")
    priority = {"default": 1, "allow": 2, "deny": 3}
    normalized: dict[str, tuple[ExtensionArtifactSpec, str]] = {}
    for raw, grouped_mode in grouped:
        if not isinstance(raw, Mapping):
            raise ValueError("extension artifact fields are invalid")
        descriptor = dict(raw)
        mode = descriptor.pop("mode", descriptor.pop("policy", grouped_mode or "default"))
        if mode not in _EXTENSION_POLICY_MODES:
            raise ValueError("extension policy mode is invalid")
        artifact = parse_extension_artifact(descriptor)
        previous = normalized.get(artifact.extension_id)
        if previous is not None:
            old_artifact, old_mode = previous
            if _artifact(old_artifact) != _artifact(artifact):
                raise ValueError("extension policy conflicts with itself")
            if priority[mode] <= priority[old_mode]:
                continue
        normalized[artifact.extension_id] = (artifact, mode)
    return tuple(normalized[key] for key in sorted(normalized))


__all__ = ("WorkspaceInferenceService",)
