"""SDK V3 日志摄取、存储与历史编排：分块入库、指标提取、历史读取与导出。"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import math
import re
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from src.plugin_sdk import Log
from src.plugin_sdk.data import DataClient, DataFilter, DataQuery, DataSort

from ..dtos import ActorContext
from ..exceptions import Conflict, IDORError, TrainingCoreError, ValidationError
from ..repositories.log_ingest import LogIngestRepository, LogMetricDraft
from ..repositories.project_access import ProjectAccessRepository
from .framework_log_metrics import parse_framework_metrics
from .job_log_export import MAX_LOG_EXPORT_BYTES
from ..reliable_log_keys import is_guarded_key, parse_guarded_log_key, parse_reliable_log_key, reliable_log_prefix, PLATFORM_LOG_INTENT_EVENT


MAX_LOG_CHUNK_READ_BYTES = 2 * 1024 * 1024
DEFAULT_LOG_HISTORY_BYTES = 4 * 1024 * 1024
MAX_LOG_HISTORY_BYTES = 8 * 1024 * 1024
MAX_LOG_HISTORY_CHUNKS = 1000
MAX_HOT_LOG_TEXT_BYTES = 256 * 1024
_HISTORY_READ_BATCH_SIZE = 64
_HISTORY_READ_BUDGET_SECONDS = 25.0


def encode_hot_log_text(data: bytes) -> str | None:
    """将短小且合法 UTF-8（无 NUL 字节）的日志块解码为可入库热正文；否则返回 None 走对象存储。"""
    if type(data) is not bytes or len(data) > MAX_HOT_LOG_TEXT_BYTES:
        return None
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return None
    if "\x00" in text:
        return None
    return text


def _verified_hot_log_bytes(
    content_text: object,
    *,
    expected_size: int,
    expected_digest: str | None,
) -> bytes | None:
    """校验数据库热正文与字节长度/SHA-256 一致性；不一致或缺失则返回 None 透明回退对象存储。"""
    if type(content_text) is not str:
        return None
    try:
        raw = content_text.encode("utf-8")
    except UnicodeEncodeError:
        return None
    if len(raw) != expected_size:
        return None
    if expected_digest is not None and hashlib.sha256(raw).hexdigest() != expected_digest:
        return None
    return raw
_FRAMEWORK_HISTORY_CHUNKS = 64
_FRAMEWORK_HISTORY_BYTES = MAX_LOG_CHUNK_READ_BYTES
_PREFIX = "plugin/training-core/"
_STREAMS = frozenset({"stdout", "stderr"})
_RESERVED = frozenset({
    "step", "global_step", "iteration", "iter", "i", "epoch", "e", "timestamp",
    "time", "ts", "wall_time", "metrics", "metric", "value", "event",
})
_EVENTS = frozenset({"step", "metric", "metrics", "train_step", "eval_step"})
_NAME = re.compile(r"[^A-Za-z0-9_.:/-]+")
_QUANT = Decimal("0.000001")
_MAX_ABS = Decimal("1000000000000")


def _stream(value: object) -> str:
    """归一化日志流名为 stdout/stderr；非法值返回空字符串。"""
    result = str(value or "").strip().lower()
    return result if result in _STREAMS else ""


def _history_stream(value: object) -> str:
    """归一化历史查询流名为 stdout/stderr/all；非法值返回空字符串。"""
    if type(value) is not str:
        return ''
    normalized = value.strip().lower()
    return normalized if normalized in {'stdout', 'stderr', 'all'} else ''


def _non_negative(value: object, *, default: int = 0) -> int:
    """把值转换为非负整数；bool、非法值或负数回退 default。"""
    if isinstance(value, bool):
        return default
    try:
        result = int(value)
    except (TypeError, ValueError):
        return default
    return result if result >= 0 else default


def _object_key(value: object) -> str:
    """归一化对象键并做安全校验（jobs/ 前缀、长度、路径穿越）；非法返回空串。"""
    key = str(value or "").strip()
    if key.startswith(_PREFIX):
        key = key[len(_PREFIX):]
    if (
        not key or len(key) > 500 or not key.startswith("jobs/")
        or key.startswith("/") or "\\" in key or "\0" in key
        or any(part == ".." for part in key.split("/"))
    ):
        return ""
    return key


def _line_count(data: bytes) -> int:
    """统计字节流行数；末行无换行符时也计一行。"""
    return 0 if not data else data.count(b"\n") + (0 if data.endswith(b"\n") else 1)


def _metric_value(value: object) -> Decimal | None:
    """把值量化为有限 Decimal（6 位小数）；bool、非有限值或超界返回 None。"""
    if isinstance(value, bool) or isinstance(value, float) and not math.isfinite(value):
        return None
    try:
        result = Decimal(str(value)).quantize(_QUANT, rounding=ROUND_HALF_UP)
    except (InvalidOperation, TypeError, ValueError):
        return None
    return result if result.is_finite() and abs(result) < _MAX_ABS else None


def _metric_name(value: object) -> str:
    """归一化指标名：非法字符替换为下划线、截断 100 字符并修剪边界符号。"""
    return _NAME.sub("_", str(value or "").strip())[:100].strip("._-:/")


def _metric_step(record: Mapping[str, object]) -> int:
    """按常见键名顺序提取步数；全部缺失时返回 0。"""
    for key in ("step", "global_step", "iteration", "iter", "i", "epoch"):
        if key in record:
            return _non_negative(record[key])
    return 0


def _record_metrics(record: Mapping[str, object]) -> tuple[LogMetricDraft, ...]:
    """从单条 JSON 记录提取指标草稿：支持嵌套 metrics、单指标对象或扁平键值。"""
    step = _metric_step(record)
    nested = record.get("metrics")
    if isinstance(nested, Mapping):
        items = nested.items()
    elif record.get("metric") not in (None, "") and "value" in record:
        items = ((record["metric"], record["value"]),)
    else:
        event = str(record.get("e") or record.get("event") or "").strip().lower()
        if event and event not in _EVENTS:
            return ()
        items = ((key, value) for key, value in record.items() if str(key) not in _RESERVED)
    result = []
    for raw_name, raw_value in items:
        name, value = _metric_name(raw_name), _metric_value(raw_value)
        if name and value is not None:
            result.append(LogMetricDraft(step, name, value))
    return tuple(result)


def _metrics(data: bytes, payload: Mapping[str, object]) -> tuple[LogMetricDraft, ...]:
    """从 stdout 字节流提取 JSON 行指标；无命中时回退 payload 的指标采样字段。"""
    result = []
    for line in data.decode("utf-8", errors="replace").splitlines():
        if not line.lstrip().startswith("{"):
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if type(record) is dict:
            result.extend(_record_metrics(record))
    if result:
        return tuple(result)
    raw = payload.get("metrics") or payload.get("metric_samples") or ()
    if isinstance(raw, Iterable) and not isinstance(raw, (str, bytes, Mapping)):
        for item in raw:
            if isinstance(item, Mapping):
                name, value = _metric_name(item.get("name") or item.get("metric")), _metric_value(item.get("value"))
                if name and value is not None:
                    result.append(LogMetricDraft(_non_negative(item.get("step")), name, value))
    return tuple(result)


@dataclass(frozen=True, slots=True)
class LogIngestDependencies:
    """日志摄取服务的外部依赖集合：对象存储读写删、实时推送、票据签发与可靠日志存储。"""

    storage_read: object
    storage_write: object
    storage_delete: object
    enqueue_observability: object
    push_log: object
    issue_ticket: object
    push_preparation_log: object | None = None
    immutable_write: object | None = None
    immutable_read: object | None = None
    publish_reliable_event: object | None = None
    publish_reliable_event_inline: object | None = None
    immutable_read_many: object | None = None
    business_commit_frame: object | None = None
    business_commit_batch: object | None = None
    business_commit_platform: object | None = None
    enqueue_metric_reconcile: object | None = None
    business_read_frame: object | None = None
    business_read_history: object | None = None
    business_read_export_range: object | None = None
    business_export_fence: object | None = None
    push_reliable_log: object | None = None

    def __post_init__(self) -> None:
        """校验全部必需依赖可调用；可选依赖非 None 时也必须可调用。"""
        if not all(callable(value) for value in (
            self.storage_read, self.storage_write, self.storage_delete, self.enqueue_observability,
            self.push_log, self.issue_ticket,
        )):
            raise TypeError("LogIngestDependencies 必须全部可调用")
        if self.push_preparation_log is not None and not callable(self.push_preparation_log):
            raise TypeError("准备日志推送依赖必须可调用")
        if any(value is not None and not callable(value) for value in (self.immutable_write,self.immutable_read,self.publish_reliable_event,self.publish_reliable_event_inline,self.immutable_read_many,self.business_commit_frame,self.business_commit_batch,self.business_commit_platform,self.enqueue_metric_reconcile,self.business_read_frame,self.business_read_history,self.business_read_export_range,self.business_export_fence,self.push_reliable_log)):
            raise TypeError("可靠日志保护存储依赖必须可调用")


class LogIngestV3Service:
    """日志摄取 V3 服务：分块入库、指标提取、历史读取、导出与可靠日志转发。"""

    __slots__ = ("__data", "__auth", "__dependencies", "__repository")

    def __init__(self, data: DataClient, dependencies: LogIngestDependencies) -> None:
        """绑定数据客户端、依赖集合并构造仓储与项目访问组件。"""
        if type(data) is not DataClient or type(dependencies) is not LogIngestDependencies:
            raise TypeError("LogIngestV3Service 依赖无效")
        self.__data = data
        self.__repository = LogIngestRepository(data)
        self.__auth = ProjectAccessRepository(data)
        self.__dependencies = dependencies

    def store_reliable_frame(self, frame) -> dict[str, object]:
        """转发可靠日志帧到 ReliableLogStore 存储。"""
        from .reliable_logs import ReliableLogStore
        return ReliableLogStore(self.__data, self.__repository, self.__dependencies).store(frame)

    def store_reliable_batch(self, frames) -> dict:
        from .reliable_logs import ReliableLogStore
        return ReliableLogStore(self.__data,self.__repository,self.__dependencies).store_batch(frames)

    def push_reliable_batch(self,record,*,inline_payloads=None):
        from .reliable_batches import push_committed_batch
        from .reliable_logs import ReliableLogStore
        return push_committed_batch(ReliableLogStore(self.__data,self.__repository,self.__dependencies),record,inline_payloads)

    def open_reliable_output(self, scope) -> dict:
        """打开（或创建）可靠输出采集作用域。"""
        from .reliable_logs import ReliableLogStore
        return ReliableLogStore(self.__data, self.__repository, self.__dependencies).open(scope)

    def existing_reliable_output_scope(self,scope,*,actor_user_id,project_id,project_ids) -> dict:
        """读取已存在的可靠输出作用域并校验调用方归属。"""
        from .reliable_logs import ReliableLogStore
        return ReliableLogStore(self.__data,self.__repository,self.__dependencies).existing_open_scope(scope,
            actor_user_id=actor_user_id,project_id=project_id,project_ids=project_ids)

    def reliable_output_scope(self,scope) -> dict:
        """解析可靠输出作用域的当前状态描述。"""
        from .reliable_logs import ReliableLogStore
        return ReliableLogStore(self.__data,self.__repository,self.__dependencies).output_scope(scope)

    def seal_reliable_output(self, scope, final_sequence, capture_incomplete, ack_sequence=None, *, allow_create=False, no_capture=False, late_ack=False) -> dict:
        """封存可靠输出采集：确认最终序号、捕获完整性与迟到 ACK。"""
        from .reliable_logs import ReliableLogStore
        return ReliableLogStore(self.__data,self.__repository,self.__dependencies).seal(scope,final_sequence,capture_incomplete,ack_sequence,allow_create=False,no_capture=no_capture,late_ack=late_ack)

    def push_reliable_receipt(self, receipt_id: str, *, raw_bytes: bytes | None = None) -> None:
        """把可靠日志回执推送到实时通道；可携带原始字节。"""
        from .reliable_logs import ReliableLogStore
        ReliableLogStore(self.__data, self.__repository, self.__dependencies).push_receipt(
            receipt_id, raw_bytes=raw_bytes,
        )

    def _reject_legacy_if_reliable(self,job_id):
        """任务已使用可靠正式输出后，拒绝任何降级为旧版非保护写入的重试。"""
        # Once a job has used reliable formal output, it cannot silently
        # downgrade any retry to unguarded formal writes. Old committed logs
        # remain readable; known old reliable frames use exact receipt replay.
        page=self.__data.repository('TrainingReliableOutputCursor').list(DataQuery(filters=(
            DataFilter('job_id','eq',job_id),),page_size=1,select=('job_id',)))
        intents=self.__data.repository('JobOutboxEvent').list(DataQuery(filters=(
            DataFilter('aggregate_id','eq',job_id),DataFilter('event_type','eq',PLATFORM_LOG_INTENT_EVENT)),
            page_size=1,select=('event_type',)))
        if page.total or page.records or intents.total or intents.records:
            raise Conflict('可靠日志采集已启用，禁止旧版非保护正式日志写入')

    def ingest_event(self, event_or_payload: object) -> dict[str, object]:
        """摄取日志事件：解包载荷、校验字段、读取对象存储分块后持久化。"""
        payload = event_or_payload
        if type(payload) is dict and type(payload.get("data")) is dict:
            payload = payload["data"]
        if type(payload) is not dict:
            return {"created": False, "metrics_created": 0, "reason": "invalid_payload"}
        job_id = str(payload.get("job_id") or "").strip()
        level = _stream(payload.get("stream") or payload.get("level"))
        key = _object_key(payload.get("s3_key") or payload.get("object_key"))
        if not job_id or not level or not key:
            return {"created": False, "metrics_created": 0, "reason": "missing_or_invalid_payload"}
        self._reject_legacy_if_reliable(job_id)
        try:
            data = bytes(self.__dependencies.storage_read(key, MAX_LOG_CHUNK_READ_BYTES) or b"")
        except Exception:
            data = b""
        return self._persist(job_id, level, key, data, payload)

    def _persist(
        self,
        job_id: str,
        level: str,
        key: str,
        data: bytes,
        payload: Mapping[str, object],
        *,
        notify_telemetry: bool = True,
    ) -> dict[str, object]:
        """持久化日志分块：入库、提取 stdout 指标、入队观测并推送遥测 SSE。"""
        byte_size = _non_negative(payload.get("byte_size"), default=len(data)) or len(data)
        lines = _non_negative(payload.get("lines_count"), default=_line_count(data)) or _line_count(data)
        result = self.__repository.ingest(
            job_id=job_id, object_key=key, byte_size=byte_size, lines_count=lines,
            level=level, metrics=_metrics(data, payload) if level == "stdout" else (),
            content_text=encode_hot_log_text(data) if len(data) == byte_size else None,
        )
        if result.created:
            self.__dependencies.enqueue_observability(job_id, "runner.log_chunk")
        if notify_telemetry and int(result.metrics_created or 0) > 0:
            try:
                from .job_telemetry_stream import publish_job_telemetry_update
                publish_job_telemetry_update(str(job_id), kind="job_metric")
            except Exception as exc:
                Log.debug(f"[training-core/log-ingest] 遥测 SSE 推送跳过: {type(exc).__name__}")
        return {
            "created": result.created, "metrics_created": result.metrics_created,
            "log_chunk_id": result.chunk_id, "seq": result.seq,
        }

    def _read_log_chunk(self, row, *, job_id: str | None = None) -> bytes:
        """读取日志分块字节：受保护键走不可变存储并校验摘要，其余走对象存储。"""
        if row.object_key.startswith('business-log:'):
            if self.__dependencies.business_read_frame is None:
                raise Conflict('业务日志存储不可用')
            if not job_id:
                raise Conflict('业务日志读取缺少已授权任务身份')
            info=self.__dependencies.business_read_frame(job_id,row.object_key)
            data=info.get('body')
            if (type(data) is not bytes or len(data)!=row.byte_size or info.get('stream')!=row.level
                    or hashlib.sha256(data).hexdigest()!=info.get('digest')):
                raise Conflict('业务日志引用校验失败')
            return data
        if is_guarded_key(row.object_key):
            if self.__dependencies.immutable_read is None:
                raise Conflict('可靠日志保护存储不可用')
            _job,_handle,_source,_stream,digest,_offset = parse_guarded_log_key(row.object_key)
            data = self.__dependencies.immutable_read(row.object_key,digest,row.byte_size)
            if type(data) is not bytes or len(data)!=row.byte_size or hashlib.sha256(data).hexdigest()!=digest:
                raise Conflict('可靠日志对象校验失败')
            return data
        return bytes(self.__dependencies.storage_read(row.object_key,MAX_LOG_CHUNK_READ_BYTES) or b'')

    def _framework_observations(self, job_id: str, exec_handle_id: str, *, min_anchor: int = 0):
        """重组有界的不可变日志分块；绝不跨缺口或跨执行拼接。"""
        candidates, _ = self.__repository.history(
            job_id, level="stdout", limit=_FRAMEWORK_HISTORY_CHUNKS, exec_handle_id=exec_handle_id,
        )
        chunks = []
        budget = _FRAMEWORK_HISTORY_BYTES
        legacy = f"jobs/{job_id}/executions/{exec_handle_id}/logs/stdout/"
        protected = reliable_log_prefix(job_id,exec_handle_id,'stdout')
        # A guarded execution is authoritative if present; never splice any
        # overlapping legacy chunks into the exact reliable source stream.
        prefix = protected if any(row.object_key.startswith(protected) for row in candidates) else legacy
        for row in candidates[:_FRAMEWORK_HISTORY_CHUNKS]:
            if not row.object_key.startswith(prefix):
                continue
            match = re.fullmatch(r"[0-9a-f]{64}/([0-9]{20})\.bin",row.object_key[len(prefix):])
            if not match:
                continue
            if row.byte_size > MAX_LOG_CHUNK_READ_BYTES or row.byte_size > budget:
                break
            try:
                payload = self._read_log_chunk(row)
            except Exception:
                continue
            if (len(payload)!=row.byte_size or not payload or hashlib.sha256(payload).hexdigest()
                    !=row.object_key[len(prefix):].split('/')[0]):
                continue
            chunks.append((int(match.group(1)),payload))
            budget -= len(payload)
        # Contiguous byte ranges have one original stream offset. If there is
        # overlap or a missing segment, abandon that boundary instead of
        # fabricating a complete table or step.
        groups: list[tuple[int, bytearray]] = []
        for offset, payload in sorted(chunks):
            if groups and offset == groups[-1][0] + len(groups[-1][1]):
                groups[-1][1].extend(payload)
            elif groups and offset < groups[-1][0] + len(groups[-1][1]):
                continue
            else:
                groups.append((offset, bytearray(payload)))
        return tuple(
            observed.draft
            for offset, data in groups
            for observed in parse_framework_metrics(bytes(data), start_offset=offset)
            if observed.anchor > min_anchor
        )

    def preview_framework_metrics(self, actor: ActorContext, job_id: str, *, exec_handle_id: str):
        """只读预览已留存真实 runner 日志的有界框架指标。"""
        project_id, _ = self.__repository.job_identity(job_id)
        self._authorize(actor, project_id)
        if type(exec_handle_id) is not str or re.fullmatch(r"[A-Za-z0-9_-]{1,128}", exec_handle_id) is None:
            raise ValidationError("执行句柄非法")
        if exec_handle_id.startswith(("prep-", "collection-")):
            return ()
        return self._framework_observations(job_id, exec_handle_id)

    def backfill_framework_metrics(self, actor: ActorContext, job_id: str, *, exec_handle_id: str,
                                   runner_kind: str) -> int:
        """仅供显式维护回填指标；读取路径与外部 runner 永不调用。"""
        if not (actor.is_superuser or actor._is_service):
            raise IDORError("需要管理员权限回填训练日志指标")
        self.__repository.runner_identity(job_id, runner_kind=runner_kind, exec_handle_id=exec_handle_id)
        metrics = self.preview_framework_metrics(actor, job_id, exec_handle_id=exec_handle_id)
        return self.__repository.record_framework_metrics(job_id, exec_handle_id, metrics)

    def store(self, job_id: str, *, stream: str, offset: int, data_base64: str, exec_handle_id: str, runner_kind: str,
              preparation: bool = False) -> dict[str, object]:
        """存储 runner 日志分块：校验流/偏移/Base64，写对象存储并持久化索引。

        准备日志通过持久意图写入统一业务日志存储；正式日志由独立可靠帧协议处理。
        """
        if type(preparation) is not bool:
            raise ValidationError("preparation 必须为布尔值")
        level = _stream(stream)
        normalized_offset = offset
        if not level or type(offset) is not int or not 0 <= offset <= 2**63 - 1:
            raise ValidationError("stream 或 offset 非法")
        if type(data_base64) is not str or not data_base64:
            raise ValidationError("data_base64 必须是非空字符串")
        try:
            data = base64.b64decode(data_base64.encode("ascii"), validate=True)
        except (UnicodeEncodeError, binascii.Error, ValueError) as exc:
            raise ValidationError("data_base64 不是合法 Base64") from exc
        if not data or len(data) > MAX_LOG_CHUNK_READ_BYTES:
            raise ValidationError("日志分块为空或超过 2MiB")
        try:
            _project_id, owner_user_id = self.__repository.runner_identity(job_id, runner_kind=runner_kind, exec_handle_id=exec_handle_id)
        except IDORError:
            if (preparation and runner_kind == 'venv' and type(exec_handle_id) is str
                    and re.fullmatch(r'dispatch-[0-9a-f]{64}', exec_handle_id) is not None
                    and len(data) <= 2048 and offset <= 100_000_000):
                from src.plugin_sdk.runtime import get_caller_plugin_id, get_invocation_project_ids, get_node_action_origin
                origin = get_node_action_origin()
                if (get_caller_plugin_id() == 'training-runner-venv' and origin is not None
                        and origin[1] == 'plugin:training-runner-venv:output'):
                    from ..repositories.dispatch_ledger import is_compensated_preparation_origin
                    if is_compensated_preparation_origin(
                        self.__data, job_id=job_id, handle=exec_handle_id, runner_kind=runner_kind,
                        node_uuid=origin[0], project_ids=get_invocation_project_ids(),
                    ):
                        return {'stored': False, 'status': 'stale_compensated'}
            raise
        if type(exec_handle_id) is not str or re.fullmatch(r'[A-Za-z0-9_-]{1,128}', exec_handle_id) is None:
            raise ValidationError("执行句柄非法")
        storage_handle = exec_handle_id
        if preparation:
            if (runner_kind not in ("venv", "docker") or re.fullmatch(r'dispatch-[0-9a-f]{64}', exec_handle_id) is None
                    or len(data) > 2048 or offset > 100_000_000):
                raise ValidationError("准备日志执行身份或分块范围无效")
            from .guarded_platform_logs import GuardedPlatformLogStore
            return GuardedPlatformLogStore(self.__data,self.__repository,self.__dependencies).store(
                job_id=job_id,handle=exec_handle_id,runner_kind=runner_kind,source='prep',
                stream=level,offset=normalized_offset,body=data)
        self._reject_legacy_if_reliable(job_id)
        digest = hashlib.sha256(data).hexdigest()
        key = f"jobs/{job_id}/executions/{storage_handle}/logs/{level}/{digest}/{normalized_offset:020d}.bin"
        self.__dependencies.storage_write(key, data, "application/octet-stream")
        try:
            ingest = self._persist(
                job_id,
                level,
                key,
                data,
                {"byte_size": len(data), "lines_count": _line_count(data)},
                notify_telemetry=False,
            )
        except Conflict:
            self.__dependencies.storage_delete(key)
            raise
        if not preparation or ingest["created"]:
            push = self.__dependencies.push_preparation_log if preparation and self.__dependencies.push_preparation_log else self.__dependencies.push_log
            push(job_id, owner_user_id, level, normalized_offset, data, int(ingest['seq']))
        # The structured SDK JSON path above is unchanged. Console frameworks
        # must use immutable real stdout, never synthetic preparation messages.
        # A replay safely repairs a crash between committing the chunk and its
        # derived metrics. No raw log data is copied into metric rows.
        if not preparation and level == "stdout":
            try:
                observed = self._framework_observations(job_id, exec_handle_id, min_anchor=normalized_offset)
                framework_count = self.__repository.record_framework_metrics(job_id, exec_handle_id, observed)
                ingest["metrics_created"] += framework_count
            except Exception as exc:
                # Derived observations must never interrupt durable raw logs or
                # the running job. Admin backfill can replay the original bytes.
                Log.warning(f"[training-core] framework metric projection deferred: {type(exc).__name__}")
        if int(ingest.get("metrics_created") or 0) > 0:
            try:
                from .job_telemetry_stream import publish_job_telemetry_update
                publish_job_telemetry_update(
                    str(job_id),
                    owner_user_id=int(owner_user_id or 0),
                    kind="job_metric",
                )
            except Exception as exc:
                Log.debug(f"[training-core/log-ingest] 遥测 SSE 推送跳过: {type(exc).__name__}")
        return {
            "object_key": key, "byte_size": len(data),
            "lines_count": _line_count(data), "ingest": ingest,
        }

    def store_collection_result(self, job_id: str, *, exec_handle_id: str, runner_kind: str,
                                event_id: str, lines: tuple[str, ...], failed: bool) -> dict[str, object]:
        """可信的 core 内部产物收集结果写入；偏移与进程日志分离。"""
        _project_id, owner_user_id = self.__repository.runner_identity(job_id, runner_kind=runner_kind, exec_handle_id=exec_handle_id)
        if not event_id or len(event_id) > 200 or len(lines) > 64:
            raise ValidationError("产物收集日志事件非法")
        data = ("\n".join(lines) + "\n").encode("utf-8")
        if not data or len(data) > 64 * 1024:
            raise ValidationError("产物收集日志超长")
        level = "stderr" if failed else "stdout"
        source = "collection-" + hashlib.sha256(f"{exec_handle_id}:{event_id}".encode()).hexdigest()
        from .guarded_platform_logs import GuardedPlatformLogStore
        return GuardedPlatformLogStore(self.__data,self.__repository,self.__dependencies).store(
            job_id=job_id,handle=exec_handle_id,runner_kind=runner_kind,source=source,
            stream=level,offset=0,body=data)['ingest']

    def push_platform_log(self,intent_id: str) -> None:
        """按意图 ID 推送受保护平台日志到实时通道。"""
        from .guarded_platform_logs import GuardedPlatformLogStore
        GuardedPlatformLogStore(self.__data,self.__repository,self.__dependencies).push(intent_id)

    def _authorize(self, actor: ActorContext, project_id: str) -> None:
        """校验 actor 是否为项目成员（超管/服务账号放行）。

        Raises:
            IDORError: 匿名用户或非项目成员。
        """
        if actor.is_superuser or actor._is_service:
            return
        if actor.is_anonymous or not self.__auth.is_member(project_id, user_id=actor.user_id):
            raise IDORError("无权读取任务日志")

    def _read_protected_batches(self, specs: list[tuple[str, str, int]]) -> list[bytes]:
        """在时间预算内分批批量读取受保护日志对象；失败统一抛 503。"""
        if not specs or self.__dependencies.immutable_read_many is None:
            return []
        import time
        deadline = time.monotonic() + _HISTORY_READ_BUDGET_SECONDS
        batch_payloads: list[bytes] = []
        try:
            for start in range(0, len(specs), _HISTORY_READ_BATCH_SIZE):
                remaining = deadline - time.monotonic()
                if remaining <= 0.1:
                    raise Conflict('历史日志读取超时')
                sub_specs = tuple(specs[start:start + _HISTORY_READ_BATCH_SIZE])
                chunk_batch = self.__dependencies.immutable_read_many(sub_specs, min(15.0, remaining))
                if type(chunk_batch) not in (list, tuple) or len(chunk_batch) != len(sub_specs):
                    raise Conflict('批量读取历史日志数量不匹配')
                batch_payloads.extend(chunk_batch)
        except Exception as exc:
            raise TrainingCoreError('历史日志暂不可用，请稍后重试', code='training.log_storage_unavailable', http_status=503) from exc
        return batch_payloads

    def _receipt_history(self,job_id,project_id,handle,stream,limit,max_bytes):
        """按执行回执读取可靠日志历史：校验游标归属、分页取回执并批量读对象。"""
        from .reliable_logs import ReliableLogStore, ReliableOutputScope
        if type(handle) is not str or re.fullmatch(r'[A-Za-z0-9_-]{1,128}',handle) is None:
            raise ValidationError('执行句柄非法')
        cursors=self.__data.repository('TrainingReliableOutputCursor').list(DataQuery(filters=(
            DataFilter('job_id','eq',job_id),DataFilter('project_id','eq',project_id),DataFilter('exec_handle_id','eq',handle)),
            page_size=2,select=('job_id','project_id','node_uuid','runner_kind','old_last_seq','next_sequence')))
        if cursors.total!=1 or len(cursors.records)!=1:
            raise IDORError('指定执行的可靠日志不存在或身份不唯一')
        cursor=cursors.records[0]
        binding=ReliableLogStore(self.__data,self.__repository,self.__dependencies).output_scope(
            ReliableOutputScope(job_id,handle,cursor.fields['node_uuid'],cursor.fields['runner_kind']))
        new_items=[];new_total=0;new_exact=True;new_truncated=False;coverage="complete";new_used=0
        boundary=cursor.fields.get('old_last_seq')
        if boundary is not None and cursor.fields['next_sequence']>boundary+1:
            try:
                if self.__dependencies.business_read_history is None:
                    raise Conflict("已确认批次历史读取不可用")
                found=self.__dependencies.business_read_history(job_id,handle,stream,limit,max_bytes)
                new_total=found['total'];new_exact=found['total_exact'];new_truncated=found['truncated'];coverage=found['coverage']
                for item in found['items']:
                    data=item['body']
                    new_used+=len(data)
                    new_items.append({'seq':item['seq'],'execution_seq':item['seq'],'offset':item['offset'],'stream':item['stream'],
                        'text':data.decode('utf-8','replace'),'byte_size':len(data),'preparation':False,
                        'preparation_kind':None,'available':True,'created_at':item['created_at'],
                        'history_only':item['history_only'],'exec_handle_id':handle,
                        **({'record_type':'gap','gap_size':item['gap_size']} if item['record_type']=='gap' else {})})
            except Exception as exc:
                raise TrainingCoreError('历史日志暂不可用，请稍后重试', code='training.log_storage_unavailable', http_status=503) from exc
        filters=(DataFilter('cursor_id','eq',str(cursor.key.id)),DataFilter('state','eq','committed'))
        if boundary is not None: filters+=(DataFilter('sequence','lt',boundary+1),)
        if stream!='all': filters+=(DataFilter('stream','eq',stream),)
        max_db_page = 500
        receipt_records = []
        seen_ids: set[str] = set()
        total_receipts = 0
        cursor_seq: int | None = None
        old_limit=0 if new_truncated else max(0,limit-len(new_items))
        while len(receipt_records) < old_limit or cursor_seq is None:
            page_size = min(max(1,old_limit-len(receipt_records)), max_db_page)
            scoped_filters = filters if cursor_seq is None else filters + (DataFilter('sequence', 'lt', cursor_seq),)
            page = self.__data.repository('TrainingReliableOutputReceipt').list(DataQuery(
                filters=scoped_filters,
                ordering=(DataSort('sequence','desc'),DataSort('id','desc')),
                page=1, page_size=page_size,
                select=('job_id','project_id','sequence','stream','stream_offset','byte_size','redacted_digest','object_key','history_only','created_at'),
            ))
            if cursor_seq is None:
                total_receipts = int(page.total)
            if not old_limit:break
            for row in page.records:
                row_id = str(row.key.id)
                sequence = int(row.fields['sequence'])
                if row_id in seen_ids or (cursor_seq is not None and sequence >= cursor_seq):
                    raise Conflict('可靠日志历史回执排序不一致')
                seen_ids.add(row_id)
                receipt_records.append(row)
                cursor_seq = sequence
            if len(page.records) < page_size:
                break

        planned = []
        protected_specs: list[tuple[str, str, int]] = []
        planned_bytes = new_used
        byte_truncated = False
        for row in receipt_records[:old_limit]:
            facts=row.fields
            if str(facts['job_id'])!=job_id or str(facts['project_id'])!=project_id:
                raise IDORError('可靠日志历史回执归属不匹配')
            try:
                if facts['object_key'].startswith('business-log:'):
                    from .reliable_logs import business_reference
                    if facts['object_key']!=business_reference(project_id,job_id,handle,facts['sequence']):
                        raise ValueError('business log reference mismatch')
                    j,h,l,d,o=(job_id,handle,facts['stream'],facts['redacted_digest'],facts['stream_offset'])
                else:
                    j,h,l,d,o=parse_reliable_log_key(facts['object_key'])
            except ValueError as exc:
                raise TrainingCoreError('历史日志对象身份无效', code='training.log_storage_unavailable', http_status=503) from exc
            if (j,h,l,d,o)!=(job_id,handle,facts['stream'],facts['redacted_digest'],facts['stream_offset']):
                raise IDORError('可靠日志历史对象身份不匹配')
            size=facts['byte_size']
            if type(size) is not int or not 0 <= size <= MAX_LOG_CHUNK_READ_BYTES:
                raise TrainingCoreError('历史日志分块超过读取上限', code='training.log_storage_unavailable', http_status=503)
            if (planned or new_items) and planned_bytes+size>max_bytes:
                byte_truncated=True;break
            if size>max_bytes:
                raise TrainingCoreError('历史日志分块超过读取上限', code='training.log_storage_unavailable', http_status=503)
            # An exact execution receipt is an audit read of the protected
            # object, not the live job preview cache. Verify its current
            # storage state so a missing/tombstoned object never returns 200.
            # Empty receipts deliberately have no object.
            hot_bytes = b'' if size == 0 else None
            needs_batch = hot_bytes is None and not facts["object_key"].startswith("business-log:") and self.__dependencies.immutable_read_many is not None
            if needs_batch:
                protected_specs.append((facts['object_key'], d, size))
            planned_bytes += size
            planned.append((facts, l, d, o, size, hot_bytes, needs_batch))

        batch_payloads = self._read_protected_batches(protected_specs)
        selected=[];used=0;batch_index=0
        for facts, l, d, o, size, hot_bytes, needs_batch in planned:
            try:
                if hot_bytes is not None:
                    data = hot_bytes
                elif needs_batch:
                    data = batch_payloads[batch_index]
                    batch_index += 1
                elif facts['object_key'].startswith('business-log:'):
                    info=self.__dependencies.business_read_frame(job_id,facts['object_key'])
                    data=info.get('body')
                else:
                    if self.__dependencies.immutable_read is None:
                        raise Conflict('可靠日志保护存储不可用')
                    data=self.__dependencies.immutable_read(facts['object_key'],d,size)
                if type(data) is not bytes or len(data)!=size or (size > 0 and hashlib.sha256(data).hexdigest()!=d):
                    raise Conflict('可靠日志历史对象校验失败')
            except Exception as exc:
                raise TrainingCoreError('历史日志暂不可用，请稍后重试', code='training.log_storage_unavailable', http_status=503) from exc
            used+=len(data)
            stamp=facts['created_at']
            selected.append({'seq':facts['sequence'],'execution_seq':facts['sequence'],'offset':o,'stream':l,'text':data.decode('utf-8','replace'),
                'byte_size':len(data),'preparation':False,'preparation_kind':None,'available':True,
                'created_at':stamp.isoformat() if isinstance(stamp,datetime) else str(stamp),'history_only':facts['history_only'],'exec_handle_id':handle})
        selected.reverse()
        selected.extend(reversed(new_items))
        total=total_receipts+new_total
        return {'job_id':job_id,'stream':stream,'exec_handle_id':handle,'history_only':binding['history_only'],
                'chunks':selected,'total_chunks':total,'total_chunks_exact':new_exact,'returned_chunks':len(selected),
                'returned_bytes':used+new_used,'coverage':coverage,
                'truncated':new_truncated or byte_truncated or total>len(selected)}

    def history(
        self, actor: ActorContext, job_id: str, *, stream: str = "stdout",
        limit: int = MAX_LOG_HISTORY_CHUNKS, max_bytes: int = DEFAULT_LOG_HISTORY_BYTES,
        exec_handle_id: str = "",
        before_seq: int | None = None, after_seq: int | None = None,
    ) -> dict[str, object]:
        """读取任务日志历史：校验参数与权限，热正文优先、受保护对象批量读取。"""
        level = _history_stream(stream)
        if not level or type(limit) is not int or not 1 <= limit <= MAX_LOG_HISTORY_CHUNKS:
            raise ValidationError("日志历史参数无效")
        if type(max_bytes) is not int or not MAX_LOG_CHUNK_READ_BYTES <= max_bytes <= MAX_LOG_HISTORY_BYTES:
            raise ValidationError("max_bytes 范围无效")
        if (before_seq is not None and (type(before_seq) is not int or not 0 <= before_seq <= 2**31-1)
                or after_seq is not None and (type(after_seq) is not int or not -1 <= after_seq <= 2**31-1)
                or before_seq is not None and after_seq is not None):
            raise ValidationError("日志历史游标无效")
        project_id, _owner = self.__repository.job_identity(job_id)
        self._authorize(actor, project_id)
        if exec_handle_id:
            if before_seq is not None or after_seq is not None:
                raise ValidationError("按执行回执读取日志不支持任务序号游标")
            return self._receipt_history(job_id,project_id,exec_handle_id,level,limit,max_bytes)
        candidates, total = self.__repository.history(job_id, level=level, limit=limit,
            project_id=project_id, before_seq=before_seq, after_seq=after_seq)
        planned, planned_bytes, byte_truncated = [], 0, False
        protected_specs: list[tuple[str, str, int]] = []
        for row in candidates[:limit]:
            # Validate the persisted row size before requesting external bytes.
            expected = row.byte_size
            if type(expected) is not int or not 0 <= expected <= MAX_LOG_CHUNK_READ_BYTES:
                raise TrainingCoreError('历史日志分块超过读取上限', code='training.log_storage_unavailable', http_status=503)
            if planned and planned_bytes + expected > max_bytes:
                byte_truncated = True
                break
            if expected > max_bytes:
                raise TrainingCoreError('历史日志分块超过读取上限', code='training.log_storage_unavailable', http_status=503)
            legacy_digest = None
            guarded_digest = None
            if row.object_key.startswith('business-log:'):
                preparation=False
            elif is_guarded_key(row.object_key):
                try:
                    stored_job, _handle, source, stored_stream, guarded_digest, _offset_value = parse_guarded_log_key(row.object_key)
                except ValueError as exc:
                    raise TrainingCoreError('历史日志对象身份无效', code='training.log_storage_unavailable', http_status=503) from exc
                if stored_job != job_id or stored_stream != row.level:
                    raise IDORError("可靠日志历史对象身份不匹配")
                preparation = source == 'prep'
            else:
                from .job_log_export import _legacy_digest
                legacy_digest = _legacy_digest(row.object_key, job_id, row.level)
                preparation = bool(re.fullmatch(r"jobs/[^/]+/executions/prep-dispatch-[0-9a-f]{64}/logs/(?:stdout|stderr)/[0-9a-f]{64}/[0-9]{20}\.bin", row.object_key))
            expected_digest = guarded_digest if guarded_digest is not None else legacy_digest
            hot_bytes = None if row.object_key.startswith('business-log:') else b'' if expected == 0 else _verified_hot_log_bytes(
                row.content_text, expected_size=expected, expected_digest=expected_digest,
            )
            needs_batch = (
                hot_bytes is None
                and guarded_digest is not None
                and self.__dependencies.immutable_read_many is not None
            )
            if needs_batch:
                protected_specs.append((row.object_key, guarded_digest, expected))
            planned_bytes += expected
            planned.append((row, expected, preparation, guarded_digest, legacy_digest, hot_bytes, needs_batch))

        batch_payloads = self._read_protected_batches(protected_specs)

        selected, used, batch_index = [], 0, 0
        for row, expected, preparation, guarded_digest, legacy_digest, hot_bytes, needs_batch in planned:
            exec_handle_id=None
            execution_seq=None
            gap_size=None
            reference_offset=None
            if guarded_digest is not None:
                _, handle, source, _, _, _ = parse_guarded_log_key(row.object_key)
                if source=='formal':
                    exec_handle_id=handle
            try:
                if row.object_key.startswith('business-log:'):
                    info=self.__dependencies.business_read_frame(job_id,row.object_key)
                    data=info.get('body')
                    if (type(data) is not bytes or len(data)!=expected or info.get('stream')!=row.level
                            or hashlib.sha256(data).hexdigest()!=info.get('digest')):
                        raise Conflict('业务日志引用校验失败')
                    exec_handle_id=info.get('exec_handle_id'); reference_offset=info.get('offset')
                    raw_execution_seq=info.get('sequence')
                    if exec_handle_id and type(raw_execution_seq) is int and 0<=raw_execution_seq<=2**53-1:
                        execution_seq=raw_execution_seq
                    if info.get('record_type')=='gap':
                        gap_size=info.get('gap_size')
                        if type(gap_size) is not int or gap_size<=0 or data:
                            raise Conflict('业务日志缺口校验失败')
                    if info.get('platform_source'):
                        preparation=info['platform_source']=='prep'
                        exec_handle_id=None  # platform stages are not formal executions
                        execution_seq=None
                elif hot_bytes is not None:
                    data = hot_bytes
                elif needs_batch:
                    data = batch_payloads[batch_index]
                    batch_index += 1
                    if type(data) is not bytes or len(data) != expected or hashlib.sha256(data).hexdigest() != guarded_digest:
                        raise Conflict('历史日志对象校验失败')
                else:
                    data = self._read_log_chunk(row)
                    if len(data) != expected or (legacy_digest is not None and hashlib.sha256(data).hexdigest() != legacy_digest):
                        raise Conflict('历史日志对象校验失败')
            except Exception as exc:
                raise TrainingCoreError('历史日志暂不可用，请稍后重试', code='training.log_storage_unavailable', http_status=503) from exc
            if data and selected and used + len(data) > max_bytes:
                byte_truncated = True
                break
            if len(data) > max_bytes:
                # A bounded cursor must not silently skip bytes inside one row.
                raise TrainingCoreError('历史日志分块超过读取上限', code='training.log_storage_unavailable', http_status=503)
            used += len(data)
            offset = reference_offset if reference_offset is not None else _offset(row.object_key, row.seq)
            selected.append({
                "seq": row.seq, "offset": offset, "stream": row.level,
                **({"exec_handle_id": exec_handle_id} if exec_handle_id else {}),
                **({"execution_seq": execution_seq} if execution_seq is not None else {}),
                **({"record_type":"gap","gap_size":gap_size} if gap_size is not None else {}),
                "text": data.decode("utf-8", errors="replace"), "byte_size": len(data),
                # Derive trustworthy source from existing prep storage identity;
                # do not infer from text or expose private object key.
                "preparation": preparation,
                "preparation_kind": ("installer" if 20_000_000 <= offset < 90_000_000 else "stage") if preparation else None,
                "available": bool(data) or row.byte_size == 0,
                "created_at": row.created_at.isoformat() if isinstance(row.created_at, datetime) else str(row.created_at),
            })
        if after_seq is None:
            selected.reverse()
        has_more = byte_truncated or total > len(selected) or len(candidates) > len(selected)
        return {
            "job_id": job_id, "stream": level, "chunks": selected, "total_chunks": total,
            "returned_chunks": len(selected), "returned_bytes": used,
            "truncated": has_more, "has_more": has_more,
            "next_before_seq": selected[0]['seq'] if selected and has_more and after_seq is None else None,
            "next_after_seq": selected[-1]['seq'] if selected and has_more and after_seq is not None else None,
        }

    def export_stream(
        self, actor: ActorContext, job_id: str, *, stream: str = "all",
        max_bytes: int = MAX_LOG_EXPORT_BYTES,
    ) -> Iterator[bytes]:
        """导出完整日志流：鉴权与完整性校验全部完成后才返回字节。"""
        from .job_log_export import export_complete_logs

        content = export_complete_logs(
            self.__data, self.__repository, self.__dependencies,
            self._authorize, self._read_log_chunk, actor, job_id,
            stream=_history_stream(stream), max_bytes=max_bytes,
        )
        # HttpResponse consumes this eagerly. All authorization, size and
        # integrity checks are complete before any bytes can be returned.
        return iter((content,))

    def ticket(self, actor: ActorContext, job_id: str, *, stream: str = 'stdout') -> dict[str, object]:
        """签发日志直读票据：校验流名与项目权限后由依赖签发。"""
        level = _history_stream(stream)
        if not level:
            raise ValidationError('日志流非法')
        project_id, owner_user_id = self.__repository.job_identity(job_id)
        self._authorize(actor, project_id)
        return self.__dependencies.issue_ticket(job_id, owner_user_id, actor, level)


def _offset(object_key: str, fallback: int) -> int:
    """从对象键尾部解析流偏移；非法或负值回退 fallback（下限 0）。"""
    try:
        result = int(object_key.rsplit("/", 1)[-1].split(".", 1)[0])
    except (TypeError, ValueError):
        return max(fallback, 0)
    return result if result >= 0 else max(fallback, 0)


__all__ = (
    "DEFAULT_LOG_HISTORY_BYTES", "LogIngestDependencies", "LogIngestV3Service",
    "MAX_LOG_CHUNK_READ_BYTES", "MAX_LOG_EXPORT_BYTES", "MAX_LOG_HISTORY_BYTES", "MAX_LOG_HISTORY_CHUNKS",
)
