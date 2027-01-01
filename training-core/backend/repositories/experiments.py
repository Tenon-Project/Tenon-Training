"""声明式数据持久化：实验的增删改查、分析数据读取与级联删除。"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Mapping

from src.plugin_sdk.data import (
    CreateRecord,
    DataFilter,
    DataPredicate,
    DataQuery,
    DataSort,
    NamedQueryRequest,
    PageDTO,
    RecordDTO,
    RecordKey,
)

from ..exceptions import Conflict, NotFound
from ..models import JobState
from ..repro_bundle import public_repro_bundle
from ..uuid_identifiers import canonical_uuid_text
from .reliable_output_retention import purge_guarded_owned_job_objects


_EXPERIMENT_FIELDS = (
    "id", "project_id", "name", "description", "created_by_id", "git_repo",
    "git_commit_sha", "created_at", "updated_at", "version", "idempotency_key",
)
_JOB_FIELDS = (
    "id", "experiment_id", "project_id", "submitted_by_user_id", "state",
    "gpu_request_json", "estimated_gpu_hours", "reserved_gpu_hours", "actual_gpu_hours",
    "env_preset_version_id", "dataset_version_ids_json", "entrypoint", "args_json",
    "repro_bundle_json", "runner_kind", "max_runtime_seconds", "submitted_at",
    "started_at", "finished_at", "exit_code", "archived_at", "version",
)
_TERMINAL_STATES = frozenset({"completed", "failed", "cancelled", "preempted"})


def _datetime(value: object) -> datetime | None:
    """将 Host 返回的时间值解析为 datetime；空值返回 None，ISO 字符串按 UTC 处理。"""
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return value
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


def _mapping(value: object, *, default: Mapping[str, object] | None = None) -> Mapping[str, object]:
    """将 Host 返回的 JSON 字段拷贝为 dict；None 时返回默认值。"""
    if value is None and default is not None:
        return dict(default)
    if not isinstance(value, Mapping):
        raise ValueError("Host 返回 JSON 对象无效")
    return dict(value)


def _list(value: object) -> tuple[object, ...]:
    """将 Host 返回的 JSON 列表字段拷贝为元组。"""
    if not isinstance(value, (list, tuple)):
        raise ValueError("Host 返回 JSON 列表无效")
    return tuple(value)


@dataclass(frozen=True, slots=True)
class ExperimentRecord:
    """实验记录，含代码仓库溯源字段与 Host 并发版本号。"""

    id: str
    project_id: str
    name: str
    description: str
    created_by_id: int
    git_repo: str
    git_commit_sha: str
    created_at: datetime | None
    updated_at: datetime | None
    version: int
    idempotency_key: str
    created: bool

    @classmethod
    def from_dto(cls, value: RecordDTO) -> "ExperimentRecord":
        """从 Host 返回的 RecordDTO 构造实验记录，并校验并发版本号一致。"""
        fields = value.fields
        if type(value.version) is not int or int(fields["version"]) != value.version:
            raise ValueError("Experiment Host 并发版本无效")
        return cls(
            id=str(value.key.id), project_id=str(fields["project_id"]),
            name=str(fields["name"]), description=str(fields.get("description") or ""),
            created_by_id=int(fields["created_by_id"]), git_repo=str(fields.get("git_repo") or ""),
            git_commit_sha=str(fields.get("git_commit_sha") or ""),
            created_at=_datetime(fields.get("created_at")),
            updated_at=_datetime(fields.get("updated_at")), version=value.version,
            idempotency_key=str(fields.get("idempotency_key") or ""), created=value.created,
        )


@dataclass(frozen=True, slots=True)
class ExperimentPage:
    """实验分页结果，可附带各实验运行中任务数。"""

    records: tuple[ExperimentRecord, ...]
    total: int
    page: int
    page_size: int
    running_job_counts: Mapping[str, int] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class ExperimentDraft:
    """创建实验时通过校验的草稿字段。"""

    project_id: str
    name: str
    description: str
    created_by_id: int
    git_repo: str
    git_commit_sha: str | None


@dataclass(frozen=True, slots=True)
class AnalysisJobRecord:
    """训练任务的分析视图记录，含 GPU 申请、时长与 repro bundle 等字段。"""

    id: str
    experiment_id: str
    project_id: str
    submitted_by_user_id: int
    state: str
    gpu_request: Mapping[str, object]
    estimated_gpu_hours: Decimal
    reserved_gpu_hours: Decimal
    actual_gpu_hours: Decimal | None
    env_preset_version_id: str
    dataset_version_ids: tuple[object, ...]
    entrypoint: str
    args: tuple[object, ...]
    repro_bundle: Mapping[str, object]
    runner_kind: str
    max_runtime_seconds: int
    submitted_at: datetime | None
    started_at: datetime | None
    finished_at: datetime | None
    exit_code: int | None
    version: int

    @classmethod
    def from_dto(cls, value: RecordDTO) -> "AnalysisJobRecord":
        """从 Host 返回的 RecordDTO 构造任务分析记录，GPU 时长用 Decimal 保留精度。"""
        fields = value.fields
        if type(value.version) is not int or int(fields["version"]) != value.version:
            raise ValueError("TrainingJob Host 并发版本无效")
        return cls(
            id=str(value.key.id), experiment_id=str(fields["experiment_id"]),
            project_id=str(fields["project_id"]),
            submitted_by_user_id=int(fields.get("submitted_by_user_id") or 0),
            state=str(fields["state"]), gpu_request=_mapping(fields.get("gpu_request_json"), default={}),
            estimated_gpu_hours=Decimal(str(fields.get("estimated_gpu_hours") or 0)),
            reserved_gpu_hours=Decimal(str(fields.get("reserved_gpu_hours") or 0)),
            actual_gpu_hours=(
                None if fields.get("actual_gpu_hours") is None
                else Decimal(str(fields["actual_gpu_hours"]))
            ),
            env_preset_version_id=str(fields.get("env_preset_version_id") or ""),
            dataset_version_ids=_list(fields.get("dataset_version_ids_json") or []),
            entrypoint=str(fields.get("entrypoint") or ""),
            args=_list(fields.get("args_json") or []),
            repro_bundle=public_repro_bundle(_mapping(fields.get("repro_bundle_json"), default={})),
            runner_kind=str(fields.get("runner_kind") or ""),
            max_runtime_seconds=int(fields.get("max_runtime_seconds") or 0),
            submitted_at=_datetime(fields.get("submitted_at")),
            started_at=_datetime(fields.get("started_at")),
            finished_at=_datetime(fields.get("finished_at")),
            exit_code=(None if fields.get("exit_code") is None else int(fields["exit_code"])),
            version=value.version,
        )


@dataclass(frozen=True, slots=True)
class MetricRecord:
    """任务训练指标采样记录。"""

    id: str
    job_id: str
    step: int
    name: str
    value: Decimal
    recorded_at: datetime | None


@dataclass(frozen=True, slots=True)
class ArtifactRecord:
    """任务产物记录，含对象存储 key 与逻辑路径。"""

    id: str
    job_id: str
    object_key: str
    name: str = ""
    logical_path: str = ""


@dataclass(frozen=True, slots=True)
class CheckpointRecord:
    """检查点记录，含最新/最优标记与评估指标值。"""

    id: str
    artifact_id: str
    job_id: str
    step: int
    metric_name: str
    metric_value: Decimal | None
    is_latest: bool
    is_best: bool
    created_at: datetime | None


class ExperimentRepository:
    """实验仓储：实验本体读写、分析数据聚合与级联删除。"""

    __slots__ = ("__data",)

    def __init__(self, data) -> None:
        """保存数据客户端。"""
        self.__data = data

    @staticmethod
    def _experiment(value: RecordDTO) -> ExperimentRecord:
        """将 Host 返回的 RecordDTO 转换为实验记录。"""
        return ExperimentRecord.from_dto(value)

    def get(self, experiment_id: str, *, repository=None) -> ExperimentRecord | None:
        """按主键读取单个实验；不存在时返回 None。"""
        target = repository or self.__data.repository("Experiment")
        value = target.get(key=RecordKey(experiment_id), select=_EXPERIMENT_FIELDS)
        return None if value is None else self._experiment(value)

    def get_many(self, experiment_ids: tuple[str, ...]) -> dict[str, ExperimentRecord]:
        """按标识符批量读取实验记录；单次不超过 200 条并按规范 UUID 归一。"""
        normalized = tuple(dict.fromkeys(
            canonical_uuid_text(str(item).strip())
            for item in experiment_ids if str(item).strip()
        ))
        if not normalized:
            return {}
        if len(normalized) > 200:
            raise ValueError("Experiment 批量读取不得超过 200 条")
        result = self.__data.repository("Experiment").list(DataQuery(
            filters=(DataFilter("id", "in", normalized),),
            page_size=len(normalized),
            select=_EXPERIMENT_FIELDS,
        ))
        return {
            canonical_uuid_text(str(item.key.id)): self._experiment(item)
            for item in result.records
        }

    def list_for_project(self, project_id: str, *, page: int, page_size: int, sort_by: str = 'created_at', descending: bool = True) -> ExperimentPage:
        """分页列出项目内实验，支持指定排序字段与方向。"""
        result = self.__data.repository("Experiment").list(DataQuery(
            filters=(DataFilter("project_id", "eq", project_id),),
            ordering=(DataSort(sort_by, 'desc' if descending else 'asc'), DataSort("id", "desc")),
            page=page, page_size=page_size, select=_EXPERIMENT_FIELDS,
        ))
        return ExperimentPage(
            records=tuple(self._experiment(item) for item in result.records),
            total=result.total, page=result.page, page_size=result.page_size,
        )

    def running_job_counts_by_experiment(
        self, project_id: str, experiment_ids: tuple[str, ...],
    ) -> dict[str, int]:
        """按实验聚合未归档的运行中任务数量，供列表状态列使用。"""
        normalized = tuple(dict.fromkeys(
            canonical_uuid_text(str(item).strip())
            for item in experiment_ids if str(item).strip()
        ))
        if not normalized:
            return {}
        if len(normalized) > 200:
            counts = {}
            for start in range(0, len(normalized), 200):
                counts.update(self.running_job_counts_by_experiment(project_id, normalized[start:start + 200]))
            return counts
        response = self.__data.repository("TrainingJob").query_named(NamedQueryRequest(
            name="experiment_list_running_job_count_by_experiment",
            filters=DataPredicate.all_of(
                DataFilter("project_id", "in", (project_id,)),
                DataFilter("experiment_id", "in", normalized),
                DataFilter("state", "in", tuple(sorted(JobState.ACTIVE))),
                DataFilter("archived_at", "is_null", True),
            ),
        ))
        if not isinstance(response, PageDTO):
            raise ValueError("experiment_list_running_job_count_by_experiment Host 返回无效")
        counts: dict[str, int] = {}
        for record in response.records:
            experiment_id = canonical_uuid_text(str(record.fields.get("experiment_id") or ""))
            count = record.fields.get("value")
            if experiment_id not in normalized or experiment_id in counts or type(count) is not int or count < 0:
                raise ValueError("experiment_list_running_job_count_by_experiment Host 返回分组计数无效")
            counts[experiment_id] = count
        return counts

    def create(self, draft: ExperimentDraft, *, idempotency_key: str) -> ExperimentRecord:
        """幂等创建实验并在同一事务写入创建 outbox 事件。

        Args:
            draft: 已通过校验的实验草稿。
            idempotency_key: 幂等键。

        Returns:
            新建的实验记录。
        """
        with self.__data.transaction() as transaction:
            experiments = transaction.repository("Experiment")
            value = experiments.create(CreateRecord({
                "project_id": draft.project_id, "name": draft.name,
                "description": draft.description, "created_by_id": draft.created_by_id,
                "git_repo": draft.git_repo, "git_commit_sha": draft.git_commit_sha,
            }), idempotency_key=idempotency_key, select=_EXPERIMENT_FIELDS)
            record = self._experiment(value)
            transaction.repository("JobOutboxEvent").create(CreateRecord({
                "aggregate_id": record.id, "project_id": draft.project_id,
                "event_type": "training.experiment.created",
                "payload_json": {
                    "experiment_id": record.id, "project_id": draft.project_id,
                    "name": draft.name, "created_by_id": draft.created_by_id,
                },
                "published": False,
            }), idempotency_key=f"experiment-created:{idempotency_key}")
            return record

    def list_jobs(
        self, experiment_id: str, *, requested_ids: tuple[str, ...] = (), limit: int = 8,
    ) -> tuple[AnalysisJobRecord, ...]:
        """列出实验下未归档的任务，可限定任务 ID 或按提交时间取前 N 条。"""
        filters = [
            DataFilter("experiment_id", "eq", experiment_id),
            DataFilter("archived_at", "is_null", True),
        ]
        if requested_ids:
            filters.append(DataFilter("id", "in", requested_ids))
        result = self.__data.repository("TrainingJob").list(DataQuery(
            filters=tuple(filters), ordering=(DataSort("submitted_at", "desc"), DataSort("id", "desc")),
            page_size=max(1, len(requested_ids) if requested_ids else limit), select=_JOB_FIELDS,
        ))
        return tuple(AnalysisJobRecord.from_dto(item) for item in result.records)

    def list_metrics(
        self, job_ids: tuple[str, ...], *, metric_names: tuple[str, ...] = (),
    ) -> tuple[MetricRecord, ...]:
        """分页拉取指定任务（可选限定指标名）的全部训练指标采样。"""
        filters = [DataFilter("job_id", "in", job_ids)]
        if metric_names:
            filters.append(DataFilter("name", "in", metric_names))
        result: list[MetricRecord] = []
        page = 1
        while True:
            batch = self.__data.repository("TrainingJobMetric").list(DataQuery(
                filters=tuple(filters),
                ordering=(DataSort("job_id"), DataSort("name"), DataSort("step"), DataSort("recorded_at"), DataSort("id")),
                page=page, page_size=500,
            ))
            result.extend(MetricRecord(
                id=str(item.key.id), job_id=str(item.fields["job_id"]),
                step=int(item.fields.get("step") or 0), name=str(item.fields["name"]),
                value=Decimal(str(item.fields["value"])),
                recorded_at=_datetime(item.fields.get("recorded_at")),
            ) for item in batch.records)
            if page * batch.page_size >= batch.total:
                break
            page += 1
        return tuple(result)

    def list_tracking_params(
        self, job_ids: tuple[str, ...], *, project_id: str = "",
    ) -> dict[str, dict[str, str]]:
        """按任务聚合其最新 tracking run 的全部超参数键值。"""
        if not job_ids:
            return {}
        run_filters = [DataFilter("job_id", "in", job_ids)]
        if project_id:
            run_filters.append(DataFilter("project_id", "eq", project_id))
        runs_page = self.__data.repository("TrackingRun").list(DataQuery(
            filters=tuple(run_filters),
            ordering=(DataSort("created_at", "desc"), DataSort("id", "desc")),
            page_size=500,
            select=("id", "job_id", "project_id"),
        ))
        latest_run_by_job: dict[str, str] = {}
        run_to_job: dict[str, str] = {}
        for item in runs_page.records:
            job_id = str(item.fields.get("job_id") or "")
            if not job_id or job_id in latest_run_by_job:
                continue
            run_id = str(item.key.id)
            latest_run_by_job[job_id] = run_id
            run_to_job[run_id] = job_id
        if not run_to_job:
            return {}
        params_by_job: dict[str, dict[str, str]] = {job_id: {} for job_id in latest_run_by_job}
        page = 1
        while True:
            batch = self.__data.repository("TrackingParam").list(DataQuery(
                filters=(DataFilter("run_id", "in", tuple(run_to_job)),),
                ordering=(DataSort("key"), DataSort("id")),
                page=page,
                page_size=500,
                select=("run_id", "key", "value_text"),
            ))
            for item in batch.records:
                run_id = str(item.fields.get("run_id") or "")
                job_id = run_to_job.get(run_id)
                key = str(item.fields.get("key") or "").strip()
                if job_id and key:
                    params_by_job.setdefault(job_id, {})[key] = str(item.fields.get("value_text") or "")
            if page * batch.page_size >= batch.total:
                break
            page += 1
        return params_by_job

    def checkpoint_recommendations(
        self, job_ids: tuple[str, ...],
    ) -> dict[str, tuple[CheckpointRecord, ArtifactRecord]]:
        """为每个任务挑选推荐检查点（最优优先、最新次之）并关联产物记录。"""
        if not job_ids:
            return {}
        artifacts_page = self.__data.repository("TrainingArtifact").list(DataQuery(
            filters=(DataFilter("job_id", "in", job_ids), DataFilter("deleted", "eq", False)),
            page_size=500, select=("id", "job_id", "name", "object_key", "metadata_json", "deleted"),
        ))
        artifacts = {}
        for item in artifacts_page.records:
            metadata = item.fields.get("metadata_json")
            logical_path = (
                str(metadata.get("logical_path") or "").strip()
                if isinstance(metadata, Mapping) else ""
            )
            artifacts[str(item.key.id)] = ArtifactRecord(
                id=str(item.key.id), job_id=str(item.fields["job_id"]),
                object_key=str(item.fields["object_key"]),
                name=str(item.fields.get("name") or "").strip(),
                logical_path=logical_path,
            )
        if not artifacts:
            return {}
        checkpoints_page = self.__data.repository("Checkpoint").list(DataQuery(
            filters=(DataFilter("job_id", "in", job_ids), DataFilter("artifact_id", "in", tuple(artifacts))),
            ordering=(DataSort("job_id"), DataSort("is_best", "desc"), DataSort("is_latest", "desc"),
                      DataSort("step", "desc"), DataSort("created_at", "desc"), DataSort("id", "desc")),
            page_size=500,
        ))
        output: dict[str, tuple[CheckpointRecord, ArtifactRecord]] = {}
        for item in checkpoints_page.records:
            fields = item.fields
            job_id = str(fields["job_id"])
            artifact_id = str(fields["artifact_id"])
            artifact = artifacts.get(artifact_id)
            if job_id in output or artifact is None:
                continue
            metric_value = fields.get("metric_value")
            output[job_id] = (
                CheckpointRecord(
                    id=str(item.key.id), artifact_id=artifact_id, job_id=job_id,
                    step=int(fields.get("step") or 0), metric_name=str(fields.get("metric_name") or ""),
                    metric_value=None if metric_value is None else Decimal(str(metric_value)),
                    is_latest=bool(fields.get("is_latest")), is_best=bool(fields.get("is_best")),
                    created_at=_datetime(fields.get("created_at")),
                ),
                artifact,
            )
        return output

    @staticmethod
    def _delete_matching(repository, filters: tuple[DataFilter, ...]) -> None:
        """循环分页删除匹配过滤条件的全部记录，逐条带并发版本号。"""
        while True:
            page = repository.list(DataQuery(filters=filters, page_size=500))
            if not page.records:
                return
            for item in page.records:
                repository.delete(RecordKey(item.key.id), expected_version=item.version)

    def delete(self, current: ExperimentRecord, *, approval_id: str, actor_user_id: int) -> None:
        """删除实验及其全部关联任务、指标、日志与产物对象，写入删除 outbox 事件。

        Args:
            current: 调用方持有的实验记录，用于并发版本校验。
            approval_id: 关联审批 ID，写入 outbox 载荷。
            actor_user_id: 操作者用户 ID，写入 outbox 载荷。

        Raises:
            NotFound: 实验不存在。
            Conflict: 实验被并发修改、任务数超限或仍有未结束任务。
        """
        from ..services.job_deletion import (touch_project_scope, assert_scope_independent_assets,
                                             assert_scope_no_retained_artifacts)
        with self.__data.transaction() as transaction:
            touch_project_scope(transaction,project_id=current.project_id,experiment_id=current.id)
            assert_scope_independent_assets(transaction,project_id=current.project_id,experiment_id=current.id)
            experiments = transaction.repository("Experiment")
            locked = self.get(current.id, repository=experiments)
            if locked is None:
                raise NotFound("实验不存在")
            if locked.version != current.version:
                raise Conflict("实验已被并发修改")
            jobs = transaction.repository("TrainingJob")
            job_page = jobs.list(DataQuery(
                filters=(DataFilter("experiment_id", "eq", current.id),),
                ordering=(DataSort("id"),), page_size=500, select=("id", "state", "version"),
            ))
            if job_page.total > len(job_page.records):
                raise Conflict("实验任务数超过单次安全删除上限")
            if any(str(item.fields["state"]) not in _TERMINAL_STATES for item in job_page.records):
                raise Conflict("实验下仍有未结束任务，无法删除")
            versions = {str(job.key.id): purge_guarded_owned_job_objects(transaction,
                project_id=locked.project_id, job_id=str(job.key.id), state=job.fields['state'], version=job.version,
                deletion_scope={'type':'experiment','id':locked.id,'approval_id':approval_id})
                for job in job_page.records}
            assert_scope_no_retained_artifacts(transaction, project_id=locked.project_id, experiment_id=locked.id)
            from .deletion_batches import delete_unversioned
            for job in job_page.records:
                job_id = str(job.key.id)
                filters = (DataFilter("job_id", "eq", job_id),)
                for model in ("TrainingJobMetric", "TrainingJobLogChunk"):
                    delete_unversioned(transaction.repository(model), filters, ("job_id",))
                self._delete_matching(transaction.repository("ExperimentArchive"), filters)
                jobs.delete(RecordKey(job_id), expected_version=versions[job_id])
            transaction.repository("JobOutboxEvent").create(CreateRecord({
                "aggregate_id": locked.id, "project_id": locked.project_id,
                "event_type": "training.experiment.deleted",
                "payload_json": {
                    "experiment_id": locked.id, "project_id": locked.project_id,
                    "name": locked.name, "approval_id": approval_id,
                    "actor_user_id": actor_user_id,
                },
                "published": False,
            }), idempotency_key=f"experiment-deleted:{locked.id}:{locked.version}")
            experiments.delete(RecordKey(locked.id), expected_version=locked.version)


__all__ = (
    "AnalysisJobRecord", "ExperimentDraft", "ExperimentPage", "ExperimentRecord",
    "ExperimentRepository", "MetricRecord",
)
