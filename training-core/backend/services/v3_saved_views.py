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
        """初始化保存视图用例服务。

        Args:
            data: 插件 SDK 数据客户端。
        """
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
        """创建保存视图：校验属主一致性与项目成员身份后落库。

        Args:
            actor_user_id: 调用用户 id。
            actor_is_superuser: 调用者是否超管。
            draft: 保存视图草稿。
            idempotency_key: 幂等键。

        Returns:
            创建的保存视图记录。

        Raises:
            TypeError: draft 类型或超管标志类型不符时抛出。
            PermissionError: 属主与调用用户不一致时抛出。
        """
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
        """分页列出可见的保存视图：超管看项目全部，普通用户看自己创建或共享的。

        Args:
            actor_user_id: 调用用户 id。
            actor_is_superuser: 调用者是否超管。
            project_id: 项目 id。
            shared_only: 仅返回共享视图。
            page: 页码。
            page_size: 每页条数。

        Returns:
            保存视图分页结果。

        Raises:
            TypeError: 超管标志类型不符时抛出。
            PermissionError: 非超管且非项目成员时抛出。
        """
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
        """按 id 获取可见的保存视图：超管看项目全部，普通用户看自己或共享的。

        Args:
            actor_user_id: 调用用户 id。
            actor_is_superuser: 调用者是否超管。
            project_id: 项目 id。
            view_id: 视图 id。

        Returns:
            保存视图记录；不存在或不可见时返回 None。

        Raises:
            TypeError: 超管标志类型不符时抛出。
            PermissionError: 非超管且非项目成员时抛出。
        """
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
        """更新保存视图：超管可改项目内任意记录，普通用户仅能改自己的。

        Args:
            actor_user_id: 调用用户 id。
            actor_is_superuser: 调用者是否超管。
            project_id: 项目 id。
            view_id: 视图 id。
            update: 更新内容。

        Returns:
            更新后的保存视图记录。

        Raises:
            TypeError: 超管标志类型不符时抛出。
            PermissionError: 记录不存在或无权修改时抛出。
        """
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
        """删除保存视图：超管可删项目内任意记录，普通用户仅能删自己的。

        Args:
            actor_user_id: 调用用户 id。
            actor_is_superuser: 调用者是否超管。
            project_id: 项目 id。
            view_id: 视图 id。

        Returns:
            是否实际删除了记录。

        Raises:
            TypeError: 超管标志类型不符时抛出。
            PermissionError: 非超管且非项目成员时抛出。
        """
        actor_id = require_actor_user_id(actor_user_id)
        if type(actor_is_superuser) is not bool:
            raise TypeError("actor_is_superuser 必须是布尔值")
        if actor_is_superuser:
            return self.__repository.delete_for_project(project_id, view_id)
        self.__access.require_member(project_id, user_id=actor_id)
        return self.__repository.delete_owned(project_id, owner_user_id=actor_id, view_id=view_id)


__all__ = ("SavedViewV3Service",)
