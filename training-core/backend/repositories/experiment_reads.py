"""训练实验的 SDK V3 项目范围只读仓储。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from src.plugin_sdk.data import DataFilter, DataQuery, DataSort, PageDTO, RecordDTO


_MAX_IDENTIFIER_LENGTH = 64
_MAX_PAGE_SIZE = 200


def _identifier(value: object, *, field: str) -> str:
    """校验标识符字段：去空白、非空且长度受限，返回规范化文本。"""
    text = str(value or "").strip()
    if not text or len(text) > _MAX_IDENTIFIER_LENGTH:
        raise ValueError(f"{field} 无效")
    return text


def _timestamp(value: object) -> str | None:
    """将 Host 返回的时间值归一化为 ISO 字符串；空值返回 None。"""
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


@dataclass(frozen=True)
class ExperimentReadRecord:
    """训练实验的只读记录，含代码仓库与提交 SHA 溯源字段。"""

    id: str
    project_id: str
    name: str
    description: str
    created_by_id: int
    git_repo: str
    git_commit_sha: str | None
    created_at: str | None
    updated_at: str | None

    @classmethod
    def from_dto(cls, record: RecordDTO) -> "ExperimentReadRecord":
        """从 Host 返回的 RecordDTO 构造只读实验记录。"""
        fields = record.fields
        commit = fields.get("git_commit_sha")
        return cls(
            id=str(record.key.id),
            project_id=str(fields["project_id"]),
            name=str(fields["name"]),
            description=str(fields.get("description") or ""),
            created_by_id=int(fields["created_by_id"]),
            git_repo=str(fields.get("git_repo") or ""),
            git_commit_sha=str(commit) if commit not in (None, "") else None,
            created_at=_timestamp(fields.get("created_at")),
            updated_at=_timestamp(fields.get("updated_at")),
        )


@dataclass(frozen=True)
class ExperimentReadPage:
    """训练实验的分页只读结果。"""

    records: tuple[ExperimentReadRecord, ...]
    total: int
    page: int
    page_size: int

    @classmethod
    def from_dto(cls, page: PageDTO) -> "ExperimentReadPage":
        """从 Host 返回的 PageDTO 构造分页结果。"""
        return cls(
            records=tuple(ExperimentReadRecord.from_dto(record) for record in page.records),
            total=int(page.total),
            page=int(page.page),
            page_size=int(page.page_size),
        )


class ExperimentReadRepository:
    """只允许按所属项目读取实验，防止 detail IDOR。"""

    __slots__ = ("__data",)

    def __init__(self, data):
        """初始化仓储：注入数据 API。"""
        self.__data = data

    def _repository(self):
        """返回底层 Experiment 数据仓储句柄。"""
        return self.__data.repository("Experiment")

    @staticmethod
    def _filters(project_id: object, *, experiment_id: object | None = None):
        """构造项目范围过滤条件，可选附加实验 ID 过滤。"""
        filters = [DataFilter("project_id", "eq", _identifier(project_id, field="project_id"))]
        if experiment_id is not None:
            filters.append(DataFilter("id", "eq", _identifier(experiment_id, field="experiment_id")))
        return tuple(filters)

    def list_for_project(
        self,
        project_id: object,
        *,
        page: int = 1,
        page_size: int = 50,
    ) -> ExperimentReadPage:
        """按创建时间倒序分页列出项目内实验。

        Args:
            project_id: 项目 ID。
            page: 页码。
            page_size: 每页大小，上限 200。

        Returns:
            分页的实验只读结果。

        Raises:
            ValueError: page_size 超出范围或标识符无效。
        """
        normalized_page_size = int(page_size)
        if not 1 <= normalized_page_size <= _MAX_PAGE_SIZE:
            raise ValueError("page_size 无效")
        result = self._repository().list(DataQuery(
            filters=self._filters(project_id),
            ordering=(DataSort("created_at", "desc"), DataSort("id", "desc")),
            page=int(page),
            page_size=normalized_page_size,
        ))
        return ExperimentReadPage.from_dto(result)

    def get_for_project(self, project_id: object, experiment_id: object) -> ExperimentReadRecord | None:
        """在项目范围内读取单个实验；不存在或越权时返回 None。"""
        result = self._repository().list(DataQuery(
            filters=self._filters(project_id, experiment_id=experiment_id),
            page_size=1,
        ))
        return ExperimentReadRecord.from_dto(result.records[0]) if result.records else None


__all__ = (
    "ExperimentReadPage",
    "ExperimentReadRecord",
    "ExperimentReadRepository",
)
