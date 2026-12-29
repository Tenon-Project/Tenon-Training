"""训练项目管理员授权的 SDK V3 只读仓储。"""

from __future__ import annotations

from src.plugin_sdk.data import DataFilter, DataQuery


_MAX_PROJECT_ID_LENGTH = 64
_ADMIN_ROLES = ("owner", "admin")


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


class ProjectAuthorizationRepository:
    """固定 owner/admin 判定，供迁移后的敏感服务在写事务前授权。"""

    __slots__ = ("__data",)

    def __init__(self, data):
        """初始化仓储：注入数据 API。"""
        self.__data = data

    def _repository(self, name: str):
        """返回指定模型的数据仓储句柄。"""
        return self.__data.repository(name)

    def is_admin(self, project_id: object, *, user_id: object) -> bool:
        """判断用户是否为项目 owner 或 admin 角色成员。"""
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
                DataFilter("role", "in", _ADMIN_ROLES),
            ),
            page_size=1,
        ))
        return bool(membership.records)

    def require_admin(self, project_id: object, *, user_id: object) -> None:
        """要求项目管理员身份，否则抛 PermissionError。"""
        if not self.is_admin(project_id, user_id=user_id):
            raise PermissionError("需要项目管理员权限")


__all__ = ("ProjectAuthorizationRepository",)
