"""SDK V3 log ingestion, storage and history orchestration."""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import math
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from src.plugin_sdk.data import DataClient

from ..dtos import ActorContext
from ..exceptions import Conflict, IDORError, TrainingCoreError, ValidationError
from ..repositories.log_ingest import LogIngestRepository, LogMetricDraft
from ..repositories.project_access import ProjectAccessRepository


MAX_LOG_CHUNK_READ_BYTES = 2 * 1024 * 1024
DEFAULT_LOG_HISTORY_BYTES = 4 * 1024 * 1024
MAX_LOG_HISTORY_BYTES = 8 * 1024 * 1024
MAX_LOG_HISTORY_CHUNKS = 200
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
    result = str(value or "").strip().lower()
    return result if result in _STREAMS else ""


def _history_stream(value: object) -> str:
    if type(value) is not str:
        return ''
    normalized = value.strip().lower()
    return normalized if normalized in {'stdout', 'stderr', 'all'} else ''


def _non_negative(value: object, *, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    try:
        result = int(value)
    except (TypeError, ValueError):
        return default
    return result if result >= 0 else default


def _object_key(value: object) -> str:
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
    return 0 if not data else data.count(b"\n") + (0 if data.endswith(b"\n") else 1)


def _metric_value(value: object) -> Decimal | None:
    if isinstance(value, bool) or isinstance(value, float) and not math.isfinite(value):
        return None
    try:
        result = Decimal(str(value)).quantize(_QUANT, rounding=ROUND_HALF_UP)
    except (InvalidOperation, TypeError, ValueError):
        return None
    return result if result.is_finite() and abs(result) < _MAX_ABS else None


def _metric_name(value: object) -> str:
    return _NAME.sub("_", str(value or "").strip())[:100].strip("._-:/")


def _metric_step(record: Mapping[str, object]) -> int:
    for key in ("step", "global_step", "iteration", "iter", "i", "epoch"):
        if key in record:
            return _non_negative(record[key])
    return 0


def _record_metrics(record: Mapping[str, object]) -> tuple[LogMetricDraft, ...]:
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
    storage_read: object
    storage_write: object
    storage_delete: object
    enqueue_observability: object
    push_log: object
    issue_ticket: object

    def __post_init__(self) -> None:
        if not all(callable(value) for value in (
            self.storage_read, self.storage_write, self.storage_delete, self.enqueue_observability,
            self.push_log, self.issue_ticket,
        )):
            raise TypeError("LogIngestDependencies 必须全部可调用")


class LogIngestV3Service:
    __slots__ = ("__auth", "__dependencies", "__repository")

    def __init__(self, data: DataClient, dependencies: LogIngestDependencies) -> None:
        if type(data) is not DataClient or type(dependencies) is not LogIngestDependencies:
            raise TypeError("LogIngestV3Service 依赖无效")
        self.__repository = LogIngestRepository(data)
        self.__auth = ProjectAccessRepository(data)
        self.__dependencies = dependencies

    def ingest_event(self, event_or_payload: object) -> dict[str, object]:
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
        try:
            data = bytes(self.__dependencies.storage_read(key, MAX_LOG_CHUNK_READ_BYTES) or b"")
        except Exception:
            data = b""
        return self._persist(job_id, level, key, data, payload)

    def _persist(
        self, job_id: str, level: str, key: str, data: bytes, payload: Mapping[str, object],
    ) -> dict[str, object]:
        byte_size = _non_negative(payload.get("byte_size"), default=len(data)) or len(data)
        lines = _non_negative(payload.get("lines_count"), default=_line_count(data)) or _line_count(data)
        result = self.__repository.ingest(
            job_id=job_id, object_key=key, byte_size=byte_size, lines_count=lines,
            level=level, metrics=_metrics(data, payload) if level == "stdout" else (),
        )
        if result.created:
            self.__dependencies.enqueue_observability(job_id, "runner.log_chunk")
        return {
            "created": result.created, "metrics_created": result.metrics_created,
            "log_chunk_id": result.chunk_id, "seq": result.seq,
        }

    def store(self, job_id: str, *, stream: str, offset: int, data_base64: str, exec_handle_id: str, runner_kind: str) -> dict[str, object]:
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
        _project_id, owner_user_id = self.__repository.runner_identity(job_id, runner_kind=runner_kind, exec_handle_id=exec_handle_id)
        if type(exec_handle_id) is not str or re.fullmatch(r'[A-Za-z0-9_-]{1,128}', exec_handle_id) is None:
            raise ValidationError("执行句柄非法")
        digest = hashlib.sha256(data).hexdigest()
        key = f"jobs/{job_id}/executions/{exec_handle_id}/logs/{level}/{digest}/{normalized_offset:020d}.bin"
        self.__dependencies.storage_write(key, data, "application/octet-stream")
        try:
            ingest = self._persist(job_id, level, key, data, {
                "byte_size": len(data), "lines_count": _line_count(data),
            })
        except Conflict:
            self.__dependencies.storage_delete(key)
            raise
        self.__dependencies.push_log(job_id, owner_user_id, level, normalized_offset, data, int(ingest['seq']))
        return {
            "object_key": key, "byte_size": len(data),
            "lines_count": _line_count(data), "ingest": ingest,
        }

    def _authorize(self, actor: ActorContext, project_id: str) -> None:
        if actor.is_superuser or actor._is_service:
            return
        if actor.is_anonymous or not self.__auth.is_member(project_id, user_id=actor.user_id):
            raise IDORError("无权读取任务日志")

    def history(
        self, actor: ActorContext, job_id: str, *, stream: str = "stdout",
        limit: int = MAX_LOG_HISTORY_CHUNKS, max_bytes: int = DEFAULT_LOG_HISTORY_BYTES,
    ) -> dict[str, object]:
        level = _history_stream(stream)
        if not level or type(limit) is not int or not 1 <= limit <= MAX_LOG_HISTORY_CHUNKS:
            raise ValidationError("日志历史参数无效")
        if type(max_bytes) is not int or not MAX_LOG_CHUNK_READ_BYTES <= max_bytes <= MAX_LOG_HISTORY_BYTES:
            raise ValidationError("max_bytes 范围无效")
        project_id, _owner = self.__repository.job_identity(job_id)
        self._authorize(actor, project_id)
        candidates, total = self.__repository.history(job_id, level=level, limit=limit)
        selected, used, byte_truncated = [], 0, False
        for row in candidates[:limit]:
            try:
                data = bytes(self.__dependencies.storage_read(row.object_key, MAX_LOG_CHUNK_READ_BYTES) or b"")
            except Exception as exc:
                raise TrainingCoreError('历史日志暂不可用，请稍后重试', code='training.log_storage_unavailable', http_status=503) from exc
            if data and selected and used + len(data) > max_bytes:
                byte_truncated = True
                break
            if len(data) > max_bytes:
                data, byte_truncated = data[-max_bytes:], True
            used += len(data)
            selected.append({
                "seq": row.seq, "offset": _offset(row.object_key, row.seq), "stream": row.level,
                "text": data.decode("utf-8", errors="replace"), "byte_size": len(data),
                "available": bool(data) or row.byte_size == 0,
                "created_at": row.created_at.isoformat() if isinstance(row.created_at, datetime) else str(row.created_at),
            })
        selected.reverse()
        return {
            "job_id": job_id, "stream": level, "chunks": selected, "total_chunks": total,
            "returned_chunks": len(selected), "returned_bytes": used,
            "truncated": byte_truncated or total > len(selected),
        }

    def ticket(self, actor: ActorContext, job_id: str, *, stream: str = 'stdout') -> dict[str, object]:
        level = _history_stream(stream)
        if not level:
            raise ValidationError('日志流非法')
        project_id, owner_user_id = self.__repository.job_identity(job_id)
        self._authorize(actor, project_id)
        return self.__dependencies.issue_ticket(job_id, owner_user_id, actor, level)


def _offset(object_key: str, fallback: int) -> int:
    try:
        result = int(object_key.rsplit("/", 1)[-1].split(".", 1)[0])
    except (TypeError, ValueError):
        return max(fallback, 0)
    return result if result >= 0 else max(fallback, 0)


__all__ = (
    "DEFAULT_LOG_HISTORY_BYTES", "LogIngestDependencies", "LogIngestV3Service",
    "MAX_LOG_CHUNK_READ_BYTES", "MAX_LOG_HISTORY_BYTES", "MAX_LOG_HISTORY_CHUNKS",
)
