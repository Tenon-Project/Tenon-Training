"""SDK V3 TensorBoard event 文件解析编排服务。"""

from __future__ import annotations

import hashlib
import io
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from src.plugin_sdk.data import DataClient

from ..repositories.tensorboard_ingest import (
    TensorBoardHParamDraft, TensorBoardIngestRepository, TensorBoardProfilerDraft,
    TensorBoardScalarDraft,
)
from . import tensorboard_parser as parser


TENSORBOARD_EVENT_PARSE_TASK_TYPE = "training_core.tensorboard_event_parse"
MAX_OBJECT_READ_BYTES = 64 * 1024 * 1024
_QUANT = Decimal("0.00000001")
_MAX_ABS = Decimal("1000000000000")


def _decimal(value: object) -> Decimal:
    """把任意值量化为 8 位小数的有限 Decimal；非法或超界值归零。"""
    try:
        result = Decimal(str(value)).quantize(_QUANT, rounding=ROUND_HALF_UP)
    except (InvalidOperation, TypeError, ValueError):
        return Decimal("0")
    return result if result.is_finite() and abs(result) < _MAX_ABS else Decimal("0")


def _wall_time(value: object) -> datetime:
    """把秒级时间戳转换为 UTC  aware datetime。"""
    return datetime.fromtimestamp(float(value), tz=timezone.utc)


def _idempotency(job_id: str, object_key: str) -> str:
    """按任务 id 与对象键生成 event 文件注册的幂等键。"""
    return "tb-event:" + hashlib.sha256(f"{job_id}\0{object_key}".encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class TensorBoardIngestDependencies:
    """TensorBoard 摄取服务的存储依赖集合。"""

    storage_read: object

    def __post_init__(self) -> None:
        """校验存储读取依赖可调用。"""
        if not callable(self.storage_read):
            raise TypeError("TensorBoard storage_read 必须可调用")


class TensorBoardIngestV3Service:
    """TensorBoard event 文件摄取服务：注册、解析与批量扫描。"""

    __slots__ = ("__dependencies", "__repository")

    def __init__(self, data: DataClient, dependencies: TensorBoardIngestDependencies) -> None:
        """初始化摄取服务。

        Args:
            data: 插件 SDK 数据客户端。
            dependencies: 存储读取依赖。

        Raises:
            TypeError: 依赖类型不满足要求时抛出。
        """
        if type(data) is not DataClient or type(dependencies) is not TensorBoardIngestDependencies:
            raise TypeError("TensorBoardIngestV3Service 依赖无效")
        self.__repository = TensorBoardIngestRepository(data)
        self.__dependencies = dependencies

    def parse_file(self, event_file_id: str, *, now: datetime) -> dict[str, object]:
        """解析单个 event 文件：支持断点续读，增量摄取标量、超参与 profiler 数据。

        Args:
            event_file_id: event 文件记录 id。
            now: 当前时间。

        Returns:
            含 status（parsed/pending/failed/missing/deleted/archived）、
            摄取计数与错误信息的字典。
        """
        event = self.__repository.get(event_file_id)
        if event is None:
            return {"event_file_id": event_file_id, "status": "missing", "error": "event_file_not_found"}
        status = str(event.fields["status"] or "")
        if status in {"deleted", "archived"}:
            return {"event_file_id": event_file_id, "status": status, "error": ""}
        resolved = self.__repository.resolve_run(event)
        if resolved is None:
            return {"event_file_id": event_file_id, "status": "pending", "error": "no_run"}
        object_key = str(event.fields["object_key"] or "")
        if not object_key:
            self.__repository.fail(event, error="missing_object_key")
            return {"event_file_id": event_file_id, "status": "failed", "error": "missing_object_key"}
        data = bytes(self.__dependencies.storage_read(object_key, MAX_OBJECT_READ_BYTES) or b"")
        if not data:
            return {"event_file_id": event_file_id, "status": "failed", "error": "object_read_empty"}
        cursor = int(event.fields["parser_cursor"] or 0)
        if len(data) < cursor:
            cursor = 0
        stream = io.BytesIO(data)
        stream.seek(cursor)
        try:
            parsed = parser.parse_event_stream(stream, validate_crc=False)
        except Exception as exc:
            message = f"parse_error: {str(exc)[:400]}"
            self.__repository.fail(event, error=message)
            return {"event_file_id": event_file_id, "status": "failed", "error": message}
        new_cursor = max(cursor, min(stream.tell(), len(data)))
        if new_cursor == cursor and parsed.records_read == 0:
            return {
                "event_file_id": event_file_id, "status": "parsed",
                "metrics_ingested": 0, "hparams_ingested": 0,
                "profiler_ingested": 0, "error": "", "replayed": True,
            }
        scalars = tuple(TensorBoardScalarDraft(
            str(sample.tag), int(sample.step), _wall_time(sample.wall_time), _decimal(sample.value),
        ) for sample in parsed.scalars)
        hparams = tuple(TensorBoardHParamDraft(str(item.kind), str(item.tag)) for item in parsed.hparam_events)
        profilers = tuple(TensorBoardProfilerDraft(
            str(item.tag), str(item.file_path), int(item.step), _wall_time(item.wall_time),
        ) for item in parsed.profiler_events)
        result = self.__repository.persist(
            event, run_id=resolved[0], experiment_id=resolved[1], cursor=new_cursor,
            size_bytes=len(data),
            first_wall_time=_wall_time(parsed.first_wall_time) if parsed.first_wall_time else None,
            last_wall_time=_wall_time(parsed.last_wall_time) if parsed.last_wall_time else None,
            last_step=int(parsed.last_step), scalars=scalars, hparams=hparams,
            profilers=profilers, now=now,
        )
        return {
            "event_file_id": event_file_id, "status": result.status,
            "metrics_ingested": result.metrics_created,
            "hparams_ingested": result.hparams_created,
            "profiler_ingested": result.profiler_created, "error": "",
            "replayed": result.replayed,
        }

    def scan(self, payload: Mapping[str, object], *, now: datetime) -> dict[str, int]:
        """批量扫描待解析的 event 文件并逐个解析。

        Args:
            payload: 仅接受 limit 键（1-200，默认 50）。
            now: 当前时间。

        Returns:
            含 scanned、parsed、failed、skipped、metrics_created 计数的字典。

        Raises:
            ValueError: payload 含未知键或 limit 非法时抛出。
        """
        if type(payload) is not dict or set(payload) - {"limit"}:
            raise ValueError("TensorBoard scan payload 无效")
        limit = payload.get("limit", 50)
        if type(limit) is not int or not 1 <= limit <= 200:
            raise ValueError("TensorBoard scan limit 必须在 1 到 200")
        ids = self.__repository.pending_ids(limit=limit)
        parsed_count = failed = skipped = metrics = 0
        for event_file_id in ids:
            try:
                result = self.parse_file(event_file_id, now=now)
            except Exception:
                failed += 1
                continue
            status = result["status"]
            if status == "parsed":
                parsed_count += 1
                metrics += int(result["metrics_ingested"])
            elif status == "pending":
                skipped += 1
            else:
                failed += 1
        return {
            "scanned": len(ids), "parsed": parsed_count, "failed": failed,
            "skipped": skipped, "metrics_created": metrics,
        }

    def register(
        self, *, job_id: str, project_id: str, object_key: str, now: datetime,
        run_id: str | None = None, attempt_id: str | None = None, node_uuid: str = "",
        rank: int = 0, size_bytes: int = 0, sha256: str = "",
        uploaded_at: datetime | None = None,
    ) -> dict[str, object]:
        """登记一个 TensorBoard event 文件（幂等，重复登记返回已有记录）。

        Args:
            job_id: 关联任务 id。
            project_id: 项目 id。
            object_key: 对象存储键（不超过 500 字符）。
            now: 当前时间。
            run_id: 可选的 run id。
            attempt_id: 可选的尝试 id。
            node_uuid: 节点 uuid。
            rank: 分布式 rank（非负整数）。
            size_bytes: 文件大小（非负整数）。
            sha256: 内容摘要。
            uploaded_at: 上传时间，缺省用 now。

        Returns:
            含 event_file_id 与 created 标志的字典。

        Raises:
            ValueError: 标识或数值字段非法时抛出。
        """
        if not job_id or not project_id or not object_key or len(object_key) > 500:
            raise ValueError("TensorBoard event file 标识无效")
        if type(rank) is not int or rank < 0 or type(size_bytes) is not int or size_bytes < 0:
            raise ValueError("TensorBoard event file 数值无效")
        identifier, created = self.__repository.register({
            "job_id": job_id, "project_id": project_id, "run_id": run_id,
            "attempt_id": attempt_id, "node_uuid": str(node_uuid)[:64], "rank": rank,
            "object_key": object_key, "size_bytes": size_bytes, "sha256": str(sha256)[:64],
            "first_wall_time": None, "last_wall_time": None, "last_step": 0,
            "parser_cursor": 0, "status": "pending", "error": "",
            "metrics_ingested": 0, "hparams_ingested": 0, "profiler_ingested": 0,
            "uploaded_at": uploaded_at or now, "parsed_at": None,
        }, idempotency_key=_idempotency(job_id, object_key))
        return {"event_file_id": identifier, "created": created}


__all__ = (
    "MAX_OBJECT_READ_BYTES", "TENSORBOARD_EVENT_PARSE_TASK_TYPE",
    "TensorBoardIngestDependencies", "TensorBoardIngestV3Service",
)
