"""训练 CodeSnapshot 的 SDK V3 项目范围只读仓储。"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime

from src.plugin_sdk.data import DataFilter, DataQuery, DataSort, RecordDTO


_MAX_IDENTIFIER_LENGTH = 64
_READY_STATUS = "ready"


def _identifier(value: object, *, field: str) -> str:
    """校验标识文本非空且未超长。

    Raises:
        ValueError: 文本为空或超长。
    """
    text = str(value or "").strip()
    if not text or len(text) > _MAX_IDENTIFIER_LENGTH:
        raise ValueError(f"{field} 无效")
    return text


def _timestamp(value: object) -> str | None:
    """把时间字段归一为 ISO 文本，空值归一为 None。"""
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


@dataclass(frozen=True)
class CodeSnapshotReadRecord:
    """代码快照的只读视图。

    Attributes:
        id: 快照 ID。
        project_id: 所属项目 ID。
        repository_id: 关联托管仓库 ID，上传来源时为空。
        upload_package_id: 关联上传包 ID，Git 来源时为空。
        source_kind: 来源类型，git 或 upload。
        commit_sha: 提交 SHA。
        content_hash: 内容哈希。
        object_key: 归档对象键。
        size_bytes: 归档字节数。
        branch: 分支名。
        ref: 引用名。
        archive_format: 归档格式。
        status: 物化状态。
        created_by_id: 创建者用户 ID。
        created_at: 创建时间 ISO 文本。
        updated_at: 更新时间 ISO 文本。
        upload_public_id: 上传包的对外标识，仅在解析上传身份时填充。
    """

    id: str
    project_id: str
    repository_id: str | None
    upload_package_id: str | None
    source_kind: str
    commit_sha: str
    content_hash: str
    object_key: str
    size_bytes: int
    branch: str
    ref: str
    archive_format: str
    status: str
    created_by_id: int
    created_at: str | None
    updated_at: str | None
    upload_public_id: str | None = None

    @classmethod
    def from_dto(cls, record: RecordDTO) -> "CodeSnapshotReadRecord":
        """从宿主数据记录构造只读视图。"""
        fields = record.fields
        repository_id = fields.get("repository_id")
        upload_package_id = fields.get("upload_package_id")
        return cls(
            id=str(record.key.id),
            project_id=str(fields["project_id"]),
            repository_id=str(repository_id) if repository_id not in (None, "") else None,
            upload_package_id=str(upload_package_id) if upload_package_id not in (None, "") else None,
            source_kind=str(fields.get("source_kind") or ""),
            commit_sha=str(fields.get("commit_sha") or ""),
            content_hash=str(fields.get("content_hash") or ""),
            object_key=str(fields.get("object_key") or ""),
            size_bytes=int(fields.get("size_bytes") or 0),
            branch=str(fields.get("branch") or ""),
            ref=str(fields.get("ref") or ""),
            archive_format=str(fields.get("archive_format") or ""),
            status=str(fields.get("status") or ""),
            created_by_id=int(fields["created_by_id"]),
            created_at=_timestamp(fields.get("created_at")),
            updated_at=_timestamp(fields.get("updated_at")),
        )


class CodeSnapshotReadRepository:
    """仅返回当前项目已物化完成的代码快照。"""

    __slots__ = ("__data",)

    def __init__(self, data):
        """绑定插件声明式数据客户端。"""
        self.__data = data

    def is_pending_for_project(
        self,
        project_id: object,
        snapshot_id: object,
    ) -> bool:
        """判断镜像是否仍在物化中。

        调度器据此区分「镜像还没准备好」与「镜像不存在」：前者应等待，
        后者是真实错误。

        Args:
            project_id: 项目 ID。
            snapshot_id: 镜像 ID。

        Returns:
            镜像处于 pending 或 running 时为真。
        """
        page = self.__data.repository("CodeSnapshot").list(DataQuery(
            filters=(
                DataFilter("project_id", "eq", _identifier(project_id, field="project_id")),
                DataFilter("id", "eq", _identifier(snapshot_id, field="snapshot_id")),
                DataFilter("status", "in", ("pending", "running")),
            ),
            page_size=1,
            select=("id",),
        ))
        return bool(page.records)

    def project_code(self, project_id: str) -> CodeSnapshotReadRecord | None:
        """读取项目的默认代码快照，优先返回已物化完成的一个。

        Args:
            project_id: 项目 ID。

        Returns:
            最新快照记录；项目没有 Git 来源快照时返回 ``None``。
        """
        repository = self.__data.repository("CodeSnapshot")
        filters = (
            DataFilter("project_id", "eq", _identifier(project_id, field="project_id")),
            DataFilter("source_kind", "eq", "git"),
        )
        for conditions in (filters + (DataFilter("status", "eq", _READY_STATUS),), filters):
            page = repository.list(DataQuery(
                filters=conditions,
                ordering=(DataSort("created_at", "desc"), DataSort("id", "desc")),
                page_size=1,
            ))
            if page.records:
                return CodeSnapshotReadRecord.from_dto(page.records[0])
        return None

    def get_ready_for_project(
        self,
        project_id: object,
        snapshot_id: object,
        *, resolve_upload_identity: bool = False,
    ) -> CodeSnapshotReadRecord | None:
        """在项目范围内读取已物化完成的代码快照。

        Args:
            project_id: 项目 ID。
            snapshot_id: 快照 ID。
            resolve_upload_identity: 上传来源时是否解析并复验上传包身份。

        Returns:
            匹配且状态为 ready 的快照；不满足条件时返回 ``None``。
        """
        page = self.__data.repository("CodeSnapshot").list(DataQuery(
            filters=(
                DataFilter("project_id", "eq", _identifier(project_id, field="project_id")),
                DataFilter("id", "eq", _identifier(snapshot_id, field="snapshot_id")),
                DataFilter("status", "eq", _READY_STATUS),
            ),
            page_size=1,
        ))
        if not page.records:
            return None
        snapshot = CodeSnapshotReadRecord.from_dto(page.records[0])
        if resolve_upload_identity and snapshot.source_kind == 'upload':
            if not snapshot.upload_package_id:
                return None
            uploads = self.__data.repository('CodeUploadPackage').list(DataQuery(
                filters=(DataFilter('project_id', 'eq', snapshot.project_id),
                         DataFilter('id', 'eq', snapshot.upload_package_id)),
                page_size=1, select=('upload_id', 'object_key', 'content_hash', 'size_bytes', 'status'),
            ))
            if not uploads.records:
                return None
            upload = uploads.records[0].fields
            if (upload['status'] != 'ready' or upload['object_key'] != snapshot.object_key
                    or upload['content_hash'] != snapshot.content_hash or upload['size_bytes'] != snapshot.size_bytes):
                return None
            snapshot = replace(snapshot, upload_public_id=str(upload['upload_id']))
        return snapshot


__all__ = ("CodeSnapshotReadRecord", "CodeSnapshotReadRepository")
