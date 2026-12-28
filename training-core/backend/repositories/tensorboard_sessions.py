"""TensorBoard 会话与代理授权票据生命周期的声明式持久化。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from src.plugin_sdk.data import (
    CreateRecord, DataClient, DataFilter, DataQuery, DataSort, PageDTO, RecordDTO,
    RecordKey, UpdateRecord,
)
from src.plugin_sdk.time import parse_datetime_value

from ..exceptions import Conflict, IDORError, NotFound, ValidationError
from ..uuid_identifiers import canonical_uuid_text


_SESSION_FIELDS = frozenset({
    "project_id", "run_id", "job_id", "proxy_path", "status", "error_message",
    "prepare_claim_token", "prepare_claimed_at", "prepare_attempt",
    "owner_user_id", "logdir_object_prefix", "expires_at", "last_accessed_at",
    "created_at", "updated_at", "version",
})
_GRANT_FIELDS = frozenset({
    "session_id", "project_id", "user_id", "token_hash", "expires_at",
    "last_used_at", "revoked_at", "created_at", "version",
})


def _timestamp(value: object, *, field: str, nullable: bool = False) -> datetime | None:
    """解析必须带时区的时间值；nullable=True 时缺失返回 None。"""
    result = parse_datetime_value(value)
    if result is None:
        if nullable:
            return None
        raise ValueError(f"{field} 无效")
    if result.tzinfo is None:
        raise ValueError(f"{field} 必须包含时区")
    return result


def _page(value: object, *, label: str, limit: int) -> PageDTO:
    """校验分页响应形状与数量上限。"""
    if type(value) is not PageDTO or value.total != len(value.records) or value.total > limit:
        raise ValueError(f"{label} 响应超过上限或格式无效")
    return value


@dataclass(frozen=True, slots=True)
class TensorBoardSessionRecord:
    """TensorBoard 会话记录：状态机、准备认领令牌与有效期。"""

    id: str
    project_id: str
    run_id: str | None
    job_id: str | None
    proxy_path: str
    status: str
    error_message: str
    prepare_claim_token: str
    prepare_claimed_at: datetime | None
    prepare_attempt: int
    owner_user_id: int
    logdir_object_prefix: str
    expires_at: datetime
    last_accessed_at: datetime | None
    created_at: datetime
    updated_at: datetime
    version: int
    created: bool

    @classmethod
    def from_dto(cls, value: object) -> "TensorBoardSessionRecord":
        """从 Host 返回的 RecordDTO 构造会话记录，严格校验版本与关键字段。"""
        if type(value) is not RecordDTO or value.relations or set(value.fields) != _SESSION_FIELDS:
            raise ValueError("TensorBoardSession Host 返回字段无效")
        fields = value.fields
        if type(value.version) is not int or fields["version"] != value.version:
            raise ValueError("TensorBoardSession Host 并发版本无效")
        if type(fields["owner_user_id"]) is not int or fields["owner_user_id"] < 1:
            raise ValueError("TensorBoardSession owner_user_id 无效")
        if type(fields["prepare_attempt"]) is not int or fields["prepare_attempt"] < 0:
            raise ValueError("TensorBoardSession prepare_attempt 无效")
        return cls(
            id=str(value.key.id), project_id=str(fields["project_id"]),
            run_id=str(fields["run_id"]) if fields["run_id"] else None,
            job_id=str(fields["job_id"]) if fields["job_id"] else None,
            proxy_path=str(fields["proxy_path"] or ""), status=str(fields["status"]),
            error_message=str(fields["error_message"] or ""),
            prepare_claim_token=str(fields["prepare_claim_token"] or ""),
            prepare_claimed_at=_timestamp(
                fields["prepare_claimed_at"], field="prepare_claimed_at", nullable=True,
            ),
            prepare_attempt=fields["prepare_attempt"],
            owner_user_id=fields["owner_user_id"],
            logdir_object_prefix=str(fields["logdir_object_prefix"]),
            expires_at=_timestamp(fields["expires_at"], field="expires_at"),
            last_accessed_at=_timestamp(
                fields["last_accessed_at"], field="last_accessed_at", nullable=True,
            ),
            created_at=_timestamp(fields["created_at"], field="created_at"),
            updated_at=_timestamp(fields["updated_at"], field="updated_at"),
            version=value.version, created=value.created,
        )


@dataclass(frozen=True, slots=True)
class TensorBoardSessionDraft:
    """创建 TensorBoard 会话的草稿字段。"""

    project_id: str
    run_id: str | None
    job_id: str | None
    owner_user_id: int
    logdir_object_prefix: str
    expires_at: datetime
    now: datetime


@dataclass(frozen=True, slots=True)
class TensorBoardProxyGrantRecord:
    """TensorBoard 代理授权票据记录：token 哈希、有效期与吊销状态。"""

    id: str
    session_id: str
    project_id: str
    user_id: int
    token_hash: str
    expires_at: datetime
    last_used_at: datetime | None
    revoked_at: datetime | None
    version: int

    @classmethod
    def from_dto(cls, value: object) -> "TensorBoardProxyGrantRecord":
        """从 Host 返回的 RecordDTO 构造授权票据记录。"""
        if type(value) is not RecordDTO or value.relations or set(value.fields) != _GRANT_FIELDS:
            raise ValueError("TensorBoardProxyGrant Host 返回字段无效")
        fields = value.fields
        if type(value.version) is not int or fields["version"] != value.version:
            raise ValueError("TensorBoardProxyGrant Host 并发版本无效")
        if type(fields["user_id"]) is not int or fields["user_id"] < 1:
            raise ValueError("TensorBoardProxyGrant user_id 无效")
        return cls(
            id=str(value.key.id), session_id=str(fields["session_id"]),
            project_id=str(fields["project_id"]), user_id=fields["user_id"],
            token_hash=str(fields["token_hash"]),
            expires_at=_timestamp(fields["expires_at"], field="expires_at"),
            last_used_at=_timestamp(fields["last_used_at"], field="last_used_at", nullable=True),
            revoked_at=_timestamp(fields["revoked_at"], field="revoked_at", nullable=True),
            version=value.version,
        )


class TensorBoardSessionRepository:
    """TensorBoard 会话仓储：状态机迁移、代理票据签发/吊销与清理扫描。"""

    __slots__ = ("__data",)

    def __init__(self, data: DataClient) -> None:
        """要求传入精确类型的 DataClient，防止误用鸭子类型对象。"""
        if type(data) is not DataClient:
            raise TypeError("data 必须是精确 DataClient")
        self.__data = data

    @staticmethod
    def _session(value: object) -> TensorBoardSessionRecord:
        """构造会话记录。"""
        return TensorBoardSessionRecord.from_dto(value)

    def get(self, session_id: str, *, repository=None) -> TensorBoardSessionRecord | None:
        """按主键读取会话记录；可指定事务内仓储，不存在返回 None。"""
        target = repository or self.__data.repository("TensorBoardSession")
        value = target.get(key=RecordKey(session_id), select=tuple(sorted(_SESSION_FIELDS)))
        return None if value is None else self._session(value)

    def require_binding(
        self, project_id: str, *, run_id: str | None, job_id: str | None,
    ) -> str:
        """校验 run/job 归属并返回本会话应绑定的训练执行 ID。

        事件文件按 ``tb-events/{job_id}/`` 落盘，读取时整目录枚举。只传
        ``run_id`` 的场景必须回填该 run 所属的 job，否则前缀校验无从约束，
        成员可指向他人任务的目录。缺少可绑定的 job 时直接拒绝。
        """
        resolved_job_id = job_id
        if job_id:
            value = self.__data.repository("TrainingJob").get(
                key=RecordKey(job_id), select=("project_id",),
            )
            if value is None:
                raise IDORError("TrainingJob 不存在或不属于当前项目")
            if set(value.fields) != {"project_id"} or canonical_uuid_text(str(value.fields["project_id"])) != canonical_uuid_text(str(project_id)):
                raise IDORError("TrainingJob 不存在或不属于当前项目")
        if run_id:
            value = self.__data.repository("TrackingRun").get(
                key=RecordKey(run_id), select=("project_id", "job_id"),
            )
            if value is None:
                raise IDORError("TrackingRun 不存在或不属于当前项目")
            if set(value.fields) != {"project_id", "job_id"}:
                raise ValueError("TrackingRun Host 返回字段无效")
            if canonical_uuid_text(str(value.fields["project_id"])) != canonical_uuid_text(str(project_id)):
                raise IDORError("TrackingRun 不存在或不属于当前项目")
            run_job_id = str(value.fields["job_id"] or "")
            if job_id and canonical_uuid_text(run_job_id) != canonical_uuid_text(str(job_id)):
                raise Conflict("run_id 与 job_id 不属于同一训练执行")
            if not job_id:
                if not run_job_id:
                    raise ValidationError("TrackingRun 未绑定训练任务，无法定位 TensorBoard 事件")
                resolved_job_id = run_job_id
        if not resolved_job_id:
            raise ValidationError("TensorBoard 会话必须绑定训练任务")
        return resolved_job_id

    def create(
        self, draft: TensorBoardSessionDraft, *, idempotency_key: str,
    ) -> TensorBoardSessionRecord:
        """以幂等键创建 preparing 状态的新会话。"""
        with self.__data.transaction() as transaction:
            sessions = transaction.repository("TensorBoardSession")
            value = sessions.create(CreateRecord({
                "project_id": draft.project_id, "run_id": draft.run_id,
                "job_id": draft.job_id, "proxy_path": "", "status": "preparing",
                "prepare_claim_token": "", "prepare_claimed_at": None,
                "error_message": "", "owner_user_id": draft.owner_user_id,
                "logdir_object_prefix": draft.logdir_object_prefix,
                "expires_at": draft.expires_at, "last_accessed_at": draft.now,
            }), idempotency_key=idempotency_key, select=tuple(sorted(_SESSION_FIELDS)))
            return self._session(value)

    def list_for_project(
        self, project_id: str, *, run_id: str | None = None, job_id: str | None = None,
        status: str | None = None, limit: int = 100,
    ) -> tuple[TensorBoardSessionRecord, ...]:
        """按项目读取会话列表，可选按 run/job/状态过滤，按创建时间倒序。"""
        filters = [DataFilter("project_id", "eq", project_id)]
        if run_id:
            filters.append(DataFilter("run_id", "eq", run_id))
        if job_id:
            filters.append(DataFilter("job_id", "eq", job_id))
        if status:
            filters.append(DataFilter("status", "eq", status))
        page = _page(self.__data.repository("TensorBoardSession").list(DataQuery(
            filters=tuple(filters), ordering=(DataSort("created_at", "desc"), DataSort("id", "desc")),
            page_size=limit, select=tuple(sorted(_SESSION_FIELDS)),
        )), label="TensorBoardSession 列表", limit=limit)
        return tuple(self._session(value) for value in page.records)

    def update(
        self, current: TensorBoardSessionRecord, changes: dict[str, object],
    ) -> TensorBoardSessionRecord:
        """以 CAS 更新会话字段并返回新记录。"""
        value = self.__data.repository("TensorBoardSession").update(
            RecordKey(current.id), UpdateRecord(changes), expected_version=current.version,
            select=tuple(sorted(_SESSION_FIELDS)),
        )
        return self._session(value)

    def stop_and_revoke(
        self, current: TensorBoardSessionRecord, *, now: datetime,
    ) -> TensorBoardSessionRecord:
        """停止会话并吊销其全部未撤销票据。"""
        return self.transition_and_revoke(current, target="stopped", now=now)

    def transition_and_revoke(
        self, current: TensorBoardSessionRecord, *, target: str, now: datetime,
    ) -> TensorBoardSessionRecord:
        """单事务内以 CAS 迁移会话到目标状态，并吊销全部未撤销授权票据。"""
        with self.__data.transaction() as transaction:
            sessions = transaction.repository("TensorBoardSession")
            locked = self.get(current.id, repository=sessions)
            if locked is None:
                raise NotFound("TensorBoardSession 不存在")
            if locked.status == target:
                return locked
            if locked.version != current.version:
                raise Conflict("TensorBoardSession 并发冲突")
            grants = transaction.repository("TensorBoardProxyGrant")
            page = _page(grants.list(DataQuery(
                filters=(DataFilter("session_id", "eq", locked.id), DataFilter("revoked_at", "is_null", True)),
                ordering=(DataSort("created_at"), DataSort("id")), page_size=500,
                select=tuple(sorted(_GRANT_FIELDS)),
            )), label="TensorBoardProxyGrant 吊销", limit=500)
            for value in page.records:
                grant = TensorBoardProxyGrantRecord.from_dto(value)
                grants.update(
                    RecordKey(grant.id), UpdateRecord({"revoked_at": now}),
                    expected_version=grant.version, select=tuple(sorted(_GRANT_FIELDS)),
                )
            value = sessions.update(
                RecordKey(locked.id), UpdateRecord({
                    "status": target,
                    "prepare_claim_token": "",
                    "prepare_claimed_at": None,
                }),
                expected_version=locked.version, select=tuple(sorted(_SESSION_FIELDS)),
            )
            return self._session(value)

    def sweep_candidates(
        self, statuses: tuple[str, ...], *, limit: int = 500,
    ) -> tuple[TensorBoardSessionRecord, ...]:
        """按状态集合返回待清扫的会话候选，按 id 排序。"""
        page = _page(self.__data.repository("TensorBoardSession").list(DataQuery(
            filters=(DataFilter("status", "in", statuses),),
            ordering=(DataSort("id"),), page_size=limit,
            select=tuple(sorted(_SESSION_FIELDS)),
        )), label="TensorBoardSession sweep", limit=limit)
        return tuple(self._session(value) for value in page.records)

    def archive_candidates(
        self, *, before: datetime, limit: int = 500,
    ) -> tuple[TensorBoardSessionRecord, ...]:
        """返回更新时间早于 before 的 expired 会话归档候选。"""
        page = _page(self.__data.repository("TensorBoardSession").list(DataQuery(
            filters=(
                DataFilter("status", "eq", "expired"),
                DataFilter("updated_at", "lt", before),
            ), ordering=(DataSort("id"),), page_size=limit,
            select=tuple(sorted(_SESSION_FIELDS)),
        )), label="TensorBoardSession archive", limit=limit)
        return tuple(self._session(value) for value in page.records)

    def delete_expired_grants(self, *, now: datetime, limit: int = 500) -> int:
        """删除已过期（expires_at 不晚于 now）的授权票据，返回删除数量。"""
        with self.__data.transaction() as transaction:
            grants = transaction.repository("TensorBoardProxyGrant")
            page = _page(grants.list(DataQuery(
                filters=(DataFilter("expires_at", "lte", now),),
                ordering=(DataSort("id"),), page_size=limit,
                select=tuple(sorted(_GRANT_FIELDS)),
            )), label="TensorBoardProxyGrant cleanup", limit=limit)
            for value in page.records:
                grant = TensorBoardProxyGrantRecord.from_dto(value)
                grants.delete(RecordKey(grant.id), expected_version=grant.version)
            return len(page.records)

    def authorize_grant(
        self, session_id: str, *, token_hash: str, now: datetime,
    ) -> tuple[TensorBoardSessionRecord, TensorBoardProxyGrantRecord] | None:
        """校验票据有效性与会话活跃状态；超过 60 秒未使用则滑动续期。"""
        with self.__data.transaction() as transaction:
            sessions = transaction.repository("TensorBoardSession")
            session = self.get(session_id, repository=sessions)
            if session is None or session.status != "active" or session.expires_at <= now:
                return None
            grants = transaction.repository("TensorBoardProxyGrant")
            page = _page(grants.list(DataQuery(
                filters=(
                    DataFilter("session_id", "eq", session_id),
                    DataFilter("token_hash", "eq", token_hash),
                    DataFilter("revoked_at", "is_null", True),
                    DataFilter("expires_at", "gt", now),
                ), page_size=1, select=tuple(sorted(_GRANT_FIELDS)),
            )), label="TensorBoardProxyGrant authorize", limit=1)
            if not page.records:
                return None
            grant = TensorBoardProxyGrantRecord.from_dto(page.records[0])
            if grant.last_used_at is None or grant.last_used_at < now - timedelta(seconds=60):
                value = grants.update(
                    RecordKey(grant.id), UpdateRecord({
                        "last_used_at": now,
                        "expires_at": min(session.expires_at, now + timedelta(minutes=30)),
                    }), expected_version=grant.version, select=tuple(sorted(_GRANT_FIELDS)),
                )
                grant = TensorBoardProxyGrantRecord.from_dto(value)
                session = self._session(sessions.update(
                    RecordKey(session.id), UpdateRecord({"last_accessed_at": now}),
                    expected_version=session.version, select=tuple(sorted(_SESSION_FIELDS)),
                ))
            return session, grant

    def data_summary(self, session: TensorBoardSessionRecord) -> dict[str, int]:
        """统计会话作用域内的事件文件、解析状态与已摄取指标数量。"""
        event_filters = [DataFilter("project_id", "eq", session.project_id)]
        if session.logdir_object_prefix:
            event_filters.append(DataFilter(
                "object_key", "startswith", session.logdir_object_prefix,
            ))
        if session.job_id:
            event_filters.append(DataFilter("job_id", "eq", session.job_id))
        if session.run_id:
            event_filters.append(DataFilter("run_id", "eq", session.run_id))
        events = self.__data.repository("TensorBoardEventFile")
        event_count = events.count(DataQuery(filters=tuple(event_filters)))
        parsed_count = events.count(DataQuery(filters=tuple(
            (*event_filters, DataFilter("status", "eq", "parsed")),
        )))
        failed_count = events.count(DataQuery(filters=tuple(
            (*event_filters, DataFilter("status", "eq", "failed")),
        )))
        metric_filters = [
            DataFilter("project_id", "eq", session.project_id),
            DataFilter("source", "eq", "tensorboard"),
        ]
        if session.job_id:
            metric_filters.append(DataFilter("job_id", "eq", session.job_id))
        if session.run_id:
            metric_filters.append(DataFilter("run_id", "eq", session.run_id))
        metric_count = self.__data.repository("TrackingMetricSample").count(DataQuery(
            filters=tuple(metric_filters),
        ))
        values = (event_count, parsed_count, failed_count, metric_count)
        if any(type(value) is not int or value < 0 for value in values):
            raise ValueError("TensorBoard summary Host 返回无效")
        return {
            "event_file_count": event_count,
            "parsed_event_file_count": parsed_count,
            "failed_event_file_count": failed_count,
            "metrics_ingested": metric_count,
        }

    def create_grant(
        self, current: TensorBoardSessionRecord, *, user_id: int, token_hash: str,
        expires_at: datetime, now: datetime, idempotency_key: str,
    ) -> TensorBoardProxyGrantRecord:
        """为活跃会话签发代理授权票据；会话不可签发票据时抛 Conflict。"""
        with self.__data.transaction() as transaction:
            sessions = transaction.repository("TensorBoardSession")
            locked = self.get(current.id, repository=sessions)
            if locked is None:
                raise NotFound("TensorBoardSession 不存在")
            if locked.version != current.version or locked.status != "active" or locked.expires_at <= now:
                raise Conflict("TensorBoard 会话不可签发票据")
            value = transaction.repository("TensorBoardProxyGrant").create(CreateRecord({
                "session_id": locked.id, "project_id": locked.project_id, "user_id": user_id,
                "token_hash": token_hash, "expires_at": expires_at, "last_used_at": now,
                "revoked_at": None,
            }), idempotency_key=idempotency_key, select=tuple(sorted(_GRANT_FIELDS)))
            return TensorBoardProxyGrantRecord.from_dto(value)

    def claim_prepare(
        self, session_id: str, *, token: str, now: datetime, timeout: timedelta,
    ) -> tuple[str, TensorBoardSessionRecord]:
        """认领 preparing 会话的准备锁；返回 terminal/busy/claimed 三种结果之一。"""
        with self.__data.transaction() as transaction:
            sessions = transaction.repository("TensorBoardSession")
            current = self.get(session_id, repository=sessions)
            if current is None:
                raise NotFound("TensorBoardSession 不存在")
            if current.status in {"active", "failed", "stopped", "expired", "archived"}:
                return "terminal", current
            if (
                current.prepare_claim_token and current.prepare_claim_token != token
                and current.prepare_claimed_at is not None
                and current.prepare_claimed_at > now - timeout
            ):
                return "busy", current
            value = sessions.update(
                RecordKey(current.id), UpdateRecord({
                    "status": "preparing", "error_message": "",
                    "prepare_claim_token": token, "prepare_claimed_at": now,
                }), expected_version=current.version, select=tuple(sorted(_SESSION_FIELDS)),
            )
            return "claimed", self._session(value)

    def complete_prepare(
        self, claim: TensorBoardSessionRecord, *, token: str, now: datetime,
    ) -> TensorBoardSessionRecord:
        """校验准备锁令牌与版本后把会话置为 active。"""
        current = self.get(claim.id)
        if current is None:
            raise NotFound("TensorBoardSession 不存在")
        if current.prepare_claim_token != token or current.version != claim.version:
            raise Conflict("TensorBoardSession prepare claim 已失效")
        return self.update(current, {
            "status": "active", "error_message": "", "prepare_claim_token": "",
            "prepare_claimed_at": None, "last_accessed_at": now,
        })

    def fail_prepare(
        self, claim: TensorBoardSessionRecord, *, token: str, message: str,
    ) -> bool:
        """校验准备锁后把会话置为 failed 并记录错误；锁失效返回 False。"""
        current = self.get(claim.id)
        if (
            current is None or current.prepare_claim_token != token
            or current.version != claim.version
        ):
            return False
        self.update(current, {
            "status": "failed", "error_message": str(message or "")[:2000],
            "prepare_claim_token": "", "prepare_claimed_at": None,
        })
        return True


__all__ = (
    "TensorBoardProxyGrantRecord", "TensorBoardSessionDraft",
    "TensorBoardSessionRecord", "TensorBoardSessionRepository",
)
