"""旧 ModelVersion 单向迁移到注册模型体系的声明式数据仓储。"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Mapping

from src.plugin_sdk.data import CreateRecord, DataFilter, DataQuery, DataSort
from src.plugin_sdk.errors import PluginConflictError


@dataclass(frozen=True, slots=True)
class LegacyModelVersionRecord:
    """旧 ModelVersion 的只读快照，供迁移使用。"""

    id: str
    project_id: str
    job_id: str
    artifact_id: str
    version_name: str
    dataset_version_ids: tuple[object, ...]
    git_commit_sha: str
    env_preset_version_id: str
    status: str
    approval_state: str
    metrics: Mapping[str, object]
    metadata: Mapping[str, object]
    created_by_user_id: int


def _mapping(value: object, *, field: str) -> Mapping[str, object]:
    """将 Host 返回的 JSON 对象字段拷贝为 dict；类型无效时抛错。"""
    if not isinstance(value, Mapping):
        raise ValueError(f"{field} Host 返回值无效")
    return dict(value)


class ModelVersionMigrationRepository:
    """旧模型版本迁移仓储：读取遗留记录并幂等写入注册模型体系。"""

    __slots__ = ("__data",)

    def __init__(self, data) -> None:
        """保存宿主数据网关引用，供后续仓储查询使用。"""
        self.__data = data

    @staticmethod
    def _legacy(value) -> LegacyModelVersionRecord:
        """从 Host 返回的 RecordDTO 构造旧版本快照，校验数据集 ID 列表。"""
        fields = value.fields
        dataset_ids = fields.get("dataset_version_ids_json")
        if not isinstance(dataset_ids, (list, tuple)):
            raise ValueError("dataset_version_ids_json Host 返回值无效")
        return LegacyModelVersionRecord(
            id=str(value.key.id), project_id=str(fields["project_id"]),
            job_id=str(fields.get("job_id") or ""), artifact_id=str(fields.get("artifact_id") or ""),
            version_name=str(fields.get("version_name") or ""),
            dataset_version_ids=tuple(dataset_ids), git_commit_sha=str(fields.get("git_commit_sha") or ""),
            env_preset_version_id=str(fields.get("env_preset_version_id") or ""),
            status=str(fields.get("status") or ""),
            approval_state=str(fields.get("approval_state") or ""),
            metrics=_mapping(fields.get("metrics_json"), field="metrics_json"),
            metadata=_mapping(fields.get("metadata_json"), field="metadata_json"),
            created_by_user_id=int(fields.get("created_by_user_id") or 0),
        )

    def list_legacy(self, *, project_id: str = "") -> tuple[LegacyModelVersionRecord, ...]:
        """分页拉取全部（或指定项目的）旧 ModelVersion 记录。"""
        filters = (DataFilter("project_id", "eq", project_id),) if project_id else ()
        records: list[LegacyModelVersionRecord] = []
        page = 1
        while True:
            result = self.__data.repository("ModelVersion").list(DataQuery(
                filters=filters, ordering=(DataSort("id"),), page=page, page_size=500,
            ))
            records.extend(self._legacy(item) for item in result.records)
            if page * result.page_size >= result.total:
                return tuple(records)
            page += 1

    @staticmethod
    def _existing_version(repository, legacy_id: str):
        """按来源 ID 查询是否已存在迁移产物；无命中返回 None。"""
        result = repository.list(DataQuery(
            filters=(DataFilter("source_model_version_id", "eq", legacy_id),), page_size=1,
        ))
        return result.records[0] if result.records else None

    def is_migrated(self, legacy_id: str) -> bool:
        """判断旧版本是否已迁移。"""
        return self._existing_version(
            self.__data.repository("RegisteredModelVersion"), legacy_id,
        ) is not None

    def _migrate_once(self, legacy: LegacyModelVersionRecord) -> str:
        """单次迁移：复用或创建同名注册模型，登记版本与血缘快照。

        Returns:
            "migrated" 表示本次迁移，"skipped" 表示已存在。
        """
        with self.__data.transaction() as transaction:
            versions = transaction.repository("RegisteredModelVersion")
            if self._existing_version(versions, legacy.id) is not None:
                return "skipped"
            models = transaction.repository("RegisteredModel")
            model_name = legacy.version_name.strip() or f"model-{legacy.id.replace('-', '')[:8]}"
            existing_models = models.list(DataQuery(
                filters=(
                    DataFilter("project_id", "eq", legacy.project_id),
                    DataFilter("name", "eq", model_name),
                ),
                page_size=1,
            ))
            if existing_models.records:
                registered_model_id = str(existing_models.records[0].key.id)
            else:
                model_key = hashlib.sha256(model_name.encode("utf-8")).hexdigest()[:32]
                registered_model = models.create(CreateRecord({
                    "project_id": legacy.project_id, "name": model_name,
                    "description": f"迁移自旧 ModelVersion (id={legacy.id})",
                    "owner_user_id": legacy.created_by_user_id,
                    "visibility": "project", "archived": False,
                }), idempotency_key=f"legacy-model:{legacy.project_id}:{model_key}")
                registered_model_id = str(registered_model.key.id)
            latest = versions.list(DataQuery(
                filters=(DataFilter("registered_model_id", "eq", registered_model_id),),
                ordering=(DataSort("version", "desc"), DataSort("id", "desc")), page_size=1,
            ))
            next_version = int(latest.records[0].fields["version"]) + 1 if latest.records else 1
            resolved_object_key = ""
            if legacy.artifact_id:
                art_page = transaction.repository("TrainingArtifact").list(DataQuery(
                    filters=(
                        DataFilter("id", "eq", legacy.artifact_id),
                        DataFilter("project_id", "eq", legacy.project_id),
                    ),
                    page_size=1,
                    select=("project_id", "job_id", "object_key"),
                ))
                artifact = art_page.records[0] if art_page.records else None
                if (
                    artifact is not None
                    and (not legacy.job_id or str(artifact.fields.get("job_id") or "") == legacy.job_id)
                ):
                    resolved_object_key = str(artifact.fields.get("object_key") or "").strip()
            versions.create(CreateRecord({
                "registered_model_id": registered_model_id,
                "project_id": legacy.project_id, "version": next_version,
                "source_run_id": None, "source_job_id": legacy.job_id or None,
                "source_artifact_id": legacy.artifact_id or None,
                "source_model_version_id": legacy.id, "status": "draft", "stage": "none",
                "description": legacy.version_name, "object_key": resolved_object_key,
                "lineage_json": {
                    "metrics": dict(legacy.metrics), "metadata": dict(legacy.metadata),
                    "dataset_version_ids": list(legacy.dataset_version_ids),
                    "git_commit_sha": legacy.git_commit_sha,
                    "env_preset_version_id": legacy.env_preset_version_id,
                    "artifact_id": legacy.artifact_id, "old_status": legacy.status,
                    "old_approval_state": legacy.approval_state,
                },
                "created_by_user_id": legacy.created_by_user_id,
            }), idempotency_key=f"legacy-model-version:{legacy.id}")
            return "migrated"

    def migrate(self, legacy: LegacyModelVersionRecord) -> str:
        """迁移旧版本，冲突时重查是否已迁移并按幂等收敛。"""
        for attempt in range(3):
            try:
                return self._migrate_once(legacy)
            except PluginConflictError:
                if self.is_migrated(legacy.id):
                    return "skipped"
                if attempt == 2:
                    raise
        raise AssertionError("unreachable")


__all__ = ("LegacyModelVersionRecord", "ModelVersionMigrationRepository")
