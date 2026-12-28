"""产物、检查点、历史模型版本与评估结果的声明式持久化仓储。"""

from __future__ import annotations

import hashlib
import json
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Mapping

from src.plugin_sdk.data import (
    CreateRecord, DataFilter, DataQuery, DataSort, RecordKey, UpdateRecord,
)
from ..repro_bundle import public_repro_bundle


_JOB_FIELDS = (
    "project_id", "experiment_id", "repro_bundle_json", "dataset_version_ids_json",
    "env_preset_version_id",
)
_ARTIFACT_FIELDS = (
    "project_id", "experiment_id", "job_id", "artifact_type", "name", "object_key",
    "size_bytes", "sha256", "content_type", "source", "metadata_json",
    "created_by_user_id", "created_by_plugin", "deleted", "deleted_at", "created_at",
    "version", "idempotency_key",
)
_CHECKPOINT_FIELDS = (
    "artifact_id", "project_id", "experiment_id", "job_id", "step", "metric_name",
    "metric_value", "is_latest", "is_best", "retention_policy", "created_at",
    "version", "idempotency_key",
)
_MODEL_FIELDS = (
    "project_id", "experiment_id", "job_id", "artifact_id", "version_name",
    "dataset_version_ids_json", "git_commit_sha", "env_preset_version_id", "status",
    "approval_state", "metrics_json", "metadata_json", "created_by_user_id", "created_at",
    "published_at", "row_version", "idempotency_key",
)
_EVALUATION_FIELDS = (
    "model_version_id", "project_id", "experiment_id", "job_id", "evaluator",
    "dataset_version_id", "metrics_json", "status", "summary", "created_at",
    "version", "idempotency_key",
)
_RUN_FIELDS = ("project_id", "job_id", "attempt_id", "created_at")
_TENSORBOARD_FIELDS = (
    "job_id", "project_id", "run_id", "attempt_id", "node_uuid", "rank", "object_key",
    "size_bytes", "sha256", "uploaded_at", "version",
)


def _key(prefix: str, *values: object) -> str:
    """按取值摘要派生稳定幂等键。"""
    payload = "\0".join(str(value) for value in values).encode()
    return f"{prefix}:{hashlib.sha256(payload).hexdigest()}"


def _time(value: object) -> datetime | None:
    """把时间字段归一为 datetime，空值归一为 None。"""
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return value
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


def _one(repository, filters, fields):
    """按过滤条件读取首条记录。"""
    page = repository.list(DataQuery(filters=tuple(filters), page_size=1, select=fields))
    return page.records[0] if page.records else None


def _all(repository, *, filters=(), ordering=(), fields=(), max_rows=10_000):
    """分页读取全部匹配记录，受最大行数上限约束。

    Raises:
        ValueError: 超过 ``max_rows`` 上限。
    """
    rows = []
    page_no = 1
    while True:
        page = repository.list(DataQuery(
            filters=tuple(filters), ordering=tuple(ordering), page=page_no,
            page_size=min(500, max_rows - len(rows)), select=tuple(fields),
        ))
        rows.extend(page.records)
        if len(rows) >= page.total:
            return tuple(rows)
        if len(rows) >= max_rows:
            raise ValueError(f"声明式数据读取超过上限 {max_rows}")
        page_no += 1


@dataclass(frozen=True, slots=True)
class ArtifactJob:
    """产物登记所需的最小任务快照。

    Attributes:
        id: 任务 ID。
        project_id: 所属项目 ID。
        experiment_id: 所属实验 ID。
        repro_bundle_json: 对外可见的复现包内容。
        dataset_version_ids_json: 关联的数据集版本 ID。
        env_preset_version_id: 环境预设版本 ID。
    """

    id: str
    project_id: str
    experiment_id: str
    repro_bundle_json: Mapping[str, object]
    dataset_version_ids_json: tuple[str, ...]
    env_preset_version_id: str | None

    @classmethod
    def from_dto(cls, value):
        """从宿主数据记录构造任务快照，并抽取公开复现包。"""
        fields = value.fields
        return cls(
            str(value.key.id), str(fields["project_id"]), str(fields["experiment_id"]),
            public_repro_bundle(fields["repro_bundle_json"] or {}),
            tuple(str(item) for item in (fields["dataset_version_ids_json"] or ())),
            None if fields["env_preset_version_id"] in (None, "") else str(fields["env_preset_version_id"]),
        )


@dataclass(frozen=True, slots=True)
class ArtifactRecord:
    """训练产物的只读记录。

    Attributes:
        id: 产物 ID。
        project_id: 所属项目 ID。
        experiment_id: 所属实验 ID。
        job_id: 来源任务 ID。
        artifact_type: 产物类型。
        name: 产物名。
        object_key: 对象存储键。
        size_bytes: 字节数。
        sha256: 内容 SHA-256。
        content_type: MIME 类型。
        source: 来源。
        metadata_json: 附加元数据。
        created_by_user_id: 创建者用户 ID。
        created_by_plugin: 创建方插件 ID。
        deleted: 是否已软删除。
        deleted_at: 删除时间。
        created_at: 创建时间。
        version: 乐观锁版本号。
    """

    id: str
    project_id: str
    experiment_id: str
    job_id: str
    artifact_type: str
    name: str
    object_key: str
    size_bytes: int
    sha256: str
    content_type: str
    source: str
    metadata_json: Mapping[str, object]
    created_by_user_id: int
    created_by_plugin: str
    deleted: bool
    deleted_at: datetime | None
    created_at: datetime | None
    version: int

    @classmethod
    def from_dto(cls, value):
        """从宿主数据记录构造产物记录，缺省值按业务默认填充。"""
        f = value.fields
        return cls(
            str(value.key.id), str(f["project_id"]), str(f["experiment_id"]), str(f["job_id"]),
            str(f["artifact_type"] or "other"), str(f["name"] or ""), str(f["object_key"]),
            int(f["size_bytes"] or 0), str(f["sha256"] or ""),
            str(f["content_type"] or "application/octet-stream"), str(f["source"] or "runner"),
            dict(f["metadata_json"] or {}), int(f["created_by_user_id"] or 0),
            str(f["created_by_plugin"] or ""), bool(f["deleted"]), _time(f["deleted_at"]),
            _time(f["created_at"]), value.version,
        )


@dataclass(frozen=True, slots=True)
class CheckpointRecord:
    """检查点的只读记录。

    Attributes:
        id: 检查点 ID。
        artifact_id: 关联产物 ID。
        project_id: 所属项目 ID。
        experiment_id: 所属实验 ID。
        job_id: 来源任务 ID。
        step: 训练步数。
        metric_name: 指标名。
        metric_value: 指标值。
        is_latest: 是否为最新检查点。
        is_best: 是否为最优检查点。
        retention_policy: 保留策略。
        created_at: 创建时间。
        version: 乐观锁版本号。
    """

    id: str
    artifact_id: str
    project_id: str
    experiment_id: str
    job_id: str
    step: int
    metric_name: str
    metric_value: Decimal | None
    is_latest: bool
    is_best: bool
    retention_policy: str
    created_at: datetime | None
    version: int

    @classmethod
    def from_dto(cls, value):
        """从宿主数据记录构造检查点记录，保留策略缺省为 keep。"""
        f = value.fields
        return cls(
            str(value.key.id), str(f["artifact_id"]), str(f["project_id"]),
            str(f["experiment_id"]), str(f["job_id"]), int(f["step"] or 0),
            str(f["metric_name"] or ""), f["metric_value"], bool(f["is_latest"]),
            bool(f["is_best"]), str(f["retention_policy"] or "keep"),
            _time(f["created_at"]), value.version,
        )


@dataclass(frozen=True, slots=True)
class ModelVersionRecord:
    """模型版本的只读记录。

    Attributes:
        id: 模型版本 ID。
        project_id: 所属项目 ID。
        experiment_id: 所属实验 ID。
        job_id: 来源任务 ID。
        artifact_id: 关联产物 ID。
        version_name: 版本号名称，项目内唯一。
        dataset_version_ids_json: 关联的数据集版本 ID。
        git_commit_sha: 代码提交 SHA。
        env_preset_version_id: 环境预设版本 ID。
        status: 版本状态。
        approval_state: 审批状态。
        metrics_json: 指标数据。
        metadata_json: 附加元数据。
        created_by_user_id: 创建者用户 ID。
        created_at: 创建时间。
        published_at: 发布时间。
        row_version: 乐观锁版本号。
    """

    id: str
    project_id: str
    experiment_id: str
    job_id: str
    artifact_id: str
    version_name: str
    dataset_version_ids_json: tuple[str, ...]
    git_commit_sha: str
    env_preset_version_id: str | None
    status: str
    approval_state: str
    metrics_json: Mapping[str, object]
    metadata_json: Mapping[str, object]
    created_by_user_id: int
    created_at: datetime | None
    published_at: datetime | None
    row_version: int

    @classmethod
    def from_dto(cls, value):
        """从宿主数据记录构造模型版本记录，状态缺省为 draft、免审批。"""
        f = value.fields
        return cls(
            str(value.key.id), str(f["project_id"]), str(f["experiment_id"]), str(f["job_id"]),
            str(f["artifact_id"]), str(f["version_name"]),
            tuple(str(item) for item in (f["dataset_version_ids_json"] or ())),
            str(f["git_commit_sha"] or ""),
            None if f["env_preset_version_id"] in (None, "") else str(f["env_preset_version_id"]),
            str(f["status"] or "draft"), str(f["approval_state"] or "not_required"),
            dict(f["metrics_json"] or {}), dict(f["metadata_json"] or {}),
            int(f["created_by_user_id"] or 0), _time(f["created_at"]), _time(f["published_at"]),
            value.version,
        )


@dataclass(frozen=True, slots=True)
class EvaluationRecord:
    """评估结果的只读记录。

    Attributes:
        id: 评估记录 ID。
        model_version_id: 关联模型版本 ID。
        project_id: 所属项目 ID。
        experiment_id: 所属实验 ID。
        job_id: 来源任务 ID。
        evaluator: 评估器标识。
        dataset_version_id: 评估所用数据集版本 ID。
        metrics_json: 评估指标。
        status: 评估状态。
        summary: 评估摘要。
        created_at: 创建时间。
        version: 乐观锁版本号。
    """

    id: str
    model_version_id: str
    project_id: str
    experiment_id: str
    job_id: str
    evaluator: str
    dataset_version_id: str | None
    metrics_json: Mapping[str, object]
    status: str
    summary: str
    created_at: datetime | None
    version: int

    @classmethod
    def from_dto(cls, value):
        """从宿主数据记录构造评估记录，状态缺省为 completed。"""
        f = value.fields
        return cls(
            str(value.key.id), str(f["model_version_id"]), str(f["project_id"]),
            str(f["experiment_id"]), str(f["job_id"]), str(f["evaluator"] or ""),
            None if f["dataset_version_id"] in (None, "") else str(f["dataset_version_id"]),
            dict(f["metrics_json"] or {}), str(f["status"] or "completed"),
            str(f["summary"] or ""), _time(f["created_at"]), value.version,
        )


class ArtifactRepository:
    """产物、检查点、模型版本与评估结果的声明式读写仓储。"""

    __slots__ = ("__data",)

    def __init__(self, data) -> None:
        """绑定插件声明式数据客户端。"""
        self.__data = data

    def job(self, job_id: str) -> ArtifactJob | None:
        """读取产物登记所需的最小任务快照。"""
        value = self.__data.repository("TrainingJob").get(
            key=RecordKey(job_id), select=_JOB_FIELDS,
        )
        return None if value is None else ArtifactJob.from_dto(value)

    def artifact(self, artifact_id: str, *, include_deleted: bool = False) -> ArtifactRecord | None:
        """按 ID 读取单个产物，默认过滤已软删除的记录。"""
        value = self.__data.repository("TrainingArtifact").get(
            key=RecordKey(artifact_id), select=_ARTIFACT_FIELDS,
        )
        if value is None:
            return None
        record = ArtifactRecord.from_dto(value)
        return record if include_deleted or not record.deleted else None

    def artifacts_by_ids(self, artifact_ids: tuple[str, ...]):
        """按 ID 集合批量读取未删除的产物。

        Returns:
            产物元组，顺序不保证与入参一致。

        Raises:
            ValueError: ID 数量超过 500 条上限。
        """
        if not artifact_ids:
            return ()
        if len(artifact_ids) > 500:
            raise ValueError("artifact_ids 超过 500 条上限")
        values = _all(
            self.__data.repository("TrainingArtifact"),
            filters=(
                DataFilter("id", "in", artifact_ids),
                DataFilter("deleted", "eq", False),
            ), fields=_ARTIFACT_FIELDS, max_rows=500,
        )
        return tuple(ArtifactRecord.from_dto(value) for value in values)

    def artifacts_for_job(self, job_id: str, *, include_deleted: bool = False):
        """列出任务下的产物，按创建时间倒序。"""
        filters = [DataFilter("job_id", "eq", job_id)]
        if not include_deleted:
            filters.append(DataFilter("deleted", "eq", False))
        values = _all(
            self.__data.repository("TrainingArtifact"), filters=filters,
            ordering=(DataSort("created_at", "desc"), DataSort("id", "desc")),
            fields=_ARTIFACT_FIELDS,
        )
        return tuple(ArtifactRecord.from_dto(value) for value in values)

    def checkpoints_for_job(self, job_id: str):
        """列出任务下的检查点，按步数与创建时间倒序。"""
        values = _all(
            self.__data.repository("Checkpoint"),
            filters=(DataFilter("job_id", "eq", job_id),),
            ordering=(DataSort("step", "desc"), DataSort("created_at", "desc"), DataSort("id", "desc")),
            fields=_CHECKPOINT_FIELDS,
        )
        return tuple(CheckpointRecord.from_dto(value) for value in values)

    def checkpoint(self, checkpoint_id: str) -> CheckpointRecord | None:
        """按 ID 读取单个检查点。"""
        value = self.__data.repository("Checkpoint").get(
            key=RecordKey(checkpoint_id), select=_CHECKPOINT_FIELDS,
        )
        return None if value is None else CheckpointRecord.from_dto(value)

    def latest_tracking_run(self, job_id: str, project_id: str) -> tuple[str, str | None] | None:
        """读取任务在项目内最新的跟踪运行。

        Returns:
            ``(run_id, attempt_id)``；不存在时返回 ``None``。
        """
        page = self.__data.repository("TrackingRun").list(DataQuery(
            filters=(
                DataFilter("job_id", "eq", job_id),
                DataFilter("project_id", "eq", project_id),
            ), ordering=(DataSort("created_at", "desc"), DataSort("id", "desc")),
            page_size=1, select=_RUN_FIELDS,
        ))
        value = page.records[0] if page.records else None
        if value is None:
            return None
        attempt_id = value.fields["attempt_id"]
        return str(value.key.id), None if attempt_id in (None, "") else str(attempt_id)

    def tracking_run(
        self, run_id: str, job_id: str, project_id: str,
    ) -> tuple[str, str | None] | None:
        """按 ID 读取跟踪运行，并复验任务与项目归属。

        Returns:
            ``(run_id, attempt_id)``；不存在或归属不匹配时返回 ``None``。
        """
        value = self.__data.repository("TrackingRun").get(
            key=RecordKey(run_id), select=_RUN_FIELDS,
        )
        if value is None:
            return None
        if str(value.fields["job_id"] or "") != job_id or str(value.fields["project_id"]) != project_id:
            return None
        attempt_id = value.fields["attempt_id"]
        return str(value.key.id), None if attempt_id in (None, "") else str(attempt_id)

    @staticmethod
    def _outbox(
        repository, *, event_type: str, aggregate_id: str, project_id: str,
        payload: dict, idempotency_key: str | None = None,
    ):
        """按幂等键写入未发布的 Outbox 事件。

        Args:
            repository: JobOutboxEvent 仓储。
            event_type: 事件类型。
            aggregate_id: 聚合根 ID。
            project_id: 所属项目 ID。
            payload: 事件载荷。
            idempotency_key: 幂等键，缺省时按事件类型与聚合根派生。
        """
        idem = idempotency_key or _key("artifact-outbox", event_type, aggregate_id)
        repository.create(CreateRecord({
            "aggregate_id": aggregate_id, "project_id": project_id, "event_type": event_type,
            "payload_json": dict(payload), "published": False,
        }), idempotency_key=idem)

    def register_artifact(
        self, job: ArtifactJob, values: dict, *, checkpoint: dict | None,
        tensorboard_event: dict | None = None,
        transaction=None,
    ):
        """登记产物：按任务与对象键幂等，可复现被软删除的普通产物。

        受保护命名空间（``guarded/``）下的产物一旦被删除即不得复活。

        Args:
            job: 任务快照。
            values: 产物创建字段。
            checkpoint: 检查点字段；为空时不写检查点。
            tensorboard_event: TensorBoard 事件文件字段。
            transaction: 外部事务；为空时自建事务。

        Returns:
            ``(产物记录, 检查点记录)``，无检查点时第二项为 ``None``。

        Raises:
            ValueError: 试图复活受保护产物。
        """
        with (self.__data.transaction() if transaction is None else nullcontext(transaction)) as transaction:
            from ..services.job_deletion import touch_project_scope
            touch_project_scope(transaction,project_id=str(job.project_id),experiment_id=str(job.experiment_id))
            artifacts = transaction.repository("TrainingArtifact")
            current_value = _one(artifacts, (
                DataFilter("job_id", "eq", job.id), DataFilter("object_key", "eq", values["object_key"]),
            ), _ARTIFACT_FIELDS)
            created = current_value is None
            if current_value is None:
                from ..services.job_deletion import touch_job
                touch_job(transaction, str(job.id), str(job.project_id))
                idem = _key("artifact", job.id, values["object_key"])
                current_value = artifacts.create(
                    CreateRecord(values), idempotency_key=idem, select=_ARTIFACT_FIELDS,
                )
            else:
                current = ArtifactRecord.from_dto(current_value)
                if current.deleted:
                    from ..services.job_deletion import touch_job
                    touch_job(transaction,str(job.id),str(job.project_id))
                    if str(values["object_key"]).startswith("guarded/"):
                        raise ValueError("guarded artifact cannot be resurrected")
                    changes = dict(values)
                    changes.pop("project_id", None)
                    changes.pop("experiment_id", None)
                    changes.pop("job_id", None)
                    changes.pop("object_key", None)
                    changes.update({"deleted": False, "deleted_at": None})
                    current_value = artifacts.update(
                        RecordKey(current.id), UpdateRecord(changes),
                        expected_version=current.version, select=_ARTIFACT_FIELDS,
                    )
            artifact = ArtifactRecord.from_dto(current_value)
            checkpoint_record = None
            if checkpoint is not None:
                checkpoint_record = self._upsert_checkpoint(
                    transaction, job, artifact, checkpoint,
                )
            if tensorboard_event is not None:
                self._upsert_tensorboard_event(transaction, tensorboard_event)
            if created:
                self._outbox(
                    transaction.repository("JobOutboxEvent"),
                    event_type="training.artifact.registered", aggregate_id=artifact.id,
                    project_id=job.project_id, payload={
                        "artifact_id": artifact.id, "job_id": job.id,
                        "project_id": job.project_id, "artifact_type": artifact.artifact_type,
                        "object_key": artifact.object_key,
                    },
                )
            return artifact, checkpoint_record

    @staticmethod
    def _upsert_tensorboard_event(transaction, values: dict) -> None:
        """按任务与对象键幂等写入或合并 TensorBoard 事件文件。

        已存在时只吸收更大的字节数与更新的摘要、时间和运行标识。
        """
        files = transaction.repository("TensorBoardEventFile")
        current = _one(files, (
            DataFilter("job_id", "eq", values["job_id"]),
            DataFilter("object_key", "eq", values["object_key"]),
        ), _TENSORBOARD_FIELDS)
        if current is None:
            idem = _key("tensorboard-event", values["job_id"], values["object_key"])
            files.create(
                CreateRecord(values), idempotency_key=idem, select=_TENSORBOARD_FIELDS,
            )
            return
        update = {
            "size_bytes": max(int(current.fields["size_bytes"] or 0), int(values["size_bytes"])),
            "sha256": values["sha256"] or current.fields["sha256"],
            "uploaded_at": values["uploaded_at"] or current.fields["uploaded_at"],
            "run_id": current.fields["run_id"] or values["run_id"],
            "attempt_id": current.fields["attempt_id"] or values["attempt_id"],
        }
        files.update(
            RecordKey(current.key.id), UpdateRecord(update), expected_version=current.version,
            select=_TENSORBOARD_FIELDS,
        )

    def _upsert_checkpoint(self, transaction, job, artifact, values):
        """按产物 ID 幂等写入检查点，并按需重新标记 latest/best。

        Args:
            transaction: 当前数据事务。
            job: 任务快照。
            artifact: 关联产物记录。
            values: 检查点字段，可含 ``is_latest`` 与 ``is_best`` 意图标记。

        Returns:
            写入后的检查点记录。
        """
        checkpoints = transaction.repository("Checkpoint")
        current_value = _one(
            checkpoints, (DataFilter("artifact_id", "eq", artifact.id),), _CHECKPOINT_FIELDS,
        )
        desired_latest = bool(values.pop("is_latest", False))
        desired_best = bool(values.pop("is_best", False))
        if current_value is None:
            idem = _key("checkpoint", artifact.id)
            current_value = checkpoints.create(CreateRecord({
                "artifact_id": artifact.id, "project_id": job.project_id,
                "experiment_id": job.experiment_id, "job_id": job.id,
                "is_latest": False, "is_best": False, **values,
            }), idempotency_key=idem, select=_CHECKPOINT_FIELDS)
        else:
            current = CheckpointRecord.from_dto(current_value)
            current_value = checkpoints.update(
                RecordKey(current.id), UpdateRecord(values), expected_version=current.version,
                select=_CHECKPOINT_FIELDS,
            )
        current = CheckpointRecord.from_dto(current_value)
        if desired_latest or desired_best:
            current = self._mark(transaction, current, latest=desired_latest, best=desired_best)
        return current

    def _mark(self, transaction, current, *, latest: bool, best: bool):
        """把指定检查点标记为 latest/best，并清除同任务的其它标记。

        Args:
            transaction: 当前数据事务。
            current: 当前检查点记录。
            latest: 是否标记为最新。
            best: 是否标记为最优。

        Returns:
            标记后的检查点记录；无变化时返回原记录。
        """
        checkpoints = transaction.repository("Checkpoint")
        changed = False
        for field, requested in (("is_latest", latest), ("is_best", best)):
            if not requested:
                continue
            page = checkpoints.list(DataQuery(
                filters=(DataFilter("job_id", "eq", current.job_id), DataFilter(field, "eq", True)),
                page_size=500, select=_CHECKPOINT_FIELDS,
            ))
            for value in page.records:
                other = CheckpointRecord.from_dto(value)
                if other.id != current.id:
                    checkpoints.update(
                        RecordKey(other.id), UpdateRecord({field: False}),
                        expected_version=other.version, select=_CHECKPOINT_FIELDS,
                    )
                    changed = True
        changes = {}
        if latest and not current.is_latest:
            changes["is_latest"] = True
        if best and not current.is_best:
            changes["is_best"] = True
        if changes:
            value = checkpoints.update(
                RecordKey(current.id), UpdateRecord(changes), expected_version=current.version,
                select=_CHECKPOINT_FIELDS,
            )
            current = CheckpointRecord.from_dto(value)
            changed = True
        if changed:
            self._outbox(
                transaction.repository("JobOutboxEvent"),
                event_type="training.checkpoint.marked", aggregate_id=current.id,
                project_id=current.project_id, payload={
                    "checkpoint_id": current.id, "job_id": current.job_id,
                    "is_latest": current.is_latest, "is_best": current.is_best,
                }, idempotency_key=_key("checkpoint-marked", current.id, current.version),
            )
        return current

    def mark_checkpoint(self, checkpoint_id: str, *, latest: bool, best: bool):
        """按 ID 重新标记检查点的 latest/best。

        Returns:
            标记后的检查点记录；检查点不存在时返回 ``None``。
        """
        with self.__data.transaction() as transaction:
            value = transaction.repository("Checkpoint").get(
                key=RecordKey(checkpoint_id), select=_CHECKPOINT_FIELDS,
            )
            if value is None:
                return None
            return self._mark(
                transaction, CheckpointRecord.from_dto(value), latest=latest, best=best,
            )

    def delete_artifact(self, artifact_id: str, *, reason: str, now: datetime):
        """软删除产物并连带删除其检查点，同时派发删除事件。

        Args:
            artifact_id: 产物 ID。
            reason: 删除原因，写入事件载荷。
            now: 删除时间。

        Returns:
            删除后的产物记录；产物不存在时返回 ``None``，已删除时返回原记录。
        """
        with self.__data.transaction() as transaction:
            artifacts = transaction.repository("TrainingArtifact")
            value = artifacts.get(key=RecordKey(artifact_id), select=_ARTIFACT_FIELDS)
            if value is None:
                return None
            current = ArtifactRecord.from_dto(value)
            if current.deleted:
                return current
            checkpoints = transaction.repository("Checkpoint")
            checkpoint = _one(
                checkpoints, (DataFilter("artifact_id", "eq", current.id),), _CHECKPOINT_FIELDS,
            )
            if checkpoint is not None:
                record = CheckpointRecord.from_dto(checkpoint)
                checkpoints.delete(RecordKey(record.id), expected_version=record.version)
            updated = artifacts.update(
                RecordKey(current.id), UpdateRecord({"deleted": True, "deleted_at": now}),
                expected_version=current.version, select=_ARTIFACT_FIELDS,
            )
            result = ArtifactRecord.from_dto(updated)
            self._outbox(
                transaction.repository("JobOutboxEvent"),
                event_type="training.artifact.deleted", aggregate_id=result.id,
                project_id=result.project_id, payload={
                    "artifact_id": result.id, "job_id": result.job_id,
                    "project_id": result.project_id, "object_key": result.object_key,
                    "reason": reason,
                },
            )
            return result

    def retention_checkpoints(self, *, limit: int):
        """列出受保留策略约束的检查点，供清理任务评估。

        Args:
            limit: 期望的处理规模，用于换算读取上限。

        Returns:
            检查点元组，最多读取 ``limit * 4`` 条且不超过 500 条。
        """
        values = self.__data.repository("Checkpoint").list(DataQuery(
            filters=(DataFilter(
                "retention_policy", "in", ("delete", "latest_only", "best_only", "ttl"),
            ),), ordering=(DataSort("created_at"), DataSort("id")),
            page_size=min(500, limit * 4), select=_CHECKPOINT_FIELDS,
        ))
        return tuple(CheckpointRecord.from_dto(value) for value in values.records)

    def job_has_marked_checkpoint(self, job_id: str, *, field: str) -> bool:
        """判断任务下是否已存在指定标记字段的检查点。"""
        page = self.__data.repository("Checkpoint").list(DataQuery(
            filters=(DataFilter("job_id", "eq", job_id), DataFilter(field, "eq", True)),
            page_size=1, select=(field,),
        ))
        return bool(page.records)

    def model_versions(self, job_id: str):
        """列出任务下的模型版本，按创建时间倒序。"""
        values = _all(
            self.__data.repository("ModelVersion"),
            filters=(DataFilter("job_id", "eq", job_id),),
            ordering=(DataSort("created_at", "desc"), DataSort("id", "desc")), fields=_MODEL_FIELDS,
        )
        return tuple(ModelVersionRecord.from_dto(value) for value in values)

    def model_version(self, model_version_id: str) -> ModelVersionRecord | None:
        """按 ID 读取单个模型版本。"""
        value = self.__data.repository("ModelVersion").get(
            key=RecordKey(model_version_id), select=_MODEL_FIELDS,
        )
        return None if value is None else ModelVersionRecord.from_dto(value)

    def register_model_version(self, values: dict):
        """按项目内版本号名称幂等注册模型版本。

        Args:
            values: 模型版本创建字段。

        Returns:
            模型版本记录；同名版本已存在时返回原记录。
        """
        with self.__data.transaction() as transaction:
            from ..services.job_deletion import touch_artifact_reference, touch_project_scope
            touch_project_scope(transaction,project_id=str(values["project_id"]),experiment_id=str(values.get("experiment_id") or "") or None)
            touch_artifact_reference(transaction,str(values["artifact_id"]),str(values["project_id"]))

            models = transaction.repository("ModelVersion")
            existing = _one(models, (
                DataFilter("project_id", "eq", values["project_id"]),
                DataFilter("version_name", "eq", values["version_name"]),
            ), _MODEL_FIELDS)
            if existing is not None:
                return ModelVersionRecord.from_dto(existing)
            idem = _key("model-version", values["project_id"], values["version_name"])
            created = models.create(
                CreateRecord(values), idempotency_key=idem, select=_MODEL_FIELDS,
            )
            record = ModelVersionRecord.from_dto(created)
            self._outbox(
                transaction.repository("JobOutboxEvent"),
                event_type="training.model.version.registered", aggregate_id=record.id,
                project_id=record.project_id, payload={
                    "model_version_id": record.id, "job_id": record.job_id,
                    "artifact_id": record.artifact_id, "status": record.status,
                },
            )
            return record

    def evaluations(self, model_version_id: str):
        """列出模型版本下的评估结果，按创建时间倒序。"""
        values = _all(
            self.__data.repository("EvaluationResult"),
            filters=(DataFilter("model_version_id", "eq", model_version_id),),
            ordering=(DataSort("created_at", "desc"), DataSort("id", "desc")),
            fields=_EVALUATION_FIELDS,
        )
        return tuple(EvaluationRecord.from_dto(value) for value in values)

    def register_evaluation(self, values: dict):
        """按字段规范化摘要派生的幂等键注册评估结果。

        Args:
            values: 评估结果创建字段。

        Returns:
            评估记录；相同内容已注册时返回原记录。
        """
        canonical = json.dumps(values, sort_keys=True, separators=(",", ":"), default=str)
        idem = _key("evaluation", canonical)
        with self.__data.transaction() as transaction:
            evaluations = transaction.repository("EvaluationResult")
            existing = _one(
                evaluations, (DataFilter("idempotency_key", "eq", idem),), _EVALUATION_FIELDS,
            )
            if existing is not None:
                return EvaluationRecord.from_dto(existing)
            created = evaluations.create(
                CreateRecord(values), idempotency_key=idem, select=_EVALUATION_FIELDS,
            )
            record = EvaluationRecord.from_dto(created)
            self._outbox(
                transaction.repository("JobOutboxEvent"),
                event_type="training.evaluation.registered", aggregate_id=record.id,
                project_id=record.project_id, payload={
                    "evaluation_id": record.id, "model_version_id": record.model_version_id,
                    "job_id": record.job_id, "status": record.status,
                },
            )
            return record


__all__ = (
    "ArtifactJob", "ArtifactRecord", "CheckpointRecord", "ModelVersionRecord",
    "EvaluationRecord", "ArtifactRepository",
)
