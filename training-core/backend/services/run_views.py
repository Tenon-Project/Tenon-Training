"""保存运行视图与对比集的 SDK V3 实时门面。"""

from __future__ import annotations

import json
from typing import Any

from src.plugin_sdk import Log
from src.plugin_sdk.errors import PluginConflictError, PluginValidationError

from ..dtos import ActorContext
from ..exceptions import IDORError, ValidationError
from ..repositories.comparison_sets import (
    ComparisonSetDraft,
    ComparisonSetRecord,
    ComparisonSetUpdate,
)
from ..repositories.saved_views import SavedViewDraft, SavedViewRecord, SavedViewUpdate
from .v3_comparison_sets import ComparisonSetV3Service
from .v3_saved_views import SavedViewV3Service


MAX_SAVED_VIEWS_PER_PROJECT = 200
MAX_COMPARISON_SETS_PER_PROJECT = 200
MAX_COMPARISON_RUNS = 12


def _emit_audit(action: str, actor: ActorContext, project_id: str, content: str) -> None:
    """写入视图操作审计；审计失败仅记录告警，不影响主流程。"""
    try:
        from .. import _get_plugin

        plugin = _get_plugin()
        if plugin is not None:
            plugin.write_audit(int(actor.user_id), action, "TrainingViews", content)
    except Exception as exc:
        Log.warning(f"[training-core/run_views] 审计写入失败 action={action} project_id={project_id}: {exc}")


def _raise_public(error: Exception) -> None:
    """把内部异常转换为对外公开的 IDOR/校验错误，其余原样抛出。"""
    if isinstance(error, PermissionError):
        raise IDORError(str(error)) from error
    if isinstance(error, (TypeError, ValueError, PluginConflictError, PluginValidationError)):
        raise ValidationError(str(error)) from error
    raise error


def _json_object(value: object, *, field: str, default: dict[str, Any]) -> dict[str, Any]:
    """把值规范化为 JSON 对象：空值回退默认，字符串尝试解析，非对象拒绝。

    Args:
        value: 原始值（None、字符串或字典）。
        field: 字段名（用于错误信息）。
        default: 空值时使用的默认对象。

    Returns:
        规范化后的字典。

    Raises:
        ValidationError: JSON 解析失败或值不是对象时抛出。
    """
    if value in (None, ""):
        return dict(default)
    if type(value) is str:
        try:
            value = json.loads(value)
        except json.JSONDecodeError as exc:
            raise ValidationError(f"{field} 不是合法 JSON") from exc
    if type(value) is not dict:
        raise ValidationError(f"{field} 必须是对象")
    return value


def _string_list(value: object, *, field: str) -> tuple[str, ...]:
    """把值规范化为字符串元组：空值回退空元组，字符串尝试解析为数组。

    Args:
        value: 原始值（None、字符串或列表）。
        field: 字段名（用于错误信息）。

    Returns:
        字符串元组。

    Raises:
        ValidationError: JSON 解析失败或元素非字符串时抛出。
    """
    if value in (None, ""):
        return ()
    if type(value) is str:
        try:
            value = json.loads(value)
        except json.JSONDecodeError as exc:
            raise ValidationError(f"{field} 不是合法 JSON") from exc
    if type(value) is not list or any(type(item) is not str for item in value):
        raise ValidationError(f"{field} 必须是字符串数组")
    return tuple(value)


def _saved_response(record: SavedViewRecord) -> dict[str, object]:
    """把保存视图记录序列化为前端响应字典。"""
    return {
        "id": record.id,
        "project_id": record.project_id,
        "experiment_id": record.experiment_id or "",
        "name": record.name,
        "query": dict(record.query),
        "columns": list(record.columns),
        "chart_config": dict(record.chart_config),
        "owner_user_id": record.owner_user_id,
        "is_shared": record.is_shared,
        "created_at": record.created_at,
        "updated_at": record.updated_at,
    }


def _comparison_response(record: ComparisonSetRecord) -> dict[str, object]:
    """把对比集记录序列化为前端响应字典。"""
    return {
        "id": record.id,
        "project_id": record.project_id,
        "name": record.name,
        "run_ids": list(record.run_ids),
        "metric_names": list(record.metric_names),
        "param_keys": list(record.param_keys),
        "owner_user_id": record.owner_user_id,
        "created_at": record.created_at,
        "updated_at": record.updated_at,
    }


def create_saved_view(
    data,
    actor: ActorContext,
    project_id: str,
    *,
    idempotency_key: str,
    name: str,
    query_json: dict[str, Any] | str = "",
    columns_json: list[str] | str = "",
    chart_config_json: dict[str, Any] | str = "",
    experiment_id: str | None = None,
    is_shared: bool = False,
) -> dict[str, object]:
    """创建保存的运行视图（查询、列与图表配置）。

    Args:
        data: 插件 SDK 数据客户端。
        actor: 操作者上下文。
        project_id: 项目 id。
        idempotency_key: 幂等键。
        name: 视图名称。
        query_json: 查询条件（字典或 JSON 字符串）。
        columns_json: 列配置（列表或 JSON 字符串）。
        chart_config_json: 图表配置（字典或 JSON 字符串）。
        experiment_id: 可选的实验 id。
        is_shared: 是否共享给项目成员。

    Returns:
        保存视图响应字典。

    Raises:
        ValidationError: JSON 字段非法时抛出。
        IDORError: 非项目成员时抛出。
    """
    try:
        record = SavedViewV3Service(data).create(
            actor_user_id=actor.user_id,
            actor_is_superuser=actor.is_superuser,
            draft=SavedViewDraft(
                project_id=project_id,
                owner_user_id=actor.user_id,
                name=name,
                query=_json_object(query_json, field="query_json", default={
                    "query": "", "experiment_id": "", "sort_by": "created_at", "sort_desc": True,
                }),
                columns=_string_list(columns_json, field="columns_json"),
                chart_config=_json_object(chart_config_json, field="chart_config_json", default={}),
                experiment_id=experiment_id or "",
                is_shared=is_shared,
            ),
            idempotency_key=idempotency_key,
        )
    except Exception as error:
        _raise_public(error)
    result = _saved_response(record)
    _emit_audit("training.run.saved_view.created", actor, project_id, f"view_id={record.id}")
    return result


def list_saved_views(
    data, actor: ActorContext, project_id: str, *, include_shared_only: bool = False,
) -> list[dict[str, object]]:
    """列出项目内可见的保存视图（最多 200 条）。

    Args:
        data: 插件 SDK 数据客户端。
        actor: 操作者上下文。
        project_id: 项目 id。
        include_shared_only: 仅返回共享视图。

    Returns:
        保存视图响应字典列表。

    Raises:
        IDORError: 非项目成员时抛出。
    """
    try:
        page = SavedViewV3Service(data).list_visible(
            actor_user_id=actor.user_id,
            actor_is_superuser=actor.is_superuser,
            project_id=project_id,
            shared_only=include_shared_only,
            page=1,
            page_size=200,
        )
    except Exception as error:
        _raise_public(error)
    return [_saved_response(record) for record in page.records]


def get_saved_view(data, actor: ActorContext, project_id: str, view_id: str) -> dict[str, object]:
    """获取单个可见的保存视图。

    Args:
        data: 插件 SDK 数据客户端。
        actor: 操作者上下文。
        project_id: 项目 id。
        view_id: 视图 id。

    Returns:
        保存视图响应字典。

    Raises:
        IDORError: 视图不存在或无权访问时抛出。
    """
    try:
        record = SavedViewV3Service(data).get_visible(
            actor_user_id=actor.user_id,
            actor_is_superuser=actor.is_superuser,
            project_id=project_id,
            view_id=view_id,
        )
    except Exception as error:
        _raise_public(error)
    if record is None:
        raise IDORError("保存视图不存在或无权访问")
    return _saved_response(record)


def update_saved_view(
    data,
    actor: ActorContext,
    project_id: str,
    view_id: str,
    *,
    name: str | None = None,
    query_json: dict[str, Any] | str | None = None,
    columns_json: list[str] | str | None = None,
    chart_config_json: dict[str, Any] | str | None = None,
    is_shared: bool | None = None,
) -> dict[str, object]:
    """更新保存视图（仅传需修改的字段）。

    Args:
        data: 插件 SDK 数据客户端。
        actor: 操作者上下文。
        project_id: 项目 id。
        view_id: 视图 id。
        name: 新名称。
        query_json: 新查询条件。
        columns_json: 新列配置。
        chart_config_json: 新图表配置。
        is_shared: 是否共享。

    Returns:
        更新后的保存视图响应字典。

    Raises:
        IDORError: 视图不存在或无权修改时抛出。
        ValidationError: JSON 字段非法时抛出。
    """
    try:
        record = SavedViewV3Service(data).update(
            actor_user_id=actor.user_id,
            actor_is_superuser=actor.is_superuser,
            project_id=project_id,
            view_id=view_id,
            update=SavedViewUpdate(
                name=name,
                query=_json_object(query_json, field="query_json", default={}) if query_json is not None else None,
                columns=_string_list(columns_json, field="columns_json") if columns_json is not None else None,
                chart_config=(
                    _json_object(chart_config_json, field="chart_config_json", default={})
                    if chart_config_json is not None else None
                ),
                is_shared=is_shared,
            ),
        )
    except Exception as error:
        _raise_public(error)
    _emit_audit("training.run.saved_view.updated", actor, project_id, f"view_id={view_id}")
    return _saved_response(record)


def delete_saved_view(data, actor: ActorContext, project_id: str, view_id: str) -> None:
    """删除保存视图。

    Args:
        data: 插件 SDK 数据客户端。
        actor: 操作者上下文。
        project_id: 项目 id。
        view_id: 视图 id。

    Raises:
        IDORError: 视图不存在或无权删除时抛出。
    """
    try:
        deleted = SavedViewV3Service(data).delete(
            actor_user_id=actor.user_id,
            actor_is_superuser=actor.is_superuser,
            project_id=project_id,
            view_id=view_id,
        )
    except Exception as error:
        _raise_public(error)
    if not deleted:
        raise IDORError("保存视图不存在或无权删除")
    _emit_audit("training.run.saved_view.deleted", actor, project_id, f"view_id={view_id}")


def create_comparison_set(
    data,
    actor: ActorContext,
    project_id: str,
    *,
    idempotency_key: str,
    name: str,
    run_ids: list[str],
    metric_names: list[str] | None = None,
    param_keys: list[str] | None = None,
) -> dict[str, object]:
    """创建运行对比集（固定一组运行、指标与参数）。

    Args:
        data: 插件 SDK 数据客户端。
        actor: 操作者上下文。
        project_id: 项目 id。
        idempotency_key: 幂等键。
        name: 对比集名称。
        run_ids: 运行 id 列表。
        metric_names: 指标名列表。
        param_keys: 参数键列表。

    Returns:
        对比集响应字典。

    Raises:
        IDORError: 非项目成员时抛出。
    """
    try:
        record = ComparisonSetV3Service(data).create(
            actor_user_id=actor.user_id,
            actor_is_superuser=actor.is_superuser,
            draft=ComparisonSetDraft(
                project_id=project_id,
                owner_user_id=actor.user_id,
                name=name,
                run_ids=tuple(run_ids),
                metric_names=tuple(metric_names or ()),
                param_keys=tuple(param_keys or ()),
            ),
            idempotency_key=idempotency_key,
        )
    except Exception as error:
        _raise_public(error)
    _emit_audit("training.run.comparison_set.created", actor, project_id, f"set_id={record.id}")
    return _comparison_response(record)


def list_comparison_sets(data, actor: ActorContext, project_id: str) -> list[dict[str, object]]:
    """列出项目内可见的对比集（最多 200 条）。

    Args:
        data: 插件 SDK 数据客户端。
        actor: 操作者上下文。
        project_id: 项目 id。

    Returns:
        对比集响应字典列表。

    Raises:
        IDORError: 非项目成员时抛出。
    """
    try:
        page = ComparisonSetV3Service(data).list_owned(
            actor_user_id=actor.user_id,
            actor_is_superuser=actor.is_superuser,
            project_id=project_id,
            page=1,
            page_size=200,
        )
    except Exception as error:
        _raise_public(error)
    return [_comparison_response(record) for record in page.records]


def get_comparison_set(
    data, actor: ActorContext, project_id: str, set_id: str,
) -> dict[str, object]:
    """获取单个可见的对比集。

    Args:
        data: 插件 SDK 数据客户端。
        actor: 操作者上下文。
        project_id: 项目 id。
        set_id: 对比集 id。

    Returns:
        对比集响应字典。

    Raises:
        IDORError: 对比集不存在或无权访问时抛出。
    """
    try:
        record = ComparisonSetV3Service(data).get_owned(
            actor_user_id=actor.user_id,
            actor_is_superuser=actor.is_superuser,
            project_id=project_id,
            set_id=set_id,
        )
    except Exception as error:
        _raise_public(error)
    if record is None:
        raise IDORError("对比集不存在或无权访问")
    return _comparison_response(record)


def update_comparison_set(
    data,
    actor: ActorContext,
    project_id: str,
    set_id: str,
    *,
    name: str | None = None,
    run_ids: list[str] | None = None,
    metric_names: list[str] | None = None,
    param_keys: list[str] | None = None,
) -> dict[str, object]:
    """更新对比集（仅传需修改的字段）。

    Args:
        data: 插件 SDK 数据客户端。
        actor: 操作者上下文。
        project_id: 项目 id。
        set_id: 对比集 id。
        name: 新名称。
        run_ids: 新运行 id 列表。
        metric_names: 新指标名列表。
        param_keys: 新参数键列表。

    Returns:
        更新后的对比集响应字典。

    Raises:
        IDORError: 对比集不存在或无权修改时抛出。
    """
    try:
        record = ComparisonSetV3Service(data).update(
            actor_user_id=actor.user_id,
            actor_is_superuser=actor.is_superuser,
            project_id=project_id,
            set_id=set_id,
            update=ComparisonSetUpdate(
                name=name,
                run_ids=tuple(run_ids) if run_ids is not None else None,
                metric_names=tuple(metric_names) if metric_names is not None else None,
                param_keys=tuple(param_keys) if param_keys is not None else None,
            ),
        )
    except Exception as error:
        _raise_public(error)
    _emit_audit("training.run.comparison_set.updated", actor, project_id, f"set_id={set_id}")
    return _comparison_response(record)


def delete_comparison_set(data, actor: ActorContext, project_id: str, set_id: str) -> None:
    """删除对比集。

    Args:
        data: 插件 SDK 数据客户端。
        actor: 操作者上下文。
        project_id: 项目 id。
        set_id: 对比集 id。

    Raises:
        IDORError: 对比集不存在或无权删除时抛出。
    """
    try:
        deleted = ComparisonSetV3Service(data).delete(
            actor_user_id=actor.user_id,
            actor_is_superuser=actor.is_superuser,
            project_id=project_id,
            set_id=set_id,
        )
    except Exception as error:
        _raise_public(error)
    if not deleted:
        raise IDORError("对比集不存在或无权删除")
    _emit_audit("training.run.comparison_set.deleted", actor, project_id, f"set_id={set_id}")


__all__ = (
    "MAX_COMPARISON_RUNS",
    "MAX_COMPARISON_SETS_PER_PROJECT",
    "MAX_SAVED_VIEWS_PER_PROJECT",
    "create_comparison_set",
    "create_saved_view",
    "delete_comparison_set",
    "delete_saved_view",
    "get_comparison_set",
    "get_saved_view",
    "list_comparison_sets",
    "list_saved_views",
    "update_comparison_set",
    "update_saved_view",
)
