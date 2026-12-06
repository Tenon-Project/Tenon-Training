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
