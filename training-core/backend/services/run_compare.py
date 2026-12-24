"""Live JSON facade for declared-data run comparisons and visualizations."""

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
    if isinstance(error, PermissionError):
        raise IDORError("不是项目成员或运行记录不属于当前项目") from error
    if isinstance(error, (TypeError, ValueError)):
        raise ValidationError(str(error)) from error
    raise error


def _comparison_response(value: RunComparisonDTO) -> dict[str, object]:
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
