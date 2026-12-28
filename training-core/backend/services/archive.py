"""基于 SDK V3 声明式数据的归档查询与扫描服务。"""

from __future__ import annotations

from typing import Mapping

from ..dtos import ActorContext
from ..exceptions import IDORError, NotFound
from ..repositories.archive import ArchiveRepository
from ..repositories.project_access import ProjectAccessRepository


def _require_project_member(data, actor: ActorContext, project_id: str) -> None:
    """校验操作者具备目标项目的成员资格，超级用户直接放行。"""
    if actor.is_superuser:
        return
    try:
        ProjectAccessRepository(data).require_member(project_id, user_id=actor.user_id)
    except PermissionError as exc:
        raise IDORError("不是项目成员") from exc


def list_project_archives(
    data,
    actor: ActorContext,
    project_id: str,
    *,
    page: int,
    page_size: int,
) -> dict:
    """分页列出指定项目下的归档记录。

    Args:
        data: 插件声明式数据网关。
        actor: 当前最终用户上下文，须为项目成员或超级用户。
        project_id: 目标项目 ID。
        page: 页码，从 1 开始。
        page_size: 每页条数。

    Returns:
        含 items、total、page、page_size 的分页响应字典。

    Raises:
        IDORError: 操作者不是该项目成员且非超级用户。
    """
    _require_project_member(data, actor, project_id)
    records, total = ArchiveRepository(data).list_for_project(
        project_id, page=page, page_size=page_size,
    )
    return {
        "items": [record.to_response() for record in records],
        "total": total,
        "page": page,
        "page_size": page_size,
    }


def get_archive(data, actor: ActorContext, archive_id: str) -> dict:
    """按归档 ID 读取单条归档详情。

    Args:
        data: 插件声明式数据网关。
        actor: 当前最终用户上下文，须具备归档所属项目的成员资格。
        archive_id: 归档记录 ID。

    Returns:
        归档的响应字典。

    Raises:
        NotFound: 归档记录不存在。
        IDORError: 操作者不是归档所属项目的成员且非超级用户。
    """
    record = ArchiveRepository(data).get(archive_id)
    if record is None:
        raise NotFound("归档不存在")
    _require_project_member(data, actor, record.project_id)
    return record.to_response()


def archive_pending_handler(payload: Mapping[str, object]) -> dict:
    """扫描待归档对象的 worker 入口，把命中记录入队。

    Args:
        payload: worker 任务载荷，必须是空对象。

    Returns:
        仓储层返回的扫描统计结果。

    Raises:
        ValueError: payload 不是空字典对象。
    """
    if type(payload) is not dict or payload:
        raise ValueError("归档扫描 payload 必须是空对象")
    from src.plugin_sdk.runtime import get_context
    from src.plugin_sdk.time import system_now

    return ArchiveRepository(get_context().data).enqueue_pending(now=system_now())


__all__ = ("archive_pending_handler", "get_archive", "list_project_archives")
