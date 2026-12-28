"""声明式数据运行对比与可视化的 JSON 门面。"""

from __future__ import annotations

from dataclasses import asdict

from ..dtos import ActorContext
from ..exceptions import IDORError, ValidationError
from ..repositories.run_presentation import format_run_name
from .v3_run_comparison import (
    ParallelCoordinatesDTO,
    RunComparisonDTO,
    RunComparisonV3Service,
    RunVisualizationV3Service,
)


MAX_COMPARE_RUNS = 12
MAX_POINTS_PER_SERIES = 200
DEFAULT_MAX_POINTS = 200
MAX_VIS_RUNS = 30
MAX_VIS_DIMENSIONS = 20


def _raise_public(error: Exception) -> None:
    """把内部异常转换为对外公开的 IDOR/校验错误，其余原样抛出。"""
    if isinstance(error, PermissionError):
        raise IDORError("不是项目成员或运行记录不属于当前项目") from error
    if isinstance(error, (TypeError, ValueError)):
        raise ValidationError(str(error)) from error
    raise error


def _comparison_response(value: RunComparisonDTO) -> dict[str, object]:
    """把运行对比 DTO 序列化为前端 JSON 响应结构。"""
    return {
        "runs": [asdict(run) for run in value.runs],
        "metrics": [
            {
                "name": metric.name,
                "direction": metric.direction,
                "per_run": [
                    {
                        "run_id": series.run_id,
                        "points": [asdict(point) for point in series.points],
                        "raw_points": series.raw_points,
                        "downsampled": series.downsampled,
                    }
                    for series in metric.per_run
                ],
            }
            for metric in value.metrics
        ],
        "params": [
            {"key": item.key, "values": {entry.run_id: entry.value for entry in item.values}}
            for item in value.params
        ],
        "tags": [
            {"key": item.key, "values": {entry.run_id: entry.value for entry in item.values}}
            for item in value.tags
        ],
        "rankings": {
            ranking.name: {
                "direction": ranking.direction,
                "items": [asdict(item) for item in ranking.items],
                "best_run_id": ranking.best_run_id,
            }
            for ranking in value.rankings
        },
    }


def compare_runs(
    data,
    actor: ActorContext,
    project_id: str,
    *,
    run_ids: list[str],
    metric_names: list[str] | None = None,
    param_keys: list[str] | None = None,
    max_points: int | None = DEFAULT_MAX_POINTS,
) -> dict[str, object]:
    """对比多个运行的指标曲线、参数与标签。

    Args:
        data: 插件 SDK 数据客户端。
        actor: 操作者上下文。
        project_id: 项目 id。
        run_ids: 待对比的运行 id 列表（上限 MAX_COMPARE_RUNS）。
        metric_names: 可选的指标名过滤。
        param_keys: 可选的参数键过滤。
        max_points: 每条序列最大点数（降采样阈值）。

    Returns:
        含 runs、metrics、params、tags、rankings 的响应字典。

    Raises:
        IDORError: 非项目成员或运行不属于当前项目时抛出。
        ValidationError: 参数非法时抛出。
    """
    try:
        result = RunComparisonV3Service(data).compare(
            actor_user_id=actor.user_id,
            actor_is_superuser=actor.is_superuser,
            project_id=project_id,
            run_ids=run_ids,
            metric_names=metric_names,
            param_keys=param_keys,
            max_points=max_points,
        )
    except Exception as error:
        _raise_public(error)
    return _comparison_response(result)


def _parallel_response(value: ParallelCoordinatesDTO) -> dict[str, object]:
    """把平行坐标 DTO 序列化为前端 JSON 响应结构。"""
    dimensions = []
    for dimension in value.dimensions:
        item = {"name": dimension.name, "kind": dimension.kind, "key": dimension.key}
        if dimension.direction is not None:
            item["direction"] = dimension.direction
        dimensions.append(item)
    return {
        "runs": [asdict(run) for run in value.runs],
        "dimensions": dimensions,
        "points": [
            {
                "run_id": point.run_id,
                "run_name": point.run_name,
                "values": dict(point.values),
            }
            for point in value.points
        ],
    }


def build_parallel_coordinates(
    data,
    actor: ActorContext,
    project_id: str,
    *,
    run_ids: list[str],
    metric_names: list[str] | None = None,
    param_keys: list[str] | None = None,
    metric_aggregation: str = "last",
) -> dict[str, object]:
    """构建平行坐标图数据：每个运行一个点，各维度为指标/参数值。

    Args:
        data: 插件 SDK 数据客户端。
        actor: 操作者上下文。
        project_id: 项目 id。
        run_ids: 运行 id 列表（上限 MAX_VIS_RUNS）。
        metric_names: 指标名列表（上限 MAX_VIS_DIMENSIONS）。
        param_keys: 参数键列表。
        metric_aggregation: 指标聚合方式（默认 last）。

    Returns:
        含 runs、dimensions、points 的响应字典。

    Raises:
        IDORError: 非项目成员或运行不属于当前项目时抛出。
        ValidationError: 维度数量超限或参数非法时抛出。
    """
    try:
        result = RunVisualizationV3Service(data).parallel_coordinates(
            actor_user_id=actor.user_id,
            actor_is_superuser=actor.is_superuser,
            project_id=project_id,
            run_ids=run_ids,
            metric_names=metric_names,
            param_keys=param_keys,
            metric_aggregation=metric_aggregation,
        )
    except Exception as error:
        _raise_public(error)
    return _parallel_response(result)


def _dimension(value: object) -> tuple[str, str, str]:
    """解析维度表达式（param.<key> 或 metric.<name>），返回 (原始名, 类型, 键)。

    Args:
        value: 维度表达式字符串。

    Returns:
        (完整名称, 维度类型, 键名) 三元组。

    Raises:
        ValidationError: 表达式格式非法时抛出。
    """
    if type(value) is not str or len(value) > 167:
        raise ValidationError("维度格式非法")
    parts = value.split(".", 1)
    if len(parts) != 2 or parts[0] not in {"param", "metric"} or not parts[1]:
        raise ValidationError(f"维度格式非法: {value}，应为 param.<key> 或 metric.<name>")
    return value, parts[0], parts[1]


def build_scatter_plot(
    data,
    actor: ActorContext,
    project_id: str,
    *,
    run_ids: list[str],
    x_axis: str,
    y_axis: str,
    color_by: str | None = None,
    metric_aggregation: str = "last",
) -> dict[str, object]:
    """构建散点图数据：以 x/y（及 color_by）维度取值，复用平行坐标投影。

    Args:
        data: 插件 SDK 数据客户端。
        actor: 操作者上下文。
        project_id: 项目 id。
        run_ids: 运行 id 列表。
        x_axis: x 轴维度表达式（param.<key> 或 metric.<name>）。
        y_axis: y 轴维度表达式。
        color_by: 可选的颜色维度表达式。
        metric_aggregation: 指标聚合方式（默认 last）。

    Returns:
        含 runs、x_axis、y_axis、color_by、points 的响应字典。

    Raises:
        ValidationError: 维度表达式非法或维度超限。
        IDORError: 非项目成员或运行不属于当前项目。
    """
    x = _dimension(x_axis)
    y = _dimension(y_axis)
    color = _dimension(color_by) if color_by is not None else None
    parsed = (x, y) + ((color,) if color else ())
    param_keys = [item[2] for item in parsed if item[1] == "param"]
    metric_names = [item[2] for item in parsed if item[1] == "metric"]
    parallel = build_parallel_coordinates(
        data,
        actor,
        project_id,
        run_ids=run_ids,
        metric_names=metric_names or None,
        param_keys=param_keys or None,
        metric_aggregation=metric_aggregation,
    )
    values_by_run = {
        str(point["run_id"]): point["values"]
        for point in parallel["points"]
    }
    return {
        "runs": parallel["runs"],
        "x_axis": {"name": x[0], "kind": x[1], "key": x[2]},
        "y_axis": {"name": y[0], "kind": y[1], "key": y[2]},
        "color_by": (
            {"name": color[0], "kind": color[1], "key": color[2]}
            if color else None
        ),
        "points": [
            {
                "run_id": run["id"],
                "run_name": format_run_name(run),
                "x": values_by_run[str(run["id"])].get(x[0]),
                "y": values_by_run[str(run["id"])].get(y[0]),
                "color": values_by_run[str(run["id"])].get(color[0]) if color else None,
            }
            for run in parallel["runs"]
        ],
    }


__all__ = [
    "DEFAULT_MAX_POINTS",
    "MAX_COMPARE_RUNS",
    "MAX_POINTS_PER_SERIES",
    "MAX_VIS_DIMENSIONS",
    "MAX_VIS_RUNS",
    "build_parallel_coordinates",
    "build_scatter_plot",
    "compare_runs",
]
