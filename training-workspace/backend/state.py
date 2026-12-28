"""工作区与操作的状态机：以显式转移表约束合法的状态迁移。"""
from __future__ import annotations


class InvalidStateTransition(ValueError):
    """请求的状态迁移不在允许集合内时抛出。"""

    pass


# 工作区状态转移表：键为当前状态，值为允许迁移到的状态集合；
# 终态 deleted 的集合为空，表示不可再迁出。
_WORKSPACE_TRANSITIONS = {
    "pending": frozenset({"provisioning", "deleting"}),
    "provisioning": frozenset({"stopped", "failed", "deleting"}),
    "stopped": frozenset({"queued", "dormant", "deleting", "expired"}),
    "queued": frozenset({"starting", "stopping", "stopped", "failed"}),
    "starting": frozenset({"running", "stopping", "stopped", "failed"}),
    "running": frozenset({"idle", "stopping", "failed"}),
    "idle": frozenset({"running", "stopping", "failed"}),
    "stopping": frozenset({"stopped", "failed", "running", "idle"}),
    "dormant": frozenset({"queued", "deleting", "expired"}),
    "failed": frozenset({"queued", "stopping", "deleting", "stopped"}),
    "expired": frozenset({"deleting"}),
    "deleting": frozenset({"deleted", "failed"}),
    "deleted": frozenset(),
}
WORKSPACE_STATES = frozenset(_WORKSPACE_TRANSITIONS)

# 操作状态转移表：succeeded / failed / cancelled 均为终态，不可再迁出。
_OPERATION_TRANSITIONS = {
    "pending": frozenset({"running", "cancelled", "failed"}),
    "running": frozenset({"succeeded", "failed", "cancelled"}),
    "succeeded": frozenset(),
    "failed": frozenset(),
    "cancelled": frozenset(),
}


def _transition(current: str, target: str, transitions) -> str:
    """在给定转移表中校验一次状态迁移。

    Args:
        current: 当前状态。
        target: 目标状态。
        transitions: 状态到允许目标集合的映射。

    Returns:
        校验通过的目标状态。

    Raises:
        InvalidStateTransition: 当前状态不在表中，或目标状态不在允许集合内时抛出。
    """
    allowed = transitions.get(current)
    if allowed is None or target not in allowed:
        raise InvalidStateTransition(f"invalid state transition: {current} -> {target}")
    return target


def transition_workspace(current: str, target: str) -> str:
    """按工作区状态机校验一次迁移，返回目标状态。

    Args:
        current: 当前工作区状态。
        target: 目标工作区状态。

    Returns:
        校验通过的目标状态。

    Raises:
        InvalidStateTransition: 迁移不在工作区状态转移表允许范围内时抛出。
    """
    return _transition(current, target, _WORKSPACE_TRANSITIONS)


def transition_operation(current: str, target: str) -> str:
    """按操作状态机校验一次迁移，返回目标状态。

    Args:
        current: 当前操作状态。
        target: 目标操作状态。

    Returns:
        校验通过的目标状态。

    Raises:
        InvalidStateTransition: 迁移不在操作状态转移表允许范围内时抛出。
    """
    return _transition(current, target, _OPERATION_TRANSITIONS)


__all__ = [
    "InvalidStateTransition",
    "WORKSPACE_STATES",
    "transition_operation",
    "transition_workspace",
]
