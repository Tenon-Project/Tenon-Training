"""实验归档读取与待归档 Outbox 扫描的 SDK V3 声明式仓储。"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from datetime import datetime
from types import MappingProxyType
from typing import Any, Mapping

from src.plugin_sdk.data import (
    CreateRecord,
    DataClient,
    DataFilter,
    DataQuery,
    DataSort,
    PageDTO,
    RecordDTO,
    RecordKey,
)

from ..uuid_identifiers import canonical_uuid_text


_ARCHIVE_FIELDS = frozenset({
    "experiment_id", "project_id", "job_id", "bundle_object_key",
    "bundle_size_bytes", "bundle_sha256", "summary_json", "archived_at",
})
_JOB_FIELDS = frozenset({"experiment_id", "project_id", "state"})
_TERMINAL_STATES = ("completed", "failed", "preempted")
_PENDING_EVENT = "training.archive.pending"
_MAX_SCAN_SIZE = 200


def _canonical_uuid(value: object, *, field: str) -> str:
    """校验取值是规范小写带连字符的 UUID 文本。

    Raises:
        ValueError: 不是字符串、无法解析或不是规范形式。
    """
    if type(value) is not str:
        raise ValueError(f"{field} 必须是 UUID 字符串")
    try:
        normalized = str(uuid.UUID(value))
    except ValueError as exc:
        raise ValueError(f"{field} 必须是 UUID 字符串") from exc
    if normalized != value:
        raise ValueError(f"{field} 必须是规范 UUID")
    return value


def _json_object(value: object, *, field: str) -> Mapping[str, Any]:
    """把 JSON 取值归一为键排序的不可变映射。

    Raises:
        ValueError: 不是对象或无法序列化往返。
    """
    if type(value) is not dict:
        raise ValueError(f"{field} 必须是 JSON 对象")
    try:
        normalized = json.loads(json.dumps(value, ensure_ascii=False, sort_keys=True))
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field} 必须是 JSON 对象") from exc
    if type(normalized) is not dict:
        raise ValueError(f"{field} 必须是 JSON 对象")
    return MappingProxyType(normalized)


@dataclass(frozen=True, slots=True)
class ExperimentArchiveRecord:
    """实验归档记录的只读视图。

    Attributes:
        id: 归档记录 ID。
        experiment_id: 所属实验 ID。
        project_id: 所属项目 ID。
        job_id: 归档来源任务 ID。
        bundle_object_key: 归档包对象键。
        bundle_size_bytes: 归档包字节数。
        bundle_sha256: 归档包 SHA-256。
        summary: 归档摘要。
        archived_at: 归档时间文本。
    """

    id: str
    experiment_id: str
    project_id: str
    job_id: str
    bundle_object_key: str
    bundle_size_bytes: int
    bundle_sha256: str
    summary: Mapping[str, Any]
    archived_at: str

    @classmethod
    def from_dto(cls, value: object) -> "ExperimentArchiveRecord":
        """从宿主数据记录构造归档记录，校验字段集与取值范围。

        Raises:
            ValueError: 记录类型、字段集、大小、对象键、摘要、时间或 UUID 非法。
        """
        if type(value) is not RecordDTO or value.relations or set(value.fields) != _ARCHIVE_FIELDS:
            raise ValueError("归档仓储返回字段无效")
        fields = value.fields
        size = fields["bundle_size_bytes"]
        if type(size) is not int or size < 0:
            raise ValueError("归档大小无效")
        object_key = fields["bundle_object_key"]
        digest = fields["bundle_sha256"]
        archived_at = fields["archived_at"]
        if type(object_key) is not str or len(object_key) > 500:
            raise ValueError("归档对象键无效")
        if type(digest) is not str or len(digest) > 64:
            raise ValueError("归档摘要无效")
        if type(archived_at) is not str or not archived_at:
            raise ValueError("归档时间无效")
        return cls(
            id=_canonical_uuid(str(value.key.id), field="archive_id"),
            experiment_id=_canonical_uuid(fields["experiment_id"], field="experiment_id"),
            project_id=_canonical_uuid(fields["project_id"], field="project_id"),
            job_id=_canonical_uuid(fields["job_id"], field="job_id"),
            bundle_object_key=object_key,
            bundle_size_bytes=size,
            bundle_sha256=digest,
            summary=_json_object(fields["summary_json"], field="summary_json"),
            archived_at=archived_at,
        )

    def to_response(self) -> dict[str, object]:
        """展开为对外响应字段字典。"""
        return {
            "id": self.id,
            "experiment_id": self.experiment_id,
            "project_id": self.project_id,
            "job_id": self.job_id,
            "bundle_object_key": self.bundle_object_key,
            "bundle_size_bytes": self.bundle_size_bytes,
            "bundle_sha256": self.bundle_sha256,
            "summary_json": dict(self.summary),
            "archived_at": self.archived_at,
        }


@dataclass(frozen=True, slots=True)
class ArchiveCandidate:
    """待归档的终态任务候选。

    Attributes:
        job_id: 任务 ID。
        experiment_id: 所属实验 ID。
        project_id: 所属项目 ID。
        state: 任务终态。
    """

    job_id: str
    experiment_id: str
    project_id: str
    state: str

    @classmethod
    def from_dto(cls, value: object) -> "ArchiveCandidate":
        """从宿主数据记录构造候选，校验字段集与终态取值。

        Raises:
            ValueError: 记录类型、字段集、状态或 UUID 非法。
        """
        if type(value) is not RecordDTO or value.relations or set(value.fields) != _JOB_FIELDS:
            raise ValueError("归档候选仓储返回字段无效")
        fields = value.fields
        state = fields["state"]
        if type(state) is not str or state not in _TERMINAL_STATES:
            raise ValueError("归档候选状态无效")
        return cls(
            job_id=_canonical_uuid(str(value.key.id), field="job_id"),
            experiment_id=_canonical_uuid(fields["experiment_id"], field="experiment_id"),
            project_id=_canonical_uuid(fields["project_id"], field="project_id"),
            state=state,
        )


class ArchiveRepository:
    """固定查询形状的归档仓储，带受限的事务内扫描器。"""

    __slots__ = ("__data",)

    def __init__(self, data: DataClient) -> None:
        """绑定插件声明式数据客户端。

        Raises:
            TypeError: 传入的不是精确的 ``DataClient``。
        """
        if type(data) is not DataClient:
            raise TypeError("data 必须是精确 DataClient")
        self.__data = data

    def list_for_project(
        self, project_id: str, *, page: int, page_size: int,
    ) -> tuple[tuple[ExperimentArchiveRecord, ...], int]:
        """分页列出项目内的实验归档。

        Args:
            project_id: 项目 UUID。
            page: 页码，从 1 开始。
            page_size: 每页条数，1 到 200。

        Returns:
            归档记录元组与总条数。

        Raises:
            ValueError: UUID、分页参数非法或分页响应形状不符。
        """
        project = _canonical_uuid(project_id, field="project_id")
        if type(page) is not int or page < 1 or type(page_size) is not int or not 1 <= page_size <= 200:
            raise ValueError("归档分页范围无效")
        result = self.__data.repository("ExperimentArchive").list(DataQuery(
            filters=(DataFilter("project_id", "eq", project),),
            ordering=(DataSort("archived_at", "desc"), DataSort("id", "desc")),
            page=page,
            page_size=page_size,
            select=tuple(sorted(_ARCHIVE_FIELDS)),
        ))
        if type(result) is not PageDTO or result.page != page or result.page_size != page_size:
            raise ValueError("归档分页响应无效")
        return tuple(ExperimentArchiveRecord.from_dto(item) for item in result.records), result.total

    def get(self, archive_id: str) -> ExperimentArchiveRecord | None:
        """按主键读取单条归档记录。

        Args:
            archive_id: 归档 ID，接受大写或无连字符的 UUID 变体。

        Returns:
            归档记录；不存在时返回 ``None``。

        Raises:
            ValueError: 归档 ID 无法解析为 UUID。
        """
        # 面向调用方的标识统一归一（接受大写/无连字符变体）后按主键读取；
        # 宿主数据网关限制 `id` 主键不可作为过滤字段，故走 RecordKey 主键 get。
        identifier = canonical_uuid_text(str(archive_id).strip())
        if not identifier:
            raise ValueError("archive_id 无效")
        # canonical_uuid_text 对不可解析为 UUID 的字符串原样透传：这里显式拒绝，
        # 避免把非法主键构造成 RecordKey 打到宿主网关（HTTP 路由 uuid: 转换器已拦截，
        # 直调仓储层时同样快速失败而不是网关 500）。
        try:
            uuid.UUID(identifier)
        except ValueError as exc:
            raise ValueError("archive_id 无效") from exc
        result = self.__data.repository("ExperimentArchive").get(
            key=RecordKey(identifier), select=tuple(sorted(_ARCHIVE_FIELDS)),
        )
        if result is None:
            return None
        return ExperimentArchiveRecord.from_dto(result)

    def enqueue_pending(self, *, now: datetime, limit: int = _MAX_SCAN_SIZE) -> dict[str, int]:
        """扫描终态任务，为尚未归档且无待处理事件的候选补投归档事件。

        以 5 分钟为桶轮换扫描页并复用桶级幂等键，避免重复投递与热点。

        Args:
            now: 扫描时间，必须带时区。
            limit: 单轮候选上限，1 到 200。

        Returns:
            含 ``scanned`` 与 ``enqueued`` 计数的字典。

        Raises:
            ValueError: 时间、上限非法或任一分页响应形状不符。
        """
        if type(now) is not datetime or now.tzinfo is None:
            raise ValueError("归档扫描 now 必须包含时区")
        if type(limit) is not int or not 1 <= limit <= _MAX_SCAN_SIZE:
            raise ValueError("归档扫描上限必须在 1 到 200 之间")
        with self.__data.transaction() as transaction:
            def read_page(page: int) -> PageDTO:
                """读取并校验指定页的归档候选任务分页响应。"""
                jobs = transaction.repository("TrainingJob").list(DataQuery(
                    filters=(DataFilter("state", "in", _TERMINAL_STATES),),
                    ordering=(DataSort("id"),),
                    page=page,
                    page_size=limit,
                    select=tuple(sorted(_JOB_FIELDS)),
                ))
                if (type(jobs) is not PageDTO or jobs.page != page or jobs.page_size != limit
                        or len(jobs.records) != min(limit, max(0, jobs.total - (page - 1) * limit))):
                    raise ValueError("归档候选分页响应无效")
                return jobs

            jobs = read_page(1)
            pages = (jobs.total + limit - 1) // limit
            if pages > 1:
                page = 1 + (int(now.timestamp()) // 300) % pages
                if page != 1:
                    jobs = read_page(page)
            candidates = tuple(ArchiveCandidate.from_dto(item) for item in jobs.records)
            archives = transaction.repository("ExperimentArchive")
            outbox = transaction.repository("JobOutboxEvent")
            enqueued = 0
            for candidate in candidates:
                recovery_key = (
                    f"archive-pending:{candidate.job_id}:{int(now.timestamp()) // 300}"
                )
                archived = archives.list(DataQuery(
                    filters=(DataFilter("job_id", "eq", candidate.job_id),),
                    page_size=1,
                    select=("job_id",),
                ))
                if type(archived) is not PageDTO or archived.total < len(archived.records) or archived.total > 1:
                    raise ValueError("归档去重响应无效")
                if archived.records:
                    continue
                pending = outbox.list(DataQuery(
                    filters=(
                        DataFilter("aggregate_id", "eq", candidate.job_id),
                        DataFilter("event_type", "eq", _PENDING_EVENT),
                        DataFilter("published", "eq", False),
                    ),
                    page_size=1,
                    select=("event_type",),
                ))
                if type(pending) is not PageDTO or pending.total < len(pending.records) or pending.total > 1:
                    raise ValueError("归档 outbox 去重响应无效")
                if pending.records:
                    continue
                existing_bucket = outbox.list(DataQuery(
                    filters=(DataFilter("idempotency_key", "eq", recovery_key),),
                    page_size=1,
                    select=("event_type",),
                ))
                if (
                    type(existing_bucket) is not PageDTO
                    or existing_bucket.total < len(existing_bucket.records)
                    or existing_bucket.total > 1
                ):
                    raise ValueError("归档 outbox bucket 去重响应无效")
                if existing_bucket.records:
                    continue
                created = outbox.create(CreateRecord({
                    "aggregate_id": candidate.job_id,
                    "project_id": candidate.project_id,
                    "event_type": _PENDING_EVENT,
                    "payload_json": {
                        "job_id": candidate.job_id,
                        "project_id": candidate.project_id,
                        "experiment_id": candidate.experiment_id,
                        "state": candidate.state,
                    },
                    "published": False,
                }), idempotency_key=recovery_key, select=("event_type",))
                if type(created) is not RecordDTO:
                    raise ValueError("归档 outbox 创建响应无效")
                enqueued += int(created.created)
        return {"scanned": len(candidates), "enqueued": enqueued}


__all__ = ("ArchiveCandidate", "ArchiveRepository", "ExperimentArchiveRecord")
