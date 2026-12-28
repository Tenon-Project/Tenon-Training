"""training-cvat 连接管理服务。

负责项目成员鉴权、连接参数归一化校验、Token 的宿主 Secret 存储与
轮换清理、连接 CRUD、连通性测试及测试事实的乐观版本落库。
"""

from __future__ import annotations

import hashlib
import re
import uuid
from datetime import datetime, timezone

from src.plugin_sdk.errors import PluginConflictError, PluginNotFoundError
from src.plugin_sdk.runtime import get_context

from ..dtos import CvatConnectionConfig, CvatConnectionDTO, actor_plugin_payload
from ..exceptions import CvatConflict, CvatForbidden, CvatNotFound, CvatValidationError
from ..repositories import CvatConnectionRecord, CvatDataRepository
from .connection_url import normalize_base_url
from .cvat_client import CvatClient


_PLUGIN_ID = "training-cvat"
_PROJECT_API = "training.project.get"
_MAX_NAME_LENGTH = 160
_MAX_ORGANIZATION_LENGTH = 160
_TEST_STATUSES = frozenset({'never', 'connected', 'failed'})
_TEST_ERROR_CODE_RE = re.compile(r'^[a-z0-9_.-]{1,100}$')


def _normalize_uuid(value: object, field: str) -> str:
    """将字段值归一化为标准 UUID 字符串。

    Args:
        value: 待归一化的值。
        field: 字段名，用于错误提示。

    Returns:
        标准格式的 UUID 字符串。

    Raises:
        CvatValidationError: 值不是有效 UUID 时。
    """
    try:
        return str(uuid.UUID(str(value)))
    except (TypeError, ValueError, AttributeError) as exc:
        raise CvatValidationError(f"{field} 必须是有效 UUID") from exc


def _normalize_name(value: object) -> str:
    """校验并归一化连接名称（非空、无 NUL、限长）。"""
    if not isinstance(value, str) or not value.strip():
        raise CvatValidationError("name 不能为空")
    normalized = value.strip()
    if "\x00" in normalized or len(normalized) > _MAX_NAME_LENGTH:
        raise CvatValidationError(f"name 长度不能超过 {_MAX_NAME_LENGTH}")
    return normalized


def _normalize_base_url(value: object) -> str:
    """归一化 CVAT 服务地址，委托 connection_url.normalize_base_url。"""
    return normalize_base_url(value)


def _normalize_token(value: object) -> str:
    """校验并归一化 Token（非空、无控制字符、限长 4096）。"""
    if not isinstance(value, str) or not value.strip():
        raise CvatValidationError("token 不能为空")
    normalized = value.strip()
    if "\x00" in normalized or "\r" in normalized or "\n" in normalized or len(normalized) > 4096:
        raise CvatValidationError("token 格式非法")
    return normalized


def _normalize_organization_slug(value: object) -> str:
    """校验并归一化组织标识（None 视为空串，限长且无控制字符）。"""
    if value is None:
        return ""
    if not isinstance(value, str):
        raise CvatValidationError("organization_slug 必须是字符串")
    normalized = value.strip()
    if "\x00" in normalized or "\r" in normalized or "\n" in normalized:
        raise CvatValidationError("organization_slug 格式非法")
    if len(normalized) > _MAX_ORGANIZATION_LENGTH:
        raise CvatValidationError(f"organization_slug 长度不能超过 {_MAX_ORGANIZATION_LENGTH}")
    return normalized


def _normalize_enabled(value: object) -> bool:
    """校验启用开关必须为布尔值。"""
    if not isinstance(value, bool):
        raise CvatValidationError("enabled 必须是布尔值")
    return value


def _actor_user_id(actor) -> int:
    """提取并校验操作主体的用户 ID，匿名主体直接拒绝。

    Args:
        actor: 操作主体上下文。

    Returns:
        正整数用户 ID。

    Raises:
        CvatForbidden: 用户 ID 非法或为匿名时。
    """
    user_id = actor.user_id
    if isinstance(user_id, bool) or not isinstance(user_id, int) or user_id <= 0:
        raise CvatForbidden("需要已认证用户")
    return user_id


def assert_project_member(actor, project_id: object, plugin_service) -> str:
    """校验操作主体是训练项目成员并返回归一化项目 ID。

    通过 training-core 的 training.project.get 插件 API 验证访问权。

    Args:
        actor: 操作主体上下文。
        project_id: 训练项目 ID。
        plugin_service: 插件服务对象。

    Returns:
        标准格式的 UUID 字符串项目 ID。

    Raises:
        CvatForbidden: 主体无权访问该训练项目时。
    """
    normalized_project_id = _normalize_uuid(project_id, "project_id")
    _actor_user_id(actor)
    try:
        plugin_service.call_plugin_api(
            "training-core",
            _PROJECT_API,
            actor_plugin_payload(actor),
            normalized_project_id,
        )
    except Exception as exc:
        raise CvatForbidden("无权访问该训练项目") from exc
    return normalized_project_id


def _secret_location(project_id: str) -> tuple[str, str]:
    """生成连接 Token 的宿主 Secret 命名空间与键。"""
    return f"project-{project_id}", f"connection-{uuid.uuid4()}"


def _store_token(plugin_service, project_id: str, token: str) -> tuple[str, str, str]:
    """将 Token 明文存入宿主 Secret 服务并返回定位信息与引用。

    校验宿主返回的 secret_ref 前缀与键一致；不合法时回滚已写入的
    Secret 并抛出 RuntimeError。

    Args:
        plugin_service: 插件服务对象。
        project_id: 训练项目 ID。
        token: Token 明文。

    Returns:
        (命名空间, 键, secret_ref) 三元组。

    Raises:
        RuntimeError: 宿主 Secret 服务返回非法结果或引用时。
    """
    namespace, key = _secret_location(project_id)
    result = plugin_service.host_store_secret(
        namespace,
        key,
        token,
        metadata={"purpose": "CVAT API token"},
    )
    if not isinstance(result, dict):
        plugin_service.host_delete_secret(namespace, key)
        raise RuntimeError("宿主 Secret 服务返回非法结果")
    secret_ref = result.get("secret_ref")
    expected_prefix = f"plugin-secret://{_PLUGIN_ID}/{namespace}/"
    if not isinstance(secret_ref, str) or not secret_ref.startswith(expected_prefix) or not secret_ref.endswith(key):
        plugin_service.host_delete_secret(namespace, key)
        raise RuntimeError("宿主 Secret 服务返回非法引用")
    return namespace, key, secret_ref


def _delete_secret_quietly(plugin_service, namespace: str, key: str) -> None:
    """静默删除宿主 Secret，忽略删除失败（用于回滚与轮换清理）。"""
    try:
        plugin_service.host_delete_secret(namespace, key)
    except Exception:
        return


def _secret_location_from_ref(secret_ref: str) -> tuple[str, str]:
    """从 secret_ref 反解宿主 Secret 的命名空间与键。

    Args:
        secret_ref: 形如 plugin-secret://<plugin_id>/<namespace>/<key> 的引用。

    Returns:
        (命名空间, 键) 二元组。

    Raises:
        RuntimeError: 引用格式非法时。
    """
    prefix = f"plugin-secret://{_PLUGIN_ID}/"
    if not isinstance(secret_ref, str) or not secret_ref.startswith(prefix):
        raise RuntimeError("数据库中的 CVAT Secret 引用非法")
    remainder = secret_ref[len(prefix):]
    namespace, separator, key = remainder.partition("/")
    if not separator or not namespace or not key or "/" in key:
        raise RuntimeError("数据库中的 CVAT Secret 引用非法")
    return namespace, key


def _to_dto(row: CvatConnectionRecord) -> CvatConnectionDTO:
    """将连接领域记录转换为对外 DTO（不含 Token 明文）。"""
    if row.created_at is None or row.updated_at is None:
        raise RuntimeError("CVAT 连接缺少创建或更新时间")
    return CvatConnectionDTO(
        id=row.id,
        project_id=row.project_id,
        name=row.name,
        base_url=row.base_url,
        token_configured=bool(row.token_secret_ref),
        organization_slug=row.organization_slug,
        enabled=row.enabled,
        created_by_user_id=row.created_by_user_id,
        last_test_status=row.last_test_status or 'never',
        last_tested_at=row.last_tested_at,
        last_test_version=row.last_test_version,
        last_test_template_count=max(row.last_test_template_count, 0),
        last_test_error_code=row.last_test_error_code,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _to_config(row: CvatConnectionRecord) -> CvatConnectionConfig:
    """将连接领域记录转换为内部配置视图（含 Secret 引用与版本号）。"""
    return CvatConnectionConfig(
        id=row.id,
        project_id=row.project_id,
        base_url=row.base_url,
        token_secret_ref=row.token_secret_ref,
        organization_slug=row.organization_slug,
        version=row.version,
    )


def _get_row(project_id: str, connection_id: object, *, repository: CvatDataRepository | None = None) -> CvatConnectionRecord:
    """按项目与连接 ID 读取连接记录，跨项目访问视为不存在。

    Args:
        project_id: 归一化项目 ID。
        connection_id: 连接 ID。
        repository: 可选仓储实例（用于事务内复用）。

    Returns:
        连接领域记录。

    Raises:
        CvatNotFound: 连接不存在或不属于该项目时。
    """
    row = (repository or CvatDataRepository()).get_connection(_normalize_uuid(connection_id, "connection_id"))
    if row is None or row.project_id != project_id:
        raise CvatNotFound("CVAT 连接不存在")
    return row


def _connection_create_key(project_id: str, name: str) -> str:
    """由项目 ID 与名称派生连接创建的幂等键。"""
    return hashlib.sha256(f"connection:{project_id}:{name}".encode("utf-8")).hexdigest()


def create_connection(actor, *, project_id: object, command, plugin_service) -> CvatConnectionDTO:
    """创建项目 CVAT 连接：归一化参数、存储 Token Secret 并落库。

    同项目内名称重复（幂等键冲突）时返回冲突；创建失败时
    回滚已写入的 Secret。

    Args:
        actor: 操作主体上下文。
        project_id: 训练项目 ID。
        command: 创建命令（CvatConnectionCreate）。
        plugin_service: 插件服务对象。

    Returns:
        创建后的连接 DTO。

    Raises:
        CvatValidationError: 任一参数校验失败时。
        CvatConflict: 名称重复或并发修改时。
    """
    normalized_project_id = assert_project_member(actor, project_id, plugin_service)
    user_id = _actor_user_id(actor)
    name = _normalize_name(command.name)
    base_url = _normalize_base_url(command.base_url)
    token = _normalize_token(command.token)
    organization_slug = _normalize_organization_slug(command.organization_slug)
    enabled = _normalize_enabled(command.enabled)
    namespace, key, secret_ref = _store_token(plugin_service, normalized_project_id, token)
    try:
        row = CvatDataRepository().create_connection(
            project_id=normalized_project_id,
            name=name,
            base_url=base_url,
            token_secret_ref=secret_ref,
            organization_slug=organization_slug,
            enabled=enabled,
            created_by_user_id=user_id,
            idempotency_key=_connection_create_key(normalized_project_id, name),
        )
    except PluginConflictError as exc:
        _delete_secret_quietly(plugin_service, namespace, key)
        raise CvatConflict("同一项目内连接名称不能重复或已被并发修改") from exc
    except Exception:
        _delete_secret_quietly(plugin_service, namespace, key)
        raise
    return _to_dto(row)


def list_connections(actor, *, project_id: object, plugin_service) -> tuple[CvatConnectionDTO, ...]:
    """列出项目的全部 CVAT 连接（需项目成员权限）。

    Args:
        actor: 操作主体上下文。
        project_id: 训练项目 ID。
        plugin_service: 插件服务对象。

    Returns:
        连接 DTO 元组。
    """
    normalized_project_id = assert_project_member(actor, project_id, plugin_service)
    return tuple(_to_dto(row) for row in CvatDataRepository().list_connections(normalized_project_id))


def get_connection(actor, *, project_id: object, connection_id: object, plugin_service) -> CvatConnectionDTO:
    """读取单个连接 DTO（需项目成员权限）。

    Args:
        actor: 操作主体上下文。
        project_id: 训练项目 ID。
        connection_id: 连接 ID。
        plugin_service: 插件服务对象。

    Returns:
        连接 DTO。
    """
    normalized_project_id = assert_project_member(actor, project_id, plugin_service)
    return _to_dto(_get_row(normalized_project_id, connection_id))


def get_connection_config(actor, *, project_id: object, connection_id: object, plugin_service) -> CvatConnectionConfig:
    """读取连接内部配置（需项目成员权限，连接必须已启用）。

    Args:
        actor: 操作主体上下文。
        project_id: 训练项目 ID。
        connection_id: 连接 ID。
        plugin_service: 插件服务对象。

    Returns:
        含 Secret 引用与版本号的连接配置。
    """
    normalized_project_id = assert_project_member(actor, project_id, plugin_service)
    return config_for_project(normalized_project_id, connection_id)


def config_for_project(project_id: str, connection_id: str) -> CvatConnectionConfig:
    """按项目与连接 ID 读取启用中的连接配置（无主体鉴权，供内部调用）。

    Args:
        project_id: 归一化项目 ID。
        connection_id: 连接 ID。

    Returns:
        连接配置。

    Raises:
        CvatNotFound: 连接不存在时。
        CvatConflict: 连接已禁用时。
    """
    row = _get_row(project_id, connection_id)
    if not row.enabled:
        raise CvatConflict("CVAT 连接已禁用")
    return _to_config(row)


def rotate_connection_token(actor, *, project_id: object, connection_id: object, token: object, plugin_service) -> CvatConnectionDTO:
    """轮换连接 Token：写入新 Secret、更新引用并清理旧 Secret。

    轮换成功后重置最近测试事实（状态回到 never）。
    更新失败时回滚新 Secret。

    Args:
        actor: 操作主体上下文。
        project_id: 训练项目 ID。
        connection_id: 连接 ID。
        token: 新 Token 明文。
        plugin_service: 插件服务对象。

    Returns:
        轮换后的连接 DTO。
    """
    normalized_project_id = assert_project_member(actor, project_id, plugin_service)
    normalized_token = _normalize_token(token)
    namespace, key, new_secret_ref = _store_token(plugin_service, normalized_project_id, normalized_token)
    try:
        repository = CvatDataRepository()
        row = _get_row(normalized_project_id, connection_id, repository=repository)
        old_namespace, old_key = _secret_location_from_ref(row.token_secret_ref)
        rotated = repository.update_connection(row, {
            "token_secret_ref": new_secret_ref,
            "last_test_status": "never",
            "last_tested_at": None,
            "last_test_version": "",
            "last_test_template_count": 0,
            "last_test_error_code": "",
        })
    except Exception:
        _delete_secret_quietly(plugin_service, namespace, key)
        raise
    _delete_secret_quietly(plugin_service, old_namespace, old_key)
    return _to_dto(rotated)


def delete_connection(actor, *, project_id: object, connection_id: object, plugin_service) -> dict[str, object]:
    """删除连接：事务内先禁用、确认无进行中导入后删除记录，事务外清理 Secret。

    Args:
        actor: 操作主体上下文。
        project_id: 训练项目 ID。
        connection_id: 连接 ID。
        plugin_service: 插件服务对象。

    Returns:
        包含被删除连接 id 与 deleted 标志的字典。

    Raises:
        CvatConflict: 连接仍有进行中的导入时。
    """
    normalized_project_id = assert_project_member(actor, project_id, plugin_service)
    data = get_context().data
    with data.transaction() as transaction:
        repository = CvatDataRepository(transaction)
        row = _get_row(normalized_project_id, connection_id, repository=repository)
        row = repository.update_connection(row, {"enabled": False})
        if repository.has_active_import_runs(row):
            raise CvatConflict("连接仍有进行中的导入，不能删除")
        namespace, key = _secret_location_from_ref(row.token_secret_ref)
        deleted_id = row.id
        repository.delete_connection(row)
    _delete_secret_quietly(plugin_service, namespace, key)
    return {"id": deleted_id, "deleted": True}


class _PluginAuthenticatedHttpPort:
    """将 CVAT 客户端 HTTP 请求适配到插件宿主的认证出网通道。"""

    def __init__(self, plugin_service):
        """绑定插件服务对象。

        Args:
            plugin_service: 插件服务对象。
        """
        self._plugin_service = plugin_service

    def request(self, request):
        """通过宿主认证出网通道执行一次 HTTP 请求。

        Args:
            request: 携带 egress/secret_ref 等描述的请求对象。

        Returns:
            宿主返回的响应对象。
        """
        return self._plugin_service.host_authenticated_http_request(
            egress=request.egress,
            method=request.method,
            url=request.url,
            secret_ref=request.secret_ref,
            authorization_scheme=request.authorization_scheme,
            headers=request.headers,
            params=request.params,
            json_body=request.json_body,
        )


def build_client(config: CvatConnectionConfig, plugin_service) -> CvatClient:
    """按连接配置构造经宿主认证通道出网的 CVAT 客户端。

    Args:
        config: 连接配置。
        plugin_service: 插件服务对象。

    Returns:
        CvatClient 实例。
    """
    return CvatClient(config, _PluginAuthenticatedHttpPort(plugin_service))


def test_connection(actor, *, project_id: object, connection_id: object, plugin_service):
    """读取连接配置并执行一次连通性测试。

    Args:
        actor: 操作主体上下文。
        project_id: 训练项目 ID。
        connection_id: 连接 ID。
        plugin_service: 插件服务对象。

    Returns:
        连通性测试结果（CvatConnectionHealth）。
    """
    config = get_connection_config(actor, project_id=project_id, connection_id=connection_id, plugin_service=plugin_service)
    return build_client(config, plugin_service).test_connection()


def record_connection_test(
    *,
    project_id: object,
    connection_id: object,
    expected_version: int,
    status: str,
    version: str = '',
    template_count: int = 0,
    error_code: str = '',
) -> CvatConnectionDTO | None:
    """保存同版本连接的脱敏验证事实，拒绝轮换、停用或删除后的迟到结果。

    仅当连接当前版本号与期望版本一致且仍启用时落库；否则返回 None。

    Args:
        project_id: 训练项目 ID。
        connection_id: 连接 ID。
        expected_version: 测试发起时的连接版本号。
        status: 测试状态，取值 never/connected/failed。
        version: 连接成功时的版本号（截断至 80 字符）。
        template_count: 成功时解析到的模板数量。
        error_code: 失败时的错误码，非法格式归一为 test_failed。

    Returns:
        更新后的连接 DTO；连接已轮换/停用/删除或版本不匹配时返回 None。

    Raises:
        ValueError: 状态、版本号或模板数非法时。
    """
    if status not in _TEST_STATUSES:
        raise ValueError('未知 CVAT 连接测试状态')
    if isinstance(expected_version, bool) or not isinstance(expected_version, int) or expected_version < 1:
        raise ValueError('CVAT 连接测试版本非法')
    if isinstance(template_count, bool) or not isinstance(template_count, int) or template_count < 0:
        raise ValueError('CVAT 模板数量非法')
    normalized_error = str(error_code or '').strip().lower()
    if normalized_error and not _TEST_ERROR_CODE_RE.fullmatch(normalized_error):
        normalized_error = 'test_failed'
    normalized_project_id = _normalize_uuid(project_id, 'project_id')
    repository = CvatDataRepository()
    try:
        row = _get_row(normalized_project_id, connection_id, repository=repository)
    except CvatNotFound:
        return None
    if row.version != expected_version or not row.enabled:
        return None
    tested_at = datetime.now(timezone.utc)
    updated = {
        'last_test_status': status,
        'last_tested_at': tested_at,
        'last_test_version': str(version or '')[:80] if status == 'connected' else '',
        'last_test_template_count': template_count if status == 'connected' else 0,
        'last_test_error_code': normalized_error if status == 'failed' else '',
    }
    try:
        return _to_dto(repository.update_connection(row, updated))
    except (PluginConflictError, PluginNotFoundError):
        return None


__all__ = (
    "assert_project_member",
    "build_client",
    "create_connection",
    "delete_connection",
    "get_connection",
    "get_connection_config",
    "list_connections",
    "rotate_connection_token",
    "record_connection_test",
    "test_connection",
)
