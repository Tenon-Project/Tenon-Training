"""training-cvat 的声明式数据仓储。

插件只接收 SDK 的冻结 ``RecordDTO``，在这里转换为本插件的不可变领域记录；
不向业务服务泄露动态 Django 模型、QuerySet 或事务对象。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Mapping

from src.plugin_sdk.data import (
    CreateRecord,
    DataFilter,
    DataQuery,
    DataSort,
    RecordDTO,
    RecordKey,
    RepositoryClient,
    UpdateRecord,
)
from src.plugin_sdk.runtime import get_context
from src.plugin_sdk.time import ensure_aware_datetime
from .exceptions import CvatUpstreamUnavailable


def _project_records(repository: RepositoryClient, project_id: str, ordering: tuple[DataSort, ...]) -> tuple[RecordDTO, ...]:
    """完整读取有界项目集合，分页变化或超限时拒绝返回截断列表。"""
    records: list[RecordDTO] = []
    identifiers: set[str] = set()
    total: int | None = None
    for page_number in range(1, 21):
        page = repository.list(DataQuery(filters=(DataFilter('project_id', 'eq', str(project_id)),),
            ordering=ordering, page=page_number, page_size=500))
        if total is None:
            total = page.total
        if page.total != total or total > 10_000:
            raise CvatUpstreamUnavailable(code='training_cvat.collection_unavailable')
        for record in page.records:
            identifier = str(record.key.id)
            if identifier in identifiers or record.fields.get('project_id') != str(project_id):
                raise CvatUpstreamUnavailable(code='training_cvat.collection_unavailable')
            identifiers.add(identifier)
            records.append(record)
        if len(records) == total:
            return tuple(records)
        if not page.records or len(records) > total:
            break
    raise CvatUpstreamUnavailable(code='training_cvat.collection_unavailable')


def _text(fields: Mapping[str, object], name: str) -> str:
    """读取文本字段，缺失或 None 时回退为空字符串。

    Args:
        fields: 记录字段映射。
        name: 字段名。

    Returns:
        字段值的字符串形式。
    """
    value = fields.get(name)
    return "" if value is None else str(value)


def _integer(fields: Mapping[str, object], name: str) -> int:
    """读取整数字段，缺失时回退为 0。

    Args:
        fields: 记录字段映射。
        name: 字段名。

    Returns:
        字段的整数值。

    Raises:
        ValueError: 字段值是布尔值时。
    """
    value = fields.get(name)
    if isinstance(value, bool):
        raise ValueError(f"{name} 不能是布尔值")
    return int(value or 0)


def _boolean(fields: Mapping[str, object], name: str) -> bool:
    """读取布尔字段，缺失时回退为 False。"""
    return bool(fields.get(name))


def _timestamp(fields: Mapping[str, object], name: str) -> datetime | None:
    """读取时间戳字段并统一为带时区的 datetime。

    Args:
        fields: 记录字段映射。
        name: 字段名。

    Returns:
        带时区的时间戳；字段缺失或为空时返回 None。
    """
    value = fields.get(name)
    if isinstance(value, datetime):
        return ensure_aware_datetime(value)
    if isinstance(value, str) and value:
        return ensure_aware_datetime(datetime.fromisoformat(value.replace("Z", "+00:00")))
    return None


def _record_key(value: str) -> RecordKey:
    """将字符串主键转换为 SDK RecordKey，纯十进制整数走 int 键。"""
    return RecordKey(int(value)) if value.isdecimal() else RecordKey(value)


def _optional_text(fields: Mapping[str, object], name: str) -> str | None:
    """读取可选文本字段，None 或空字符串回退为 None。"""
    value = fields.get(name)
    return str(value) if value not in (None, "") else None


def _json_list(fields: Mapping[str, object], name: str) -> tuple[str, ...]:
    """读取 JSON 列表字段为字符串元组，非列表时返回空元组。"""
    value = fields.get(name)
    if not isinstance(value, list):
        return ()
    return tuple(str(item) for item in value)


def _json_mapping(fields: Mapping[str, object], name: str) -> dict[str, object]:
    """读取 JSON 映射字段，键统一为字符串；非映射时返回空字典。"""
    value = fields.get(name)
    return {str(key): item for key, item in value.items()} if isinstance(value, Mapping) else {}


@dataclass(frozen=True)
class CvatConnectionRecord:
    """CVAT 连接的不可变领域记录，含最近一次连通性测试事实。"""

    id: str
    project_id: str
    name: str
    base_url: str
    token_secret_ref: str
    organization_slug: str
    enabled: bool
    created_by_user_id: int
    last_test_status: str
    last_tested_at: datetime | None
    last_test_version: str
    last_test_template_count: int
    last_test_error_code: str
    version: int
    created: bool
    created_at: datetime | None
    updated_at: datetime | None

    @classmethod
    def from_record(cls, record: RecordDTO) -> "CvatConnectionRecord":
        """从 SDK RecordDTO 构造连接领域记录。

        Args:
            record: SDK 返回的冻结记录 DTO。

        Returns:
            不可变的 CvatConnectionRecord。

        Raises:
            ValueError: 记录缺少并发版本号时。
        """
        fields = record.fields
        if record.version is None:
            raise ValueError("CVAT 连接缺少并发版本")
        return cls(
            id=str(record.key.id),
            project_id=_text(fields, "project_id"),
            name=_text(fields, "name"),
            base_url=_text(fields, "base_url"),
            token_secret_ref=_text(fields, "token_secret_ref"),
            organization_slug=_text(fields, "organization_slug"),
            enabled=_boolean(fields, "enabled"),
            created_by_user_id=_integer(fields, "created_by_user_id"),
            last_test_status=_text(fields, "last_test_status"),
            last_tested_at=_timestamp(fields, "last_tested_at"),
            last_test_version=_text(fields, "last_test_version"),
            last_test_template_count=_integer(fields, "last_test_template_count"),
            last_test_error_code=_text(fields, "last_test_error_code"),
            version=int(record.version),
            created=record.created,
            created_at=_timestamp(fields, "created_at"),
            updated_at=_timestamp(fields, "updated_at"),
        )


@dataclass(frozen=True)
class CvatImportRunRecord:
    """CVAT 导入任务的不可变领域记录。

    覆盖导入生命周期状态、外部租约、幂等键、内容哈希、校验摘要、
    目标数据集分支绑定以及取消/忽略/取代等标志位。
    """

    id: str
    project_id: str
    connection_id: str
    source_kind: str
    source_id: int
    source_name_snapshot: str
    dataset_name: str
    template_id: str
    format_name_snapshot: str
    include_images: bool
    requested_version: str
    cvat_request_id: str
    external_lease_id: str
    created_blob_hashes_json: tuple[str, ...]
    status: str
    progress: int
    progress_changed_at: datetime | None
    poll_count: int
    cancel_requested: bool
    dataset_id: str | None
    dataset_version_id: str | None
    consumption_profile_id: str | None
    content_hash: str
    data_entry_path: str
    validation_summary_json: dict[str, object]
    idempotency_key: str
    error_code: str
    error_summary: str
    created_by_user_id: int
    version: int
    created: bool
    created_at: datetime | None
    updated_at: datetime | None
    completed_at: datetime | None
    dismissed: bool = False
    card_cancelled: bool = False
    superseded_by_id: str | None = None
    target_dataset_id: str | None = None
    target_branch_id: str | None = None
    source_version_id: str | None = None
    bootstrap_main: bool = False

    @classmethod
    def from_record(cls, record: RecordDTO) -> "CvatImportRunRecord":
        """从 SDK RecordDTO 构造导入任务领域记录。

        Args:
            record: SDK 返回的冻结记录 DTO。

        Returns:
            不可变的 CvatImportRunRecord。

        Raises:
            ValueError: 记录缺少并发版本号时。
        """
        fields = record.fields
        if record.version is None:
            raise ValueError("CVAT 导入记录缺少并发版本")
        return cls(
            id=str(record.key.id),
            project_id=_text(fields, "project_id"),
            connection_id=_text(fields, "connection_id"),
            source_kind=_text(fields, "source_kind"),
            source_id=_integer(fields, "source_id"),
            source_name_snapshot=_text(fields, "source_name_snapshot"),
            dataset_name=_text(fields, "dataset_name"),
            template_id=_text(fields, "template_id"),
            format_name_snapshot=_text(fields, "format_name_snapshot"),
            include_images=_boolean(fields, "include_images"),
            requested_version=_text(fields, "requested_version"),
            cvat_request_id=_text(fields, "cvat_request_id"),
            external_lease_id=_text(fields, "external_lease_id"),
            created_blob_hashes_json=_json_list(fields, "created_blob_hashes_json"),
            status=_text(fields, "status"),
            progress=_integer(fields, "progress"),
            progress_changed_at=_timestamp(fields, "progress_changed_at"),
            poll_count=_integer(fields, "poll_count"),
            cancel_requested=_boolean(fields, "cancel_requested"),
            dataset_id=_optional_text(fields, "dataset_id"),
            dataset_version_id=_optional_text(fields, "dataset_version_id"),
            consumption_profile_id=_optional_text(fields, "consumption_profile_id"),
            content_hash=_text(fields, "content_hash"),
            data_entry_path=_text(fields, "data_entry_path"),
            validation_summary_json=_json_mapping(fields, "validation_summary_json"),
            idempotency_key=_text(fields, "idempotency_key"),
            error_code=_text(fields, "error_code"),
            error_summary=_text(fields, "error_summary"),
            created_by_user_id=_integer(fields, "created_by_user_id"),
            version=int(record.version),
            created=record.created,
            created_at=_timestamp(fields, "created_at"),
            updated_at=_timestamp(fields, "updated_at"),
            completed_at=_timestamp(fields, "completed_at"),
            dismissed=bool(fields.get("dismissed", False)),
            card_cancelled=bool(fields.get("card_cancelled", False)),
            superseded_by_id=_optional_text(fields, "superseded_by_id"),
            target_dataset_id=_optional_text(fields, "target_dataset_id"),
            target_branch_id=_optional_text(fields, "target_branch_id"),
            source_version_id=_optional_text(fields, "source_version_id"),
            bootstrap_main=bool(fields.get("bootstrap_main", False)),
        )


class CvatDataRepository:
    """当前调用上下文内三张 CVAT 插件表的固定操作集合。"""

    __slots__ = ("__connections", "__runs", "__audit_snapshots")

    def __init__(self, data=None):
        """初始化仓储，绑定当前调用上下文中的三个 CVAT 插件表。

        Args:
            data: 可选的数据客户端；缺省时取当前插件上下文的 data。
        """
        client = get_context().data if data is None else data
        self.__connections = client.repository("CvatConnection")
        self.__runs = client.repository("CvatImportRun")
        self.__audit_snapshots = client.repository("CvatImportAuditSnapshot")

    def create_connection(
        self,
        *,
        project_id: str,
        name: str,
        base_url: str,
        token_secret_ref: str,
        organization_slug: str,
        enabled: bool,
        created_by_user_id: int,
        idempotency_key: str,
    ) -> CvatConnectionRecord:
        """创建 CVAT 连接记录（幂等键防重）。

        Args:
            project_id: 所属训练项目 ID。
            name: 连接名称。
            base_url: CVAT 服务地址。
            token_secret_ref: Token 的 Secret 引用。
            organization_slug: CVAT 组织标识。
            enabled: 是否启用。
            created_by_user_id: 创建者用户 ID。
            idempotency_key: 幂等键。

        Returns:
            创建后的连接领域记录。
        """
        record = self.__connections.create(
            CreateRecord({
                "project_id": str(project_id),
                "name": str(name),
                "base_url": str(base_url),
                "token_secret_ref": str(token_secret_ref),
                "organization_slug": str(organization_slug),
                "enabled": bool(enabled),
                "created_by_user_id": int(created_by_user_id),
            }),
            idempotency_key=str(idempotency_key),
        )
        return CvatConnectionRecord.from_record(record)

    def list_connections(self, project_id: str) -> tuple[CvatConnectionRecord, ...]:
        """读取完整的项目连接列表。

        Args:
            project_id: 训练项目 ID。

        Returns:
            按名称与 ID 排序的连接记录元组；集合超限时抛 CvatUpstreamUnavailable。
        """
        records = _project_records(self.__connections, project_id, (DataSort('name'), DataSort('id')))
        return tuple(CvatConnectionRecord.from_record(record) for record in records)

    def get_connection(self, connection_id: str) -> CvatConnectionRecord | None:
        """按 ID 读取单个连接记录。

        Args:
            connection_id: 连接 ID。

        Returns:
            连接领域记录；不存在时返回 None。
        """
        record = self.__connections.get(key=_record_key(connection_id))
        return CvatConnectionRecord.from_record(record) if record is not None else None

    def update_connection(
        self,
        connection: CvatConnectionRecord,
        changes: Mapping[str, object],
    ) -> CvatConnectionRecord:
        """以乐观版本号更新连接记录。

        Args:
            connection: 当前连接记录，其 version 作为期望版本。
            changes: 待更新字段映射。

        Returns:
            更新后的连接领域记录。
        """
        record = self.__connections.update(
            _record_key(connection.id),
            UpdateRecord(dict(changes)),
            expected_version=connection.version,
        )
        return CvatConnectionRecord.from_record(record)

    def delete_connection(self, connection: CvatConnectionRecord) -> None:
        """以乐观版本号删除连接记录。

        Args:
            connection: 待删除的连接记录。
        """
        self.__connections.delete(
            _record_key(connection.id),
            expected_version=connection.version,
        )

    def has_active_import_runs(self, connection: CvatConnectionRecord) -> bool:
        """判断连接下是否存在进行中的导入任务。

        Args:
            connection: 待检查的连接记录。

        Returns:
            存在 queued/exporting/waiting_cvat/importing/validating
            状态任务时返回 True。
        """
        result = self.__connections.related(
            _record_key(connection.id),
            relation="import_runs",
            query=DataQuery(
                filters=(DataFilter("status", "in", (
                    "queued", "exporting", "waiting_cvat", "importing", "validating",
                )),),
                ordering=(DataSort("id"),),
                page_size=100,
            ),
        )
        return bool(result is not None and result.total)

    def get_import_run(self, import_run_id: str) -> CvatImportRunRecord | None:
        """按 ID 读取单个导入任务记录。

        Args:
            import_run_id: 导入任务 ID。

        Returns:
            导入任务领域记录；不存在时返回 None。
        """
        record = self.__runs.get(key=_record_key(import_run_id))
        return CvatImportRunRecord.from_record(record) if record is not None else None

    def list_import_runs(self, project_id: str) -> tuple[CvatImportRunRecord, ...]:
        """按创建时间倒序读取完整的项目导入记录。

        Args:
            project_id: 训练项目 ID。

        Returns:
            导入任务记录元组；集合超限时抛 CvatUpstreamUnavailable。
        """
        records = _project_records(self.__runs, project_id, (DataSort('created_at', 'desc'), DataSort('id', 'desc')))
        return tuple(CvatImportRunRecord.from_record(record) for record in records)

    def find_completed_source(self, project_id: str, dataset_id: str, version_id: str):
        """查找数据集版本对应的最早 completed 导入记录。

        Args:
            project_id: 训练项目 ID。
            dataset_id: 数据集 ID。
            version_id: 数据集版本 ID。

        Returns:
            匹配的导入记录；无匹配时返回 None。
        """
        result = self.__runs.list(DataQuery(filters=(
            DataFilter("project_id", "eq", project_id),
            DataFilter("dataset_id", "eq", dataset_id),
            DataFilter("dataset_version_id", "eq", version_id),
            DataFilter("status", "eq", "completed"),
        ), ordering=(DataSort("created_at", "asc"), DataSort("id", "asc")), page_size=1))
        return CvatImportRunRecord.from_record(result.records[0]) if result.records else None

    def active_updates(self, project_id: str, dataset_id: str, branch_id: str):
        """查询指向目标数据集分支的进行中导入记录（用于并发更新判定）。

        Args:
            project_id: 训练项目 ID。
            dataset_id: 目标数据集 ID。
            branch_id: 目标分支 ID。

        Returns:
            匹配的记录列表（至多一条）。
        """
        result = self.__runs.list(DataQuery(filters=(
            DataFilter("project_id", "eq", project_id),
            DataFilter("target_dataset_id", "eq", dataset_id),
            DataFilter("target_branch_id", "eq", branch_id),
            DataFilter("status", "in", ["queued", "exporting", "waiting_cvat", "importing", "validating"]),
        ), page_size=1))
        return result.records

    def find_import_runs_by_idempotency(self, idempotency_key: str) -> tuple[CvatImportRunRecord, ...]:
        """按幂等键查找导入记录，用于重放判定。

        Args:
            idempotency_key: 幂等键。

        Returns:
            匹配的导入记录元组。
        """
        result = self.__runs.list(DataQuery(
            filters=(DataFilter("idempotency_key", "eq", str(idempotency_key)),),
            ordering=(DataSort("created_at", "desc"), DataSort("id", "desc")),
            page_size=100,
        ))
        return tuple(CvatImportRunRecord.from_record(record) for record in result.records)

    def create_import_run(
        self,
        values: Mapping[str, object],
        *,
        idempotency_key: str,
    ) -> CvatImportRunRecord:
        """创建导入任务记录（幂等键防重）。

        Args:
            values: 待写入的字段映射。
            idempotency_key: 幂等键。

        Returns:
            创建后的导入任务领域记录。
        """
        record = self.__runs.create(
            CreateRecord(dict(values)),
            idempotency_key=str(idempotency_key),
        )
        return CvatImportRunRecord.from_record(record)

    def update_import_run(
        self,
        import_run: CvatImportRunRecord,
        changes: Mapping[str, object],
    ) -> CvatImportRunRecord:
        """以乐观版本号更新导入任务记录。

        进度真实推进且未显式携带 progress_changed_at 时，自动刷新
        该时间戳，作为进度停滞超时判定的起点。

        Args:
            import_run: 当前导入任务记录，其 version 作为期望版本。
            changes: 待更新字段映射。

        Returns:
            更新后的导入任务领域记录。
        """
        fields = dict(changes)
        # 进度停滞判定超时以 progress_changed_at 起算，任何真实进度推进都必须刷新该时间戳。
        if 'progress' in fields and int(fields['progress']) != import_run.progress and 'progress_changed_at' not in fields:
            fields['progress_changed_at'] = datetime.now(timezone.utc)
        record = self.__runs.update(
            _record_key(import_run.id),
            UpdateRecord(fields),
            expected_version=import_run.version,
        )
        return CvatImportRunRecord.from_record(record)

    def find_audit_snapshot(
        self,
        *,
        import_run_id: str,
        resource_revision: str,
    ) -> RecordDTO | None:
        """按导入任务 ID 与资源修订号查找审计快照。

        Args:
            import_run_id: 导入任务 ID。
            resource_revision: CVAT 资源修订号。

        Returns:
            匹配的原始记录 DTO；无匹配时返回 None。
        """
        result = self.__audit_snapshots.list(DataQuery(
            filters=(
                DataFilter("import_run_id", "eq", str(import_run_id)),
                DataFilter("resource_revision", "eq", str(resource_revision)),
            ),
            page_size=1,
        ))
        return result.records[0] if result.records else None

    def create_audit_snapshot(
        self,
        values: Mapping[str, object],
        *,
        idempotency_key: str,
    ) -> RecordDTO:
        """创建导入审计快照记录（幂等键防重）。

        Args:
            values: 待写入的字段映射。
            idempotency_key: 幂等键。

        Returns:
            创建后的原始记录 DTO。
        """
        return self.__audit_snapshots.create(
            CreateRecord(dict(values)),
            idempotency_key=str(idempotency_key),
        )


__all__ = ("CvatConnectionRecord", "CvatDataRepository", "CvatImportRunRecord")
