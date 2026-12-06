"""保存视图的 SDK V3 用例服务。"""

from __future__ import annotations

from ._v3_actor import require_actor_user_id
from ..repositories.project_access import ProjectAccessRepository
from ..repositories.saved_views import (
    SavedViewDraft,
    SavedViewPage,
    SavedViewRecord,
    SavedViewRepository,
    SavedViewUpdate,
)


class SavedViewV3Service:
    """将项目成员授权与固定的保存视图数据操作组合为一个用例边界。"""

    __slots__ = ("__access", "__repository")

    def __init__(self, data):
        self.__access = ProjectAccessRepository(data)
        self.__repository = SavedViewRepository(data)

    def create(
        self,
        *,
        actor_user_id: object,
        actor_is_superuser: bool = False,
        draft: SavedViewDraft,
        idempotency_key: str,
    ) -> SavedViewRecord:
        if not isinstance(draft, SavedViewDraft):
            raise TypeError("draft 必须是 SavedViewDraft")
        actor_id = require_actor_user_id(actor_user_id)
        if draft.owner_user_id != actor_id:
            raise PermissionError("owner_user_id 必须与调用用户一致")
        if type(actor_is_superuser) is not bool:
            raise TypeError("actor_is_superuser 必须是布尔值")
        if not actor_is_superuser:
            self.__access.require_member(draft.project_id, user_id=actor_id)
        return self.__repository.create(draft, idempotency_key=idempotency_key)

    def list_visible(
        self,
        *,
        actor_user_id: object,
        actor_is_superuser: bool = False,
        project_id: str,
        shared_only: bool = False,
        page: int = 1,
        page_size: int = 50,
    ) -> SavedViewPage:
        actor_id = require_actor_user_id(actor_user_id)
        if type(actor_is_superuser) is not bool:
            raise TypeError("actor_is_superuser 必须是布尔值")
        if actor_is_superuser:
            return self.__repository.list_for_project(
                project_id, shared_only=shared_only, page=page, page_size=page_size,
            )
        self.__access.require_member(project_id, user_id=actor_id)
        return self.__repository.list_visible(
            project_id,
            viewer_user_id=actor_id,
            shared_only=shared_only,
            page=page,
            page_size=page_size,
        )

    def get_visible(
        self,
        *,
        actor_user_id: object,
        actor_is_superuser: bool = False,
        project_id: str,
        view_id: str,
    ) -> SavedViewRecord | None:
        actor_id = require_actor_user_id(actor_user_id)
        if type(actor_is_superuser) is not bool:
            raise TypeError("actor_is_superuser 必须是布尔值")
        if actor_is_superuser:
            return self.__repository.get_for_project(project_id, view_id)
        self.__access.require_member(project_id, user_id=actor_id)
        return self.__repository.get_visible(
            project_id, viewer_user_id=actor_id, view_id=view_id,
        )

    def update(
        self,
        *,
        actor_user_id: object,
        actor_is_superuser: bool = False,
        project_id: str,
        view_id: str,
        update: SavedViewUpdate,
    ) -> SavedViewRecord:
        actor_id = require_actor_user_id(actor_user_id)
        if type(actor_is_superuser) is not bool:
            raise TypeError("actor_is_superuser 必须是布尔值")
        if actor_is_superuser:
            record = self.__repository.update_for_project(
                project_id, view_id=view_id, update=update,
            )
        else:
            self.__access.require_member(project_id, user_id=actor_id)
            record = self.__repository.update_owned(
                project_id, owner_user_id=actor_id, view_id=view_id, update=update,
            )
        if record is None:
            raise PermissionError("保存视图不存在或无权修改")
        return record

    def delete(
        self, *, actor_user_id: object, actor_is_superuser: bool = False,
        project_id: str, view_id: str,
    ) -> bool:
        actor_id = require_actor_user_id(actor_user_id)
        if type(actor_is_superuser) is not bool:
            raise TypeError("actor_is_superuser 必须是布尔值")
        if actor_is_superuser:
            return self.__repository.delete_for_project(project_id, view_id)
        self.__access.require_member(project_id, user_id=actor_id)
        return self.__repository.delete_owned(project_id, owner_user_id=actor_id, view_id=view_id)


__all__ = ("SavedViewV3Service",)
