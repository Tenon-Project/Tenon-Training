"""工作区后端使用的冻结数据传输对象。

集中定义跨层传递的操作者上下文与运行时池策略，全部为不可变 dataclass，
便于在服务、仓储与 API 之间安全传递而不被中途篡改。
"""

from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID


# 允许作为运行时承载目标的类型集合，与宿主运行时控制面的目标枚举保持一致。
RUNTIME_POOL_TARGET_KINDS = frozenset(
    {"panel_local", "dedicated_hosts", "fixed_node", "node_group"}
)


@dataclass(frozen=True)
class ActorContext:
    """发起当前操作的用户身份快照。"""

    user_id: int
    username: str = ""
    is_superuser: bool = False

    @property
    def is_anonymous(self) -> bool:
        """判断当前身份是否为匿名（未登录或系统内置占位账号）。"""
        return self.user_id <= 0

    def to_plugin_payload(self) -> dict[str, object]:
        """序列化为可跨插件边界传递的操作者载荷。"""
        return {
            "user_id": self.user_id,
            "username": self.username,
            "is_superuser": self.is_superuser,
        }


@dataclass(frozen=True)
class RuntimePoolPolicy:
    """运行时池的投放策略，决定工作区可以落在哪类承载目标上。"""

    allowed_target_kinds: frozenset[str]
    default_pool_id: str
    allow_project_pool_selection: bool

    def __post_init__(self) -> None:
        """在构造时校验策略合法性，非法配置立即抛出 ValueError。"""
        if (
            not isinstance(self.allowed_target_kinds, frozenset)
            or not self.allowed_target_kinds
            or not self.allowed_target_kinds <= RUNTIME_POOL_TARGET_KINDS
        ):
            raise ValueError("allowed runtime target kinds are invalid")
        if type(self.default_pool_id) is not str:
            raise ValueError("default runtime pool id is invalid")
        if self.default_pool_id:
            try:
                normalized = str(UUID(self.default_pool_id))
            except (AttributeError, TypeError, ValueError) as error:
                raise ValueError("default runtime pool id is invalid") from error
            if normalized != self.default_pool_id:
                raise ValueError("default runtime pool id is invalid")
        if type(self.allow_project_pool_selection) is not bool:
            raise ValueError("project runtime pool selection policy is invalid")


__all__ = [
    "ActorContext",
    "RUNTIME_POOL_TARGET_KINDS",
    "RuntimePoolPolicy",
]
