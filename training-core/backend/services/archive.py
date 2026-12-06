"""Archive HTTP and scanner services backed by declared SDK V3 data."""

from __future__ import annotations

from typing import Mapping

from ..dtos import ActorContext
from ..exceptions import IDORError, NotFound
from ..repositories.archive import ArchiveRepository
from ..repositories.project_access import ProjectAccessRepository


def _require_project_member(data, actor: ActorContext, project_id: str) -> None:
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
    record = ArchiveRepository(data).get(archive_id)
    if record is None:
        raise NotFound("归档不存在")
    _require_project_member(data, actor, record.project_id)
    return record.to_response()


def archive_pending_handler(payload: Mapping[str, object]) -> dict:
    if type(payload) is not dict or payload:
        raise ValueError("归档扫描 payload 必须是空对象")
    from src.plugin_sdk.runtime import get_context
    from src.plugin_sdk.time import system_now

    return ArchiveRepository(get_context().data).enqueue_pending(now=system_now())


__all__ = ("archive_pending_handler", "get_archive", "list_project_archives")
