"""API 与仓储共用的不可变动作到 Guard 业务类型的映射契约。

工作区的环境构建与环境变更分别对应不同的审批业务类型，
本模块以冻结常量与纯函数固化这一映射，避免两侧各自推断而产生分歧。
"""
from .exceptions import WorkspaceValidationError

BUILD_GUARD_KIND = "environment_build"
CHANGE_GUARD_KIND = "environment_change"
LEGACY_GUARD_KIND_ID = "plugin:training-workspace/" + CHANGE_GUARD_KIND

BUILD_ACTIONS = frozenset(("build", "retry"))
CHANGE_ACTIONS = frozenset(("apply", "rollback", "legacy_import"))


def guard_kind_for_action(action):
    """把环境操作动作映射为 Guard 业务类型。

    Args:
        action: 环境操作动作名（构建、重试、应用、回滚或旧版导入）。

    Returns:
        对应的 Guard 业务类型字符串。

    Raises:
        WorkspaceValidationError: 动作类型非法或不在已知集合内时抛出。
    """
    if type(action) is not str:
        raise WorkspaceValidationError("操作类型无效")
    if action in BUILD_ACTIONS:
        return BUILD_GUARD_KIND
    if action in CHANGE_ACTIONS:
        return CHANGE_GUARD_KIND
    raise WorkspaceValidationError("操作类型无效")


def full_guard_kind(action):
    """返回带插件命名空间前缀的完整 Guard 业务类型标识。"""
    return "plugin:training-workspace/" + guard_kind_for_action(action)
