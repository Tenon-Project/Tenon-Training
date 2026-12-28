"""工作区存储记账服务：预留/提交/释放配额、用量校验与 Outbox 投递。"""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone

from src.plugin_sdk.errors import (
    PluginConflictError,
    PluginError,
    PluginQuotaError,
    PluginUnavailableError,
)
from src.plugin_sdk.time import ensure_aware_datetime

from ..exceptions import (WorkspaceConflictError, WorkspaceProtocolError,
                          WorkspaceStorageQuotaExceeded, WorkspaceStorageQuotaUnavailable,
                          WorkspaceStorageQuotaUnconfigured)
from ..repositories.storage_accounting import (
    WorkspaceStorageAccountingRepository,
    WorkspaceStorageOutboxClaim,
    WorkspaceStorageVolumeFacts,
)
from ..storage import usage_is_fresh


_OWNER_PLUGIN_ID = "training-workspace"
_RESOURCE_KIND = "workspace_volume"
_RESERVE_RESPONSE_FIELDS = frozenset({
    "reservation_id", "expires_at", "state", "replayed",
})
_COMMIT_RESPONSE_FIELDS = frozenset({"allocation_id", "state", "replayed"})
_RELEASE_RESPONSE_FIELDS = frozenset({
    "reservation_id", "allocation_id", "state", "released_at", "replayed",
})
_PUBLISH_RESPONSE_FIELDS = frozenset({
    "accepted", "stale", "generation", "quota_state", "replayed",
})
_SUMMARY_FIELDS = frozenset({
    "consistency", "freshness", "current_usage", "user_scope", "project_scope",
})
_FRESHNESS_FIELDS = frozenset({
    "state", "measured_at", "age_seconds", "max_age_seconds",
})
_CURRENT_USAGE_FIELDS = frozenset({
    "workspace_id", "resource_kind", "allocation_id", "generation",
    "logical_bytes", "physical_scope", "physical_bytes", "inodes",
    "accounting_complete", "measured_at",
})
_SCOPE_FIELDS = frozenset({
    "scope_key",
    "logical_bytes_limit", "reserved_logical_bytes", "allocated_logical_bytes",
    "unallocated_logical_bytes", "used_logical_bytes", "remaining_logical_bytes",
    "billable_logical_bytes",
    "reserved_inodes", "allocated_inodes", "unallocated_inodes", "used_inodes",
    "physical_bytes", "quota_state", "accounting_complete", "version",
})


def _uuid(value: object, field: str) -> str:
    """校验 UUID 字段必须为规范（带连字符）形式。"""
    if type(value) is not str:
        raise WorkspaceProtocolError(f"{field} must be a UUID")
    try:
        normalized = str(uuid.UUID(value))
    except ValueError as error:
        raise WorkspaceProtocolError(f"{field} must be a UUID") from error
    if normalized != value:
        raise WorkspaceProtocolError(f"{field} must be canonical")
    return value


def _rfc3339(value: object, field: str) -> datetime:
    """解析 RFC3339 时间字符串并要求带时区，归一为 UTC。"""
    if type(value) is not str or not value:
        raise WorkspaceProtocolError(f"{field} must be RFC3339")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as error:
        raise WorkspaceProtocolError(f"{field} must be RFC3339") from error
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise WorkspaceProtocolError(f"{field} must be timezone-aware")
    return parsed.astimezone(timezone.utc)


def _utc_text(value: datetime) -> str:
    """把 datetime 归一为 UTC 的 ISO 8601 文本。"""
    return ensure_aware_datetime(value).astimezone(timezone.utc).isoformat()


def _ledger_idempotency_key(operation: str, source_key: str) -> str:
    """派生有界、按操作隔离的中央台账幂等键。"""
    if operation not in {"reserve", "commit"}:
        raise WorkspaceProtocolError("storage accounting operation is invalid")
    return (
        f"workspace-storage:{operation}:"
        f"{hashlib.sha256(source_key.encode('utf-8')).hexdigest()}"
    )


def _actor(user_id: int, *, username: str = "") -> dict[str, object]:
    """构造存储记账操作者上下文（固定非超管）。"""
    if type(user_id) is not int or user_id < 1:
        raise WorkspaceProtocolError("storage accounting user is invalid")
    return {
        "user_id": user_id,
        "username": username or f"user-{user_id}",
        "is_superuser": False,
    }


def _common(
    *,
    project_id: str,
    user_id: int,
    workspace_id: str,
    actor_user_id: int | None = None,
) -> dict[str, object]:
    """构造存储记账请求的公共身份字段；委托操作时附加委托人。"""
    result: dict[str, object] = {
        "owner_plugin_id": _OWNER_PLUGIN_ID,
        "project_id": _uuid(project_id, "project_id"),
        "user_id": user_id,
        "workspace_id": _uuid(workspace_id, "workspace_id"),
        "resource_kind": _RESOURCE_KIND,
    }
    if actor_user_id is not None:
        if type(actor_user_id) is not int or actor_user_id < 1:
            raise WorkspaceProtocolError("storage accounting actor is invalid")
        if actor_user_id != user_id:
            result["delegated_by_user_id"] = actor_user_id
    return result


@dataclass(frozen=True, slots=True)
class WorkspaceStorageAllocation:
    """存储分配结果：预留 ID、分配 ID 与过期时间。"""

    reservation_id: str
    allocation_id: str
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class WorkspaceStorageReservation:
    """存储预留结果：预留 ID 与过期时间。"""

    reservation_id: str
    expires_at: datetime


class WorkspaceStorageAccountingService:
    """工作区存储配额记账服务：预留、提交、释放、用量校验与 Outbox 投递。"""

    def __init__(
        self,
        repository: WorkspaceStorageAccountingRepository,
        *,
        reserve: Callable[[Mapping[str, object], Mapping[str, object]], object],
        commit: Callable[[Mapping[str, object], Mapping[str, object]], object],
        release: Callable[[Mapping[str, object], Mapping[str, object]], object],
        publish: Callable[[Mapping[str, object], Mapping[str, object]], object],
        summary: Callable[[Mapping[str, object], Mapping[str, object]], object],
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ) -> None:
        """绑定仓储与中央台账回调（预留/提交/释放/发布/汇总）及时钟。"""
        if type(repository) is not WorkspaceStorageAccountingRepository:
            raise TypeError("repository must be WorkspaceStorageAccountingRepository")
        callbacks = (reserve, commit, release, publish, summary, clock)
        if any(not callable(callback) for callback in callbacks):
            raise TypeError("storage accounting callbacks must be callable")
        self._repository = repository
        self._reserve = reserve
        self._commit = commit
        self._release = release
        self._publish = publish
        self._summary = summary
        self._clock = clock

    def _now(self) -> datetime:
        """读取时钟并归一为 UTC 时间。"""
        value = self._clock()
        if not isinstance(value, datetime):
            raise WorkspaceProtocolError("storage accounting clock is invalid")
        return ensure_aware_datetime(value).astimezone(timezone.utc)

    def volume_facts(
        self,
        *,
        workspace_id: str,
        project_id: str | None = None,
    ) -> WorkspaceStorageVolumeFacts | None:
        """读取工作区卷用量事实快照。"""
        return self._repository.volume_facts(
            workspace_id=workspace_id,
            project_id=project_id,
        )

    @staticmethod
    def _quota_remaining(scope, *, scope_key: str) -> int | None:
        """从配额作用域计算剩余字节；数据不一致或不完整时返回 None。"""
        if (not isinstance(scope, Mapping) or set(scope) != _SCOPE_FIELDS
                or scope.get("scope_key") != scope_key
                or scope.get("accounting_complete") is not True):
            return None
        keys = ("logical_bytes_limit", "reserved_logical_bytes", "allocated_logical_bytes",
                "unallocated_logical_bytes", "billable_logical_bytes", "remaining_logical_bytes")
        if any(type(scope[key]) is not int or scope[key] < 0 for key in keys):
            return None
        billable = sum(scope[key] for key in keys[1:4])
        remaining = max(0, scope["logical_bytes_limit"] - billable)
        return remaining if billable == scope["billable_logical_bytes"] and remaining == scope["remaining_logical_bytes"] else None

    def reservation_quota_error(self, *, actor, identity, requested_bytes: int | None):
        """预留失败时生成精确配额错误：能定位耗尽作用域则带上剩余量与范围。"""
        fallback = WorkspaceStorageQuotaExceeded(requested_bytes=requested_bytes)
        if requested_bytes is None:
            return fallback
        try:
            summary = self._summary(actor, identity)
        except Exception:
            return fallback
        if (not isinstance(summary, Mapping) or set(summary) != _SUMMARY_FIELDS
                or summary.get("consistency") != "transactional"):
            return fallback
        for scope, key in (("user", f"user:{identity['user_id']}"),
                           ("project", f"project:{identity['project_id']}")):
            remaining = self._quota_remaining(summary[f"{scope}_scope"], scope_key=key)
            if remaining == 0:
                return WorkspaceStorageQuotaExceeded(requested_bytes=requested_bytes,
                                                     remaining_bytes=remaining, scope=scope)
        return fallback

    def _invoke(self, callback, actor, payload, *, operation: str, requested_bytes: int | None = None):
        """调用中央台账回调并把插件 SDK 异常翻译为工作区异常。"""
        try:
            return callback(actor, payload)
        except PluginUnavailableError as error:
            if error.code in {'PLUGIN_QUOTA_UNCONFIGURED', 'TRAINING_STORAGE_QUOTA_UNCONFIGURED'} and operation in {'reserve', 'commit', 'summary'}:
                raise WorkspaceStorageQuotaUnconfigured(requested_bytes=requested_bytes) from error
            raise
        except PluginQuotaError as error:
            if operation in {"reserve", "commit"}:
                identity = {key: payload[key] for key in
                            ("owner_plugin_id", "project_id", "user_id", "workspace_id", "resource_kind", "delegated_by_user_id")
                            if key in payload}
                raise self.reservation_quota_error(actor=actor, identity=identity, requested_bytes=requested_bytes) from error
            if operation == "summary":
                raise WorkspaceStorageQuotaUnavailable() from error
            raise WorkspaceConflictError(f"storage accounting {operation} quota unavailable") from error
        except PluginConflictError as error:
            raise WorkspaceConflictError(f"storage accounting {operation} conflicts with current state") from error
        except PluginError as error:
            raise WorkspaceProtocolError(
                f"storage accounting {operation} failed"
            ) from error

    def reserve_and_commit(
        self,
        *,
        actor: Mapping[str, object],
        project_id: str,
        user_id: int,
        workspace_id: str,
        logical_bytes: int,
        inodes: int,
        idempotency_key: str,
    ) -> WorkspaceStorageAllocation:
        """预留并提交存储分配；提交失败时尽力释放预留，释放失败转 Outbox。"""
        reservation = self.reserve(
            actor=actor,
            project_id=project_id,
            user_id=user_id,
            workspace_id=workspace_id,
            logical_bytes=logical_bytes,
            inodes=inodes,
            idempotency_key=idempotency_key,
        )
        common = _common(
            project_id=project_id,
            user_id=user_id,
            workspace_id=workspace_id,
            actor_user_id=actor.get("user_id"),
        )
        release_payload = {
            **common,
            "reservation_id": reservation.reservation_id,
            "idempotency_key": (
                f"workspace-storage-release:{reservation.reservation_id}"
            ),
        }
        try:
            allocation_id = self.commit(
                actor=actor,
                project_id=project_id,
                user_id=user_id,
                workspace_id=workspace_id,
                reservation_id=reservation.reservation_id,
                logical_bytes=logical_bytes,
                inodes=inodes,
                idempotency_key=idempotency_key,
            )
        except Exception:
            self.release_or_defer(actor=actor, payload=release_payload)
            raise
        return WorkspaceStorageAllocation(
            reservation_id=reservation.reservation_id,
            allocation_id=allocation_id,
            expires_at=reservation.expires_at,
        )

    def reserve(
        self,
        *,
        actor: Mapping[str, object],
        project_id: str,
        user_id: int,
        workspace_id: str,
        logical_bytes: int,
        inodes: int,
        idempotency_key: str,
        new_allocation: bool = False,
    ) -> WorkspaceStorageReservation:
        """向中央台账预留存储配额并校验响应形态。"""
        if (
            not isinstance(actor, Mapping)
            or type(actor.get("user_id")) is not int
            or int(actor["user_id"]) < 1
            or type(logical_bytes) is not int
            or logical_bytes < 1
            or type(inodes) is not int
            or inodes < 0
            or type(idempotency_key) is not str
            or not 8 <= len(idempotency_key) <= 128
        ):
            raise WorkspaceProtocolError("storage reservation request is invalid")
        common = _common(
            project_id=project_id,
            user_id=user_id,
            workspace_id=workspace_id,
            actor_user_id=actor.get("user_id") if isinstance(actor, Mapping) else None,
        )
        reserve_key = _ledger_idempotency_key("reserve", idempotency_key)
        reserved = self._invoke(
            self._reserve,
            actor,
            {
                **common,
                "logical_bytes": logical_bytes,
                "inodes": inodes,
                "idempotency_key": reserve_key,
            },
            operation="reserve",
            requested_bytes=logical_bytes if new_allocation else None,
        )
        if not isinstance(reserved, Mapping) or set(reserved) != _RESERVE_RESPONSE_FIELDS:
            raise WorkspaceProtocolError("storage reservation response fields are invalid")
        reservation_id = _uuid(reserved["reservation_id"], "reservation_id")
        expires_at = _rfc3339(reserved["expires_at"], "expires_at")
        # The central ledger exposes the reservation's persisted state.  A
        # newly-created reservation is ``active`` (``committed`` is reserved
        # for the later allocation transition); do not invent a second state
        # vocabulary at this plugin boundary.
        state = reserved["state"]
        replayed = reserved["replayed"]
        active = state == "active" and expires_at > self._now()
        committed_replay = state == "committed" and replayed is True
        if type(replayed) is not bool or not (active or committed_replay):
            raise WorkspaceProtocolError("storage reservation response is invalid")
        return WorkspaceStorageReservation(
            reservation_id=reservation_id,
            expires_at=expires_at,
        )

    def commit(
        self,
        *,
        actor: Mapping[str, object],
        project_id: str,
        user_id: int,
        workspace_id: str,
        reservation_id: str,
        logical_bytes: int,
        inodes: int,
        idempotency_key: str,
    ) -> str:
        """提交存储预留为正式分配并返回分配 ID。"""
        common = _common(
            project_id=project_id,
            user_id=user_id,
            workspace_id=workspace_id,
            actor_user_id=actor.get("user_id") if isinstance(actor, Mapping) else None,
        )
        committed = self._invoke(
            self._commit,
            actor,
            {
                **common,
                "reservation_id": _uuid(reservation_id, "reservation_id"),
                "logical_bytes": logical_bytes,
                "inodes": inodes,
                "idempotency_key": _ledger_idempotency_key(
                    "commit", idempotency_key
                ),
            },
            operation="commit",
        )
        if (
            not isinstance(committed, Mapping)
            or set(committed) != _COMMIT_RESPONSE_FIELDS
        ):
            raise WorkspaceProtocolError("storage allocation response fields are invalid")
        allocation_id = _uuid(committed["allocation_id"], "allocation_id")
        if committed["state"] != "active" or type(committed["replayed"]) is not bool:
            raise WorkspaceProtocolError("storage allocation response is invalid")
        return allocation_id

    def release_or_defer(
        self,
        *,
        actor: Mapping[str, object],
        payload: Mapping[str, object],
    ) -> None:
        """释放预留；直接释放失败时改走 Outbox 延迟释放。"""
        try:
            self.release(actor=actor, payload=payload)
        except Exception:
            workspace_id = str(payload.get("workspace_id") or "")
            reservation_id = str(payload.get("reservation_id") or "")
            self._repository.enqueue_release(
                workspace_id=_uuid(workspace_id, "workspace_id"),
                payload=dict(payload),
                idempotency_key=f"workspace-storage-release-outbox:{reservation_id}",
                now=self._now(),
            )

    def release(
        self,
        *,
        actor: Mapping[str, object],
        payload: Mapping[str, object],
    ) -> None:
        """释放存储预留并校验响应形态；委托操作补记委托人。"""
        values = dict(payload)
        actor_user_id = actor.get("user_id") if isinstance(actor, Mapping) else None
        identity_user_id = values.get("user_id")
        if (
            type(actor_user_id) is int
            and type(identity_user_id) is int
            and actor_user_id != identity_user_id
        ):
            values["delegated_by_user_id"] = actor_user_id
        released = self._invoke(
            self._release, actor, values, operation="release"
        )
        if not isinstance(released, Mapping) or set(released) != _RELEASE_RESPONSE_FIELDS:
            raise WorkspaceProtocolError("storage release response fields are invalid")
        _uuid(released["reservation_id"], "reservation_id")
        if released["allocation_id"] is not None:
            _uuid(released["allocation_id"], "allocation_id")
        _rfc3339(released["released_at"], "released_at")
        if released["state"] != "released" or type(released["replayed"]) is not bool:
            raise WorkspaceProtocolError("storage release response is invalid")

    def assert_writable(
        self,
        facts: WorkspaceStorageVolumeFacts,
        *,
        actor: Mapping[str, object],
        allow_pristine: bool = False,
        allow_stale_volume_recheck: bool = False,
        facts_loader: Callable[[], WorkspaceStorageVolumeFacts | None] | None = None,
    ) -> None:
        """断言卷可写：跨存储身份不一致时最多重试 3 次并重读事实。"""
        if facts_loader is not None and not callable(facts_loader):
            raise TypeError("facts_loader must be callable")
        current_facts = facts
        for attempt in range(3):
            try:
                return self._assert_writable_once(
                    current_facts,
                    actor=actor,
                    allow_pristine=allow_pristine,
                    allow_stale_volume_recheck=allow_stale_volume_recheck,
                )
            except WorkspaceConflictError as exc:
                # Runtime volume usage is append-only and may advance between
                # loading Workspace facts and reading the transactional SCM
                # quota summary. Re-read once per attempt only for a detected
                # cross-store identity mismatch; quota/staleness failures must
                # still fail closed.
                if (
                    facts_loader is None
                    or not str(exc).startswith("storage summary differs from workspace usage:")
                    or attempt >= 2
                ):
                    raise
                current_facts = facts_loader()
                if current_facts is None:
                    raise WorkspaceConflictError(
                        "workspace storage accounting facts are unavailable"
                    ) from exc

    def _assert_writable_once(
        self,
        facts: WorkspaceStorageVolumeFacts,
        *,
        actor: Mapping[str, object],
        allow_pristine: bool,
        allow_stale_volume_recheck: bool,
    ) -> None:
        """单次可写断言：检查用量新鲜度/超限并校验台账汇总一致性。"""
        if type(facts) is not WorkspaceStorageVolumeFacts:
            raise TypeError("facts must be WorkspaceStorageVolumeFacts")
        if (
            type(allow_pristine) is not bool
            or type(allow_stale_volume_recheck) is not bool
        ):
            raise TypeError("storage writable policy must be boolean")
        if facts.status == "over_limit" or (
            facts.generation > 0
            and not usage_is_fresh(facts.measured_at, now=self._now())
            and not (
                allow_stale_volume_recheck
                and facts.status == "within_limit"
                and facts.measured_at is not None
            )
        ):
            raise WorkspaceConflictError("workspace storage usage is stale or over limit")
        response = self._invoke(
            self._summary,
            actor,
            _common(
                project_id=facts.project_id,
                user_id=facts.owner_user_id,
                workspace_id=facts.workspace_id,
                actor_user_id=(
                    actor.get("user_id") if isinstance(actor, Mapping) else None
                ),
            ),
            operation="summary",
        )
        self._validate_summary(
            response,
            facts=facts,
            allow_pristine=allow_pristine,
            allow_stale_volume_recheck=allow_stale_volume_recheck,
        )

    def _validate_summary(
        self,
        response: object,
        *,
        facts: WorkspaceStorageVolumeFacts,
        allow_pristine: bool,
        allow_stale_volume_recheck: bool,
    ) -> None:
        """校验台账汇总响应：一致性、新鲜度、配额作用域与工作区用量逐项比对。"""
        if not isinstance(response, Mapping) or set(response) != _SUMMARY_FIELDS:
            raise WorkspaceProtocolError("storage summary response fields are invalid")
        if response["consistency"] != "transactional":
            raise WorkspaceProtocolError("storage summary consistency is invalid")
        freshness = response["freshness"]
        if not isinstance(freshness, Mapping) or set(freshness) != _FRESHNESS_FIELDS:
            raise WorkspaceProtocolError("storage summary freshness fields are invalid")
        for key in ("age_seconds", "max_age_seconds"):
            value = freshness[key]
            if value is not None and (type(value) is not int or value < 0):
                raise WorkspaceProtocolError("storage summary freshness is invalid")
        if freshness["max_age_seconds"] != 300:
            raise WorkspaceProtocolError("storage summary freshness policy differs")
        scopes = (response["user_scope"], response["project_scope"])
        for scope, scope_kind, scope_key in zip(scopes, ("user", "project"),
                (f"user:{facts.owner_user_id}", f"project:{facts.project_id}")):
            if not isinstance(scope, Mapping) or set(scope) != _SCOPE_FIELDS:
                raise WorkspaceProtocolError("storage summary quota fields are invalid")
            for key in _SCOPE_FIELDS - {
                "scope_key", "quota_state", "accounting_complete"
            }:
                if type(scope[key]) is not int or scope[key] < 0:
                    raise WorkspaceProtocolError("storage summary quota value is invalid")
            if (
                type(scope["scope_key"]) is not str
                or not scope["scope_key"]
                or type(scope["quota_state"]) is not str
                or not scope["quota_state"]
                or scope["accounting_complete"] is not True
            ):
                raise WorkspaceConflictError("storage summary quota is unavailable")
            if scope["quota_state"] in {"over_limit", "exceeded", "blocked"}:
                remaining = self._quota_remaining(scope, scope_key=scope_key)
                raise WorkspaceStorageQuotaUnavailable(remaining_bytes=remaining, scope=scope_kind)
        current = response["current_usage"]
        if (
            allow_pristine
            and facts.generation == 0
            and facts.logical_bytes == 0
            and facts.physical_bytes == 0
            and facts.inodes == 0
            and facts.measured_at is None
            and facts.status == "unknown"
            and current is None
            and freshness["state"] in {"unknown", "incomplete"}
        ):
            return
        accepted_freshness_states = {"fresh"}
        if (
            allow_stale_volume_recheck
            and facts.status == "within_limit"
            and facts.generation > 0
        ):
            # Runtime start has a second, authoritative gate in the Agent:
            # it re-measures and publishes volume usage before creating the
            # user container, and aborts when reporting fails or limits are
            # reached.  This permits recovery of an inactive Workspace without
            # weakening resize, snapshot, or training submission checks.
            accepted_freshness_states.add("stale")
        if freshness["state"] not in accepted_freshness_states or current is None:
            raise WorkspaceConflictError("storage summary is not fresh")
        if not isinstance(current, Mapping) or set(current) != _CURRENT_USAGE_FIELDS:
            raise WorkspaceProtocolError("storage current usage fields are invalid")
        measured_at = _rfc3339(current["measured_at"], "current_usage.measured_at")
        freshness_measured_at = _rfc3339(
            freshness["measured_at"], "freshness.measured_at"
        )
        integer_fields = ("generation", "logical_bytes", "physical_bytes", "inodes")
        if any(type(current[field]) is not int or current[field] < 0 for field in integer_fields):
            raise WorkspaceProtocolError("storage current usage values are invalid")
        checks = (
            ("workspace_id", current["workspace_id"] == facts.workspace_id),
            ("resource_kind", current["resource_kind"] == _RESOURCE_KIND),
            ("allocation_id", current["allocation_id"] == facts.allocation_id),
            ("generation", current["generation"] == facts.generation),
            ("logical_bytes", current["logical_bytes"] == facts.logical_bytes),
            ("physical_scope", current["physical_scope"] == "project"),
            ("physical_bytes", current["physical_bytes"] == facts.physical_bytes),
            ("inodes", current["inodes"] == facts.inodes),
            ("accounting_complete", current["accounting_complete"] is True),
            ("freshness_measured_at", measured_at == freshness_measured_at),
            ("workspace_measured_at", facts.measured_at is not None),
            (
                "measured_at",
                facts.measured_at is not None
                and measured_at == ensure_aware_datetime(facts.measured_at).astimezone(timezone.utc),
            ),
        )
        for field, matches in checks:
            if not matches:
                raise WorkspaceConflictError(
                    f"storage summary differs from workspace usage: {field}"
                )

    def deliver_claim(self, claim: WorkspaceStorageOutboxClaim) -> None:
        """投递一条 Outbox 声明：用量发布或预留释放。"""
        if type(claim) is not WorkspaceStorageOutboxClaim:
            raise TypeError("claim must be WorkspaceStorageOutboxClaim")
        payload = dict(claim.payload)
        user_id = payload.get("user_id")
        actor = _actor(user_id if type(user_id) is int else 0)
        if claim.event_kind == "usage_publish":
            response = self._invoke(
                self._publish, actor, payload, operation="publish"
            )
            if not isinstance(response, Mapping) or set(response) != _PUBLISH_RESPONSE_FIELDS:
                raise WorkspaceProtocolError("storage publish response fields are invalid")
            if any(
                type(response[field]) is not bool
                for field in ("accepted", "stale", "replayed")
            ) or type(response["generation"]) is not int or response["generation"] < 1:
                raise WorkspaceProtocolError("storage publish response is invalid")
            if type(response["quota_state"]) is not str or not response["quota_state"]:
                raise WorkspaceProtocolError("storage publish quota state is invalid")
            if "deletion_receipt" in payload:
                if response["accepted"] is not True or response["stale"] is not False or response["generation"] != payload["generation"]:
                    raise WorkspaceConflictError("terminal storage publish was not confirmed")
            elif response["accepted"] is not True and response["stale"] is not True:
                raise WorkspaceConflictError("storage publish was not accepted")
            return
        if claim.event_kind == "reservation_release":
            self.release(actor=actor, payload=payload)
            return
        raise WorkspaceProtocolError("storage outbox event kind is invalid")


class WorkspaceStorageAccountingOutboxService:
    """存储记账 Outbox 投递服务：认领待投递条目并结算结果。"""

    def __init__(
        self,
        repository: WorkspaceStorageAccountingRepository,
        accounting: WorkspaceStorageAccountingService,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ) -> None:
        """绑定仓储、记账服务与时钟。"""
        if type(repository) is not WorkspaceStorageAccountingRepository:
            raise TypeError("repository must be WorkspaceStorageAccountingRepository")
        if type(accounting) is not WorkspaceStorageAccountingService:
            raise TypeError("accounting must be WorkspaceStorageAccountingService")
        if not callable(clock):
            raise TypeError("clock must be callable")
        self._repository = repository
        self._accounting = accounting
        self._clock = clock

    def run(self, *, maximum: int = 25) -> dict[str, int]:
        """批量认领并投递 Outbox 条目，返回成功与失败计数。"""
        if type(maximum) is not int or not 1 <= maximum <= 100:
            raise ValueError("storage outbox maximum is invalid")
        delivered = 0
        failed = 0
        for _ in range(maximum):
            now = ensure_aware_datetime(self._clock()).astimezone(timezone.utc)
            claim = self._repository.claim(now=now)
            if claim is None:
                break
            result = self._deliver(claim, now=now)
            delivered += result["delivered"]
            failed += result["failed"]
        return {"delivered": delivered, "failed": failed}

    def run_usage(self, *, workspace_id: str, generation: int, outbox_id: str,
                  expected_version: int, workspace_version: int) -> dict[str, int]:
        """按工作区与代次精确认领一条用量发布条目并投递。"""
        now = ensure_aware_datetime(self._clock()).astimezone(timezone.utc)
        claim = self._repository.claim_generation(workspace_id=workspace_id, generation=generation,
            outbox_id=outbox_id, expected_version=expected_version, workspace_version=workspace_version, now=now)
        return {"delivered": 0, "failed": 0} if claim is None else self._deliver(claim, now=now)

    def _deliver(self, claim, *, now: datetime) -> dict[str, int]:
        """投递单条声明：成功即结算完成，失败记录错误；冲突按未变更处理。"""
        from src.plugin_sdk.errors import PluginConflictError
        try:
            self._accounting.deliver_claim(claim)
        except Exception as error:
            try:
                failed = self._repository.fail(claim, now=now, error_message=str(error))
            except PluginConflictError:
                failed = False
            return {"delivered": 0, "failed": int(failed)}
        try:
            delivered = self._repository.complete(claim, now=now)
        except PluginConflictError:
            delivered = False
        return {"delivered": int(delivered), "failed": 0}


__all__ = [
    "WorkspaceStorageAccountingOutboxService",
    "WorkspaceStorageAccountingService",
    "WorkspaceStorageAllocation",
    "WorkspaceStorageReservation",
]
