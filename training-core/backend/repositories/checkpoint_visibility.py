"""提交恢复输入所用检查点的可见性校验。"""

from __future__ import annotations

from src.plugin_sdk.data import DataClient, DataFilter, DataQuery, PageDTO, RecordDTO

from ..dtos import ActorContext
from ..exceptions import IDORError, NotFound
from .project_access import ProjectAccessRepository


class CheckpointVisibilityRepository:
    """检查点可见性仓库：校验调用者能否引用指定检查点。"""

    __slots__ = ("__data",)

    def __init__(self, data: DataClient) -> None:
        """绑定插件声明式数据客户端。

        Args:
            data: 宿主数据客户端。

        Raises:
            TypeError: 传入的不是精确的 ``DataClient``。
        """
        if type(data) is not DataClient:
            raise TypeError("data 必须是精确 DataClient")
        self.__data = data

    @staticmethod
    def _one(page: object, *, label: str) -> RecordDTO | None:
        """把分页响应收敛为至多一条记录，形状不符时拒绝。

        Raises:
            ValueError: 响应类型、总数或记录数不一致。
        """
        if type(page) is not PageDTO or page.total not in {0, 1} or len(page.records) != page.total:
            raise ValueError(f"{label} Host 响应无效")
        return page.records[0] if page.records else None

    def require_visible(
        self,
        actor: ActorContext,
        checkpoint_id: object,
        *,
        project_id: object | None = None,
    ) -> None:
        """校验检查点对调用者可见且归属一致。

        Args:
            actor: 调用者上下文，不允许匿名。
            checkpoint_id: 待校验的检查点 ID。
            project_id: 可选的目标项目约束，给出时检查点必须属于该项目。

        Raises:
            IDORError: 匿名、不是项目成员或检查点不属于目标项目。
            NotFound: 检查点或其产出物不存在。
            ValueError: Host 响应字段或项目归属不一致。
        """
        if type(actor) is not ActorContext or actor.is_anonymous:
            raise IDORError("未授权")
        checkpoint = self._one(self.__data.repository("Checkpoint").list(DataQuery(
            filters=(DataFilter("id", "eq", str(checkpoint_id)),),
            page_size=1,
            select=("artifact_id", "project_id"),
        )), label="Checkpoint")
        if checkpoint is None:
            raise NotFound("Checkpoint 不存在")
        if set(checkpoint.fields) != {"artifact_id", "project_id"} or checkpoint.relations:
            raise ValueError("Checkpoint Host 返回字段无效")
        checkpoint_project_id = str(checkpoint.fields["project_id"])
        if project_id is not None and checkpoint_project_id != str(project_id):
            raise IDORError("Checkpoint 不属于目标项目")
        artifact = self._one(self.__data.repository("TrainingArtifact").list(DataQuery(
            filters=(
                DataFilter("id", "eq", str(checkpoint.fields["artifact_id"])),
                DataFilter("deleted", "eq", False),
            ),
            page_size=1,
            select=("project_id",),
        )), label="TrainingArtifact")
        if artifact is None:
            raise NotFound("Checkpoint 产出物不存在")
        if set(artifact.fields) != {"project_id"} or artifact.relations:
            raise ValueError("TrainingArtifact Host 返回字段无效")
        if str(artifact.fields["project_id"]) != checkpoint_project_id:
            raise ValueError("Checkpoint 与产出物项目不一致")
        if actor.is_superuser or actor._is_service:
            return
        try:
            ProjectAccessRepository(self.__data).require_member(
                checkpoint_project_id, user_id=actor.user_id,
            )
        except PermissionError as exc:
            raise IDORError("不是项目成员") from exc


__all__ = ("CheckpointVisibilityRepository",)
