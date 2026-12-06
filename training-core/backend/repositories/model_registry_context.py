"""项目范围内的模型注册表来源与评估只读聚合。

模型注册版本只保存来源引用。这个读取层负责把引用解析为页面可展示的友好信息，
同时在每一次读取后再次校验 project_id，避免模型注册表详情成为跨项目 IDOR 的旁路。
"""

from __future__ import annotations

import re
import uuid
from datetime import datetime

from .artifacts import ArtifactRepository, ArtifactRecord, EvaluationRecord, ModelVersionRecord
from .code_snapshot_reads import CodeSnapshotReadRepository
from .datasets import DatasetRepository
from .env_presets import EnvPresetRepository
from .experiment_reads import ExperimentReadRepository
from .job_queries import JobQueryRepository, TrainingJobDTO
from .tracking_run_reads import TrackingRunReadRecord, TrackingRunReadRepository


_HEX_COMMIT = re.compile(r"^[0-9a-fA-F]{40,64}$")


def _same_project(value: object, project_id: object) -> bool:
    """比较声明式数据网关返回的 UUID，兼容 SQLite 的 hex 表示。"""
    try:
        return uuid.UUID(str(value)) == uuid.UUID(str(project_id))
    except (TypeError, ValueError, AttributeError):
        return str(value) == str(project_id)


def _timestamp(value: object) -> str | None:
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _text(value: object) -> str:
    return str(value or "").strip()


def _dataset_context(
    repository: DatasetRepository,
    project_id: str,
    version_id: str | None,
) -> dict[str, object] | None:
    if not version_id:
        return None
    version = repository.get("DatasetVersion", version_id)
    if version is None or not _same_project(version.project_id, project_id):
        return None
    dataset = repository.get("Dataset", version.dataset_id)
    if dataset is None or not _same_project(dataset.project_id, project_id):
        return None
    return {
        "id": version.id,
        "dataset_id": dataset.id,
        "name": dataset.name,
        "version": version.version_name,
        "content_hash": version.content_hash,
    }


def _environment_context(
    repository: EnvPresetRepository,
    project_id: str,
    version_id: str | None,
) -> dict[str, object] | None:
    if not version_id:
        return None
    version = repository.get_version(version_id)
    if version is None or not _same_project(version.project_id, project_id):
        return None
    preset = repository.get_preset(version.preset_id)
    if preset is None or not _same_project(preset.project_id, project_id):
        return None
    image = version.spec_json.get("image")
    return {
        "id": version.id,
        "preset_id": preset.id,
        "name": preset.name,
        "version": version.version,
        "kind": version.kind,
        "image": str(image).strip() if isinstance(image, str) else "",
    }


def _code_snapshot_context(data: object, project_id: str, snapshot_id: str | None) -> dict[str, object] | None:
    if not snapshot_id:
        return None
    snapshot = CodeSnapshotReadRepository(data).get_ready_for_project(project_id, snapshot_id)
    if snapshot is None:
        return None
    ref = _text(snapshot.ref)
    branch = _text(snapshot.branch)
    # Ready 快照的页面展示使用 ref/branch 语义，不把内部 commit hash 当作选择器回显。
    if _HEX_COMMIT.fullmatch(ref):
        ref = ""
    label = " / ".join(item for item in (ref, branch) if item)
    return {
        "id": snapshot.id,
        "source_kind": snapshot.source_kind,
        "label": label or "Ready snapshot",
        "branch": branch,
        "ref": ref,
        "status": snapshot.status,
    }


def _run_context(run: TrackingRunReadRecord | None) -> dict[str, object] | None:
    if run is None:
        return None
    return {
        "id": run.id,
        "name": run.name or "Unnamed Run",
        "status": run.status,
        "framework": run.framework,
        "source": run.source,
        "job_id": run.job_id,
        "created_at": run.created_at,
    }


def _job_context(
    data: object,
    project_id: str,
    job: TrainingJobDTO | None,
) -> tuple[dict[str, object] | None, dict[str, object] | None, dict[str, object] | None, dict[str, object] | None]:
    if job is None or not _same_project(job.project_id, project_id):
        return None, None, None, None
    experiment = ExperimentReadRepository(data).get_for_project(project_id, job.experiment_id)
    dataset_repository = DatasetRepository(data)
    dataset = _dataset_context(
        dataset_repository,
        project_id,
        job.dataset_version_ids[0] if job.dataset_version_ids else None,
    )
    environment = _environment_context(
        EnvPresetRepository(data), project_id, job.env_preset_version_id,
    )
    code_snapshot = _code_snapshot_context(data, project_id, job.code_snapshot_id)
    return (
        {
            "id": job.id,
            "state": job.state,
            "experiment_id": job.experiment_id,
            "experiment_name": experiment.name if experiment is not None else "",
            # 只返回可读的任务入口，详情页不回显内部参数、secret 或资源配置。
            "entrypoint": _text(job.entrypoint),
            "submitted_at": _timestamp(job.submitted_at),
        },
        dataset,
        environment,
        code_snapshot,
    )


def _artifact_context(artifact: ArtifactRecord | None, project_id: str) -> dict[str, object] | None:
    if artifact is None or not _same_project(artifact.project_id, project_id) or artifact.deleted:
        return None
    return {
        "id": artifact.id,
        "name": artifact.name or "Model artifact",
        "artifact_type": artifact.artifact_type,
        "size_bytes": artifact.size_bytes,
        "sha256": artifact.sha256,
        "content_type": artifact.content_type,
        "status": "ready",
        "created_at": _timestamp(artifact.created_at),
    }


def _metric_value(value: object) -> object:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


def _evaluation_context(evaluation: EvaluationRecord, project_id: str) -> dict[str, object] | None:
    if not _same_project(evaluation.project_id, project_id):
        return None
    return {
        "id": evaluation.id,
        "evaluator": evaluation.evaluator or "Evaluation",
        "dataset_version_id": evaluation.dataset_version_id,
        "metrics": {
            str(key): _metric_value(value)
            for key, value in evaluation.metrics_json.items()
        },
        "status": evaluation.status,
        "summary": evaluation.summary,
        "created_at": _timestamp(evaluation.created_at),
    }


def build_model_version_context(row: object, data: object) -> dict[str, object]:
    """构造详情页上下文；不存在或不属于当前项目的引用按未关联处理。"""
    project_id = str(row.project_id)
    tracking = TrackingRunReadRepository(data)
    source_run = tracking.get_for_project(project_id, row.source_run_id) if row.source_run_id else None

    job_repository = JobQueryRepository(data)
    source_job_id = row.source_job_id or (source_run.job_id if source_run is not None else None)
    source_job = job_repository.get(source_job_id) if source_job_id else None
    job, job_dataset, job_environment, job_code = _job_context(data, project_id, source_job)

    artifact_repository = ArtifactRepository(data)
    source_artifact = (
        artifact_repository.artifact(row.source_artifact_id)
        if row.source_artifact_id else None
    )
    legacy_version: ModelVersionRecord | None = (
        artifact_repository.model_version(row.source_model_version_id)
        if row.source_model_version_id else None
    )
    if legacy_version is not None and not _same_project(legacy_version.project_id, project_id):
        legacy_version = None

    legacy_artifact = (
        artifact_repository.artifact(legacy_version.artifact_id)
        if legacy_version is not None else None
    )
    artifact = _artifact_context(source_artifact, project_id) or _artifact_context(legacy_artifact, project_id)

    dataset = job_dataset
    environment = job_environment
    code_snapshot = job_code
    if legacy_version is not None:
        dataset = dataset or _dataset_context(
            DatasetRepository(data),
            project_id,
            legacy_version.dataset_version_ids_json[0] if legacy_version.dataset_version_ids_json else None,
        )
        environment = environment or _environment_context(
            EnvPresetRepository(data), project_id, legacy_version.env_preset_version_id,
        )

    evaluations: list[dict[str, object]] = []
    if legacy_version is not None:
        for evaluation in artifact_repository.evaluations(legacy_version.id):
            parsed = _evaluation_context(evaluation, project_id)
            if parsed is not None:
                evaluations.append(parsed)

    return {
        "source": {
            "run": _run_context(source_run),
            "job": job,
            "dataset": dataset,
            "environment": environment,
            "code_snapshot": code_snapshot,
        },
        "artifact": artifact,
        "evaluations": evaluations,
    }


def build_model_version_list_summary(row: object, data: object) -> dict[str, object]:
    """为注册模型列表生成项目范围内的最新版本摘要。

    列表只暴露可用于识别和比较的友好字段；内部来源 ID 仍只留在详情契约中。
    """
    context = build_model_version_context(row, data)
    source = context["source"]
    run = source["run"]
    evaluations = context["evaluations"]
    evaluation = next(
        (item for item in evaluations if item["status"] == "completed"),
        evaluations[0] if evaluations else None,
    )
    metrics = evaluation["metrics"] if evaluation is not None else {}
    return {
        "version": int(row.version),
        "stage": row.stage,
        "status": row.status,
        "source_run_name": run["name"] if run is not None else None,
        "metrics": metrics,
    }


__all__ = ("build_model_version_context", "build_model_version_list_summary")
