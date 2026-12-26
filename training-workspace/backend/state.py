from __future__ import annotations


class InvalidStateTransition(ValueError):
    pass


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

_OPERATION_TRANSITIONS = {
    "pending": frozenset({"running", "cancelled", "failed"}),
    "running": frozenset({"succeeded", "failed", "cancelled"}),
    "succeeded": frozenset(),
    "failed": frozenset(),
    "cancelled": frozenset(),
}


def _transition(current: str, target: str, transitions) -> str:
    allowed = transitions.get(current)
    if allowed is None or target not in allowed:
        raise InvalidStateTransition(f"invalid state transition: {current} -> {target}")
    return target


def transition_workspace(current: str, target: str) -> str:
    return _transition(current, target, _WORKSPACE_TRANSITIONS)


def transition_operation(current: str, target: str) -> str:
    return _transition(current, target, _OPERATION_TRANSITIONS)


__all__ = [
    "InvalidStateTransition",
    "WORKSPACE_STATES",
    "transition_operation",
    "transition_workspace",
]
