"""运行对比的 SDK V3 纯 DTO 聚合服务。"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from decimal import Decimal, InvalidOperation

from ._v3_actor import require_actor_user_id
from ..repositories.project_access import ProjectAccessRepository
from ..repositories.run_presentation import format_run_name
from ..repositories.run_comparison_reads import RunComparisonReadRepository
from ..repositories.tracking_run_reads import TrackingRunReadRecord, TrackingRunReadRepository
from ..uuid_identifiers import canonical_uuid_text


_MAX_RUNS = 12
_MAX_METRIC_NAMES = 30
_MAX_PARAM_KEYS = 50
_MAX_NAME_LENGTH = 160
_DEFAULT_MAX_POINTS = 200
_MAX_POINTS = 200


def _run_ids(values: tuple[object, ...] | list[object]) -> tuple[str, ...]:
    if isinstance(values, str) or not isinstance(values, (tuple, list)):
        raise TypeError("run_ids 必须是数组")
    normalized: list[str] = []
    seen: set[str] = set()
    for value in values:
        if not isinstance(value, str):
            raise TypeError("run_ids 每项必须是字符串")
        run_id = value.strip()
        if not run_id or len(run_id) > 64:
            raise ValueError("run_ids 包含无效值")
        # 样本/参数/标签记录的 run_id 以规范形式返回，归一后再用作字典键，
        # 避免无连字符输入触发“包含未请求的 run_id”。
        run_id = canonical_uuid_text(run_id)
        if run_id not in seen:
            seen.add(run_id)
            normalized.append(run_id)
    if not normalized or len(normalized) > _MAX_RUNS:
        raise ValueError("run_ids 数量必须在 1 到 12 之间")
    return tuple(normalized)


def _names(
    values: tuple[object, ...] | list[object] | None,
    *,
    field: str,
    maximum_items: int,
) -> tuple[str, ...] | None:
    if values is None:
        return None
    if isinstance(values, str) or not isinstance(values, (tuple, list)):
        raise TypeError(f"{field} 必须是数组")
    normalized: list[str] = []
    seen: set[str] = set()
    for value in values:
        if not isinstance(value, str):
            raise TypeError(f"{field} 每项必须是字符串")
        text = value.strip()
        if not text or len(text) > _MAX_NAME_LENGTH:
            raise ValueError(f"{field} 包含无效值")
        if text not in seen:
            seen.add(text)
            normalized.append(text)
    if len(normalized) > maximum_items:
        raise ValueError(f"{field} 数量超过上限 {maximum_items}")
    return tuple(normalized) or None


def _points(value: object) -> int:
    if value is None:
        return _DEFAULT_MAX_POINTS
    if type(value) is not int or not 10 <= value <= _MAX_POINTS:
        raise ValueError("max_points 必须在 10 到 200 之间")
    return value


def _metric_direction(name: str) -> str:
    lowered = name.lower()
    if any(token in lowered for token in ("loss", "error", "wer", "cer", "perplexity", "ppl")):
        return "minimize"
    return "maximize"


@dataclass(frozen=True)
class RunSummaryDTO:
    id: str
    name: str
    status: str
    framework: str
    source: str
    started_at: str | None
    ended_at: str | None
    display_name: str = ""
    job_name: str = ""
    attempt_no: int | None = None

    @classmethod
    def from_record(cls, record: TrackingRunReadRecord) -> "RunSummaryDTO":
        return cls(
            id=record.id,
            name=record.name,
            status=record.status,
            framework=record.framework,
            source=record.source,
            started_at=record.started_at,
            ended_at=record.ended_at,
            display_name=record.display_name,
            job_name=record.job_name,
            attempt_no=record.attempt_no,
        )


@dataclass(frozen=True)
class MetricPointDTO:
    step: int
    value: str
    wall_time: str | None


@dataclass(frozen=True)
class RunMetricSeriesDTO:
    run_id: str
    points: tuple[MetricPointDTO, ...]
    raw_points: int
    downsampled: bool


@dataclass(frozen=True)
class MetricComparisonDTO:
    name: str
    direction: str
    per_run: tuple[RunMetricSeriesDTO, ...]


@dataclass(frozen=True)
class RunValueDTO:
    run_id: str
    value: str


@dataclass(frozen=True)
class ParameterComparisonDTO:
    key: str
    values: tuple[RunValueDTO, ...]


@dataclass(frozen=True)
class TagComparisonDTO:
    key: str
    values: tuple[RunValueDTO, ...]


@dataclass(frozen=True)
class RankingItemDTO:
    run_id: str
    value: str


@dataclass(frozen=True)
class MetricRankingDTO:
    name: str
    direction: str
    items: tuple[RankingItemDTO, ...]
    best_run_id: str | None


@dataclass(frozen=True)
class RunComparisonDTO:
    runs: tuple[RunSummaryDTO, ...]
    metrics: tuple[MetricComparisonDTO, ...]
    params: tuple[ParameterComparisonDTO, ...]
    tags: tuple[TagComparisonDTO, ...]
    rankings: tuple[MetricRankingDTO, ...]


def _downsample(points: tuple[MetricPointDTO, ...], maximum: int) -> tuple[MetricPointDTO, ...]:
    if len(points) <= maximum:
        return points
    last_index = len(points) - 1
    indexes: list[int] = []
    seen: set[int] = set()
    for index in range(maximum):
        selected = round(index * last_index / (maximum - 1))
        if selected not in seen:
            seen.add(selected)
            indexes.append(selected)
    return tuple(points[index] for index in indexes)


def _decimal(value: str) -> Decimal | None:
    try:
        result = Decimal(value)
    except (InvalidOperation, ValueError, TypeError):
        return None
    return result if result.is_finite() else None


class RunComparisonV3Service:
    """组合项目授权、项目内 run 校验与只读对比聚合。"""

    __slots__ = ("__access", "__runs", "__reads")

    def __init__(self, data):
        self.__access = ProjectAccessRepository(data)
        self.__runs = TrackingRunReadRepository(data)
        self.__reads = RunComparisonReadRepository(data)

    def compare(
        self,
        *,
        actor_user_id: object,
        actor_is_superuser: bool = False,
        project_id: str,
        run_ids: tuple[object, ...] | list[object],
        metric_names: tuple[object, ...] | list[object] | None = None,
        param_keys: tuple[object, ...] | list[object] | None = None,
        max_points: int | None = _DEFAULT_MAX_POINTS,
    ) -> RunComparisonDTO:
        actor_id = require_actor_user_id(actor_user_id)
        normalized_run_ids = _run_ids(run_ids)
        normalized_metric_names = _names(
            metric_names,
            field="metric_names",
            maximum_items=_MAX_METRIC_NAMES,
        )
        normalized_param_keys = _names(
            param_keys,
            field="param_keys",
            maximum_items=_MAX_PARAM_KEYS,
        )
        points_cap = _points(max_points)

        if type(actor_is_superuser) is not bool:
            raise TypeError("actor_is_superuser 必须是布尔值")
        if not actor_is_superuser:
            self.__access.require_member(project_id, user_id=actor_id)
        runs = self.__runs.require_for_project(project_id, list(normalized_run_ids))
        metric_records = self.__reads.list_metric_samples(
            project_id,
            list(normalized_run_ids),
            metric_names=normalized_metric_names,
        )
        param_records = self.__reads.list_params(
            project_id,
            list(normalized_run_ids),
            param_keys=normalized_param_keys,
        )
        tag_records = self.__reads.list_tags(project_id, list(normalized_run_ids))

        metrics_by_run: dict[str, dict[str, list[MetricPointDTO]]] = {
            run_id: {} for run_id in normalized_run_ids
        }
        for record in metric_records:
            if record.run_id not in metrics_by_run:
                raise RuntimeError("指标样本包含未请求的 run_id")
            metrics_by_run[record.run_id].setdefault(record.name, []).append(MetricPointDTO(
                step=record.step,
                value=record.value,
                wall_time=record.wall_time,
            ))

        all_metric_names = sorted({
            name
            for by_name in metrics_by_run.values()
            for name in by_name
        })
        metrics: list[MetricComparisonDTO] = []
        rankings: list[MetricRankingDTO] = []
        for name in all_metric_names:
            direction = _metric_direction(name)
            per_run: list[RunMetricSeriesDTO] = []
            ranking_values: list[tuple[int, RankingItemDTO, Decimal]] = []
            for run_index, run_id in enumerate(normalized_run_ids):
                raw_points = tuple(metrics_by_run[run_id].get(name, ()))
                per_run.append(RunMetricSeriesDTO(
                    run_id=run_id,
                    points=_downsample(raw_points, points_cap),
                    raw_points=len(raw_points),
                    downsampled=len(raw_points) > points_cap,
                ))
                if raw_points:
                    numeric = _decimal(raw_points[-1].value)
                    if numeric is not None:
                        ranking_values.append((
                            run_index,
                            RankingItemDTO(run_id=run_id, value=str(numeric)),
                            numeric,
                        ))
            if direction == "maximize":
                ranking_values.sort(key=lambda item: (-item[2], item[0]))
            else:
                ranking_values.sort(key=lambda item: (item[2], item[0]))
            ranking_items = tuple(item[1] for item in ranking_values[:10])
            metrics.append(MetricComparisonDTO(name=name, direction=direction, per_run=tuple(per_run)))
            rankings.append(MetricRankingDTO(
                name=name,
                direction=direction,
                items=ranking_items,
                best_run_id=ranking_items[0].run_id if ranking_items else None,
            ))

        params_by_run: dict[str, dict[str, str]] = {run_id: {} for run_id in normalized_run_ids}
        for record in param_records:
            if record.run_id not in params_by_run:
                raise RuntimeError("参数记录包含未请求的 run_id")
            params_by_run[record.run_id][record.key] = record.value
        param_names = sorted({key for values in params_by_run.values() for key in values})
        params = tuple(ParameterComparisonDTO(
            key=key,
            values=tuple(RunValueDTO(run_id=run_id, value=params_by_run[run_id].get(key, "")) for run_id in normalized_run_ids),
        ) for key in param_names)

        tags_by_run: dict[str, dict[str, str]] = {run_id: {} for run_id in normalized_run_ids}
        for record in tag_records:
            if record.run_id not in tags_by_run:
                raise RuntimeError("标签记录包含未请求的 run_id")
            tags_by_run[record.run_id][record.key] = record.value
        tag_names = sorted({key for values in tags_by_run.values() for key in values})
        tags = tuple(TagComparisonDTO(
            key=key,
            values=tuple(RunValueDTO(run_id=run_id, value=tags_by_run[run_id].get(key, "")) for run_id in normalized_run_ids),
        ) for key in tag_names)

        return RunComparisonDTO(
            runs=tuple(RunSummaryDTO.from_record(run) for run in runs),
            metrics=tuple(metrics),
            params=params,
            tags=tags,
            rankings=tuple(rankings),
        )


@dataclass(frozen=True)
class VisualizationDimensionDTO:
    name: str
    kind: str
    key: str
    direction: str | None = None


@dataclass(frozen=True)
class VisualizationPointDTO:
    run_id: str
    run_name: str
    values: tuple[tuple[str, str | None], ...]


@dataclass(frozen=True)
class ParallelCoordinatesDTO:
    runs: tuple[RunSummaryDTO, ...]
    dimensions: tuple[VisualizationDimensionDTO, ...]
    points: tuple[VisualizationPointDTO, ...]


def _visual_run_ids(values: tuple[object, ...] | list[object]) -> tuple[str, ...]:
    if isinstance(values, str) or not isinstance(values, (tuple, list)):
        raise TypeError("run_ids 必须是数组")
    normalized: list[str] = []
    seen: set[str] = set()
    for value in values:
        if type(value) is not str:
            raise TypeError("run_ids 每项必须是字符串")
        text = value.strip()
        if not text or len(text) > 64:
            raise ValueError("run_ids 包含无效值")
        # 与 compare 保持一致：归一到规范形式后再用作字典键。
        text = canonical_uuid_text(text)
        if text not in seen:
            seen.add(text)
            normalized.append(text)
    if not 2 <= len(normalized) <= 30:
        raise ValueError("可视化 run_ids 数量必须在 2 到 30 之间")
    return tuple(normalized)


class RunVisualizationV3Service:
    """Build bounded comparison visualizations from declared read repositories."""

    __slots__ = ("__access", "__runs", "__reads")

    def __init__(self, data):
        self.__access = ProjectAccessRepository(data)
        self.__runs = TrackingRunReadRepository(data)
        self.__reads = RunComparisonReadRepository(data)

    def parallel_coordinates(
        self,
        *,
        actor_user_id: object,
        actor_is_superuser: bool,
        project_id: str,
        run_ids: tuple[object, ...] | list[object],
        metric_names: tuple[object, ...] | list[object] | None = None,
        param_keys: tuple[object, ...] | list[object] | None = None,
        metric_aggregation: str = "last",
    ) -> ParallelCoordinatesDTO:
        actor_id = require_actor_user_id(actor_user_id)
        if type(actor_is_superuser) is not bool:
            raise TypeError("actor_is_superuser 必须是布尔值")
        if metric_aggregation not in {"last", "best"}:
            raise ValueError("metric_aggregation 必须是 last 或 best")
        normalized_run_ids = _visual_run_ids(run_ids)
        normalized_metrics = _names(
            metric_names, field="metric_names", maximum_items=20,
        )
        normalized_params = _names(
            param_keys, field="param_keys", maximum_items=20,
        )
        if not actor_is_superuser:
            self.__access.require_member(project_id, user_id=actor_id)
        runs = self.__runs.require_for_project(project_id, list(normalized_run_ids))
        params = self.__reads.list_params(
            project_id, list(normalized_run_ids), param_keys=normalized_params,
        )
        metrics = self.__reads.list_metric_samples(
            project_id, list(normalized_run_ids), metric_names=normalized_metrics,
        )

        params_by_run: dict[str, dict[str, str]] = {
            run_id: {} for run_id in normalized_run_ids
        }
        for record in params:
            if record.run_id not in params_by_run:
                raise RuntimeError("参数记录包含未请求的 run_id")
            params_by_run[record.run_id][record.key] = record.value
        param_names = sorted({key for values in params_by_run.values() for key in values})

        metrics_by_run: dict[str, dict[str, list[Decimal]]] = {
            run_id: {} for run_id in normalized_run_ids
        }
        for record in metrics:
            if record.run_id not in metrics_by_run:
                raise RuntimeError("指标记录包含未请求的 run_id")
            numeric = _decimal(record.value)
            if numeric is not None:
                metrics_by_run[record.run_id].setdefault(record.name, []).append(numeric)
        metric_names_found = sorted({key for values in metrics_by_run.values() for key in values})

        dimensions = tuple(
            [VisualizationDimensionDTO(f"param.{key}", "param", key) for key in param_names]
            + [
                VisualizationDimensionDTO(
                    f"metric.{name}", "metric", name, _metric_direction(name),
                )
                for name in metric_names_found
            ]
        )
        points: list[VisualizationPointDTO] = []
        for run in runs:
            values: list[tuple[str, str | None]] = [
                (f"param.{key}", params_by_run[run.id].get(key))
                for key in param_names
            ]
            for name in metric_names_found:
                samples = metrics_by_run[run.id].get(name, [])
                selected: Decimal | None = None
                if samples:
                    if metric_aggregation == "last":
                        selected = samples[-1]
                    elif _metric_direction(name) == "minimize":
                        selected = min(samples)
                    else:
                        selected = max(samples)
                values.append((f"metric.{name}", str(selected) if selected is not None else None))
            points.append(VisualizationPointDTO(run.id, format_run_name(asdict(run)), tuple(values)))
        return ParallelCoordinatesDTO(
            runs=tuple(RunSummaryDTO.from_record(run) for run in runs),
            dimensions=dimensions,
            points=tuple(points),
        )


__all__ = (
    "ParallelCoordinatesDTO",
    "MetricComparisonDTO",
    "MetricPointDTO",
    "MetricRankingDTO",
    "ParameterComparisonDTO",
    "RankingItemDTO",
    "RunComparisonDTO",
    "RunComparisonV3Service",
    "RunVisualizationV3Service",
    "VisualizationDimensionDTO",
    "VisualizationPointDTO",
    "RunMetricSeriesDTO",
    "RunSummaryDTO",
    "RunValueDTO",
    "TagComparisonDTO",
)
