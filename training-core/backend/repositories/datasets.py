"""数据集版本、文件、分支与标签的声明式持久化仓储。"""

from __future__ import annotations

import hashlib
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from typing import Mapping

from src.plugin_sdk.data import (
    CreateRecord, DataFilter, DataQuery, DataSort, RecordKey, UpdateRecord,
)


FIELDS = {
    "Dataset": (
        "project_id", "name", "archived", "created_at", "version", "idempotency_key",
    ),
    "DatasetVersion": (
        "dataset_id", "project_id", "version", "content_hash", "manifest_object_key",
        "total_size_bytes", "source_uri", "branch_id", "parent_version_id",
        "created_by_id", "created_at", "row_version", "idempotency_key",
    ),
    "DatasetFile": (
        "version_id", "path", "blob_hash", "size_bytes", "mime_type", "is_symlink",
        "link_target", "created_at", "idempotency_key",
    ),
    "DatasetBlobReference": (
        "blob_hash", "size_bytes", "ref_count", "last_referenced_at", "version",
        "idempotency_key",
    ),
    "DatasetBranch": (
        "dataset_id", "name", "parent_version_id", "head_version_id", "is_locked",
        "created_by_id", "created_at", "version", "idempotency_key",
    ),
    "DatasetTag": (
        "dataset_id", "version_id", "name", "message", "is_locked", "created_by_id",
        "created_at", "version", "idempotency_key",
    ),
}

VERSIONED = frozenset({"Dataset", "DatasetVersion", "DatasetBlobReference", "DatasetBranch", "DatasetTag"})


def stable_key(prefix: str, *values: object) -> str:
    """按取值摘要派生稳定幂等键。"""
    digest = hashlib.sha256("\0".join(str(value) for value in values).encode()).hexdigest()
    return f"{prefix}:{digest}"


def _time(value: object) -> datetime | None:
    """把时间字段归一为 datetime，空值归一为 None。"""
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return value
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


@dataclass(frozen=True, slots=True)
class DatasetRecord:
    """数据集领域模型的统一只读视图。

    各模型字段并集于此，按 ``model`` 区分实际使用的字段子集。

    Attributes:
        model: 模型名。
        id: 记录 ID。
        project_id: 所属项目 ID。
        dataset_id: 所属数据集 ID。
        version_id: 所属数据集版本 ID。
        name: 名称。
        archived: 数据集是否已归档。
        version_name: 版本号名称，仅 DatasetVersion 使用。
        content_hash: 内容哈希。
        manifest_object_key: 清单对象键。
        total_size_bytes: 版本总字节数。
        source_uri: 来源 URI。
        branch_id: 分支 ID。
        parent_version_id: 父版本 ID。
        head_version_id: 分支头版本 ID。
        path: 文件路径。
        blob_hash: 内容块哈希。
        size_bytes: 字节数。
        mime_type: MIME 类型。
        is_symlink: 是否符号链接。
        link_target: 链接目标。
        ref_count: 引用计数。
        is_locked: 是否锁定。
        message: 标签说明。
        created_by_id: 创建者用户 ID。
        created_at: 创建时间。
        updated_at: 更新时间。
        concurrency_version: 乐观锁版本号。
        idempotency_key: 幂等键。
        created: 本次调用是否为新建。
    """

    model: str
    id: str
    project_id: str = ""
    dataset_id: str = ""
    version_id: str = ""
    name: str = ""
    archived: bool = False
    version_name: str = ""
    content_hash: str = ""
    manifest_object_key: str = ""
    total_size_bytes: int = 0
    source_uri: str | None = None
    branch_id: str = ""
    parent_version_id: str = ""
    head_version_id: str = ""
    path: str = ""
    blob_hash: str = ""
    size_bytes: int = 0
    mime_type: str = ""
    is_symlink: bool = False
    link_target: str = ""
    ref_count: int = 0
    is_locked: bool = False
    message: str = ""
    created_by_id: int = 0
    created_at: datetime | None = None
    updated_at: datetime | None = None
    concurrency_version: int = 0
    idempotency_key: str = ""
    created: bool = False

    @property
    def version(self):
        """对外暴露的并发版本：数据集版本用版本号名称，其余用行版本号。"""
        return self.version_name if self.model == "DatasetVersion" else self.concurrency_version

    @classmethod
    def from_dto(cls, model: str, value) -> "DatasetRecord":
        """从宿主数据记录构造统一视图，校验字段集与并发版本。

        Raises:
            ValueError: 字段集与模型声明不符或并发版本不一致。
        """
        fields = value.fields
        if set(fields) != set(FIELDS[model]):
            raise ValueError(f"{model} Host 返回字段无效")
        version_field = "row_version" if model == "DatasetVersion" else "version"
        concurrency_version = int(fields.get(version_field) or 0)
        if model in VERSIONED and (
            type(value.version) is not int or value.version != concurrency_version
        ):
            raise ValueError(f"{model} Host 并发版本无效")
        return cls(
            model=model, id=str(value.key.id), project_id=str(fields.get("project_id") or ""),
            dataset_id=str(fields.get("dataset_id") or ""),
            version_id=str(fields.get("version_id") or ""), name=str(fields.get("name") or ""),
            archived=bool(fields.get("archived")),
            version_name=str(fields.get("version") or "") if model == "DatasetVersion" else "",
            content_hash=str(fields.get("content_hash") or ""),
            manifest_object_key=str(fields.get("manifest_object_key") or ""),
            total_size_bytes=int(fields.get("total_size_bytes") or 0),
            source_uri=(
                None if fields.get("source_uri") in (None, "")
                else str(fields["source_uri"])
            ),
            branch_id=str(fields.get("branch_id") or ""),
            parent_version_id=str(fields.get("parent_version_id") or ""),
            head_version_id=str(fields.get("head_version_id") or ""),
            path=str(fields.get("path") or ""), blob_hash=str(fields.get("blob_hash") or ""),
            size_bytes=int(fields.get("size_bytes") or 0),
            mime_type=str(fields.get("mime_type") or ""),
            is_symlink=bool(fields.get("is_symlink")),
            link_target=str(fields.get("link_target") or ""),
            ref_count=int(fields.get("ref_count") or 0), is_locked=bool(fields.get("is_locked")),
            message=str(fields.get("message") or ""),
            created_by_id=int(fields.get("created_by_id") or 0),
            created_at=_time(fields.get("created_at")),
            updated_at=_time(fields.get("updated_at")),
            concurrency_version=concurrency_version,
            idempotency_key=str(fields.get("idempotency_key") or ""),
            created=bool(value.created),
        )


@dataclass(frozen=True, slots=True)
class DatasetJobReference:
    """训练任务对数据集版本的引用摘要。

    Attributes:
        id: 任务 ID。
        state: 任务状态。
        dataset_version_ids: 引用的数据集版本 ID。
    """

    id: str
    state: str
    dataset_version_ids: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class DatasetRecordPage:
    """数据集记录分页结果。

    Attributes:
        records: 当页记录。
        total: 总条数。
    """

    records: tuple[DatasetRecord, ...]
    total: int


class DatasetRepository:
    """数据集领域模型的通用声明式读写仓储。"""

    __slots__ = ("data",)

    def __init__(self, data) -> None:
        """绑定插件声明式数据客户端。"""
        self.data = data

    def first(self, model: str, filters=(), *, ordering=()) -> DatasetRecord | None:
        """按过滤条件读取首条记录。

        Returns:
            首条记录；无匹配时返回 ``None``。
        """
        page = self.data.repository(model).list(DataQuery(
            filters=tuple(filters), ordering=tuple(ordering), page_size=1,
            select=FIELDS[model],
        ))
        return DatasetRecord.from_dto(model, page.records[0]) if page.records else None

    def get(self, model: str, record_id: str) -> DatasetRecord | None:
        """按 ID 读取单条记录。"""
        return self.first(model, (DataFilter("id", "eq", record_id),))

    def count(self, model: str, filters=()) -> int:
        """精确计数：只执行一条 point 查询读取 total（page_size=1，不拉取全量行）。"""
        page = self.data.repository(model).list(DataQuery(
            filters=tuple(filters), page=1, page_size=1, select=("id",),
        ))
        return int(page.total or 0)

    def dataset_page(self, project_id: str, *, page: int, page_size: int, active_only=False) -> DatasetRecordPage:
        filters = (DataFilter("project_id", "eq", project_id),)
        if active_only:
            filters += (DataFilter("archived", "eq", False),)
        result = self.data.repository('Dataset').list(DataQuery(
            filters=filters,
            ordering=(DataSort('name'), DataSort('id')),
            page=page, page_size=page_size, select=FIELDS['Dataset'],
        ))
        return DatasetRecordPage(
            tuple(DatasetRecord.from_dto('Dataset', row) for row in result.records), result.total,
        )

    def version_page(self, dataset_id: str, *, page: int, page_size: int) -> DatasetRecordPage:
        """分页列出数据集的版本，按创建时间倒序。"""
        result = self.data.repository('DatasetVersion').list(DataQuery(
            filters=(DataFilter('dataset_id', 'eq', dataset_id),),
            ordering=(DataSort('created_at', 'desc'), DataSort('id', 'desc')),
            page=page, page_size=page_size, select=FIELDS['DatasetVersion'],
        ))
        return DatasetRecordPage(
            tuple(DatasetRecord.from_dto('DatasetVersion', row) for row in result.records),
            int(result.total or 0),
        )

    def top(self, model: str, filters=(), *, ordering=(), limit: int = 10):
        """只读取受限的首页数据，不要求加载整个目录。

        Args:
            model: 模型名。
            filters: 过滤条件。
            ordering: 排序声明，缺少排序主键时自动补上。
            limit: 期望条数，实际夹在 1 到 500 之间。

        Returns:
            记录元组。

        Raises:
            ValueError: 首页记录数与总数不一致。
        """
        page_size = max(1, min(int(limit), 500))
        ordering = tuple(ordering)
        key_field = 'blob_hash' if model == 'DatasetBlobReference' else 'id'
        if not any(sort.field == key_field for sort in ordering):
            ordering += (DataSort(key_field),)
        page = self.data.repository(model).list(DataQuery(
            filters=tuple(filters), ordering=tuple(ordering), page=1,
            page_size=page_size, select=FIELDS[model],
        ))
        if page.total < 0 or len(page.records) != min(page_size, page.total):
            raise ValueError(f"{model} 首页面结果不完整")
        return tuple(DatasetRecord.from_dto(model, value) for value in page.records)

    def all(self, model: str, filters=(), *, ordering=(), maximum=10_000):
        """分页读取全部匹配记录，校验总量稳定且无重复。

        Args:
            model: 模型名。
            filters: 过滤条件。
            ordering: 排序声明，缺少排序主键时自动补上。
            maximum: 总量上限。

        Returns:
            记录元组。

        Raises:
            ValueError: 上限非正、超过上限，或分页过程出现总量漂移与重复记录。
        """
        records = []
        seen = set()
        page_number = 1
        page_size = min(500, maximum)
        expected_total = None
        ordering = tuple(ordering)
        key_field = 'blob_hash' if model == 'DatasetBlobReference' else 'id'
        if not any(sort.field == key_field for sort in ordering):
            ordering += (DataSort(key_field),)
        if page_size <= 0:
            raise ValueError(f"{model} 声明查询上限必须为正数")
        while True:
            page = self.data.repository(model).list(DataQuery(
                filters=tuple(filters), ordering=tuple(ordering), page=page_number,
                page_size=page_size, select=FIELDS[model],
            ))
            if page.total < 0 or page.total > maximum:
                raise ValueError(f"{model} 声明查询超过 {maximum} 条上限")
            if expected_total is None:
                expected_total = page.total
            if page.total != expected_total or len(page.records) != min(page_size, expected_total - len(records)):
                raise ValueError(f"{model} 分页查询结果不完整")
            for value in page.records:
                record = DatasetRecord.from_dto(model, value)
                if record.id in seen:
                    raise ValueError(f"{model} 分页查询存在重复记录")
                seen.add(record.id)
                records.append(record)
            if len(records) == expected_total:
                return tuple(records)
            page_number += 1

    def create(self, model: str, values: Mapping[str, object], *, write_key: str):
        """按幂等键创建记录。"""
        value = self.data.repository(model).create(
            CreateRecord(dict(values)), idempotency_key=write_key, select=FIELDS[model],
        )
        return DatasetRecord.from_dto(model, value)

    def update(self, current: DatasetRecord, changes: Mapping[str, object]):
        """按乐观锁版本号更新记录。

        Raises:
            ValueError: 模型不支持更新（无并发版本字段）。
        """
        if current.model not in VERSIONED:
            raise ValueError(f"{current.model} 不支持更新")
        value = self.data.repository(current.model).update(
            RecordKey(current.id), UpdateRecord(dict(changes)),
            expected_version=current.concurrency_version, select=FIELDS[current.model],
        )
        return DatasetRecord.from_dto(current.model, value)

    def files(self, version_id: str):
        repository = self.data.repository('DatasetFile')
        total = None
        offset = 0
        previous = None
        while True:
            page = repository.list(DataQuery(
                filters=(DataFilter('version_id', 'eq', version_id),),
                ordering=(DataSort('path'), DataSort('id')), page=offset // 500 + 1,
                page_size=500, select=FIELDS['DatasetFile'],
            ))
            if total is None:
                total = page.total
            if page.total != total or len(page.records) != min(500, total - offset):
                raise ValueError("DatasetFile 分页查询结果不完整")
            for value in page.records:
                row = DatasetRecord.from_dto('DatasetFile', value)
                if row.version_id != str(version_id) or row.path == previous:
                    raise ValueError("DatasetFile 版本或路径不一致")
                previous = row.path
                yield row
            offset += len(page.records)
            if offset == total:
                return

    def copy_files(self, version_id, files):
        repository = self.data.repository('DatasetFile')
        pending = []
        counts = Counter()
        for item in files:
            if item.blob_hash:
                counts[item.blob_hash] += 1
            key = stable_key('dataset-file', version_id, item.path)
            pending.append((key, CreateRecord({
                'version_id': version_id, 'path': item.path, 'blob_hash': item.blob_hash,
                'size_bytes': item.size_bytes, 'mime_type': item.mime_type,
                'is_symlink': item.is_symlink, 'link_target': item.link_target,
            })))
            if len(pending) == 200:
                repository.create_many(tuple(pending))
                pending.clear()
        if pending:
            repository.create_many(tuple(pending))
        hashes = tuple(sorted(counts))
        for start in range(0, len(hashes), 200):
            references = self.all('DatasetBlobReference', (
                DataFilter('blob_hash', 'in', hashes[start:start + 200]),
            ), maximum=200)
            for reference in references:
                self.update(reference, {'ref_count': reference.ref_count + counts[reference.blob_hash]})

    def delete_files(self, files: tuple[DatasetRecord, ...]) -> None:
        self.data.repository('DatasetFile').delete_many(tuple(RecordKey(row.id) for row in files))

    def delete(self, current: DatasetRecord) -> None:
        """删除记录；支持并发版本的模型带版本号删除。"""
        expected = current.concurrency_version if current.model in VERSIONED else None
        self.data.repository(current.model).delete(
            RecordKey(current.id), expected_version=expected,
        )

    def emit_event(
        self, *, event_type: str, aggregate_id: str, project_id: str,
        payload: Mapping[str, object], generation: object,
    ) -> None:
        """按事件类型、聚合根与世代派生的幂等键写入未发布的 Outbox 事件。"""
        self.data.repository("JobOutboxEvent").create(
            CreateRecord({
                "aggregate_id": aggregate_id, "project_id": project_id,
                "event_type": event_type, "payload_json": dict(payload), "published": False,
            }), idempotency_key=stable_key(event_type, aggregate_id, generation),
            select=("event_type",),
        )

    def has_deletion_event(
        self,
        aggregate_id: str,
        *,
        event_type: str,
        approval_id: str,
        project_id: str,
    ) -> bool:
        """判断最近的事件中是否已有指定审批 ID 触发的删除事件。

        Args:
            aggregate_id: 聚合根 ID。
            event_type: 事件类型。
            approval_id: 审批 ID。
            project_id: 所属项目 ID。

        Returns:
            命中时返回真；任一参数为空时直接返回假。
        """
        if not aggregate_id or not event_type or not approval_id or not project_id:
            return False
        result = self.data.repository("JobOutboxEvent").list(DataQuery(
            filters=(
                DataFilter("aggregate_id", "eq", aggregate_id),
                DataFilter("project_id", "eq", project_id),
                DataFilter("event_type", "eq", event_type),
            ),
            ordering=(DataSort("created_at", "desc"), DataSort("id", "desc")),
            page=1,
            page_size=20,
            select=("project_id", "payload_json"),
        ))
        for value in result.records:
            payload = value.fields.get("payload_json")
            if isinstance(payload, dict) and str(payload.get("approval_id") or "") == approval_id:
                return True
        return False

    def jobs_for_project(self, project_id: str):
        from .deletion_batches import scan_jobs
        for value in scan_jobs(self.data, ("state", "dataset_version_ids_json"),
                               (DataFilter("project_id", "eq", project_id),)):
            raw_ids = value.fields["dataset_version_ids_json"]
            if not isinstance(raw_ids, (list, tuple)):
                raise ValueError("TrainingJob dataset_version_ids_json 无效")
            yield DatasetJobReference(
                id=str(value.key.id), state=str(value.fields["state"]),
                dataset_version_ids=tuple(str(item) for item in raw_ids),
            )


__all__ = ("DatasetJobReference", "DatasetRecord", "DatasetRepository", "stable_key")
