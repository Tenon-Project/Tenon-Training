"""The immutable action-to-Guard-kind contract shared by API and repository."""
from .exceptions import WorkspaceValidationError

BUILD_GUARD_KIND = "environment_build"
CHANGE_GUARD_KIND = "environment_change"
LEGACY_GUARD_KIND_ID = "plugin:training-workspace/" + CHANGE_GUARD_KIND

BUILD_ACTIONS = frozenset(("build", "retry"))
CHANGE_ACTIONS = frozenset(("apply", "rollback", "legacy_import"))


def guard_kind_for_action(action):
    if type(action) is not str:
        raise WorkspaceValidationError("操作类型无效")
    if action in BUILD_ACTIONS:
        return BUILD_GUARD_KIND
    if action in CHANGE_ACTIONS:
        return CHANGE_GUARD_KIND
    raise WorkspaceValidationError("操作类型无效")


def full_guard_kind(action):
    return "plugin:training-workspace/" + guard_kind_for_action(action)
