"""托管代码仓库开通操作的声明式持久化与状态机。"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta

from src.plugin_sdk.data import CreateRecord, DataClient, DataFilter, DataQuery, DataSort, PageDTO, RecordKey, UpdateRecord
from src.plugin_sdk.errors import PluginConflictError

from ..exceptions import Conflict, NotFound, ValidationError
from ..managed_repository_contracts import ManagedRepositoryCreate, ManagedRepositoryOperation, ManagedRepositoryRemote, canonical_id, instant, positive
from .code_delivery import _key

# 开通失败后遗留的仓库行终态。与用户显式归档的 `archived` 区分开：
# 失败行必须允许后续 rearm/retry 重新激活（见 `_retire_provisioning_repository`）。
_PROVISIONING_FAILED_STATUS = 'provisioning_failed'
# `complete()` 允许激活的来源状态：正常中间态，或上一轮失败遗留态。
_ACTIVATABLE_STATUSES = ('provisioning', _PROVISIONING_FAILED_STATUS)


def _one(repository, filters):
    """读取至多一条记录；命中多条或响应形状无效时抛 ValidationError。"""
    page = repository.list(DataQuery(filters=tuple(filters), page_size=1))
    if type(page) is not PageDTO or page.total != len(page.records) or page.total > 1:
        raise ValidationError(code='training.repository.invalid_state')
    return page.records[0] if page.records else None


class ManagedRepositoryRepository:
    """托管代码仓库操作仓储：请求、认领、结果落库与失败收敛的状态机。"""

    def __init__(self, data: DataClient):
        """要求传入精确类型的 DataClient，防止误用鸭子类型对象。"""
        if type(data) is not DataClient:
            raise TypeError('managed repository data client is invalid')
        self._data = data

    @staticmethod
    def _project(transaction, project_id: str):
        """事务内校验项目存在、未归档且无删除中意图。"""
        project = transaction.repository('Project').get(key=RecordKey(project_id), select=('archived', 'membership_version'))
        if project is None:
            raise NotFound(code='training.repository.project_not_found')
        if project.fields['archived'] is not False:
            raise Conflict(code='training.repository.project_archived')
        from ..services.project_deletion_saga import assert_no_pending_intent
        assert_no_pending_intent(transaction, project_id)
        return project

    @staticmethod
    def _event(transaction, record: ManagedRepositoryOperation, event_type: str) -> None:
        """在事务内写入审计 outbox 事件，事件类型必须在 AUDIT_EVENTS 白名单内。"""
        from ..managed_repository_contracts import AUDIT_EVENTS

        if event_type not in AUDIT_EVENTS:
            raise ValidationError(code='training.repository.invalid_state')
        transaction.repository('JobOutboxEvent').create(CreateRecord({
            'aggregate_id': record.id, 'project_id': record.project_id, 'event_type': event_type,
            'payload_json': {'project_id': record.project_id, 'operation_id': record.id, 'repository_id': record.repository_id,
                'repository_name': record.name, 'actor_user_id': record.execution_user_id}, 'published': False,
        }), idempotency_key=_key('managed-repository-audit', record.id, event_type, record.version))

    def get(self, operation_id: str) -> ManagedRepositoryOperation | None:
        """按主键读取开通操作记录；不存在返回 None。"""
        row = self._data.repository('ManagedCodeRepositoryOperation').get(key=RecordKey(canonical_id(operation_id)))
        return ManagedRepositoryOperation.from_record(row) if row is not None else None

    def list(self, project_id: str, *, page: int) -> tuple[tuple[ManagedRepositoryOperation, ...], int]:
        """分页列出项目内活跃（queued/running/syncing/failed）的开通操作。"""
        project_id = canonical_id(project_id)
        if type(page) is not int or not 1 <= page <= 10_000:
            raise ValidationError(code='training.repository.invalid_page')
        result = self._data.repository('ManagedCodeRepositoryOperation').list(DataQuery(
            filters=(DataFilter('project_id', 'eq', project_id), DataFilter('state', 'in', ('queued', 'running', 'syncing', 'failed'))),
            ordering=(DataSort('created_at', 'desc'), DataSort('id', 'desc')),
            page=page, page_size=20,
        ))
        if type(result) is not PageDTO or type(result.total) is not int or result.total < 0 or len(result.records) != min(20, max(0, result.total - (page - 1) * 20)):
            raise ValidationError(code='training.repository.invalid_state')
        records = tuple(ManagedRepositoryOperation.from_record(row) for row in result.records)
        if any(row.project_id != project_id for row in records) or len({row.id for row in records}) != len(records):
            raise ValidationError(code='training.repository.invalid_state')
        return records, result.total

    def candidates(self, *, now: datetime) -> tuple[ManagedRepositoryOperation, ...]:
        """取待处理候选：执行超 5 分钟的 running/syncing，或排队超 2 秒的 queued。"""
        now = instant(now)
        result = []
        repository = self._data.repository('ManagedCodeRepositoryOperation')
        for states, cutoff in ((('running', 'syncing'), now - timedelta(minutes=5)), (('queued',), now - timedelta(seconds=2))):
            if len(result) == 100:
                break
            page = repository.list(DataQuery(filters=(DataFilter('state', 'in', states), DataFilter('updated_at', 'lte', cutoff)),
                ordering=(DataSort('updated_at'), DataSort('id')), page_size=100 - len(result)))
            if type(page) is not PageDTO or len(page.records) != min(page.total, 100 - len(result)):
                raise ValidationError(code='training.repository.invalid_state')
            result.extend(ManagedRepositoryOperation.from_record(row) for row in page.records)
        return tuple(result)

    def rearm_candidates(self, *, now: datetime, min_age_seconds: int = 300, max_generation: int = 5) -> tuple[ManagedRepositoryOperation, ...]:
        """返回可自动复活的失败操作：只限代码平台不可用这类瞬时原因。

        `error_code` 在数据层做服务端过滤，避免固定取 20 条 oldest 失败记录后再
        内存筛掉——那会让排在后面的可复活记录永远轮不到（永久失败记录会一直
        占据首页）。权限、项目归档、存储额度等失败需要人工处理，不能被周期
        任务覆盖；代次上限避免平台长期不可用时无限重试。
        """
        now = instant(now)
        if type(min_age_seconds) is not int or min_age_seconds < 0:
            raise ValidationError(code='training.repository.invalid_state')
        if type(max_generation) is not int or not 1 <= max_generation <= 63:
            raise ValidationError(code='training.repository.invalid_state')
        page = self._data.repository('ManagedCodeRepositoryOperation').list(DataQuery(
            filters=(
                DataFilter('state', 'eq', 'failed'),
                DataFilter('error_code', 'eq', 'provider_unavailable'),
                DataFilter('generation', 'lt', max_generation),
                DataFilter('updated_at', 'lte', now - timedelta(seconds=min_age_seconds)),
            ),
            ordering=(DataSort('updated_at'), DataSort('id')), page_size=20,
        ))
        if type(page) is not PageDTO or len(page.records) != min(page.total, 20):
            raise ValidationError(code='training.repository.invalid_state')
        return tuple(ManagedRepositoryOperation.from_record(row) for row in page.records)

    def by_project(self, project_id: str) -> ManagedRepositoryOperation | None:
        """按项目读取唯一的自动开通操作记录（无论状态）。

        自动开通对每个项目只产生一条操作；这里绕开幂等键（键内含请求人），
        用于「项目是否已有过开通记录」的判定与改名后的幂等纠解。
        """
        rows = self._data.repository('ManagedCodeRepositoryOperation').list(DataQuery(
            filters=(DataFilter('project_id', 'eq', canonical_id(project_id)),),
            ordering=(DataSort('created_at'), DataSort('id')),
            page_size=1,
        ))
        if type(rows) is not PageDTO or len(rows.records) != min(rows.total, 1):
            raise ValidationError(code='training.repository.invalid_state')
        return ManagedRepositoryOperation.from_record(rows.records[0]) if rows.records else None

    def request(self, request: ManagedRepositoryCreate) -> tuple[ManagedRepositoryOperation, bool]:
        """幂等请求开通：同幂等键同内容重放返回已有记录。

        Args:
            request: 开通请求。

        Returns:
            (操作记录, 是否本次新建) 元组。

        Raises:
            Conflict: 幂等键内容不一致、同 slug 重名或并发冲突。
        """
        if type(request) is not ManagedRepositoryCreate:
            raise TypeError('managed repository request is invalid')
        try:
            return self._request_atomic(request)
        except PluginConflictError as error:
            repository = self._data.repository('ManagedCodeRepositoryOperation')
            key = _key('managed-repository-request', request.project_id, request.user_id, request.idempotency_key)
            row = _one(repository, [DataFilter('idempotency_key', 'eq', key)])
            if row is not None:
                record = ManagedRepositoryOperation.from_record(row)
                if (record.project_id, record.requested_by_user_id, record.name, record.description) == (request.project_id, request.user_id, request.name, request.description):
                    return record, False
                raise Conflict(code='training.repository.idempotency_conflict') from error
            duplicate = _one(repository, [DataFilter('project_id', 'eq', request.project_id), DataFilter('repository_slug', 'eq', request.name.lower())])
            raise Conflict(code='training.repository.name_conflict' if duplicate is not None else 'training.repository.request_conflict') from error

    def _request_atomic(self, request: ManagedRepositoryCreate) -> tuple[ManagedRepositoryOperation, bool]:
        """事务内原子创建 queued 操作记录并写请求审计事件。"""
        if type(request) is not ManagedRepositoryCreate:
            raise TypeError('managed repository request is invalid')
        key = _key('managed-repository-request', request.project_id, request.user_id, request.idempotency_key)
        with self._data.transaction() as transaction:
            self._project(transaction, request.project_id)
            repository = transaction.repository('ManagedCodeRepositoryOperation')
            replay = _one(repository, [DataFilter('idempotency_key', 'eq', key)])
            if replay is not None:
                record = ManagedRepositoryOperation.from_record(replay)
                if (record.project_id, record.requested_by_user_id, record.name, record.description) != (request.project_id, request.user_id, request.name, request.description):
                    raise Conflict(code='training.repository.idempotency_conflict')
                return record, False
            duplicate = _one(repository, [DataFilter('project_id', 'eq', request.project_id), DataFilter('repository_slug', 'eq', request.name.lower())])
            if duplicate is not None:
                raise Conflict(code='training.repository.name_conflict')
            record = repository.create(CreateRecord({'project_id': request.project_id, 'repository_id': str(uuid.uuid5(uuid.NAMESPACE_URL, key)),
                'repository_name': request.name, 'repository_slug': request.name.lower(), 'description': request.description,
                'requested_by_user_id': request.user_id, 'execution_user_id': request.user_id, 'state': 'queued',
                'attempts': 0, 'error_code': '', 'remote_json': {}}), idempotency_key=key)
            result = ManagedRepositoryOperation.from_record(record)
            self._event(transaction, result, 'training.code_repository.requested')
            return result, True

    def claim(self, operation_id: str, *, generation: int, now: datetime) -> ManagedRepositoryOperation | None:
        """认领操作进入 running/syncing；终态、代次不符或尝试耗尽时返回 None。"""
        now = instant(now)
        positive(generation)
        with self._data.transaction() as transaction:
            repository = transaction.repository('ManagedCodeRepositoryOperation')
            row = repository.get(key=RecordKey(canonical_id(operation_id)))
            if row is None:
                raise NotFound(code='training.repository.operation_not_found')
            record = ManagedRepositoryOperation.from_record(row)
            if record.state in {'completed', 'failed'} or record.generation != generation:
                return None
            if record.state in {'running', 'syncing'} and record.updated_at > now - timedelta(minutes=5):
                return None
            if record.attempts >= 100:
                self._retire_provisioning_repository(transaction, record)
                changed = repository.update(row.key, UpdateRecord({'state': 'failed', 'error_code': 'retry_exhausted'}), expected_version=row.version)
                self._event(transaction, ManagedRepositoryOperation.from_record(changed), 'training.code_repository.failed')
                return None
            changed = repository.update(row.key, UpdateRecord({'state': 'syncing' if record.remote is not None else 'running',
                'attempts': record.attempts + 1, 'error_code': ''}), expected_version=row.version)
            return ManagedRepositoryOperation.from_record(changed)

    @staticmethod
    def _current(repository, expected: ManagedRepositoryOperation):
        """校验操作仍处于 running/syncing 且与调用方持有版本一致，返回当前行。"""
        if type(expected) is not ManagedRepositoryOperation:
            raise ValidationError(code='training.repository.invalid_state')
        row = repository.get(key=RecordKey(expected.id))
        if row is None:
            raise NotFound(code='training.repository.operation_not_found')
        record = ManagedRepositoryOperation.from_record(row)
        if record.version != expected.version or record.project_id != expected.project_id or record.repository_id != expected.repository_id or record.execution_user_id != expected.execution_user_id or record.generation != expected.generation or record.state not in {'running', 'syncing'}:
            raise Conflict(code='training.repository.operation_changed')
        return row

    def record_remote(self, expected: ManagedRepositoryOperation, remote: ManagedRepositoryRemote) -> ManagedRepositoryOperation:
        """记录远端仓库开通结果：登记 CodeRepository 行并置操作为 syncing。"""
        if type(expected) is not ManagedRepositoryOperation or type(remote) is not ManagedRepositoryRemote or (remote.project_id, remote.repository_id) != (expected.project_id, expected.repository_id):
            raise ValidationError(code='training.repository.invalid_remote')
        with self._data.transaction() as transaction:
            operations = transaction.repository('ManagedCodeRepositoryOperation')
            self._project(transaction, expected.project_id)
            row = self._current(operations, expected)
            current = ManagedRepositoryOperation.from_record(row)
            if current.remote is not None:
                if current.remote != remote:
                    raise Conflict(code='training.repository.result_conflict')
                return current
            repositories = transaction.repository('CodeRepository')
            existing = _one(repositories, [DataFilter('external_id', 'eq', remote.repository_id)])
            values = {'external_id': remote.repository_id, 'project_id': remote.project_id, 'url': remote.url,
                'web_url': remote.web_url, 'default_branch': remote.default_branch, 'credential_ref': '',
                'webhook_secret_ref': '', 'status': 'provisioning', 'created_by_id': expected.requested_by_user_id}
            if existing is None:
                repositories.create(CreateRecord(values), idempotency_key=_key('managed-code-repository', remote.repository_id))
            elif any(existing.fields[field] != value for field, value in values.items()):
                raise Conflict(code='training.repository.result_conflict')
            changed = operations.update(row.key, UpdateRecord({'remote_json': remote.payload(), 'state': 'syncing'}), expected_version=row.version)
            result = ManagedRepositoryOperation.from_record(changed)
            self._event(transaction, result, 'training.code_repository.provisioned')
            return result

    def complete(self, expected: ManagedRepositoryOperation, *, membership_version: int) -> ManagedRepositoryOperation:
        """完成开通：激活仓库行、写回成员版本号并置操作为 completed。"""
        if type(expected) is not ManagedRepositoryOperation or expected.remote is None:
            raise ValidationError(code='training.repository.invalid_state')
        positive(membership_version)
        with self._data.transaction() as transaction:
            operations = transaction.repository('ManagedCodeRepositoryOperation')
            project = self._project(transaction, expected.project_id)
            latest = operations.get(key=RecordKey(expected.id))
            if latest is not None:
                current = ManagedRepositoryOperation.from_record(latest)
                if current.state == 'completed':
                    if (current.project_id, current.repository_id, current.remote) != (expected.project_id, expected.repository_id, expected.remote):
                        raise Conflict(code='training.repository.result_conflict')
                    return current
            row = self._current(operations, expected)
            if project.fields['membership_version'] != membership_version:
                raise Conflict(code='training.repository.membership_changed')
            transaction.repository('Project').update(project.key, UpdateRecord({'membership_version': membership_version}), expected_version=project.version)
            repositories = transaction.repository('CodeRepository')
            repository = _one(repositories, [DataFilter('external_id', 'eq', expected.repository_id)])
            if repository is None or repository.fields['project_id'] != expected.project_id or repository.fields['status'] not in _ACTIVATABLE_STATUSES:
                raise Conflict(code='training.repository.result_conflict')
            repositories.update(repository.key, UpdateRecord({'status': 'active'}), expected_version=repository.version)
            result = ManagedRepositoryOperation.from_record(operations.update(row.key, UpdateRecord({'state': 'completed'}), expected_version=row.version))
            self._event(transaction, result, 'training.code_repository.ready')
            return result

    def requeue(self, expected: ManagedRepositoryOperation) -> ManagedRepositoryOperation:
        """把 running/syncing 的操作重新排回 queued。"""
        with self._data.transaction() as transaction:
            repository = transaction.repository('ManagedCodeRepositoryOperation')
            row = self._current(repository, expected)
            return ManagedRepositoryOperation.from_record(repository.update(row.key, UpdateRecord({'state': 'queued'}), expected_version=row.version))

    def fail(self, expected: ManagedRepositoryOperation, *, code: str) -> ManagedRepositoryOperation:
        """把操作置为 failed 并写失败审计事件；error code 限定白名单。"""
        if code not in {'permission_denied', 'provider_unavailable', 'provisioning_failed', 'retry_exhausted', 'project_unavailable', 'storage_limit'}:
            raise ValidationError(code='training.repository.invalid_state')
        with self._data.transaction() as transaction:
            repository = transaction.repository('ManagedCodeRepositoryOperation')
            row = self._current(repository, expected)
            # 失败必须收敛仓库行：record_remote 可能已写下 provisioning 行，
            # 留着它前端会永久显示「正在创建仓库」且无法区分失败。
            self._retire_provisioning_repository(transaction, expected)
            result = ManagedRepositoryOperation.from_record(repository.update(row.key,
                UpdateRecord({'state': 'failed', 'error_code': code}), expected_version=row.version))
            self._event(transaction, result, 'training.code_repository.failed')
            return result

    @staticmethod
    def _retire_provisioning_repository(transaction, expected: ManagedRepositoryOperation) -> None:
        """把本操作遗留的 provisioning 仓库行标为 `provisioning_failed`。

        不删除是为了保留可审计事实。这里刻意**不复用** `archived`：
        `archived` 表示用户显式归档的结论态，自动重建会跳过它；而本方法
        处理的是开通失败留下的中间行，后续 rearm/retry 复活时必须能把它
        重新推成 `active`，否则一次 Gitea 抖动就会让该项目的自动开通永久
        失效（`complete()` 只接受 `provisioning`）。
        """
        repositories = transaction.repository('CodeRepository')
        row = _one(repositories, [DataFilter('external_id', 'eq', expected.repository_id)])
        if row is None:
            return
        if row.fields['project_id'] != expected.project_id or row.fields['status'] != 'provisioning':
            return
        repositories.update(
            row.key,
            UpdateRecord({'status': _PROVISIONING_FAILED_STATUS}),
            expected_version=row.version,
        )

    def retry(self, operation_id: str, *, user_id: int, expected_version: int) -> ManagedRepositoryOperation:
        """人工重试失败操作：递增代次、清零尝试次数并排回 queued。"""
        positive(user_id)
        positive(expected_version)
        with self._data.transaction() as transaction:
            repository = transaction.repository('ManagedCodeRepositoryOperation')
            row = repository.get(key=RecordKey(canonical_id(operation_id)))
            if row is None:
                raise NotFound(code='training.repository.operation_not_found')
            current = ManagedRepositoryOperation.from_record(row)
            self._project(transaction, current.project_id)
            if current.version != expected_version or current.state != 'failed' or current.generation >= 2**63 - 1:
                raise Conflict(code='training.repository.operation_changed')
            changed = repository.update(row.key, UpdateRecord({'execution_user_id': user_id,
                'generation': current.generation + 1, 'state': 'queued', 'attempts': 0, 'error_code': ''}), expected_version=row.version)
            result = ManagedRepositoryOperation.from_record(changed)
            self._event(transaction, result, 'training.code_repository.retry_requested')
            return result

    def retire_orphaned(self, operation_id: str, *, expected_version: int) -> ManagedRepositoryOperation | None:
        """把项目已消失的失败行收敛为 `project_unavailable` 终态。

        rearm 候选集只选 `provider_unavailable`：项目被删除后指向它的失败行
        每轮都会被重选，`retry()` 对项目缺失抛 `NotFound`、对已归档抛
        `Conflict`，都复活不了它。项目缺失会让整轮周期 reconcile 崩溃进
        死信直至熔断，已归档则让该行永远占据候选页。本方法在同一事务内
        复核项目确实缺失或已归档才收敛；项目仍在时抛 `Conflict` 放弃，
        交给正常 rearm 流程。行不删除，保留审计事实。

        Args:
            operation_id: 操作记录 ID。
            expected_version: 调用方最近读到的版本号，不一致抛 Conflict。

        Returns:
            收敛后的记录；行已不存在时返回 None。
        """
        positive(expected_version)
        with self._data.transaction() as transaction:
            repository = transaction.repository('ManagedCodeRepositoryOperation')
            row = repository.get(key=RecordKey(canonical_id(operation_id)))
            if row is None:
                return None
            current = ManagedRepositoryOperation.from_record(row)
            if current.state != 'failed' or current.version != expected_version:
                raise Conflict(code='training.repository.operation_changed')
            try:
                self._project(transaction, current.project_id)
            except NotFound:
                pass
            except Conflict:
                # 已归档项目同样不可复活，收敛到同一终态。
                pass
            else:
                raise Conflict(code='training.repository.operation_changed')
            result = ManagedRepositoryOperation.from_record(repository.update(row.key,
                UpdateRecord({'state': 'failed', 'error_code': 'project_unavailable'}), expected_version=row.version))
            self._event(transaction, result, 'training.code_repository.failed')
            return result
