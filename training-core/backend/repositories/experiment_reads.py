"""训练实验的 SDK V3 项目范围只读仓储。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from src.plugin_sdk.data import DataFilter, DataQuery, DataSort, PageDTO, RecordDTO


_MAX_IDENTIFIER_LENGTH = 64
_MAX_PAGE_SIZE = 200


def _identifier(value: object, *, field: str) -> str:
    text = str(value or "").strip()
    if not text or len(text) > _MAX_IDENTIFIER_LENGTH:
        raise ValueError(f"{field} 无效")
    return text


def _timestamp(value: object) -> str | None:
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


@dataclass(frozen=True)
class ExperimentReadRecord:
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
    records: tuple[ExperimentReadRecord, ...]
    total: int
    page: int
    page_size: int

    @classmethod
    def from_dto(cls, page: PageDTO) -> "ExperimentReadPage":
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
        self.__data = data

    def _repository(self):
        return self.__data.repository("Experiment")

    @staticmethod
    def _filters(project_id: object, *, experiment_id: object | None = None):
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
