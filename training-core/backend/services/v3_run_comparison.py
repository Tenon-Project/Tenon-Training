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
    """校验并规范化 run id 列表：去空白、uuid 归一、去重，数量 1-12。

    Raises:
        TypeError: 值不是数组或元素不是字符串时抛出。
        ValueError: 元素为空、超长或数量越界时抛出。
    """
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
    """校验并规范化名称列表（去空白、去重、长度与数量上限）。

    Args:
        values: 原始值（None 表示不过滤）。
        field: 字段名（用于错误信息）。
        maximum_items: 数量上限。

    Returns:
        规范化元组；输入为 None 或空列表时返回 None。

    Raises:
        TypeError: 值不是数组或元素不是字符串时抛出。
        ValueError: 元素非法或数量超限时抛出。
    """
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
    """校验降采样点数上限（None 取默认，否则 10-200）。"""
    if value is None:
        return _DEFAULT_MAX_POINTS
    if type(value) is not int or not 10 <= value <= _MAX_POINTS:
        raise ValueError("max_points 必须在 10 到 200 之间")
    return value


def _metric_direction(name: str) -> str:
    """按指标名推断优化方向：含 loss/error 等为 minimize，否则 maximize。"""
    lowered = name.lower()
    if any(token in lowered for token in ("loss", "error", "wer", "cer", "perplexity", "ppl")):
        return "minimize"
    return "maximize"


@dataclass(frozen=True)
class RunSummaryDTO:
    """运行摘要 DTO：对比视图中的单个运行基本信息。"""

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
        """从只读仓储记录构造运行摘要 DTO。"""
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
    """指标采样点 DTO：步数、值与墙钟时间。"""

    step: int
    value: str
    wall_time: str | None


@dataclass(frozen=True)
class RunMetricSeriesDTO:
    """单个运行的指标序列 DTO：降采样后的点、原始点数与降采样标志。"""

    run_id: str
    points: tuple[MetricPointDTO, ...]
    raw_points: int
    downsampled: bool


@dataclass(frozen=True)
class MetricComparisonDTO:
    """指标对比 DTO：指标名、优化方向与各运行序列。"""

    name: str
    direction: str
    per_run: tuple[RunMetricSeriesDTO, ...]


@dataclass(frozen=True)
class RunValueDTO:
    """单运行单键值 DTO。"""

    run_id: str
    value: str


@dataclass(frozen=True)
class ParameterComparisonDTO:
    """参数对比 DTO：参数键与各运行取值。"""

    key: str
    values: tuple[RunValueDTO, ...]


@dataclass(frozen=True)
class TagComparisonDTO:
    """标签对比 DTO：标签键与各运行取值。"""

    key: str
    values: tuple[RunValueDTO, ...]


@dataclass(frozen=True)
class RankingItemDTO:
    """排名条目 DTO：运行 id 与其指标值。"""

    run_id: str
    value: str


@dataclass(frozen=True)
class MetricRankingDTO:
    """指标排名 DTO：方向、条目前十与最优运行 id。"""

    name: str
    direction: str
    items: tuple[RankingItemDTO, ...]
    best_run_id: str | None


@dataclass(frozen=True)
class RunComparisonDTO:
    """运行对比聚合 DTO：运行摘要、指标、参数、标签与排名。"""

    runs: tuple[RunSummaryDTO, ...]
    metrics: tuple[MetricComparisonDTO, ...]
    params: tuple[ParameterComparisonDTO, ...]
    tags: tuple[TagComparisonDTO, ...]
    rankings: tuple[MetricRankingDTO, ...]


def _downsample(points: tuple[MetricPointDTO, ...], maximum: int) -> tuple[MetricPointDTO, ...]:
    """等间距降采样：保留首尾点，超出上限时按索引均匀抽样。"""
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
    """把字符串解析为有限 Decimal；解析失败或非有限值返回 None。"""
    try:
        result = Decimal(value)
    except (InvalidOperation, ValueError, TypeError):
        return None
    return result if result.is_finite() else None


class RunComparisonV3Service:
    """组合项目授权、项目内 run 校验与只读对比聚合。"""

    __slots__ = ("__access", "__runs", "__reads")

    def __init__(self, data):
        """初始化运行对比服务。

        Args:
            data: 插件 SDK 数据客户端。
        """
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
        """聚合多个运行的指标曲线、参数、标签与指标排名。

        Args:
            actor_user_id: 调用用户 id。
            actor_is_superuser: 调用者是否超管。
            project_id: 项目 id。
            run_ids: 待对比的运行 id（1-12 个）。
            metric_names: 可选的指标名过滤（上限 30）。
            param_keys: 可选的参数键过滤（上限 50）。
            max_points: 每条序列最大点数（10-200）。

        Returns:
            运行对比聚合 DTO。

        Raises:
            TypeError: 参数类型不符时抛出。
            ValueError: 参数取值越界时抛出。
            PermissionError: 非超管且非项目成员时抛出。
        """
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
    """可视化维度 DTO：维度名、类型（param/metric）、键与方向。"""

    name: str
    kind: str
    key: str
    direction: str | None = None


@dataclass(frozen=True)
class VisualizationPointDTO:
    """可视化点 DTO：运行 id、展示名与各维度取值。"""

    run_id: str
    run_name: str
    values: tuple[tuple[str, str | None], ...]


@dataclass(frozen=True)
class ParallelCoordinatesDTO:
    """平行坐标图 DTO：运行摘要、维度与点集。"""

    runs: tuple[RunSummaryDTO, ...]
    dimensions: tuple[VisualizationDimensionDTO, ...]
    points: tuple[VisualizationPointDTO, ...]


def _visual_run_ids(values: tuple[object, ...] | list[object]) -> tuple[str, ...]:
    """校验并规范化可视化 run id 列表：uuid 归一、去重，数量 2-30。"""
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
    """从声明式只读仓储构建有界的对比可视化（平行坐标）。"""

    __slots__ = ("__access", "__runs", "__reads")

    def __init__(self, data):
        """初始化可视化服务。

        Args:
            data: 插件 SDK 数据客户端。
        """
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
        """构建平行坐标数据：每个运行一个点，维度为参数与聚合后的指标。

        Args:
            actor_user_id: 调用用户 id。
            actor_is_superuser: 调用者是否超管。
            project_id: 项目 id。
            run_ids: 运行 id（2-30 个）。
            metric_names: 指标名过滤（上限 20）。
            param_keys: 参数键过滤（上限 20）。
            metric_aggregation: 指标聚合方式（last 取最后值，best 按方向取最优）。

        Returns:
            平行坐标 DTO。

        Raises:
            TypeError: 参数类型不符时抛出。
            ValueError: 聚合方式非法或数量越界时抛出。
            PermissionError: 非超管且非项目成员时抛出。
        """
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
