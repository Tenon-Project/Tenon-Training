"""项目范围 Secret 元数据的声明式仓储（不含明文值）。"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from types import MappingProxyType
from typing import Mapping

from src.plugin_sdk.data import (
    CreateRecord,
    DataClient,
    DataFilter,
    DataPredicate,
    DataQuery,
    DataSort,
    PageDTO,
    RecordDTO,
    RecordKey,
    UpdateRecord,
)
from src.plugin_sdk.time import parse_datetime_value


_FIELDS = frozenset({
    "project_id", "name", "description", "host_secret_ref", "host_claim_token",
    "host_claim_id", "host_claim_generation", "masked_value",
    "metadata_json", "expires_at", "revoked_at", "last_used_at",
    "created_by_id", "updated_by_id", "created_at", "updated_at", "version",
})

_JOB_FIELDS = frozenset({
    "project_id", "state", "secret_refs_json", "secret_bindings_json",
})


def _identifier(value: object, *, field: str, maximum: int = 160) -> str:
    """校验标识符字段：去空白、非空且长度受限。"""
    result = str(value or "").strip()
    if not result or len(result) > maximum:
        raise ValueError(f"{field} 无效")
    return result


def _timestamp(value: object, *, field: str, nullable: bool = True) -> datetime | None:
    """解析必须带时区的时间值；nullable=False 时缺失即抛错。"""
    result = parse_datetime_value(value)
    if result is None:
        if nullable:
            return None
        raise ValueError(f"{field} 无效")
    if result.tzinfo is None:
        raise ValueError(f"{field} 必须包含时区")
    return result


def _metadata(value: object) -> Mapping[str, object]:
    """把 metadata JSON 字段规范化为只读 Mapping。"""
    if type(value) is not dict:
        raise ValueError("Secret metadata_json 无效")
    try:
        normalized = json.loads(json.dumps(value, ensure_ascii=False, sort_keys=True))
    except (TypeError, ValueError) as exc:
        raise ValueError("Secret metadata_json 无效") from exc
    return MappingProxyType(normalized)


@dataclass(frozen=True, slots=True)
class ProjectSecretRecord:
    """项目 Secret 元数据记录：宿主引用、认领令牌与掩码值。"""

    id: str
    project_id: str
    name: str
    description: str
    host_secret_ref: str
    host_claim_token: str
    host_claim_id: str | None
    host_claim_generation: int
    masked_value: str
    metadata: Mapping[str, object]
    expires_at: datetime | None
    revoked_at: datetime | None
    last_used_at: datetime | None
    created_by_id: int
    updated_by_id: int
    created_at: datetime
    updated_at: datetime
    version: int
    created: bool

    @classmethod
    def from_dto(cls, value: object) -> "ProjectSecretRecord":
        """从 Host 返回的 RecordDTO 构造 Secret 记录，严格校验字段集与并发版本。"""
        if type(value) is not RecordDTO or value.relations or set(value.fields) != _FIELDS:
            raise ValueError("TrainingProjectSecret Host 返回字段无效")
        fields = value.fields
        if type(value.version) is not int or value.version < 0 or fields["version"] != value.version:
            raise ValueError("TrainingProjectSecret Host 并发版本无效")
        for field in ("created_by_id", "updated_by_id"):
            if type(fields[field]) is not int or fields[field] < 0:
                raise ValueError(f"{field} 无效")
        if type(fields["host_claim_generation"]) is not int or fields["host_claim_generation"] < 0:
            raise ValueError("host_claim_generation 无效")
        return cls(
            id=str(value.key.id),
            project_id=str(fields["project_id"]),
            name=str(fields["name"]),
            description=str(fields["description"] or ""),
            host_secret_ref=str(fields["host_secret_ref"]),
            host_claim_token=str(fields["host_claim_token"] or ""),
            host_claim_id=(str(fields["host_claim_id"]) if fields["host_claim_id"] else None),
            host_claim_generation=fields["host_claim_generation"],
            masked_value=str(fields["masked_value"] or "***ENCRYPTED***"),
            metadata=_metadata(fields["metadata_json"]),
            expires_at=_timestamp(fields["expires_at"], field="expires_at"),
            revoked_at=_timestamp(fields["revoked_at"], field="revoked_at"),
            last_used_at=_timestamp(fields["last_used_at"], field="last_used_at"),
            created_by_id=fields["created_by_id"],
            updated_by_id=fields["updated_by_id"],
            created_at=_timestamp(fields["created_at"], field="created_at", nullable=False),
            updated_at=_timestamp(fields["updated_at"], field="updated_at", nullable=False),
            version=value.version,
            created=value.created,
        )


@dataclass(frozen=True, slots=True)
class ProjectSecretDraft:
    """创建项目 Secret 时通过校验的草稿字段。"""

    project_id: str
    name: str
    description: str
    host_secret_ref: str
    host_claim_token: str
    host_claim_id: str
    host_claim_generation: int
    masked_value: str
    metadata: Mapping[str, object]
    expires_at: datetime | None
    created_by_id: int
    idempotency_key: str


@dataclass(frozen=True, slots=True)
class JobSecretRecord:
    """任务侧 Secret 引用与绑定记录。"""

    id: str
    project_id: str
    state: str
    secret_refs: tuple[str, ...]
    secret_bindings: tuple[Mapping[str, object], ...]

    @classmethod
    def from_dto(cls, value: object) -> "JobSecretRecord":
        """从 Host 返回的 RecordDTO 构造任务 Secret 记录，校验 JSON 列表类型。"""
        if type(value) is not RecordDTO or value.relations or set(value.fields) != _JOB_FIELDS:
            raise ValueError("TrainingJob Secret Host 返回字段无效")
        fields = value.fields
        refs = fields["secret_refs_json"]
        bindings = fields["secret_bindings_json"]
        if type(refs) is not list or any(type(item) is not str for item in refs):
            raise ValueError("TrainingJob secret_refs_json 无效")
        if type(bindings) is not list or any(type(item) is not dict for item in bindings):
            raise ValueError("TrainingJob secret_bindings_json 无效")
        return cls(
            id=str(value.key.id),
            project_id=_identifier(fields["project_id"], field="project_id", maximum=64),
            state=_identifier(fields["state"], field="state", maximum=40),
            secret_refs=tuple(refs),
            secret_bindings=tuple(MappingProxyType(dict(item)) for item in bindings),
        )


class ProjectSecretRepository:
    """项目 Secret 元数据仓储：项目内查询、创建与 CAS 更新。"""

    __slots__ = ("__data",)

    def __init__(self, data: DataClient) -> None:
        """要求传入精确类型的 DataClient，防止误用鸭子类型对象。"""
        if type(data) is not DataClient:
            raise TypeError("data 必须是精确 DataClient")
        self.__data = data

    def _repository(self):
        """返回 TrainingProjectSecret 数据仓储句柄。"""
        return self.__data.repository("TrainingProjectSecret")

    @staticmethod
    def _one(page: object) -> ProjectSecretRecord | None:
        """校验单行响应形状并构造记录；无命中返回 None。"""
        if type(page) is not PageDTO or page.total not in {0, 1} or len(page.records) != page.total:
            raise ValueError("TrainingProjectSecret 单行响应无效")
        return ProjectSecretRecord.from_dto(page.records[0]) if page.records else None

    def get_for_project(self, project_id: object, secret_id: object) -> ProjectSecretRecord | None:
        """在项目范围内按 ID 读取 Secret；不存在或越权返回 None。"""
        return self._one(self._repository().list(DataQuery(
            filters=(
                DataFilter("project_id", "eq", _identifier(project_id, field="project_id", maximum=64)),
                DataFilter("id", "eq", _identifier(secret_id, field="secret_id", maximum=64)),
            ),
            page_size=1,
        )))

    def get_by_name(self, project_id: object, name: object) -> ProjectSecretRecord | None:
        """在项目范围内按名称读取 Secret；不存在返回 None。"""
        return self._one(self._repository().list(DataQuery(
            filters=(
                DataFilter("project_id", "eq", _identifier(project_id, field="project_id", maximum=64)),
                DataFilter("name", "eq", _identifier(name, field="name")),
            ),
            page_size=1,
        )))

    def get_by_host_ref(
        self, project_id: object, host_secret_ref: object,
    ) -> ProjectSecretRecord | None:
        """按宿主 Secret 引用读取未撤销的 Secret；不存在返回 None。"""
        return self._one(self._repository().list(DataQuery(
            filters=(
                DataFilter("project_id", "eq", _identifier(
                    project_id, field="project_id", maximum=64,
                )),
                DataFilter("host_secret_ref", "eq", _identifier(
                    host_secret_ref, field="host_secret_ref", maximum=500,
                )),
                DataFilter("revoked_at", "is_null", True),
            ),
            page_size=1,
        )))

    def list_for_project(
        self, project_id: object, *, include_revoked: bool = False,
    ) -> tuple[ProjectSecretRecord, ...]:
        """列出项目内 Secret，默认排除已撤销；超过 500 条抛错。"""
        filters = [DataFilter(
            "project_id", "eq", _identifier(project_id, field="project_id", maximum=64),
        )]
        if not include_revoked:
            filters.append(DataFilter("revoked_at", "is_null", True))
        page = self._repository().list(DataQuery(
            filters=tuple(filters), ordering=(DataSort("name"), DataSort("id")), page_size=500,
        ))
        if type(page) is not PageDTO or page.total != len(page.records) or page.total > 500:
            raise ValueError("项目 Secret 数量超过上限")
        return tuple(ProjectSecretRecord.from_dto(record) for record in page.records)

    def active_by_names(
        self, project_id: object, names: tuple[str, ...], *, now: datetime,
    ) -> tuple[ProjectSecretRecord, ...]:
        """按名称批量读取活动（未撤销且未过期）Secret。"""
        normalized_names = tuple(dict.fromkeys(_identifier(name, field="name") for name in names))
        if not normalized_names or len(normalized_names) > 64:
            raise ValueError("Secret 名称数量无效")
        if type(now) is not datetime or now.tzinfo is None:
            raise ValueError("now 必须是时区时间")
        page = self._repository().list(DataQuery(
            predicate=DataPredicate.all_of(
                DataFilter("project_id", "eq", _identifier(project_id, field="project_id", maximum=64)),
                DataFilter("name", "in", normalized_names),
                DataFilter("revoked_at", "is_null", True),
                DataPredicate.any_of(
                    DataFilter("expires_at", "is_null", True),
                    DataFilter("expires_at", "gt", now),
                ),
            ),
            ordering=(DataSort("name"), DataSort("id")),
            page_size=len(normalized_names),
        ))
        if type(page) is not PageDTO or page.total != len(page.records) or page.total > len(normalized_names):
            raise ValueError("活动 Secret 响应无效")
        return tuple(ProjectSecretRecord.from_dto(record) for record in page.records)

    def create(self, draft: ProjectSecretDraft) -> ProjectSecretRecord:
        """以草稿中的幂等键创建 Secret 元数据记录。"""
        if type(draft) is not ProjectSecretDraft:
            raise TypeError("draft 类型无效")
        record = self._repository().create(CreateRecord({
            "project_id": draft.project_id,
            "name": draft.name,
            "description": draft.description,
            "host_secret_ref": draft.host_secret_ref,
            "host_claim_token": draft.host_claim_token,
            "host_claim_id": draft.host_claim_id,
            "host_claim_generation": draft.host_claim_generation,
            "masked_value": draft.masked_value,
            "metadata_json": dict(draft.metadata),
            "expires_at": draft.expires_at,
            "revoked_at": None,
            "last_used_at": None,
            "created_by_id": draft.created_by_id,
            "updated_by_id": draft.created_by_id,
        }), idempotency_key=draft.idempotency_key)
        return ProjectSecretRecord.from_dto(record)

    def update(
        self, current: ProjectSecretRecord, changes: Mapping[str, object],
    ) -> ProjectSecretRecord:
        """以 CAS 更新 Secret 元数据，字段限定白名单。"""
        if type(current) is not ProjectSecretRecord:
            raise TypeError("current 类型无效")
        allowed = {
            "description", "host_secret_ref", "host_claim_token", "host_claim_id",
            "host_claim_generation", "masked_value", "metadata_json",
            "expires_at", "revoked_at", "last_used_at", "updated_by_id",
        }
        if not changes or set(changes) - allowed:
            raise ValueError("Secret 更新字段无效")
        record = self._repository().update(
            RecordKey(current.id), UpdateRecord(dict(changes)), expected_version=current.version,
        )
        return ProjectSecretRecord.from_dto(record)

    def get_job(self, job_id: object) -> JobSecretRecord | None:
        """读取任务的 Secret 引用与绑定记录；任务不存在返回 None。"""
        value = self.__data.repository("TrainingJob").get(
            key=RecordKey(_identifier(job_id, field="job_id", maximum=64)),
            select=tuple(sorted(_JOB_FIELDS)),
        )
        return JobSecretRecord.from_dto(value) if value is not None else None


__all__ = (
    "JobSecretRecord", "ProjectSecretDraft", "ProjectSecretRecord",
    "ProjectSecretRepository",
)
