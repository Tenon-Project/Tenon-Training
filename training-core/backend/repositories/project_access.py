"""训练项目 owner/member 授权的 SDK V3 只读仓储。"""

from __future__ import annotations

from src.plugin_sdk.data import DataFilter, DataQuery


_MAX_PROJECT_ID_LENGTH = 64


def _project_id(value: object) -> str:
    """校验项目 ID：去空白、非空且长度受限。"""
    project_id = str(value or "").strip()
    if not project_id or len(project_id) > _MAX_PROJECT_ID_LENGTH:
        raise ValueError("project_id 无效")
    return project_id


def _user_id(value: object) -> int:
    """校验用户 ID：拒绝 bool 与非正整数。"""
    if isinstance(value, bool):
        raise ValueError("user_id 无效")
    try:
        user_id = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("user_id 无效") from exc
    if user_id <= 0:
        raise ValueError("user_id 无效")
    return user_id


class ProjectAccessRepository:
    """固定项目 owner/member 读取，供迁移后的服务在进入写事务前授权。"""

    __slots__ = ("__data",)

    def __init__(self, data):
        """保存数据客户端。"""
        self.__data = data

    def _repository(self, name: str):
        """返回指定模型的数据仓储句柄。"""
        return self.__data.repository(name)

    def is_member(self, project_id: object, *, user_id: object) -> bool:
        """判断用户是否为项目 owner 或成员。"""
        normalized_project_id = _project_id(project_id)
        normalized_user_id = _user_id(user_id)
        owner = self._repository("Project").list(DataQuery(
            filters=(
                DataFilter("id", "eq", normalized_project_id),
                DataFilter("owner_user_id", "eq", normalized_user_id),
            ),
            page_size=1,
        ))
        if owner.records:
            return True
        membership = self._repository("ProjectMember").list(DataQuery(
            filters=(
                DataFilter("project_id", "eq", normalized_project_id),
                DataFilter("user_id", "eq", normalized_user_id),
            ),
            page_size=1,
        ))
        return bool(membership.records)

    def member_ids(self, project_id: object, user_ids: tuple[int, ...]) -> set[int]:
        """返回候选用户中属于该项目 owner/member 的子集。"""
        project = _project_id(project_id)
        candidates = tuple(dict.fromkeys(_user_id(uid) for uid in user_ids))
        if not candidates:
            return set()
        owners = self._repository("Project").list(DataQuery(
            filters=(DataFilter("id", "eq", project),),
            select=("owner_user_id",), page_size=1,
        ))
        if not owners.records:
            return set()
        owner = _user_id(owners.records[0].fields["owner_user_id"])
        members = {owner} if owner in candidates else set()
        repository = self._repository("ProjectMember")
        for start in range(0, len(candidates), 100):
            batch = candidates[start:start + 100]
            page = repository.list(DataQuery(
                filters=(DataFilter("project_id", "eq", project), DataFilter("user_id", "in", batch)),
                select=("user_id",), page_size=len(batch),
            ))
            members.update(_user_id(row.fields["user_id"]) for row in page.records)
        return members.intersection(candidates)

    def exists(self, project_id: object) -> bool:
        """判断项目是否存在。"""
        normalized_project_id = _project_id(project_id)
        page = self._repository("Project").list(DataQuery(
            filters=(DataFilter("id", "eq", normalized_project_id),),
            page_size=1,
        ))
        return bool(page.records)

    def can_edit_code(self, project_id: object, *, user_id: object) -> bool:
        """判断用户是否可编辑项目代码（owner 或 owner/admin/developer 角色成员）。"""
        project = _project_id(project_id)
        user = _user_id(user_id)
        owner = self._repository('Project').list(DataQuery(filters=(DataFilter('id', 'eq', project),
            DataFilter('owner_user_id', 'eq', user)), page_size=1))
        if owner.records:
            return True
        member = self._repository('ProjectMember').list(DataQuery(filters=(DataFilter('project_id', 'eq', project),
            DataFilter('user_id', 'eq', user), DataFilter('role', 'in', ('owner', 'admin', 'developer'))), page_size=1))
        return bool(member.records)

    def name(self, project_id: object) -> str:
        """在调用方已通过成员校验后读取项目名称；项目缺失返回空串。"""
        normalized_project_id = _project_id(project_id)
        page = self._repository("Project").list(DataQuery(
            filters=(DataFilter("id", "eq", normalized_project_id),),
            page_size=1,
            select=("name",),
        ))
        if not page.records:
            return ""
        value = page.records[0].fields.get("name")
        if not isinstance(value, str):
            raise ValueError("Project.name 无效")
        return value.strip()

    def require_member(self, project_id: object, *, user_id: object) -> None:
        """要求项目成员身份，否则抛 PermissionError。"""
        if not self.is_member(project_id, user_id=user_id):
            raise PermissionError("不是项目成员")


__all__ = ("ProjectAccessRepository",)
