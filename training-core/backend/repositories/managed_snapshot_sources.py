"""托管代码快照来源（SnapshotSource）的声明式持久化与状态机。"""

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from src.plugin_sdk.data import CreateRecord, DataFilter, DataPredicate, DataQuery, DataSort, RecordKey, UpdateRecord
from src.plugin_sdk.time import parse_datetime_value

from ..managed_repository_contracts import canonical_id, positive
from ..exceptions import Conflict


_FIELDS = ('project_id', 'repository_id', 'actor_user_id', 'expires_at', 'state', 'namespace', 'key',
    'claim_token', 'claim_id', 'claim_generation', 'grant_id', 'fingerprint', 'updated_at')


@dataclass(frozen=True, slots=True)
class SnapshotSource:
    """快照来源记录：对象存储位置、认领令牌与就绪回执。"""

    id: str
    project_id: str
    repository_id: str
    actor_user_id: int
    expires_at: datetime
    state: str
    namespace: str
    key: str
    claim_token: str = field(repr=False)
    claim_id: str | None
    claim_generation: int
    grant_id: str | None
    fingerprint: str
    version: int

    @classmethod
    def parse(cls, dto):
        """从 RecordDTO 解析并校验快照来源：字段集、状态机、认领与位置约束。"""
        values = dto.fields
        if set(values) != set(_FIELDS):
            raise ValueError('snapshot source fields are invalid')
        expiry = parse_datetime_value(values['expires_at'])
        if expiry is None or expiry.tzinfo is None or values['state'] not in {'preparing', 'ready', 'cleanup', 'completed'}:
            raise ValueError('snapshot source state is invalid')
        if type(values['claim_token']) is not str or len(values['claim_token']) > 256 or type(values['claim_generation']) is not int or values['claim_generation'] < 0:
            raise ValueError('snapshot source claim is invalid')
        if bool(values['claim_id']) != bool(values['claim_token']) or bool(values['claim_id']) != (values['claim_generation'] > 0):
            raise ValueError('snapshot source claim is incomplete')
        if values['state'] == 'ready' and (not values['claim_id'] or not values['grant_id'] or not values['fingerprint']):
            raise ValueError('snapshot source receipt is incomplete')
        project_id = canonical_id(values['project_id'])
        snapshot_id = canonical_id(str(dto.key.id))
        if values['namespace'] != f'project-{project_id}' or values['key'] != f'managed-snapshot-{snapshot_id}':
            raise ValueError('snapshot source location is invalid')
        return cls(snapshot_id, project_id, canonical_id(values['repository_id']), positive(values['actor_user_id']),
            expiry, values['state'], values['namespace'], values['key'], values['claim_token'],
            canonical_id(values['claim_id']) if values['claim_id'] else None, values['claim_generation'],
            canonical_id(values['grant_id']) if values['grant_id'] else None, values['fingerprint'], dto.version)


class ManagedSnapshotSources:
    """快照来源仓储：准备、就绪、清理与过期回收的状态流转。"""

    def __init__(self, data):
        """初始化仓储：注入数据 API。"""
        self.data = data

    def get(self, snapshot_id: str) -> SnapshotSource | None:
        """按主键读取快照来源；不存在返回 None。"""
        row = self.data.repository('ManagedSnapshotSource').get(key=RecordKey(canonical_id(snapshot_id)), select=_FIELDS)
        return SnapshotSource.parse(row) if row is not None else None

    @staticmethod
    def _audit(transaction, source: SnapshotSource) -> None:
        """写入来源变更审计 outbox 事件，幂等键含版本号与状态。"""
        transaction.repository('JobOutboxEvent').create(CreateRecord({
            'aggregate_id': source.id, 'project_id': source.project_id,
            'event_type': 'training.code_snapshot.source_changed', 'published': False,
            'payload_json': {'snapshot_id': source.id, 'project_id': source.project_id,
                'repository_id': source.repository_id, 'actor_user_id': source.actor_user_id, 'state': source.state},
        }), idempotency_key=f'snapshot-source:{source.id}:{source.version}:{source.state}')

    def prepare(self, snapshot, repository, *, now: datetime) -> SnapshotSource:
        """准备快照来源：首次创建 preparing 行（5 分钟有效期），并校验归属一致。"""
        with self.data.transaction() as transaction:
            records = transaction.repository('ManagedSnapshotSource')
            row = records.get(key=RecordKey(snapshot.id), select=_FIELDS)
            if row is None:
                expires = datetime.fromtimestamp(int(now.timestamp()) + 300, timezone.utc)
                row = records.create(CreateRecord({
                    'project_id': snapshot.project_id, 'repository_id': repository.external_id,
                    'actor_user_id': snapshot.created_by_id, 'expires_at': expires, 'state': 'preparing',
                    'namespace': f'project-{snapshot.project_id}', 'key': f'managed-snapshot-{snapshot.id}',
                    'claim_token': '', 'claim_id': None, 'claim_generation': 0, 'grant_id': None, 'fingerprint': '',
                }), key=RecordKey(snapshot.id), idempotency_key=f'managed-snapshot:{snapshot.id}', select=_FIELDS)
                self._audit(transaction, SnapshotSource.parse(row))
            result = SnapshotSource.parse(row)
            if (result.project_id, result.repository_id, result.actor_user_id) != (snapshot.project_id, repository.external_id, snapshot.created_by_id):
                raise Conflict(code='training.code_snapshot_failed')
            if result.state not in {'preparing', 'ready'} or result.expires_at <= now:
                raise Conflict(code='training.code_snapshot_failed')
            return result

    def ready(self, source: SnapshotSource, accepted, *, grant_id: str, fingerprint: str) -> SnapshotSource:
        """登记就绪回执：写入认领令牌、grant ID 与内容指纹并置 ready。"""
        with self.data.transaction() as transaction:
            records = transaction.repository('ManagedSnapshotSource')
            row = records.get(key=RecordKey(source.id), select=_FIELDS)
            current = SnapshotSource.parse(row)
            if current.state not in {'preparing', 'ready'} or (
                current.project_id, current.repository_id, current.actor_user_id, current.expires_at,
            ) != (source.project_id, source.repository_id, source.actor_user_id, source.expires_at):
                raise Conflict(code='training.code_snapshot_failed')
            if current.claim_id and (current.claim_id, current.claim_token, current.claim_generation, current.grant_id, current.fingerprint) != (
                accepted.claim_id, accepted.claim_token, accepted.claim_generation, grant_id, fingerprint,
            ):
                raise Conflict(code='training.code_snapshot_failed')
            if current.state == 'ready':
                return current
            if current.version != source.version:
                raise Conflict(code='training.code_snapshot_failed')
            changed = records.update(RecordKey(source.id), UpdateRecord({
                'state': 'ready', 'claim_token': accepted.claim_token, 'claim_id': accepted.claim_id,
                'claim_generation': accepted.claim_generation, 'grant_id': canonical_id(grant_id), 'fingerprint': fingerprint,
            }), expected_version=current.version, select=_FIELDS)
            result = SnapshotSource.parse(changed)
            self._audit(transaction, result)
            return result

    def cleanup(self, snapshot_id: str, *, snapshot_version: int | None = None) -> SnapshotSource | None:
        """进入 cleanup 状态；可选与 CodeSnapshot 版本联动校验并回写状态。"""
        snapshot_id = canonical_id(snapshot_id)
        if snapshot_version is not None:
            positive(snapshot_version)
        with self.data.transaction() as transaction:
            records = transaction.repository('ManagedSnapshotSource')
            row = records.get(key=RecordKey(snapshot_id), select=_FIELDS)
            current = SnapshotSource.parse(row) if row is not None else None
            if current is None or current.state in {'cleanup', 'completed'}:
                return current
            if snapshot_version is not None:
                snapshots = transaction.repository('CodeSnapshot')
                snapshot = snapshots.get(key=RecordKey(snapshot_id), select=('status', 'version'))
                if snapshot is not None:
                    if snapshot.fields['status'] == 'running' and snapshot.version != snapshot_version:
                        return None
                    snapshots.update(RecordKey(snapshot_id), UpdateRecord({'status': snapshot.fields['status']}),
                        expected_version=snapshot.version, select=('status', 'version'))
            changed = records.update(RecordKey(snapshot_id), UpdateRecord({'state': 'cleanup'}),
                expected_version=current.version, select=_FIELDS)
            result = SnapshotSource.parse(changed)
            self._audit(transaction, result)
            return result

    def update(self, source: SnapshotSource, *, state: str) -> SnapshotSource:
        """把来源推进到 cleanup 或 completed 终态，并写审计事件。"""
        if state not in {'cleanup', 'completed'}:
            raise ValueError('snapshot cleanup state is invalid')
        if source.state == 'completed':
            if state == 'completed':
                return source
            raise Conflict(code='training.code_snapshot_failed')
        if state == 'completed' and source.state != 'cleanup':
            raise Conflict(code='training.code_snapshot_failed')
        with self.data.transaction() as transaction:
            row = transaction.repository('ManagedSnapshotSource').update(RecordKey(source.id), UpdateRecord({'state': state}),
                expected_version=source.version, select=_FIELDS)
            result = SnapshotSource.parse(row)
            if source.state != state:
                self._audit(transaction, result)
            return result

    def due(self, now: datetime, *, limit: int = 100) -> tuple[SnapshotSource, ...]:
        """取待清理批次：cleanup 超 15 秒未推进，或 preparing/ready 已过期。"""
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError('snapshot cleanup batch size is invalid')
        page = self.data.repository('ManagedSnapshotSource').list(DataQuery(
            predicate=DataPredicate.any_of(
                DataPredicate.all_of(DataFilter('state', 'eq', 'cleanup'), DataFilter('updated_at', 'lte', now - timedelta(seconds=15))),
                DataPredicate.all_of(DataFilter('state', 'in', ('preparing', 'ready')), DataFilter('expires_at', 'lte', now)),
            ), ordering=(DataSort('updated_at'), DataSort('id')), page_size=limit, select=_FIELDS,
        ))
        return tuple(SnapshotSource.parse(row) for row in page.records)
