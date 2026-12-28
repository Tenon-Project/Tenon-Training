"""training-cvat 导入任务服务。

承载 CVAT 数据集快照导入的完整生命周期：创建（含幂等与更新绑定）、
列表/详情查询、取消（含外部租约中止与 CVAT 请求取消）、忽略、
重试（含进度恢复语义）以及审计快照记录。
"""

from __future__ import annotations

import hashlib
import re
import uuid
from datetime import datetime, timezone
from urllib.parse import urlsplit, urlunsplit

from src.plugin_sdk.errors import PluginConflictError
from src.plugin_sdk.runtime import get_context

from ..dtos import CvatImportRunDTO, CreateCvatImportCommand, actor_plugin_payload
from ..exceptions import CvatConflict, CvatNotFound, CvatValidationError
from ..repositories import CvatDataRepository, CvatImportRunRecord
from .connections import assert_project_member, build_client, get_connection_config
from .templates import TEMPLATES


_TERMINAL_STATES = frozenset({"completed", "failed", "cancelled"})
_ACTIVE_STATES = frozenset({"queued", "exporting", "waiting_cvat", "importing", "validating"})
_ERROR_CODE_RE = re.compile(r"^[a-z0-9_.-]{1,100}$")
_URL_RE = re.compile(r"https?://[^\s]+", re.IGNORECASE)
_SECRET_RE = re.compile(r"(?i)(authorization\s*:\s*[^\s]+(?:\s+[^\s]+)?|token\s*[=:]\s*[^\s]+)")


def _uuid(value: object, field: str) -> str:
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


def _text(value: object, field: str, *, max_length: int) -> str:
    """校验字段为非空字符串并限长。"""
    if not isinstance(value, str) or not value.strip():
        raise CvatValidationError(f"{field} 不能为空")
    normalized = value.strip()
    if "\x00" in normalized or len(normalized) > max_length:
        raise CvatValidationError(f"{field} 非法或过长")
    return normalized


def _positive_int(value: object, field: str) -> int:
    """校验字段值为正整数（拒绝 bool）。"""
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise CvatValidationError(f"{field} 必须是正整数")
    return value


def _template(template_id: object):
    """按 ID 解析导入模板。

    Args:
        template_id: 模板 ID 字符串。

    Returns:
        匹配的模板规格。

    Raises:
        CvatValidationError: 模板不存在时。
    """
    normalized = _text(template_id, "template_id", max_length=100)
    template = next((item for item in TEMPLATES if item.id == normalized), None)
    if template is None:
        raise CvatValidationError("未知 CVAT 模板", code="training_cvat.template_not_found")
    return template


def _idempotency_key(
    connection_id: str,
    source_kind: str,
    source_id: int,
    template_id: str,
    include_images: bool,
    version: str,
) -> str:
    """由连接、来源、模板与版本派生导入创建幂等键。"""
    material = ":".join((
        connection_id,
        source_kind,
        str(source_id),
        template_id,
        "1" if include_images else "0",
        version,
    ))
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def _retry_idempotency_key(run: CvatImportRunRecord) -> str:
    """由原任务 ID 与其幂等键派生重试幂等键。"""
    return hashlib.sha256(f"retry:{run.id}:{run.idempotency_key}".encode("utf-8")).hexdigest()


def _worker_payload(import_run_id: object) -> dict[str, str]:
    """构造 worker 任务负载（仅含规范化的 import_run_id）。"""
    return {"import_run_id": _uuid(import_run_id, "import_run_id")}


def _enqueue_export(plugin_service, import_run_id: str) -> None:
    """入队 CVAT 导出 worker 任务（幂等键防重）。"""
    plugin_service.host_enqueue_task(
        "default",
        "training_cvat.export",
        _worker_payload(import_run_id),
        idempotency_key=f"training-cvat:export:{import_run_id}",
    )


def _after_create(plugin_service, import_run_id: str) -> None:
    """创建后的续作调度：按状态分派 poll/import worker 或导出，并发布 queued 事件。

    waiting_cvat 状态走轮询；validating 且已有数据集版本走导入校验；
    其余状态启动导出。

    Args:
        plugin_service: 插件服务对象。
        import_run_id: 新建导入任务 ID。
    """
    row = _row(import_run_id)
    if row.status == "waiting_cvat" or (row.status == "validating" and row.dataset_version_id):
        task = "training_cvat.import" if row.status == "validating" else "training_cvat.poll"
        plugin_service.host_enqueue_task("default", task, _worker_payload(import_run_id),
            idempotency_key=f"training-cvat:{task}:{import_run_id}:0")
    else:
        _enqueue_export(plugin_service, import_run_id)
    from .audit_events import emit_import_event
    emit_import_event(plugin_service, "training.cvat.import.queued", row)


def _to_dto(row: CvatImportRunRecord) -> CvatImportRunDTO:
    """将导入任务领域记录转换为对外 DTO。"""
    if row.created_at is None or row.updated_at is None:
        raise RuntimeError("CVAT 导入记录缺少创建或更新时间")
    return CvatImportRunDTO(
        id=row.id,
        project_id=row.project_id,
        connection_id=row.connection_id,
        source_kind=row.source_kind,
        source_id=row.source_id,
        source_name_snapshot=row.source_name_snapshot,
        dataset_name=row.dataset_name,
        template_id=row.template_id,
        format_name_snapshot=row.format_name_snapshot,
        include_images=row.include_images,
        requested_version=row.requested_version,
        cvat_request_id=row.cvat_request_id,
        status=row.status,
        progress=row.progress,
        poll_count=row.poll_count,
        cancel_requested=row.cancel_requested,
        dataset_id=row.dataset_id,
        dataset_version_id=row.dataset_version_id,
        consumption_profile_id=row.consumption_profile_id,
        content_hash=row.content_hash,
        data_entry_path=row.data_entry_path,
        validation_summary=dict(row.validation_summary_json),
        error_code=row.error_code,
        error_summary=row.error_summary,
        created_by_user_id=row.created_by_user_id,
        created_at=row.created_at,
        updated_at=row.updated_at,
        completed_at=row.completed_at,
        dismissed=row.dismissed,
        card_cancelled=row.card_cancelled,
        superseded_by_id=row.superseded_by_id,
        target_dataset_id=row.target_dataset_id, target_branch_id=row.target_branch_id,
        source_version_id=row.source_version_id, bootstrap_main=row.bootstrap_main,
    )


def _row(
    import_run_id: object,
    *,
    project_id: str = "",
    repository: CvatDataRepository | None = None,
) -> CvatImportRunRecord:
    """按 ID 读取导入任务记录，可选限定项目归属。

    Args:
        import_run_id: 导入任务 ID。
        project_id: 可选，限定项目 ID 时跨项目访问视为不存在。
        repository: 可选仓储实例（用于事务内复用）。

    Returns:
        导入任务领域记录。

    Raises:
        CvatNotFound: 记录不存在或项目不匹配时。
    """
    row = (repository or CvatDataRepository()).get_import_run(_uuid(import_run_id, "import_run_id"))
    if row is None or (project_id and row.project_id != _uuid(project_id, "project_id")):
        raise CvatNotFound("CVAT 导入记录不存在")
    return row


def _new_run_values(
    *,
    project_id: str,
    connection_id: str,
    source_kind: str,
    source_id: int,
    source_name_snapshot: str,
    dataset_name: str,
    template_id: str,
    include_images: bool,
    requested_version: str,
    created_by_user_id: int,
    target_dataset_id: str | None = None,
    target_branch_id: str | None = None,
    source_version_id: str | None = None,
    bootstrap_main: bool = False,
) -> dict[str, object]:
    """构造新导入任务的初始字段字典（queued 状态、进度清零）。"""
    return {
        "project_id": project_id,
        "connection_id": connection_id,
        "source_kind": source_kind,
        "source_id": source_id,
        "source_name_snapshot": source_name_snapshot,
        "dataset_name": dataset_name,
        "template_id": template_id,
        "format_name_snapshot": "",
        "include_images": include_images,
        "requested_version": requested_version,
        "cvat_request_id": "",
        "external_lease_id": "",
        "created_blob_hashes_json": [],
        "status": "queued",
        "progress": 0,
        "poll_count": 0,
        "cancel_requested": False,
        "dataset_id": None,
        "dataset_version_id": None,
        "target_dataset_id": target_dataset_id, "target_branch_id": target_branch_id,
        "source_version_id": source_version_id, "bootstrap_main": bootstrap_main,
        "consumption_profile_id": None,
        "content_hash": "",
        "data_entry_path": "",
        "validation_summary_json": {},
        "error_code": "",
        "error_summary": "",
        "created_by_user_id": created_by_user_id,
    }


def create_import_run(actor, command: CreateCvatImportCommand, *, plugin_service, replaces: str | None = None, target_dataset_id: str | None = None,
                      target_branch_id: str | None = None, source_version_id: str | None = None, bootstrap_main: bool = False) -> CvatImportRunDTO:
    """创建 CVAT 导入任务（幂等、支持更新与替换语义）。

    校验项目成员、连接可用性与命令参数；replaces 指向已失败/取消的
    旧任务时继承其目标绑定；带 target_dataset_id 时先核验可信导入
    来源。事务内复验连接版本与幂等冲突，冲突时按状态归一返回。

    Args:
        actor: 操作主体上下文。
        command: 创建命令（CreateCvatImportCommand）。
        plugin_service: 插件服务对象。
        replaces: 可选，被本任务替换的旧导入任务 ID。
        target_dataset_id: 可选，更新导入的目标数据集 ID。
        target_branch_id: 可选，目标分支 ID。
        source_version_id: 可选，来源数据集版本 ID。
        bootstrap_main: 是否为主分支引导更新。

    Returns:
        新建或幂等命中的导入任务 DTO。

    Raises:
        CvatValidationError: 参数校验失败时。
        CvatConflict: 连接变化、来源变更、并发冲突或非法修改时。
    """
    if not isinstance(command, CreateCvatImportCommand):
        raise CvatValidationError("command 必须是 CreateCvatImportCommand")
    project_id = assert_project_member(actor, command.project_id, plugin_service)
    connection = get_connection_config(
        actor,
        project_id=project_id,
        connection_id=command.connection_id,
        plugin_service=plugin_service,
    )
    source_kind = _text(command.source_kind, "source_kind", max_length=16)
    if source_kind not in {"project", "task"}:
        raise CvatValidationError("source_kind 只能是 project 或 task")
    source_id = _positive_int(command.source_id, "source_id")
    source_name = _text(command.source_name, "source_name", max_length=200)
    dataset_name = _text(command.dataset_name, "dataset_name", max_length=200)
    version = _text(command.version, "version", max_length=100)
    template = _template(command.template_id)
    key = _idempotency_key(connection.id, source_kind, source_id, template.id, template.include_images, version)
    if replaces:
        old = _row(replaces, project_id=project_id)
        if old.status not in {"failed", "cancelled"}:
            raise CvatConflict("仅可修改已失败或取消的导入记录")
        if old.target_dataset_id:
            target_dataset_id, target_branch_id, source_version_id = old.target_dataset_id, old.target_branch_id, old.source_version_id
            bootstrap_main = old.bootstrap_main
            if (old.connection_id, old.source_kind, old.source_id, old.template_id, old.dataset_name) != (
                connection.id, source_kind, source_id, template.id, dataset_name):
                raise CvatConflict("更新任务不能切换数据集或导入源")
        if (old.connection_id, old.source_kind, old.source_id, old.template_id, old.dataset_name, old.requested_version) == (
            connection.id, source_kind, source_id, template.id, dataset_name, version
        ):
            return retry_import_run(actor, project_id=project_id, import_run_id=old.id, plugin_service=plugin_service)
        # 保持规范来源身份不变，除非唯一变化的字段是目标数据集名称。
        if key == _idempotency_key(old.connection_id, old.source_kind, old.source_id, old.template_id, old.include_images, old.requested_version):
            key = hashlib.sha256(f"modify:{old.id}:{key}:{dataset_name}".encode("utf-8")).hexdigest()
    if target_dataset_id:
        verified = _verified_import_source(actor, project_id, target_dataset_id, source_version_id, plugin_service, branch_id=target_branch_id, bootstrap_main=bootstrap_main)
        if verified is None or verified[1]["dataset_name"] != dataset_name:
            raise CvatConflict("更新来源或目标分支已变更，请刷新")
        key = hashlib.sha256(f"update:{target_dataset_id}:{target_branch_id}:{source_version_id}:{key}".encode()).hexdigest()
    try:
        data = get_context().data
        with data.transaction() as transaction:
            repository = CvatDataRepository(transaction)
            current_connection = repository.get_connection(connection.id)
            if (
                current_connection is None
                or current_connection.project_id != project_id
                or not current_connection.enabled
                or current_connection.version != connection.version
            ):
                raise CvatConflict("CVAT 连接已变化、禁用或不存在，请刷新后重试")
            existing = repository.find_import_runs_by_idempotency(key)
            if existing:
                if existing[0].status in _ACTIVE_STATES and existing[0].dataset_name == dataset_name:
                    return _to_dto(existing[0])
                raise CvatConflict("相同导入快照已结束；失败任务请使用重试操作")
            if target_dataset_id and repository.active_updates(project_id, target_dataset_id, target_branch_id):
                raise CvatConflict("此数据集分支已有更新任务正在运行")
            repository.update_connection(current_connection, {"enabled": True})
            row = repository.create_import_run(
                _new_run_values(
                    project_id=project_id,
                    connection_id=connection.id,
                    source_kind=source_kind,
                    source_id=source_id,
                    source_name_snapshot=source_name,
                    dataset_name=dataset_name,
                    template_id=template.id,
                    include_images=template.include_images,
                    requested_version=version,
                    created_by_user_id=int(actor.user_id),
                    target_dataset_id=target_dataset_id, target_branch_id=target_branch_id, source_version_id=source_version_id, bootstrap_main=bootstrap_main,
                ),
                idempotency_key=key,
            )
    except PluginConflictError as exc:
        current = CvatDataRepository().find_import_runs_by_idempotency(key)
        if current and current[0].status in _ACTIVE_STATES and current[0].dataset_name == dataset_name:
            return _to_dto(current[0])
        raise CvatConflict("并发创建相同 CVAT 导入冲突，请重试") from exc
    if row.created:
        _after_create(plugin_service, row.id)
    return _to_dto(row)


def _source_uri(row: CvatImportRunRecord) -> str:
    """构造导入来源的规范 URI（cvat://connection/...）。"""
    return f"cvat://connection/{row.connection_id}/{row.source_kind}/{row.source_id}"


def _verified_import_source(actor, project_id, dataset_id, version_id, plugin_service, *, branch_id=None, bootstrap_main=False):
    """核验数据集版本的可信 CVAT 导入来源。

    查找该版本最早的 completed 导入记录，经 training-core 校验
    来源与目标分支未变，且内容哈希一致。

    Args:
        actor: 操作主体上下文。
        project_id: 训练项目 ID。
        dataset_id: 数据集 ID。
        version_id: 数据集版本 ID。
        plugin_service: 插件服务对象。
        branch_id: 可选，限定目标分支。
        bootstrap_main: 是否为主分支引导更新。

    Returns:
        (导入记录, 来源校验结果) 二元组；不可信或无来源时返回 None。

    Raises:
        CvatConflict: 来源核验调用失败时。
    """
    project = assert_project_member(actor, project_id, plugin_service)
    dataset = _uuid(dataset_id, "dataset_id")
    version = _uuid(version_id, "version_id")
    row = CvatDataRepository().find_completed_source(project, dataset, version)
    if row is None:
        return None
    payload = {"project_id": project, "dataset_id": dataset, "version_id": version,
               "source_uri": _source_uri(row)}
    if branch_id:
        payload["branch_id"] = _uuid(branch_id, "branch_id")
        if bootstrap_main:
            payload["bootstrap_main"] = True
    try:
        result = plugin_service.call_plugin_api("training-core", "training.dataset.external_tree_import.source",
                                                actor_plugin_payload(actor), payload)
    except Exception as exc:
        raise CvatConflict("不能核验来源或目标分支已变更，请刷新后重试") from exc
    if not isinstance(result, dict) or result.get("dataset_id") != dataset or result.get("version_id") != version:
        return None
    if result.get("content_hash") != row.content_hash:
        return None
    return row, result


def get_dataset_import_source(actor, *, project_id, dataset_id, version_id, plugin_service,
                              can_read_connection=False, can_update=False):
    """查询数据集版本的 CVAT 导入来源详情（含权限过滤的链接与参数）。

    仅当存在可信导入来源时返回；source_url 与连接信息按读权限
    过滤，can_update 综合连接可用性、来源可达性与归档状态判定。

    Args:
        actor: 操作主体上下文。
        project_id: 训练项目 ID。
        dataset_id: 数据集 ID。
        version_id: 数据集版本 ID。
        plugin_service: 插件服务对象。
        can_read_connection: 当前用户是否可读连接信息。
        can_update: 当前用户是否可发起更新导入。

    Returns:
        来源详情字典；无来源时返回 None。
    """
    verified = _verified_import_source(actor, project_id, dataset_id, version_id, plugin_service)
    if verified is None:
        return None
    row, version = verified
    connection = CvatDataRepository().get_connection(row.connection_id)
    if connection is not None and connection.project_id != row.project_id:
        connection = None
    source_url = None
    if connection is not None and can_read_connection:
        from .connection_url import normalize_base_url
        try:
            base = normalize_base_url(connection.base_url)
            if not any(ord(c) < 0x21 or ord(c) == 0x7f or c == "\\" for c in base):
                source_url = f"{base}/{row.source_kind}s/{row.source_id}"
        except CvatValidationError:
            pass
    has_connection = bool(connection and connection.enabled)
    return {
        "provider": "cvat",
        "connection": {"id": row.connection_id, "name": connection.name if connection and can_read_connection else "",
                       "enabled": has_connection},
        "source_kind": row.source_kind, "source_id": row.source_id, "source_name": row.source_name_snapshot,
        "template_id": row.template_id, "format_name": row.format_name_snapshot,
        "imported_at": row.completed_at, "version": version["version"], "run_id": row.id,
        "source_url": source_url,
        "connection_settings_url": (f"/plugins/training-core/projects/{row.project_id}?tab=settings&settingsGroup=cvat-connections"
                                    if can_read_connection else None),
        "run_url": f"/plugins/training-cvat/projects/{row.project_id}/imports/{row.id}",
        "can_update": bool(can_update and has_connection and source_url and not version["archived"]),
        "requires_branch": True,
        "parameters": {"connection_id": row.connection_id, "source_kind": row.source_kind,
                       "source_id": row.source_id, "template_id": row.template_id,
                       "dataset_name": version["dataset_name"], "version": version["version"]},
    }


def update_dataset_import(actor, command: CreateCvatImportCommand, *, dataset_id, version_id, branch_id, plugin_service):
    """为既有数据集版本发起 CVAT 更新导入。

    主分支引导（branch_id 为空串）时派生规范主分支 UUID；核验版本
    来源可信、不允许切换数据集/来源、版本号必须变化后，委托
    create_import_run 携带目标绑定创建。

    Args:
        actor: 操作主体上下文。
        command: 创建命令（CreateCvatImportCommand）。
        dataset_id: 目标数据集 ID。
        version_id: 来源数据集版本 ID。
        branch_id: 目标分支 ID；空串表示主分支引导。
        plugin_service: 插件服务对象。

    Returns:
        新建导入任务 DTO。

    Raises:
        CvatConflict: 来源不可信、切换数据集或版本号未变化时。
    """
    bootstrap_main = branch_id == ""
    dataset_id = _uuid(dataset_id, "dataset_id")
    if bootstrap_main:
        branch_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"training-core:dataset-main:{dataset_id}"))
    else:
        branch_id = _uuid(branch_id, "branch_id")
    verified = _verified_import_source(actor, command.project_id, dataset_id, version_id, plugin_service,
                                      branch_id=branch_id, bootstrap_main=bootstrap_main)
    if verified is None:
        raise CvatConflict("数据集版本没有可信 CVAT 导入来源")
    row, version = verified
    if (command.connection_id, command.source_kind, command.source_id, command.template_id, command.dataset_name) != (
        row.connection_id, row.source_kind, row.source_id, row.template_id, version["dataset_name"]):
        raise CvatConflict("更新任务不能切换数据集或导入源")
    if command.version.strip() == version["version"]:
        raise CvatConflict("请使用新的数据集版本名")
    return create_import_run(actor, command, plugin_service=plugin_service,
        target_dataset_id=_uuid(dataset_id, "dataset_id"), target_branch_id=_uuid(branch_id, "branch_id"),
        source_version_id=_uuid(version_id, "version_id"), bootstrap_main=bootstrap_main)


def modify_import_run(actor, command: CreateCvatImportCommand, *, import_run_id: str, plugin_service) -> CvatImportRunDTO:
    """经原导入工作流提交修改，并关联被替换的终态记录。

    创建成功后将旧任务的 superseded_by_id 指向新任务；并发冲突时
    有限重试（最多 3 次）。

    Args:
        actor: 操作主体上下文。
        command: 修改后的创建命令。
        import_run_id: 被替换的旧导入任务 ID。
        plugin_service: 插件服务对象。

    Returns:
        新建导入任务 DTO。
    """
    result = create_import_run(actor, command, plugin_service=plugin_service, replaces=import_run_id)
    repository = CvatDataRepository()
    for _ in range(3):
        old = _row(import_run_id, project_id=result.project_id, repository=repository)
        if old.status not in {"failed", "cancelled"} or old.superseded_by_id == result.id:
            break
        try:
            repository.update_import_run(old, {"superseded_by_id": result.id})
            break
        except PluginConflictError:
            continue
    return result


def list_import_runs(actor, *, project_id: object, plugin_service) -> tuple[CvatImportRunDTO, ...]:
    """列出项目的全部导入任务（按创建时间倒序）。

    Args:
        actor: 操作主体上下文。
        project_id: 训练项目 ID。
        plugin_service: 插件服务对象。

    Returns:
        导入任务 DTO 元组。
    """
    normalized_project_id = assert_project_member(actor, project_id, plugin_service)
    return tuple(_to_dto(row) for row in CvatDataRepository().list_import_runs(normalized_project_id))


def get_import_run(actor, *, project_id: object, import_run_id: object, plugin_service) -> CvatImportRunDTO:
    """读取单个导入任务 DTO（需项目成员权限）。

    Args:
        actor: 操作主体上下文。
        project_id: 训练项目 ID。
        import_run_id: 导入任务 ID。
        plugin_service: 插件服务对象。

    Returns:
        导入任务 DTO。
    """
    normalized_project_id = assert_project_member(actor, project_id, plugin_service)
    return _to_dto(_row(import_run_id, project_id=normalized_project_id))


def _sanitize_summary(value: object) -> str:
    """脱敏错误摘要：去除 URL 查询串与疑似凭据，压缩空白并限长。

    Args:
        value: 原始摘要文本。

    Returns:
        不超过 500 字符的脱敏摘要。
    """
    text = str(value or "").replace("\r", " ").replace("\n", " ")

    def strip_query(match):
        """去除 URL 的查询串与片段，仅保留协议、主机与路径。"""
        parsed = urlsplit(match.group(0).rstrip(".,;"))
        return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))

    text = _URL_RE.sub(strip_query, text)
    text = _SECRET_RE.sub("[REDACTED]", text)
    return " ".join(text.split())[:500]


def _best_effort_abort_lease(plugin_service, actor, lease_id: str, created_blob_hashes) -> bool:
    """尽力中止外部导入租约并上报已创建 blob 哈希；失败不抛出。

    Args:
        plugin_service: 插件服务对象。
        actor: 操作主体上下文。
        lease_id: 外部租约 ID。
        created_blob_hashes: 已创建的 blob 哈希列表。

    Returns:
        中止调用成功返回 True，异常时返回 False。
    """
    try:
        plugin_service.call_plugin_api(
            "training-core",
            "training.dataset.external_tree_import.abort",
            actor_plugin_payload(actor),
            {"lease_id": lease_id, "created_blob_hashes": list(created_blob_hashes)},
        )
        return True
    except Exception:
        return False


def _now_for(row: CvatImportRunRecord) -> datetime:
    """返回当前 UTC 时间（预留按记录上下文调整的时间源）。"""
    return datetime.now(timezone.utc)


def fail_import_run(import_run_id: object, *, code: object, summary: object = "") -> CvatImportRunDTO:
    """将导入任务标记为 failed（事务内、幂等、错误码归一化）。

    错误码不符合 [a-z0-9_.-]{1,100} 时归一为 import_failed；
    已处于终态的任务直接返回现状。

    Args:
        import_run_id: 导入任务 ID。
        code: 错误码。
        summary: 错误摘要，经 _sanitize_summary 脱敏。

    Returns:
        更新后的导入任务 DTO。
    """
    normalized_code = str(code or "").strip().lower()
    if not _ERROR_CODE_RE.fullmatch(normalized_code):
        normalized_code = "import_failed"
    data = get_context().data
    with data.transaction() as transaction:
        repository = CvatDataRepository(transaction)
        row = _row(import_run_id, repository=repository)
        if row.status in _TERMINAL_STATES:
            return _to_dto(row)
        failed = repository.update_import_run(row, {
            "status": "failed",
            "error_code": normalized_code,
            "error_summary": _sanitize_summary(summary),
            "completed_at": _now_for(row),
        })
    return _to_dto(failed)


def cancel_import_run(actor, *, project_id: object, import_run_id: object, plugin_service, client_factory=None) -> CvatImportRunDTO:
    """取消进行中的导入任务（乐观版本重试、尽力中止外部资源）。

    事务内标记 cancel_requested 并置为 cancelled；成功后尽力中止
    外部租约与 CVAT 导出请求（失败仅忽略）。failed 任务被取消时
    置 card_cancelled 供卡片关闭语义使用。

    Args:
        actor: 操作主体上下文。
        project_id: 训练项目 ID。
        import_run_id: 导入任务 ID。
        plugin_service: 插件服务对象。
        client_factory: 可选 CVAT 客户端工厂，用于测试注入。

    Returns:
        取消后的导入任务 DTO。

    Raises:
        CvatConflict: 状态持续变化导致取消无法提交时。
    """
    normalized_project_id = assert_project_member(actor, project_id, plugin_service)
    data = get_context().data
    cancelled = None
    for _attempt in range(8):
        try:
            with data.transaction() as transaction:
                repository = CvatDataRepository(transaction)
                row = _row(import_run_id, project_id=normalized_project_id, repository=repository)
                if row.status in {"completed", "cancelled"} or row.card_cancelled:
                    return _to_dto(row)
                if row.status == "failed":
                    return _to_dto(repository.update_import_run(row, {"card_cancelled": True}))
                cancelled = repository.update_import_run(row, {
                    "cancel_requested": True,
                    "status": "cancelled",
                    "completed_at": _now_for(row),
                })
            break
        except PluginConflictError:
            continue
    if cancelled is None:
        latest = _row(import_run_id, project_id=normalized_project_id)
        if latest.status in _TERMINAL_STATES:
            return _to_dto(latest)
        raise CvatConflict("CVAT 导入状态持续变化，取消请求未能提交，请重试")
    if cancelled.external_lease_id:
        _best_effort_abort_lease(plugin_service, actor, cancelled.external_lease_id, cancelled.created_blob_hashes_json)
    if cancelled.cvat_request_id:
        config = get_connection_config(
            actor,
            project_id=normalized_project_id,
            connection_id=cancelled.connection_id,
            plugin_service=plugin_service,
        )
        try:
            client = client_factory(config) if client_factory is not None else build_client(config, plugin_service)
            client.cancel_request(cancelled.cvat_request_id)
        except Exception:
            return _to_dto(cancelled)
    return _to_dto(cancelled)


def dismiss_import_run(actor, *, project_id: object, import_run_id: object, plugin_service) -> CvatImportRunDTO:
    """隐藏已取消的导入卡片，不删除持久化记录。

    仅 cancelled 状态或「failed 且卡片已取消」的记录可被忽略；
    已忽略时幂等返回。

    Args:
        actor: 操作主体上下文。
        project_id: 训练项目 ID。
        import_run_id: 导入任务 ID。
        plugin_service: 插件服务对象。

    Returns:
        忽略后的导入任务 DTO。

    Raises:
        CvatConflict: 任务未取消或并发冲突重试耗尽时。
    """
    normalized_project_id = assert_project_member(actor, project_id, plugin_service)
    repository = CvatDataRepository()
    for _attempt in range(3):
        row = _row(import_run_id, project_id=normalized_project_id, repository=repository)
        if row.status != "cancelled" and not (row.status == "failed" and row.card_cancelled):
            raise CvatConflict("请先取消导入，再删除记录")
        if row.dismissed:
            return _to_dto(row)
        try:
            return _to_dto(repository.update_import_run(row, {"dismissed": True}))
        except PluginConflictError:
            continue
    raise CvatConflict("CVAT 导入状态已变化，请刷新后重试")


def retry_import_run(actor, *, project_id: object, import_run_id: object, plugin_service) -> CvatImportRunDTO:
    """重试失败或取消的导入任务（幂等键防重、支持进度恢复）。

    原任务进度 >= 45 且已有 CVAT 请求且未被取消时，恢复语义生效：
    继承 cvat_request_id、外部租约与校验中间态，从 waiting_cvat
    或 validating 续作；恢复宿主导入仅限原发起用户。

    Args:
        actor: 操作主体上下文。
        project_id: 训练项目 ID。
        import_run_id: 原导入任务 ID。
        plugin_service: 插件服务对象。

    Returns:
        新建的重试导入任务 DTO；幂等命中已有重试时直接返回。

    Raises:
        CvatConflict: 状态不允许重试、来源变更、分支被占用或并发冲突时。
    """
    normalized_project_id = assert_project_member(actor, project_id, plugin_service)
    repository = CvatDataRepository()
    old = _row(import_run_id, project_id=normalized_project_id, repository=repository)
    if old.status not in {"failed", "cancelled"}:
        raise CvatConflict("仅失败或取消的 CVAT 导入可以重试")
    recovering_commit = (old.progress >= 45 and old.cvat_request_id and not old.cancel_requested
        and int(actor.user_id) == old.created_by_user_id
        and (old.external_lease_id or old.dataset_version_id))
    if old.target_dataset_id:
        # 已提交的上一轮尝试会自行推进分支头；恢复时不要用旧分支头
        # 拒绝，而应先核验同一限定的租约。新的 _CORE_START 仍会
        # 原子地复验旧分支头。
        if not recovering_commit:
            verified = _verified_import_source(actor, old.project_id, old.target_dataset_id, old.source_version_id,
                plugin_service, branch_id=old.target_branch_id, bootstrap_main=old.bootstrap_main)
            if verified is None:
                raise CvatConflict("更新源或目标分支已变更，请刷新后创建新任务")
        if repository.active_updates(old.project_id, old.target_dataset_id, old.target_branch_id):
            active = repository.find_import_runs_by_idempotency(_retry_idempotency_key(old))
            if active and active[0].status in _ACTIVE_STATES:
                return _to_dto(active[0])
            raise CvatConflict("此数据集分支已有更新任务正在运行")
    retry_key = _retry_idempotency_key(old)
    values = _new_run_values(
                project_id=old.project_id,
                connection_id=old.connection_id,
                source_kind=old.source_kind,
                source_id=old.source_id,
                source_name_snapshot=old.source_name_snapshot,
                dataset_name=old.dataset_name,
                template_id=old.template_id,
                include_images=old.include_images,
                requested_version=old.requested_version,
                created_by_user_id=int(actor.user_id),
                target_dataset_id=old.target_dataset_id, target_branch_id=old.target_branch_id, source_version_id=old.source_version_id, bootstrap_main=old.bootstrap_main,
            )
    if old.progress >= 45 and old.cvat_request_id and not old.cancel_requested:
        if old.external_lease_id and int(actor.user_id) != old.created_by_user_id:
            raise CvatConflict("仅原导入发起用户可恢复已开始的宿主导入")
        values.update(status="waiting_cvat", progress=old.progress,
            cvat_request_id=old.cvat_request_id, format_name_snapshot=old.format_name_snapshot,
            external_lease_id=old.external_lease_id, data_entry_path=old.data_entry_path,
            validation_summary_json=dict(old.validation_summary_json), content_hash=old.content_hash)
        if old.dataset_version_id:
            values.update(status="validating", progress=90, dataset_id=old.dataset_id,
                dataset_version_id=old.dataset_version_id)
    try:
        row = repository.create_import_run(values, idempotency_key=retry_key)
    except PluginConflictError as exc:
        raise CvatConflict("重试导入发生并发冲突，请重试") from exc
    if row.created:
        _after_create(plugin_service, row.id)
    return _to_dto(row)


def record_audit_snapshot(*, import_run_id: object, resource_revision: str, content_hash: str, validation_summary: dict[str, object]) -> None:
    """记录导入审计快照（按导入任务与资源修订号幂等）。

    已存在相同 (import_run_id, resource_revision) 快照时直接返回；
    并发 worker 重放同一不可变快照时，已存在记录即视为成功恢复。

    Args:
        import_run_id: 导入任务 ID。
        resource_revision: CVAT 资源修订号。
        content_hash: 导出数据内容哈希。
        validation_summary: 校验摘要字典。
    """
    normalized_run_id = _uuid(import_run_id, "import_run_id")
    normalized_revision = _text(resource_revision, "resource_revision", max_length=200)
    repository = CvatDataRepository()
    if repository.find_audit_snapshot(import_run_id=normalized_run_id, resource_revision=normalized_revision) is not None:
        return
    key = hashlib.sha256(f"snapshot:{normalized_run_id}:{normalized_revision}".encode("utf-8")).hexdigest()
    try:
        repository.create_audit_snapshot(
            {
                "import_run_id": normalized_run_id,
                "resource_revision": normalized_revision,
                "label_schema_hash": "",
                "exported_at": None,
                "summary_json": {"content_hash": str(content_hash), "validation": dict(validation_summary)},
            },
            idempotency_key=key,
        )
    except PluginConflictError:
        # 同一不可变快照被并发 worker 重放时，已存在记录即为成功恢复。
        if repository.find_audit_snapshot(import_run_id=normalized_run_id, resource_revision=normalized_revision) is None:
            raise


__all__ = (
    "cancel_import_run",
    "create_import_run",
    "fail_import_run",
    "get_import_run",
    "list_import_runs",
    "record_audit_snapshot",
    "retry_import_run",
)
