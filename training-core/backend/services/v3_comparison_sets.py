"""运行对比集的 SDK V3 用例服务。"""

from __future__ import annotations

from ._v3_actor import require_actor_user_id
from ..repositories.comparison_sets import (
    ComparisonSetDraft,
    ComparisonSetPage,
    ComparisonSetRecord,
    ComparisonSetRepository,
    ComparisonSetUpdate,
)
from ..repositories.project_access import ProjectAccessRepository


class ComparisonSetV3Service:
    """将项目成员授权与固定的对比集数据操作组合为一个用例边界。"""

    __slots__ = ("__access", "__repository")

    def __init__(self, data):
        """初始化对比集用例服务。

        Args:
            data: 插件 SDK 数据客户端。
        """
        self.__access = ProjectAccessRepository(data)
        self.__repository = ComparisonSetRepository(data)

    def create(
        self,
        *,
        actor_user_id: object,
        actor_is_superuser: bool = False,
        draft: ComparisonSetDraft,
        idempotency_key: str,
    ) -> ComparisonSetRecord:
        """创建对比集：校验属主一致性与项目成员身份后落库。

        Args:
            actor_user_id: 调用用户 id。
            actor_is_superuser: 调用者是否超管。
            draft: 对比集草稿。
            idempotency_key: 幂等键。

        Returns:
            创建的对比集记录。

        Raises:
            TypeError: draft 类型或超管标志类型不符时抛出。
            PermissionError: 属主与调用用户不一致时抛出。
        """
        if not isinstance(draft, ComparisonSetDraft):
            raise TypeError("draft 必须是 ComparisonSetDraft")
        actor_id = require_actor_user_id(actor_user_id)
        if draft.owner_user_id != actor_id:
            raise PermissionError("owner_user_id 必须与调用用户一致")
        if type(actor_is_superuser) is not bool:
            raise TypeError("actor_is_superuser 必须是布尔值")
        if not actor_is_superuser:
            self.__access.require_member(draft.project_id, user_id=actor_id)
        return self.__repository.create(draft, idempotency_key=idempotency_key)

    def list_owned(
        self,
        *,
        actor_user_id: object,
        actor_is_superuser: bool = False,
        project_id: str,
        page: int = 1,
        page_size: int = 50,
    ) -> ComparisonSetPage:
        """分页列出对比集：超管看项目全部，普通用户仅看自己创建的。

        Args:
            actor_user_id: 调用用户 id。
            actor_is_superuser: 调用者是否超管。
            project_id: 项目 id。
            page: 页码。
            page_size: 每页条数。

        Returns:
            对比集分页结果。

        Raises:
            TypeError: 超管标志类型不符时抛出。
            PermissionError: 非超管且非项目成员时抛出。
        """
        actor_id = require_actor_user_id(actor_user_id)
        if type(actor_is_superuser) is not bool:
            raise TypeError("actor_is_superuser 必须是布尔值")
        if actor_is_superuser:
            return self.__repository.list_for_project(project_id, page=page, page_size=page_size)
        self.__access.require_member(project_id, user_id=actor_id)
        return self.__repository.list_owned(project_id, owner_user_id=actor_id, page=page, page_size=page_size)

    def get_owned(
        self,
        *,
        actor_user_id: object,
        actor_is_superuser: bool = False,
        project_id: str,
        set_id: str,
    ) -> ComparisonSetRecord | None:
        """按 id 获取对比集：超管看项目全部，普通用户仅能看自己创建的。

        Args:
            actor_user_id: 调用用户 id。
            actor_is_superuser: 调用者是否超管。
            project_id: 项目 id。
            set_id: 对比集 id。

        Returns:
            对比集记录；不存在或无权时返回 None。

        Raises:
            TypeError: 超管标志类型不符时抛出。
            PermissionError: 非超管且非项目成员时抛出。
        """
        actor_id = require_actor_user_id(actor_user_id)
        if type(actor_is_superuser) is not bool:
            raise TypeError("actor_is_superuser 必须是布尔值")
        if actor_is_superuser:
            return self.__repository.get_for_project(project_id, set_id)
        self.__access.require_member(project_id, user_id=actor_id)
        return self.__repository.get_owned(
            project_id, owner_user_id=actor_id, set_id=set_id,
        )

    def update(
        self,
        *,
        actor_user_id: object,
        actor_is_superuser: bool = False,
        project_id: str,
        set_id: str,
        update: ComparisonSetUpdate,
    ) -> ComparisonSetRecord:
        """更新对比集：超管可改项目内任意记录，普通用户仅能改自己的。

        Args:
            actor_user_id: 调用用户 id。
            actor_is_superuser: 调用者是否超管。
            project_id: 项目 id。
            set_id: 对比集 id。
            update: 更新内容。

        Returns:
            更新后的对比集记录。

        Raises:
            TypeError: 超管标志类型不符时抛出。
            PermissionError: 记录不存在或无权修改时抛出。
        """
        actor_id = require_actor_user_id(actor_user_id)
        if type(actor_is_superuser) is not bool:
            raise TypeError("actor_is_superuser 必须是布尔值")
        if actor_is_superuser:
            record = self.__repository.update_for_project(
                project_id, set_id=set_id, update=update,
            )
        else:
            self.__access.require_member(project_id, user_id=actor_id)
            record = self.__repository.update_owned(
                project_id, owner_user_id=actor_id, set_id=set_id, update=update,
            )
        if record is None:
            raise PermissionError("对比集不存在或无权修改")
        return record

    def delete(
        self, *, actor_user_id: object, actor_is_superuser: bool = False,
        project_id: str, set_id: str,
    ) -> bool:
        """删除对比集：超管可删项目内任意记录，普通用户仅能删自己的。

        Args:
            actor_user_id: 调用用户 id。
            actor_is_superuser: 调用者是否超管。
            project_id: 项目 id。
            set_id: 对比集 id。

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
            return self.__repository.delete_for_project(project_id, set_id)
        self.__access.require_member(project_id, user_id=actor_id)
        return self.__repository.delete_owned(project_id, owner_user_id=actor_id, set_id=set_id)


__all__ = ("ComparisonSetV3Service",)
