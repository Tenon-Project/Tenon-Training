"""运行搜索求值用的有界声明式数据读取。"""

from __future__ import annotations

from dataclasses import asdict, dataclass, replace
from datetime import datetime
from decimal import Decimal
from typing import Mapping, Sequence
from uuid import UUID

from src.plugin_sdk.data import DataFilter, DataQuery, DataSort
from .run_presentation import project_run_presentations


MAX_SEARCH_FACTS = 50_000
MAX_SEARCH_RUNS = 10_000
MAX_READ_PAGE_SIZE = 200


def _datetime(value: object) -> datetime | None:
    """把时间值解析为 datetime；空值返回 None，字符串支持 Z 后缀。"""
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return value
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


def _uuid_text(value: object) -> str:
    """将 SDK 返回的 UUID 与 JSON 内的无连字符 UUID 归一为 SDK 主键形式。"""
    return str(UUID(str(value)))


@dataclass(frozen=True, slots=True)
class SearchRunRecord:
    """搜索用的运行记录：状态已对账到真实任务终态，并携带展示标签。"""

    id: str
    project_id: str
    experiment_id: str
    job_id: str
    name: str
    status: str
    source: str
    framework: str
    created_by_user_id: int
    tags: Mapping[str, object]
    started_at: datetime | None
    ended_at: datetime | None
    created_at: datetime | None
    attempt_id: str = ""
    display_name: str = ""
    job_name: str = ""


@dataclass(frozen=True, slots=True)
class SearchRunPresentation:
    """Run 列表中可安全展示的项目内关联事实。"""

    experiment_name: str
    datasets: tuple[tuple[str, str], ...]
    environment: tuple[str, int] | None
    latest_metric: tuple[str, Decimal] | None
    attempt_no: int | None = None


class RunSearchRepository:
    """运行搜索仓储：有界分页读取运行、实验、数据集、环境与指标事实。"""

    __slots__ = ("__data",)

    def __init__(self, data) -> None:
        """保存 DataClient 句柄。"""
        self.__data = data

    def _all(
        self, model: str, *, filters: tuple[DataFilter, ...], ordering: tuple[DataSort, ...],
        select: tuple[str, ...], cap: int = MAX_SEARCH_FACTS,
    ) -> tuple[tuple[str, Mapping[str, object]], ...]:
        """分页读取指定模型的全部事实行；总数超过安全上限抛错。"""
        repository = self.__data.repository(model)
        output: list[tuple[str, Mapping[str, object]]] = []
        page = 1
        while True:
            page_size = min(MAX_READ_PAGE_SIZE, cap - len(output))
            if page_size <= 0:
                raise ValueError(f"{model} 搜索事实超过安全上限 {cap}")
            result = repository.list(DataQuery(
                filters=filters, ordering=ordering, page=page, page_size=page_size, select=select,
            ))
            if result.total > cap:
                raise ValueError(f"{model} 搜索事实超过安全上限 {cap}")
            output.extend((str(item.key.id), dict(item.fields)) for item in result.records)
            if page * result.page_size >= result.total:
                return tuple(output)
            page += 1

    def runs(self, project_id: str) -> tuple[SearchRunRecord, ...]:
        """读取项目内全部搜索运行；running 状态对账到真实任务终态并补齐展示名。"""
        fields = (
            "project_id", "experiment_id", "job_id", "attempt_id", "name", "status", "source", "framework",
            "created_by_user_id", "tags_json", "started_at", "ended_at", "created_at",
        )
        rows = self._all(
            "TrackingRun", filters=(DataFilter("project_id", "eq", project_id),),
            ordering=(DataSort("created_at"), DataSort("id")), select=fields,
            cap=MAX_SEARCH_RUNS,
        )
        running_job_ids = tuple(sorted({
            str(item.get("job_id") or "")
            for _, item in rows
            if str(item.get("status") or "") == "running" and str(item.get("job_id") or "")
        }))
        job_states = (
            self._by_id("TrainingJob", project_id, running_job_ids, select=("state", "finished_at"))
            if running_job_ids else {}
        )
        terminal_map = {
            "completed": "finished",
            "failed": "failed",
            "cancelled": "cancelled",
            "preempted": "killed",
        }
        output = []
        for key, item in rows:
            tags = item.get("tags_json")
            if not isinstance(tags, Mapping):
                raise ValueError("TrackingRun tags_json 无效")
            job_id = str(item.get("job_id") or "")
            status = str(item.get("status") or "")
            ended_at = _datetime(item.get("ended_at"))
            if status == "running" and job_id:
                job_row = job_states.get(job_id)
                if job_row is not None:
                    reconciled = terminal_map.get(str(job_row.get("state") or ""))
                    if reconciled:
                        status = reconciled
                        if ended_at is None:
                            ended_at = _datetime(job_row.get("finished_at"))
            output.append(SearchRunRecord(
                id=key, project_id=str(item["project_id"]),
                experiment_id=str(item.get("experiment_id") or ""),
                job_id=job_id, name=str(item.get("name") or ""),
                status=status, source=str(item.get("source") or ""),
                framework=str(item.get("framework") or ""),
                created_by_user_id=int(item.get("created_by_user_id") or 0), tags=dict(tags),
                started_at=_datetime(item.get("started_at")), ended_at=ended_at,
                created_at=_datetime(item.get("created_at")),
                attempt_id=str(item.get("attempt_id") or ""),
            ))
        labels = project_run_presentations(self.__data, [asdict(row) for row in output], include_attempts=False)
        return tuple(replace(row, display_name=str(labels[row.id]["display_name"]),
                             job_name=str(labels[row.id]["job_name"])) for row in output)

    def presentation(
        self, project_id: str, runs: Sequence[SearchRunRecord],
    ) -> dict[str, SearchRunPresentation]:
        """批量解析当前页 Run 的实验、数据集、环境和最后上报指标。

        每一跳都限定同一 ``project_id``。历史 Run 可能没有 Job 或关联记录，
        这种情况保留为空，而不是回退展示内部 UUID 或跨项目内容。
        """
        if not runs:
            return {}
        run_ids = tuple(row.id for row in runs)
        experiment_ids = tuple(sorted({row.experiment_id for row in runs if row.experiment_id}))
        experiments = self._by_id(
            "Experiment", project_id, experiment_ids, select=("name",),
        )
        job_ids = tuple(sorted({row.job_id for row in runs if row.job_id}))
        jobs = self._by_id(
            "TrainingJob", project_id, job_ids,
            select=("dataset_version_ids_json", "env_preset_version_id"),
        )
        version_ids: set[str] = set()
        environment_ids: set[str] = set()
        for job in jobs.values():
            raw_dataset_ids = job.get("dataset_version_ids_json")
            if isinstance(raw_dataset_ids, (list, tuple)):
                version_ids.update(
                    str(value) for value in raw_dataset_ids
                    if isinstance(value, str) and value.strip()
                )
            environment_id = job.get("env_preset_version_id")
            if environment_id not in (None, ""):
                environment_ids.add(str(environment_id))
        dataset_versions = self._by_id(
            "DatasetVersion", project_id, tuple(sorted(version_ids)),
            select=("dataset_id", "version"),
        )
        datasets = self._by_id(
            "Dataset", project_id,
            tuple(sorted({_uuid_text(row["dataset_id"]) for row in dataset_versions.values()})),
            select=("name",),
        )
        environment_versions = self._by_id(
            "EnvPresetVersion", project_id, tuple(sorted(environment_ids)),
            select=("preset_id", "version"),
        )
        environments = self._by_id(
            "EnvPreset", project_id,
            tuple(sorted({str(row["preset_id"]) for row in environment_versions.values()})),
            select=("name",),
        )
        latest_metrics = self._latest_metrics(project_id, run_ids)
        labels = project_run_presentations(self.__data, [asdict(row) for row in runs])

        result: dict[str, SearchRunPresentation] = {}
        for run in runs:
            job = jobs.get(run.job_id)
            items: list[tuple[str, str]] = []
            environment: tuple[str, int] | None = None
            if job is not None:
                raw_dataset_ids = job.get("dataset_version_ids_json")
                if isinstance(raw_dataset_ids, (list, tuple)):
                    for version_id in raw_dataset_ids:
                        version = dataset_versions.get(_uuid_text(version_id))
                        if version is None:
                            continue
                        dataset = datasets.get(_uuid_text(version["dataset_id"]))
                        if dataset is not None:
                            items.append((str(dataset["name"]), str(version["version"])))
                env_version = environment_versions.get(str(job.get("env_preset_version_id") or ""))
                if env_version is not None:
                    preset = environments.get(str(env_version["preset_id"]))
                    raw_version = env_version.get("version")
                    if preset is not None and type(raw_version) is int and raw_version > 0:
                        environment = (str(preset["name"]), raw_version)
            experiment = experiments.get(run.experiment_id)
            result[run.id] = SearchRunPresentation(
                experiment_name=str(experiment.get("name") or "") if experiment else "",
                datasets=tuple(items),
                environment=environment,
                latest_metric=latest_metrics.get(run.id),
                attempt_no=labels[run.id]["attempt_no"],
            )
        return result

    def _by_id(
        self, model: str, project_id: str, identifiers: tuple[str, ...], *, select: tuple[str, ...],
    ) -> dict[str, Mapping[str, object]]:
        """按项目作用域与 ID 集合读取行映射；ID 集合为空返回空映射。"""
        if not identifiers:
            return {}
        rows = self._all(
            model,
            filters=(
                DataFilter("project_id", "eq", project_id),
                DataFilter("id", "in", identifiers),
            ),
            ordering=(DataSort("id"),),
            select=select,
            cap=len(identifiers),
        )
        return {key: values for key, values in rows}

    def _latest_metrics(
        self, project_id: str, run_ids: tuple[str, ...],
    ) -> dict[str, tuple[str, Decimal]]:
        """按运行选出最新的有限数值指标（wall_time/step/name 字典序最大）。"""
        if not run_ids:
            return {}
        rows = self._all(
            "TrackingMetricAgg",
            filters=(
                DataFilter("project_id", "eq", project_id),
                DataFilter("run_id", "in", run_ids),
            ),
            # 仅用模型访问契约已声明的排序字段；最新值的选择在下方基于
            # ``last_wall_time`` / ``last_step`` 完成，避免扩大数据网关的排序面。
            ordering=(DataSort("run_id"), DataSort("name"), DataSort("source"), DataSort("rank"), DataSort("id")),
            select=("run_id", "name", "last_value", "last_wall_time", "last_step"),
            cap=MAX_SEARCH_FACTS,
        )
        result: dict[str, tuple[str, int, str, Decimal]] = {}
        for _, values in rows:
            run_id = str(values["run_id"])
            value = values.get("last_value")
            try:
                decimal_value = Decimal(str(value))
            except (ArithmeticError, ValueError):
                continue
            if not decimal_value.is_finite():
                continue
            candidate = (
                str(values.get("last_wall_time") or ""), int(values.get("last_step") or 0),
                str(values.get("name") or ""), decimal_value,
            )
            current = result.get(run_id)
            if current is None or candidate[:3] > current[:3]:
                result[run_id] = candidate
        return {run_id: (item[2], item[3]) for run_id, item in result.items() if item[2]}

    def params(self, project_id: str, keys: tuple[str, ...]):
        """按项目与键集合读取参数行；键集合为空返回空元组。"""
        if not keys:
            return ()
        return self._all(
            "TrackingParam", filters=(
                DataFilter("project_id", "eq", project_id), DataFilter("key", "in", keys),
            ), ordering=(DataSort("run_id"), DataSort("key"), DataSort("id")),
            select=("run_id", "key", "value_text", "value_type"),
        )

    def tags(self, project_id: str, keys: tuple[str, ...]):
        """按项目与键集合读取标签行；键集合为空返回空元组。"""
        if not keys:
            return ()
        return self._all(
            "TrackingTag", filters=(
                DataFilter("project_id", "eq", project_id), DataFilter("key", "in", keys),
            ), ordering=(DataSort("run_id"), DataSort("key"), DataSort("id")),
            select=("run_id", "key", "value_text"),
        )

    def metrics(self, project_id: str, names: tuple[str, ...]):
        """按项目与指标名集合读取带数值的指标样本；名称集合为空返回空元组。"""
        if not names:
            return ()
        return self._all(
            "TrackingMetricSample", filters=(
                DataFilter("project_id", "eq", project_id), DataFilter("name", "in", names),
                DataFilter("value_decimal", "is_null", False),
            ), ordering=(
                DataSort("run_id"), DataSort("name"), DataSort("step"),
                DataSort("created_at"), DataSort("id"),
            ), select=("run_id", "name", "step", "value_decimal", "created_at"),
        )

    def datasets(self, project_id: str):
        """读取项目内运行输入数据集关联行。"""
        return self._all(
            "TrackingInputDataset", filters=(DataFilter("project_id", "eq", project_id),),
            ordering=(DataSort("run_id"), DataSort("id")),
            select=("run_id", "dataset_version_id", "role", "slice_ref"),
        )

    def legacy_models(self, project_id: str):
        """读取项目内旧版 ModelVersion 行（用于历史血缘）。"""
        return self._all(
            "ModelVersion", filters=(DataFilter("project_id", "eq", project_id),),
            ordering=(DataSort("id"),), select=("project_id", "job_id"),
        )

    def registry_versions(self, project_id: str):
        """读取项目内注册模型版本行，按版本号排序。"""
        return self._all(
            "RegisteredModelVersion", filters=(DataFilter("project_id", "eq", project_id),),
            ordering=(DataSort("version"), DataSort("id")),
            select=("project_id", "registered_model_id", "stage", "source_run_id"),
        )


__all__ = (
    "MAX_READ_PAGE_SIZE", "MAX_SEARCH_FACTS", "MAX_SEARCH_RUNS", "RunSearchRepository",
    "SearchRunPresentation", "SearchRunRecord",
)
