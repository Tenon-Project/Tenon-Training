"""实验报告的 SDK V3 用例服务。"""

from __future__ import annotations

from ._v3_actor import require_actor_user_id
from ..repositories.experiment_reports import (
    ExperimentReportDraft,
    ExperimentReportCatalog,
    ExperimentReportPage,
    ExperimentReportRecord,
    ExperimentReportRepository,
)
from ..repositories.project_access import ProjectAccessRepository
from ..repositories.project_authorization import ProjectAuthorizationRepository
from ..exceptions import NotFound


class ExperimentReportV3Service:
    """将项目成员授权与固定的实验报告数据操作组合为一个用例边界。"""

    __slots__ = ("__access", "__authorization", "__repository")

    def __init__(self, data):
        """初始化实验报告用例服务。

        Args:
            data: 插件 SDK 数据客户端。
        """
        self.__access = ProjectAccessRepository(data)
        self.__authorization = ProjectAuthorizationRepository(data)
        self.__repository = ExperimentReportRepository(data)

    def create(
        self,
        *,
        actor_user_id: object,
        actor_is_superuser: bool = False,
        draft: ExperimentReportDraft,
        idempotency_key: str,
    ) -> ExperimentReportRecord:
        """创建实验报告：校验创建者一致性与项目成员身份后落库。

        Args:
            actor_user_id: 调用用户 id。
            actor_is_superuser: 调用者是否超管。
            draft: 实验报告草稿。
            idempotency_key: 幂等键。

        Returns:
            创建的实验报告记录。

        Raises:
            TypeError: draft 类型或超管标志类型不符时抛出。
            PermissionError: 创建者与调用用户不一致时抛出。
            NotFound: 项目不存在时抛出。
        """
        if not isinstance(draft, ExperimentReportDraft):
            raise TypeError("draft 必须是 ExperimentReportDraft")
        actor_id = require_actor_user_id(actor_user_id)
        if draft.created_by_user_id != actor_id:
            raise PermissionError("created_by_user_id 必须与调用用户一致")
        if type(actor_is_superuser) is not bool:
            raise TypeError("actor_is_superuser 必须是布尔值")
        if not actor_is_superuser:
            self.__access.require_member(draft.project_id, user_id=actor_id)
        if not self.__access.exists(draft.project_id):
            raise NotFound("项目不存在")
        return self.__repository.create(draft, idempotency_key=idempotency_key)

    def catalog_for_project(self, *, actor_user_id: object, actor_is_superuser: bool = False, project_id: str, experiment_id: str | None = None, page: int = 1, page_size: int = 200) -> ExperimentReportCatalog:
        """返回项目内实验报告目录（可按实验过滤、分页）。

        Args:
            actor_user_id: 调用用户 id。
            actor_is_superuser: 调用者是否超管。
            project_id: 项目 id。
            experiment_id: 可选的实验过滤 id。
            page: 页码。
            page_size: 每页条数。

        Returns:
            实验报告目录。

        Raises:
            TypeError: 超管标志类型不符时抛出。
            PermissionError: 非超管且非项目成员时抛出。
            NotFound: 项目不存在时抛出。
        """
        actor_id = require_actor_user_id(actor_user_id)
        if type(actor_is_superuser) is not bool:
            raise TypeError("actor_is_superuser 必须是布尔值")
        if not actor_is_superuser:
            self.__access.require_member(project_id, user_id=actor_id)
        if not self.__access.exists(project_id):
            raise NotFound("项目不存在")
        return self.__repository.catalog_for_project(project_id, experiment_id=experiment_id, page=page, page_size=page_size)

    def list_for_project(
        self,
        *,
        actor_user_id: object,
        actor_is_superuser: bool = False,
        project_id: str,
        experiment_id: str | None = None,
        page: int = 1,
        page_size: int = 50,
    ) -> ExperimentReportPage:
        """分页列出项目内的实验报告（可按实验过滤）。

        Args:
            actor_user_id: 调用用户 id。
            actor_is_superuser: 调用者是否超管。
            project_id: 项目 id。
            experiment_id: 可选的实验过滤 id。
            page: 页码。
            page_size: 每页条数。

        Returns:
            实验报告分页结果。

        Raises:
            TypeError: 超管标志类型不符时抛出。
            PermissionError: 非超管且非项目成员时抛出。
        """
        actor_id = require_actor_user_id(actor_user_id)
        if type(actor_is_superuser) is not bool:
            raise TypeError("actor_is_superuser 必须是布尔值")
        if not actor_is_superuser:
            self.__access.require_member(project_id, user_id=actor_id)
        return self.__repository.list_for_project(
            project_id,
            experiment_id=experiment_id,
            page=page,
            page_size=page_size,
        )

    def get_for_project(
        self,
        *,
        actor_user_id: object,
        actor_is_superuser: bool = False,
        project_id: str,
        report_id: str,
    ) -> ExperimentReportRecord | None:
        """按 id 获取项目内的实验报告。

        Args:
            actor_user_id: 调用用户 id。
            actor_is_superuser: 调用者是否超管。
            project_id: 项目 id。
            report_id: 报告 id。

        Returns:
            实验报告记录；不存在时返回 None。

        Raises:
            TypeError: 超管标志类型不符时抛出。
            PermissionError: 非超管且非项目成员时抛出。
        """
        actor_id = require_actor_user_id(actor_user_id)
        if type(actor_is_superuser) is not bool:
            raise TypeError("actor_is_superuser 必须是布尔值")
        if not actor_is_superuser:
            self.__access.require_member(project_id, user_id=actor_id)
        return self.__repository.get_for_project(project_id, report_id)

    def get_by_idempotency_key(
        self,
        *,
        actor_user_id: object,
        actor_is_superuser: bool = False,
        project_id: str,
        idempotency_key: str,
    ) -> ExperimentReportRecord | None:
        """按幂等键查找项目内的实验报告（用于创建去重）。

        Args:
            actor_user_id: 调用用户 id。
            actor_is_superuser: 调用者是否超管。
            project_id: 项目 id。
            idempotency_key: 幂等键。

        Returns:
            匹配的实验报告记录；不存在时返回 None。

        Raises:
            TypeError: 超管标志类型不符时抛出。
            PermissionError: 非超管且非项目成员时抛出。
        """
        actor_id = require_actor_user_id(actor_user_id)
        if type(actor_is_superuser) is not bool:
            raise TypeError("actor_is_superuser 必须是布尔值")
        if not actor_is_superuser:
            self.__access.require_member(project_id, user_id=actor_id)
        return self.__repository.get_by_idempotency_key(project_id, idempotency_key)

    def delete(
        self,
        *,
        actor_user_id: object,
        actor_is_superuser: bool = False,
        project_id: str,
        report_id: str,
    ) -> bool:
        """删除实验报告：仅报告创建者或项目管理员可删。

        Args:
            actor_user_id: 调用用户 id。
            actor_is_superuser: 调用者是否超管。
            project_id: 项目 id。
            report_id: 报告 id。

        Returns:
            是否实际删除了记录。

        Raises:
            TypeError: 超管标志类型不符时抛出。
            PermissionError: 非超管且非项目成员、或既非创建者也非管理员时抛出。
        """
        actor_id = require_actor_user_id(actor_user_id)
        if type(actor_is_superuser) is not bool:
            raise TypeError("actor_is_superuser 必须是布尔值")
        if not actor_is_superuser:
            self.__access.require_member(project_id, user_id=actor_id)
        record = self.__repository.get_for_project(project_id, report_id)
        if record is None:
            return False
        if (
            not actor_is_superuser
            and record.created_by_user_id != actor_id
            and not self.__authorization.is_admin(project_id, user_id=actor_id)
        ):
            raise PermissionError("仅报告创建者或项目管理员可删除")
        return self.__repository.delete_for_project(project_id, report_id)


__all__ = ("ExperimentReportV3Service",)
