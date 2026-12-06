from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID


RUNTIME_POOL_TARGET_KINDS = frozenset(
    {"panel_local", "dedicated_hosts", "fixed_node", "node_group"}
)


@dataclass(frozen=True)
class ActorContext:
    user_id: int
    username: str = ""
    is_superuser: bool = False

    @property
    def is_anonymous(self) -> bool:
        return self.user_id <= 0

    def to_plugin_payload(self) -> dict[str, object]:
        return {
            "user_id": self.user_id,
            "username": self.username,
            "is_superuser": self.is_superuser,
        }


@dataclass(frozen=True)
class RuntimePoolPolicy:
    allowed_target_kinds: frozenset[str]
    default_pool_id: str
    allow_project_pool_selection: bool

    def __post_init__(self) -> None:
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
