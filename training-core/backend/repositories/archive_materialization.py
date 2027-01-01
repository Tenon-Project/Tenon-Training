"""ExperimentArchive 归档物化的崩溃可恢复声明式数据工作流。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from src.plugin_sdk.data import (
    CreateRecord, DataClient, DataFilter, DataQuery, DataSort, PageDTO, RecordDTO,
    RecordKey, UpdateRecord,
)
from src.plugin_sdk.time import parse_datetime_value

from ..exceptions import Conflict, IDORError, NotFound, ValidationError
from ..reliable_log_keys import is_guarded_key, parse_reliable_log_key, PLATFORM_LOG_INTENT_EVENT
from .reliable_output_retention import ARCHIVE_INTENT_EVENT, validate_archive_intent, _key, _enqueue_tombstone, _rows
from ..models import JobState


_JOB_FIELDS = frozenset({
    "experiment_id", "project_id", "state", "reserved_gpu_hours", "actual_gpu_hours",
    "submitted_at", "started_at", "finished_at", "exit_code", "entrypoint",
    "env_preset_version_id", "repro_bundle_json",
})
_CLAIM_FIELDS = frozenset({
    "job_id", "experiment_id", "project_id", "state", "claimed_at", "bundle_object_key",
    "bundle_size_bytes", "bundle_sha256", "error_message", "version",
})
_ARCHIVE_FIELDS = frozenset({
    "experiment_id", "project_id", "job_id", "bundle_object_key", "bundle_size_bytes",
    "bundle_sha256", "summary_json", "archived_at",
})
_METRIC_FIELDS = frozenset({"step", "name", "value", "recorded_at"})
_LOG_FIELDS = frozenset({"object_key", "seq", "level", "byte_size"})


def _one(page: object, *, label: str) -> RecordDTO | None:
    """把分页响应收敛为至多一条记录。

    Raises:
        ValueError: 响应类型、总数或记录数不一致。
    """
    if type(page) is not PageDTO or page.total not in {0, 1} or len(page.records) != page.total:
        raise ValueError(f"{label} Host 响应无效")
    return page.records[0] if page.records else None


def _record(value: object, fields: frozenset[str], *, label: str, versioned: bool = False) -> RecordDTO:
    """校验记录字段集与（可选的）并发版本一致性。

    Raises:
        ValueError: 记录类型、字段集不符或并发版本不一致。
    """
    if type(value) is not RecordDTO or value.relations or set(value.fields) != fields:
        raise ValueError(f"{label} Host 返回字段无效")
    if versioned and (
        type(value.version) is not int or value.fields["version"] != value.version
    ):
        raise ValueError(f"{label} Host 并发版本无效")
    return value


def _time(value: object, *, label: str) -> datetime:
    """把时间取值解析为带时区的 datetime。

    Raises:
        ValueError: 无法解析或缺少时区信息。
    """
    parsed = value if type(value) is datetime else parse_datetime_value(value)
    if type(parsed) is not datetime or parsed.tzinfo is None:
        raise ValueError(f"{label} 无效")
    return parsed


@dataclass(frozen=True, slots=True)
class ArchiveJobSnapshot:
    """归档物化所需的最小任务快照。

    Attributes:
        id: 任务 ID。
        fields: 任务字段字典，键集合固定为 ``_JOB_FIELDS``。
    """

    id: str
    fields: dict[str, object]


@dataclass(frozen=True, slots=True)
class ArchiveMaterializationClaim:
    """一次归档物化声明的结果。

    Attributes:
        id: 声明记录 ID；无声明时为空。
        job: 关联的任务快照。
        version: 声明乐观锁版本号。
        state: 声明状态，running、completed、busy 或 failed。
        reused: 是否复用了已有声明或已完成归档。
        guarded: 是否属于受保护日志归档路径。
        capture_incomplete: 日志采集是否不完整。
    """

    id: str
    job: ArchiveJobSnapshot
    version: int
    state: str
    reused: bool
    guarded: bool = False
    capture_incomplete: bool = False


@dataclass(frozen=True, slots=True)
class ArchiveMetric:
    """归档用的训练指标点。

    Attributes:
        step: 步数。
        name: 指标名。
        value: 指标值。
        recorded_at: 记录时间。
    """

    step: int
    name: str
    value: object
    recorded_at: object


@dataclass(frozen=True, slots=True)
class ArchiveLogChunk:
    """归档用的日志分块引用。

    Attributes:
        id: 分块记录 ID。
        object_key: 日志对象键。
        seq: 全局序号。
        level: 日志等级。
        byte_size: 字节数。
        attempt_handle: 受保护路径下的执行尝试句柄，普通路径为空。
    """

    id: str
    object_key: str
    seq: int
    level: str
    byte_size: int = 0
    attempt_handle: str = ""


@dataclass(frozen=True, slots=True)
class ArchiveCommitResult:
    """归档提交结论。

    Attributes:
        archive_id: 归档记录 ID；未提交时为空。
        status: 提交后的声明状态。
        reused: 是否复用了已存在的归档。
        superseded: 声明是否已被替换而放弃提交。
    """

    archive_id: str
    status: str
    reused: bool
    superseded: bool


class ArchiveMaterializationRepository:
    """归档物化仓储：声明领取、有界读取、凭证校验与提交或放弃。"""

    __slots__ = ("__data",)

    def __init__(self, data: DataClient) -> None:
        """绑定插件声明式数据客户端。

        Raises:
            TypeError: 传入的不是精确的 ``DataClient``。
        """
        if type(data) is not DataClient:
            raise TypeError("data 必须是精确 DataClient")
        self.__data = data

    @staticmethod
    def _archive(repository, job_id: str) -> RecordDTO | None:
        """按任务 ID 读取已提交的归档记录。

        Raises:
            ValueError: 分页响应形状非法或字段集不符。
        """
        value = _one(repository.list(DataQuery(
            filters=(DataFilter("job_id", "eq", job_id),), page_size=1,
            select=tuple(sorted(_ARCHIVE_FIELDS)),
        )), label="ExperimentArchive materialization")
        return None if value is None else _record(value, _ARCHIVE_FIELDS, label="ExperimentArchive materialization")

    @staticmethod
    def _claim(repository, job_id: str) -> RecordDTO | None:
        """按任务 ID 读取归档物化声明记录。

        Raises:
            ValueError: 分页响应形状非法、字段集或并发版本不符。
        """
        value = _one(repository.list(DataQuery(
            filters=(DataFilter("job_id", "eq", job_id),), page_size=1,
            select=tuple(sorted(_CLAIM_FIELDS)),
        )), label="ExperimentArchiveClaim")
        return None if value is None else _record(
            value, _CLAIM_FIELDS, label="ExperimentArchiveClaim", versioned=True,
        )

    @staticmethod
    def _job(repository, job_id: str) -> ArchiveJobSnapshot:
        """读取任务快照并要求已终态结算。

        Raises:
            NotFound: 任务不存在。
            ValidationError: 任务尚未终态或未结算实际 GPU 时。
        """
        value = repository.get(key=RecordKey(job_id), select=tuple(sorted(_JOB_FIELDS)))
        if value is None:
            raise NotFound("训练任务不存在")
        record = _record(value, _JOB_FIELDS, label="TrainingJob archive")
        fields = dict(record.fields)
        if fields["state"] not in JobState.TERMINAL or fields["actual_gpu_hours"] is None:
            raise ValidationError("训练任务尚未终态结算")
        return ArchiveJobSnapshot(str(record.key.id), fields)

    @staticmethod
    def _guarded_ready(transaction,job_id):
        """判定任务的受保护日志是否已完整就绪。

        Args:
            transaction: 当前数据事务。
            job_id: 任务 ID。

        Returns:
            三元组 ``(guarded, ready, incomplete)``：是否走受保护归档路径、
            是否已就绪可归档、日志采集是否不完整。

        Raises:
            ValueError: 游标分页响应形状非法。
        """
        page=transaction.repository('TrainingReliableOutputCursor').list(DataQuery(
            filters=(DataFilter('job_id','eq',job_id),),page_size=100,
            select=('terminal_final_sequence','terminal_ack_sequence','next_sequence','capture_incomplete','old_last_seq')))
        if page.total>len(page.records):
            return True,False,True
        # 仅预处理失败的任务和仅采集的任务，即使没有正式进程游标，
        # 也可能存在受保护的平台日志。
        intents=_rows(transaction.repository('JobOutboxEvent'),(DataFilter('aggregate_id','eq',job_id),
            DataFilter('event_type','eq',PLATFORM_LOG_INTENT_EVENT)),('payload_json',),ordering=('id',))
        if any(not isinstance(row.fields['payload_json'],dict) or row.fields['payload_json'].get('state')!='committed'
                for row in intents):
            return True,False,True
        if not page.records:
            return bool(intents),True,False
        for row in page.records:
            final=row.fields['terminal_final_sequence']; count=row.fields['next_sequence']
            if type(final) is not int or final < -1 or row.fields['terminal_ack_sequence']!=final or count!=final+1:
                return True,False,True
            receipts=transaction.repository('TrainingReliableOutputReceipt'); filters=(DataFilter('cursor_id','eq',str(row.key.id)),)
            all_rows=receipts.list(DataQuery(filters=filters,page_size=1,select=('state',)))
            committed=receipts.list(DataQuery(filters=(*filters,DataFilter('state','eq','committed')),page_size=1,select=('state',)))
            boundary=row.fields.get('old_last_seq')
            old_count=count if boundary is None else boundary+1
            if type(old_count) is not int or not 0<=old_count<=count or all_rows.total!=old_count or committed.total!=old_count:
                return True,False,True
            # New batch receipts may be compacted immediately after terminal
            # ACK. Their body lives exclusively in business storage and is
            # not an input to the S3 archive bundle.
            if boundary is not None:
                from ..services.reliable_batches import BATCH_MODEL,FIELDS,_batch_record
                batch_repo=transaction.repository(BATCH_MODEL)
                batch_rows=_rows(batch_repo,filters,FIELDS,ordering=('first_seq','id'),page_size=200)
                last=boundary
                for batch in batch_rows:
                    meta=_batch_record(batch)
                    if meta[0]['state']!='committed' or batch.fields['first_seq']<=last or batch.fields['last_seq']>final:
                        return True,False,True
                    last=batch.fields['last_seq']
        return True,True,any(row.fields['capture_incomplete'] is True for row in page.records)

    @staticmethod
    def _lock_guarded_job(transaction,job):
        """复验任务归属与终态并借乐观锁写入固定任务行。

        Raises:
            NotFound: 任务已删除。
            IDORError: 项目、实验归属或终态不匹配。
        """
        repository=transaction.repository('TrainingJob')
        row=repository.get(key=RecordKey(job.id),select=('project_id','experiment_id','state'))
        if row is None:
            raise NotFound('训练任务已删除')
        if (str(row.fields['project_id'])!=str(job.fields['project_id']) or
                str(row.fields['experiment_id'])!=str(job.fields['experiment_id']) or row.fields['state'] not in JobState.TERMINAL):
            raise IDORError('可靠归档任务归属或终态不匹配')
        repository.update(row.key,UpdateRecord({'state':row.fields['state']}),expected_version=row.version,select=('state',))

    def claim(
        self, job_id: str, *, now: datetime, claim_timeout: timedelta,
    ) -> ArchiveMaterializationClaim:
        """领取或复用归档物化声明，超时未完成的声明可被抢占。

        Args:
            job_id: 任务 ID。
            now: 当前时间，必须带时区。
            claim_timeout: 声明有效期，介于 1 分钟到 1 小时之间。

        Returns:
            归档物化声明结果。

        Raises:
            ValidationError: 任务 ID、时间或超时参数非法。
        """
        if type(job_id) is not str or not job_id or len(job_id) > 64:
            raise ValidationError("job_id 无效")
        if type(now) is not datetime or now.tzinfo is None:
            raise ValidationError("now 必须包含时区")
        if type(claim_timeout) is not timedelta or not timedelta(minutes=1) <= claim_timeout <= timedelta(hours=1):
            raise ValidationError("claim_timeout 无效")
        with self.__data.transaction() as transaction:
            job = self._job(transaction.repository("TrainingJob"), job_id)
            guarded,ready,incomplete=self._guarded_ready(transaction,job_id)
            if guarded and not ready:
                return ArchiveMaterializationClaim('',job,0,'busy',True,True,incomplete)
            if guarded:
                self._lock_guarded_job(transaction,job)
            archive = self._archive(transaction.repository("ExperimentArchive"), job_id)
            claims = transaction.repository("ExperimentArchiveClaim")
            claim = self._claim(claims, job_id)
            if archive is not None:
                return ArchiveMaterializationClaim(
                    str(claim.key.id) if claim else "", job,
                    claim.version if claim else 0, "completed", True, guarded, incomplete,
                )
            if claim is None:
                created = claims.create(CreateRecord({
                    "job_id": job.id, "experiment_id": str(job.fields["experiment_id"]),
                    "project_id": str(job.fields["project_id"]), "state": "running",
                    "claimed_at": now, "bundle_object_key": "", "bundle_size_bytes": 0,
                    "bundle_sha256": "", "error_message": "",
                }), idempotency_key=f"archive-claim:{job.id}", select=tuple(sorted(_CLAIM_FIELDS)))
                claim = _record(created, _CLAIM_FIELDS, label="ExperimentArchiveClaim create", versioned=True)
                return ArchiveMaterializationClaim(str(claim.key.id), job, claim.version, "running", False, guarded, incomplete)
            if claim.fields["state"] == "completed":
                return ArchiveMaterializationClaim(str(claim.key.id), job, claim.version, "completed", True, guarded, incomplete)
            claimed_at = claim.fields["claimed_at"]
            if claim.fields["state"] == "running" and claimed_at is not None:
                if _time(claimed_at, label="ExperimentArchiveClaim.claimed_at") > now - claim_timeout:
                    return ArchiveMaterializationClaim(str(claim.key.id), job, claim.version, "busy", True, guarded, incomplete)
            updated = claims.update(
                RecordKey(claim.key.id), UpdateRecord({
                    "state": "running", "claimed_at": now, "error_message": "",
                }), expected_version=claim.version, select=tuple(sorted(_CLAIM_FIELDS)),
            )
            updated = _record(updated, _CLAIM_FIELDS, label="ExperimentArchiveClaim reclaim", versioned=True)
            return ArchiveMaterializationClaim(str(updated.key.id), job, updated.version, "running", False, guarded, incomplete)

    def _paged(self, repository_name, job_id, fields, *, ordering, extra_filters=()):
        repository = self.__data.repository(repository_name)
        offset = 0
        total = None
        while True:
            number = offset // 500 + 1
            page = repository.list(DataQuery(
                filters=(DataFilter("job_id", "eq", job_id), *extra_filters),
                ordering=ordering, page=number, page_size=500, select=tuple(sorted(fields)),
            ))
            if type(page) is not PageDTO or page.page != number or page.page_size != 500:
                raise ValueError(f"{repository_name} archive 分页响应无效")
            if total is None:
                total = page.total
            if page.total != total or len(page.records) != min(500, total - offset):
                raise Conflict("归档记录范围变化或分页不完整")
            for item in page.records:
                yield _record(item, fields, label=f"{repository_name} archive")
            offset += len(page.records)
            if offset == total:
                return

    def metrics(self, job_id: str):
        for item in self._paged("TrainingJobMetric", job_id, _METRIC_FIELDS,
                                ordering=(DataSort("recorded_at"), DataSort("id"))):
            yield ArchiveMetric(
                step=int(item.fields["step"]), name=str(item.fields["name"]),
                value=item.fields["value"], recorded_at=item.fields["recorded_at"],
            )

    def log_chunks(self, job_id: str, *, guarded=False) -> tuple[ArchiveLogChunk, ...]:
        """读取归档所需日志分块，受保护路径额外并入历史迟到回执。

        Args:
            job_id: 任务 ID。
            guarded: 是否走受保护日志归档路径。

        Returns:
            日志分块元组。

        Raises:
            IDORError: 历史回执游标或日志对象归属不匹配。
            Conflict: 受保护路径日志数量超出有界读取上限。
        """
        records = self._paged("TrainingJobLogChunk",job_id,_LOG_FIELDS,
            ordering=(DataSort("seq"),DataSort("id")))
        result=[ArchiveLogChunk(id=str(item.key.id),object_key=str(item.fields['object_key']),
            seq=int(item.fields['seq']),level=str(item.fields['level'] or 'info'),byte_size=int(item.fields['byte_size']))
            for item in records if not str(item.fields['object_key']).startswith('business-log:')]
        if guarded:
            # 仅历史迟到回执缺少对应的 TrainingJobLogChunk 行。它们按执行尝试
            # 归入独立的归档文件，绝不把迟到的旧字节拼接进当前 stdout/stderr。
            receipts=self._paged('TrainingReliableOutputReceipt',job_id,
                frozenset(('cursor_id','object_key','sequence','stream','byte_size')),
                ordering=(DataSort('sequence'),DataSort('id')),
                extra_filters=(DataFilter('history_only','eq',True),DataFilter('state','eq','committed')))
            per_cursor={}
            for row in receipts:
                c=str(row.fields['cursor_id'])
                if c not in per_cursor:
                    cursor=self.__data.repository('TrainingReliableOutputCursor').get(key=RecordKey(c),
                        select=('job_id','exec_handle_id'))
                    if cursor is None or str(cursor.fields['job_id'])!=job_id:
                        raise IDORError('历史归档回执游标归属不匹配')
                    per_cursor[c]=cursor.fields['exec_handle_id']
                handle=per_cursor[c]; key=row.fields['object_key']
                if key.startswith('business-log:'):
                    continue  # 正式正文由统一日志后端保存，不再复制进S3归档。
                j,h,l,_d,_o=parse_reliable_log_key(key)
                if (j,h,l)!=(job_id,handle,row.fields['stream']):
                    raise IDORError('历史归档日志对象归属不匹配')
                result.append(ArchiveLogChunk(str(row.key.id),key,int(row.fields['sequence']),l,
                    int(row.fields['byte_size']),handle))
        return tuple(result)

    @staticmethod
    def _checkpoints(data, claim):
        job = claim.job.id
        rows = _rows(data.repository('JobOutboxEvent'), (
            DataFilter('aggregate_id', 'eq', job), DataFilter('event_type', 'eq', ARCHIVE_INTENT_EVENT),
        ), ('idempotency_key', 'payload_json', 'project_id'))
        for row in rows:
            identity = row.fields['idempotency_key'] or ''
            if not identity.startswith('archive-checkpoint:'):
                continue
            payload = row.fields['payload_json']
            project = str(claim.job.fields['project_id'])
            validate_archive_intent(payload, job=job, project=project,
                                    experiment=str(claim.job.fields['experiment_id']))
            if str(row.fields['project_id']) != project or payload['claim_id'] != claim.id:
                raise IDORError('归档检查点归属不匹配')
            yield identity, row.key.id, payload

    def checkpoints(self, claim):
        return {key: payload for key, _, payload in self._checkpoints(self.__data, claim)}

    def reserve_guarded_write(self, claim, payload, *, checkpoint=None):
        """校验并持久化受保护归档的写入凭证。

        Args:
            claim: 归档物化声明，必须是受保护路径且版本一致。
            payload: 归档写入意图载荷。

        Raises:
            IDORError: 非受保护声明、意图与声明不匹配。
            Conflict: 声明已被替换。
        """
        if not claim.guarded:
            raise IDORError('普通归档不能写入保护日志归档')
        job,project,experiment=claim.job.id,str(claim.job.fields['project_id']),str(claim.job.fields['experiment_id'])
        validate_archive_intent(payload,job=job,project=project,experiment=experiment)
        if payload['claim_id']!=claim.id or payload['claim_version']!=claim.version:
            raise IDORError('可靠归档写入意图与实际声明不匹配')
        with self.__data.transaction() as transaction:
            self._lock_guarded_job(transaction,claim.job)
            current=self._claim(transaction.repository('ExperimentArchiveClaim'),job)
            if current is None or current.version!=claim.version or current.fields['state']!='running':
                raise Conflict('可靠归档声明已被替换')
            identity = _key('guarded-archive-intent', job, claim.id, claim.version)
            if checkpoint is not None:
                identity = _key('archive-checkpoint', job, claim.id, checkpoint)
            transaction.repository('JobOutboxEvent').create(CreateRecord({
                'aggregate_id':job,'project_id':project,'event_type':ARCHIVE_INTENT_EVENT,
                'payload_json':payload,'published':True,
            }),idempotency_key=identity,select=('event_type',))

    def abandon_guarded_write(self,claim,payload):
        """为被替换或失败的受保护归档写入精确墓碑。

        仅在该清单不是已提交归档时写入：此声明的延迟写入此后无法复活任何分片。

        Args:
            claim: 归档物化声明。
            payload: 归档写入意图载荷。

        Raises:
            IDORError: 销毁意图与原始写入凭证不符。
        """
        # 被替换或失败的归档可能已经写入部分不可变分片。
        # 仅当该清单不是已提交归档时才持久化精确墓碑；
        # 此后该声明的延迟写入无法复活任何分片。
        job,project,experiment=claim.job.id,str(claim.job.fields['project_id']),str(claim.job.fields['experiment_id'])
        manifest,parts=validate_archive_intent(payload,job=job,project=project,experiment=experiment)
        with self.__data.transaction() as transaction:
            if transaction.repository('TrainingJob').get(key=RecordKey(job),select=('state',)) is None:
                return  # 归属任务的删除流程已包含全部持久意图
            self._lock_guarded_job(transaction,claim.job)
            existing=self._archive(transaction.repository('ExperimentArchive'),job)
            if existing is not None and existing.fields['bundle_object_key']==manifest['key']:
                return
            outbox=transaction.repository('JobOutboxEvent')
            found=outbox.list(DataQuery(filters=(DataFilter('idempotency_key','eq',_key('guarded-archive-intent',job,claim.id,claim.version)),),
                page_size=1,select=('payload_json',)))
            if not found.records:
                return  # 未获准任何外部受保护写入
            intent=found.records[0]
            if intent.fields['payload_json']!=payload:
                raise IDORError('可靠归档销毁意图与原始写入凭证不符')
            for item in (*parts,manifest):
                _enqueue_tombstone(transaction,project=project,job=job,item={**item,'kind':'archive','source_id':str(intent.key.id)})

    def complete(
        self, claim: ArchiveMaterializationClaim, *, object_key: str, size_bytes: int,
        digest: str, summary: dict[str, object],
    ) -> ArchiveCommitResult:
        """提交归档：写入归档记录与完成事件，并把声明置为 completed。

        Args:
            claim: 归档物化声明。
            object_key: 归档包对象键。
            size_bytes: 归档包字节数。
            digest: 归档包 SHA-256。
            summary: 归档摘要。

        Returns:
            提交结论；已存在归档或声明被替换时返回相应标记。

        Raises:
            IDORError: 受保护路径对象键越界或与写入凭证不匹配。
            Conflict: 受保护路径缺少持久写入凭证。
        """
        with self.__data.transaction() as transaction:
            if claim.guarded:
                self._lock_guarded_job(transaction,claim.job)
                if not is_guarded_key(object_key):
                    raise IDORError('可靠日志归档禁止普通对象写入')
                intent=transaction.repository('JobOutboxEvent').list(DataQuery(filters=(DataFilter('idempotency_key','eq',
                    _key('guarded-archive-intent',claim.job.id,claim.id,claim.version)),),page_size=1,select=('payload_json',)))
                if len(intent.records)!=1:
                    raise Conflict('可靠归档缺少持久写入凭证')
                payload=intent.records[0].fields['payload_json']
                manifest,_parts=validate_archive_intent(payload,job=claim.job.id,project=str(claim.job.fields['project_id']),
                    experiment=str(claim.job.fields['experiment_id']))
                if (manifest['key'],payload['bundle_size'],payload['bundle_sha256'])!=(object_key,size_bytes,digest):
                    raise IDORError('可靠归档完成凭证与写入意图不匹配')
            claims = transaction.repository("ExperimentArchiveClaim")
            current = self._claim(claims, claim.job.id)
            archives = transaction.repository("ExperimentArchive")
            existing = self._archive(archives, claim.job.id)
            if existing is not None:
                return ArchiveCommitResult(str(existing.key.id), "completed", True, False)
            if current is None or current.version != claim.version or current.fields["state"] != "running":
                return ArchiveCommitResult("", str(current.fields["state"]) if current else "missing", False, True)
            if claim.guarded:
                for _, source, checkpoint in self._checkpoints(transaction, claim):
                    for item in checkpoint['objects']:
                        _enqueue_tombstone(transaction, project=str(claim.job.fields['project_id']),
                                           job=claim.job.id, item={**item, 'kind': 'archive', 'source_id': str(source)})
            archive = archives.create(CreateRecord({
                "experiment_id": str(claim.job.fields["experiment_id"]),
                "project_id": str(claim.job.fields["project_id"]), "job_id": claim.job.id,
                "bundle_object_key": object_key, "bundle_size_bytes": size_bytes,
                "bundle_sha256": digest, "summary_json": summary,
            }), idempotency_key=f"archive:{claim.job.id}", select=tuple(sorted(_ARCHIVE_FIELDS)))
            archive = _record(archive, _ARCHIVE_FIELDS, label="ExperimentArchive complete")
            transaction.repository("JobOutboxEvent").create(CreateRecord({
                "aggregate_id": str(archive.key.id), "project_id": str(claim.job.fields["project_id"]),
                "event_type": "training.archive.completed", "payload_json": {
                    "archive_id": str(archive.key.id),
                    "experiment_id": str(claim.job.fields["experiment_id"]),
                    "job_id": claim.job.id, "bundle_object_key": object_key,
                    "bundle_size_bytes": size_bytes, "bundle_sha256": digest,
                }, "published": False,
            }), idempotency_key=f"archive-completed:{claim.job.id}", select=("event_type",))
            claims.update(
                RecordKey(current.key.id), UpdateRecord({
                    "state": "completed", "bundle_object_key": object_key,
                    "bundle_size_bytes": size_bytes, "bundle_sha256": digest, "error_message": "",
                }), expected_version=current.version, select=tuple(sorted(_CLAIM_FIELDS)),
            )
            return ArchiveCommitResult(str(archive.key.id), "completed", False, False)

    def fail(self, claim: ArchiveMaterializationClaim, *, error_message: str) -> None:
        """把仍在 running 的声明标记为 failed 并记录截断后的错误信息。"""
        with self.__data.transaction() as transaction:
            claims = transaction.repository("ExperimentArchiveClaim")
            current = self._claim(claims, claim.job.id)
            if current is None or current.version != claim.version or current.fields["state"] != "running":
                return
            claims.update(
                RecordKey(current.key.id), UpdateRecord({
                    "state": "failed", "error_message": str(error_message or "")[:500],
                }), expected_version=current.version, select=tuple(sorted(_CLAIM_FIELDS)),
            )

    def delete_log_rows(self, chunks: tuple[ArchiveLogChunk, ...]) -> None:
        """在单事务内删除已归档的日志分块元数据行。"""
        with self.__data.transaction() as transaction:
            repository = transaction.repository("TrainingJobLogChunk")
            for start in range(0, len(chunks), 500):
                repository.delete_many(tuple(RecordKey(chunk.id) for chunk in chunks[start:start + 500]))


__all__ = (
    "ArchiveCommitResult", "ArchiveJobSnapshot", "ArchiveLogChunk", "ArchiveMaterializationClaim",
    "ArchiveMaterializationRepository", "ArchiveMetric",
)
