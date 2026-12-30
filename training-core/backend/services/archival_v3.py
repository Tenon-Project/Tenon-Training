"""基于 SDK V3 的实验归档打包器，具备持久化 worker 认领语义。"""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import tarfile
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal

from src.plugin_sdk.data import DataClient
from ..repro_bundle import public_repro_bundle
from ..exceptions import Conflict
from ..reliable_log_keys import is_guarded_key, parse_guarded_log_key
from .guarded_archive import build_archive_plan, restore_archive_bundle
from ..repositories.reliable_output_retention import _key

from ..repositories.archive_materialization import (
    ArchiveJobSnapshot, ArchiveMaterializationRepository,
)


ARCHIVE_TASK_TYPE = "training_core.archive_job"


class _ContinueArchive(Exception):
    """归档已保存进度，等待下一次执行。"""


def _json_default(value: object) -> str:
    """JSON 序列化兜底：时间转 ISO 文本，Decimal 转字符串保留精度。"""
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    return str(value)


def _summary(job: ArchiveJobSnapshot) -> dict[str, object]:
    """从任务快照提取归档摘要字段（身份、状态、GPU 时与启动命令等）。"""
    fields = job.fields
    return {
        "job_id": job.id, "experiment_id": str(fields["experiment_id"]),
        "project_id": str(fields["project_id"]), "state": str(fields["state"]),
        "reserved_gpu_hours": str(fields["reserved_gpu_hours"]),
        "actual_gpu_hours": str(fields["actual_gpu_hours"]),
        "submitted_at": _json_default(fields["submitted_at"]) if fields["submitted_at"] else None,
        "started_at": _json_default(fields["started_at"]) if fields["started_at"] else None,
        "finished_at": _json_default(fields["finished_at"]) if fields["finished_at"] else None,
        "exit_code": fields["exit_code"], "entrypoint": str(fields["entrypoint"] or ""),
        "env_preset_version_id": str(fields["env_preset_version_id"]),
    }


def _metrics(metrics) -> bytes:
    """把训练指标序列化为 JSON Lines 字节流（键排序以保证可复现）。"""
    buffer = io.BytesIO()
    for metric in metrics:
        payload = {
            "step": metric.step, "name": metric.name, "value": str(metric.value),
            "recorded_at": _json_default(metric.recorded_at) if metric.recorded_at else None,
        }
        buffer.write((json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n").encode())
        if buffer.tell() > 128 * 1024 * 1024:
            raise Conflict("归档指标超过 128 MiB")
    return buffer.getvalue()


def _bundle(job: ArchiveJobSnapshot, metrics: bytes, stdout: bytes, stderr: bytes,
            summary: dict[str, object], late_files=()) -> tuple[bytes, str]:
    """把复现包、指标、日志与摘要打包为确定性 tar.gz，并返回内容与 SHA-256。

    所有成员的 mtime、uid/gid 与名称字段清零，保证同一输入产出同一摘要。

    Args:
        job: 任务快照，提供复现包与任务字段。
        metrics: 指标 JSON Lines 字节流。
        stdout: 标准输出日志字节流。
        stderr: 标准错误日志字节流。
        summary: 归档摘要字典。
        late_files: 迟写日志的额外成员 (成员名, 内容) 序列。

    Returns:
        (tar.gz 字节内容, SHA-256 十六进制摘要) 二元组。
    """
    raw = io.BytesIO()
    with gzip.GzipFile(fileobj=raw, mode="wb", mtime=0) as compressed:
        with tarfile.open(fileobj=compressed, mode="w") as archive:
            repro = json.dumps(
                public_repro_bundle(job.fields["repro_bundle_json"] or {}), ensure_ascii=False,
                sort_keys=True, default=_json_default,
            ).encode()
            members = (
                ("repro_bundle.json", repro), ("metrics.jsonl", metrics),
                ("stdout.log", stdout), ("stderr.log", stderr),
                ("summary.json", json.dumps(
                    summary, ensure_ascii=False, sort_keys=True, default=_json_default,
                ).encode()),
            )
            for name, payload in (*members,*late_files):
                info = tarfile.TarInfo(name)
                info.size = len(payload)
                info.mtime = 0
                info.uid = info.gid = 0
                info.uname = info.gname = ""
                archive.addfile(info, io.BytesIO(payload))
    payload = raw.getvalue()
    return payload, hashlib.sha256(payload).hexdigest()


def _safe_error(value: object) -> str:
    """把异常文本截断为可入库的安全错误摘要。"""
    text = str(value or "")
    return text[:500]


@dataclass(frozen=True, slots=True)
class ArchivalDependencies:
    """归档服务依赖的对象存储与保留期能力集合。"""

    upload: object
    read: object
    delete: object
    retention_days: object
    immutable_write: object | None = None
    immutable_read: object | None = None
    immutable_read_many: object | None = None
    resume: object | None = None

    def __post_init__(self) -> None:
        """校验核心依赖必须可调用，保护存储依赖若非空也必须可调用。"""
        if not all(callable(value) for value in (
            self.upload, self.read, self.delete, self.retention_days,
        )):
            raise TypeError("ArchivalDependencies 必须全部可调用")
        if any(value is not None and not callable(value) for value in (self.immutable_write,self.immutable_read,self.immutable_read_many,self.resume)):
            raise TypeError('保护归档存储依赖必须可调用')


class ArchivalV3Service:
    """任务归档物化服务：认领、打包、上传与提交一体收敛。"""

    __slots__ = ("__dependencies", "__repository")

    def __init__(self, data: DataClient, dependencies: ArchivalDependencies) -> None:
        """绑定声明式仓储与存储依赖。

        Args:
            data: SDK 数据客户端。
            dependencies: 归档所需的存储与保留期依赖。

        Raises:
            TypeError: data 或 dependencies 类型不符。
        """
        if type(data) is not DataClient or type(dependencies) is not ArchivalDependencies:
            raise TypeError("ArchivalV3Service 依赖无效")
        self.__repository = ArchiveMaterializationRepository(data)
        self.__dependencies = dependencies

    def _write_parts(self, writes):
        for item, data in writes:
            result = self.__dependencies.immutable_write(item['key'], data, item['digest'])
            if (not isinstance(result, Mapping) or result.get('status') not in ('committed', 'exists_same')
                    or result.get('size_bytes') != item['size'] or result.get('sha256') != item['digest']):
                raise Conflict('可靠归档保护写入未确认')
            verified = self.__dependencies.immutable_read(item['key'], item['digest'], item['size'])
            if verified != data or type(verified) is not bytes:
                raise Conflict('可靠归档保护写入校验失败')

    def _read_batch(self, claim, specs, checkpoints):
        deps = self.__dependencies
        fingerprint = hashlib.sha256(json.dumps(specs, separators=(',', ':')).encode()).hexdigest()
        identity = _key('archive-checkpoint', claim.job.id, claim.id, fingerprint)
        previous = checkpoints.get(identity) if checkpoints is not None else None
        scope = dict(job=claim.job.id, project=str(claim.job.fields['project_id']),
                     experiment=str(claim.job.fields['experiment_id']))
        prefix = fingerprint.encode('ascii')
        if previous:
            try:
                packed = restore_archive_bundle(
                    **scope, key=previous['objects'][-1]['key'], digest=previous['bundle_sha256'],
                    size=previous['bundle_size'], read=deps.immutable_read,
                )
            except Exception:
                packed = None
            if packed is not None:
                if not packed.startswith(prefix) or len(packed) != len(prefix) + sum(size for _, _, size in specs):
                    raise Conflict('归档检查点不匹配')
                offset = len(prefix)
                for _, digest, size in specs:
                    content = packed[offset:offset + size]
                    if hashlib.sha256(content).hexdigest() != digest:
                        raise Conflict('归档检查点摘要不匹配')
                    yield content
                    offset += size
                return
        parts = []
        for start in range(0, len(specs), 64):
            group = specs[start:start + 64]
            if deps.immutable_read_many is None:
                values = tuple(deps.immutable_read(*spec) for spec in group)
            else:
                values = deps.immutable_read_many(group, 10.0)
            if type(values) not in (tuple, list) or len(values) != len(group):
                raise Conflict('归档日志批次不完整')
            for content, (_, digest, size) in zip(values, group):
                if type(content) is not bytes or len(content) != size or hashlib.sha256(content).hexdigest() != digest:
                    raise Conflict('可靠归档日志读取校验失败')
                parts.append(content)
        if checkpoints is not None:
            _, plan, writes = build_archive_plan(
                **scope, claim_id=claim.id, claim_version=previous['claim_version'] if previous else claim.version,
                data=prefix + b''.join(parts),
            )
            if previous is None:
                self.__repository.reserve_guarded_write(claim, plan, checkpoint=fingerprint)
            elif plan != previous:
                raise Conflict('归档检查点已变化')
            self._write_parts(writes)
        yield from parts
        return True

    def _protected_content(self, claim, chunks):
        specs = []
        size = 0
        for chunk in chunks:
            if not claim.guarded or chunk.byte_size < 0:
                raise Conflict('可靠归档输入非法')
            size += chunk.byte_size
            if size > 64 * 1024 * 1024:
                raise Conflict('可靠归档输入超过有界读取上限')
            if is_guarded_key(chunk.object_key):
                job, _, _, stream, digest, _ = parse_guarded_log_key(chunk.object_key)
                if job != claim.job.id or stream != chunk.level:
                    raise Conflict('可靠归档日志归属不匹配')
                specs.append((chunk.object_key, digest, chunk.byte_size))
        checkpoints = self.__repository.checkpoints(claim) if len(specs) > 512 else None
        deadline = time.monotonic() + 15
        for start in range(0, len(specs), 512):
            batch = tuple(specs[start:start + 512])
            advanced = yield from self._read_batch(claim, batch, checkpoints)
            if (advanced and self.__dependencies.resume and start + len(batch) < len(specs)
                    and time.monotonic() >= deadline):
                raise _ContinueArchive

    def archive(
        self, payload: Mapping[str, object], *, now: datetime,
        claim_timeout: timedelta = timedelta(minutes=10),
    ) -> dict[str, object]:
        """归档单个任务的日志、指标、复现包与摘要。

        先按 job_id 认领归档权（已完成直接幂等跳过，被他人持有返回可重试），
        再读取日志分块打包上传；可靠（guarded）路径改走保护写入意图 +
        逐条写后读校验，失败时放弃意图或删除已上传对象并落库失败原因。

        Args:
            payload: 任务载荷，仅允许 job_id / experiment_id / project_id。
            now: 当前时间基准。
            claim_timeout: 认领租约时长，超时后可被其他 worker 接管。

        Returns:
            含 archived 标志与原因、对象键、大小、摘要等字段的结论字典。
        """
        if type(payload) is not dict or set(payload) - {"job_id", "experiment_id", "project_id"}:
            return {"archived": False, "reason": "invalid_payload"}
        job_id = str(payload.get("job_id") or "").strip()
        if not job_id:
            return {"archived": False, "reason": "missing_job_id"}
        claim = self.__repository.claim(job_id, now=now, claim_timeout=claim_timeout)
        if claim.state == "completed":
            return {"archived": True, "idempotent_skip": True, "job_id": job_id}
        if claim.state == "busy":
            return {"archived": False, "reason": "busy", "retryable": True, "job_id": job_id}
        experiment_id = str(claim.job.fields["experiment_id"])
        object_key = f"archives/{experiment_id}/{job_id}/claim-{claim.version}.tar.gz"
        uploaded = False
        intent = None
        try:
            stdout_parts: list[bytes] = []
            stderr_parts: list[bytes] = []
            chunks = self.__repository.log_chunks(job_id,guarded=claim.guarded)
            protected = self._protected_content(claim, chunks)
            late_parts={}
            used=0
            for chunk in chunks:
                if claim.guarded and (chunk.byte_size<0 or used+chunk.byte_size>64*1024*1024):
                    raise Conflict('可靠归档输入超过有界读取上限')
                if is_guarded_key(chunk.object_key):
                    if not claim.guarded or self.__dependencies.immutable_read is None:
                        raise Conflict('可靠归档保护读取不可用')
                    content = next(protected)
                else:
                    try:
                        content = bytes(self.__dependencies.read(chunk.object_key) or b"")
                    except Exception:
                        if claim.guarded: raise
                        content = b""
                    if claim.guarded and len(content)!=chunk.byte_size:
                        raise Conflict('可靠归档普通准备日志长度不匹配')
                used+=len(content)
                if claim.guarded and used>64*1024*1024:
                    raise Conflict('可靠归档输入超过有界读取上限')
                if chunk.attempt_handle:
                    late_parts.setdefault((chunk.attempt_handle,chunk.level),[]).append(content)
                else:
                    (stderr_parts if chunk.level.lower() == "stderr" else stdout_parts).append(content)
            if claim.guarded and next(protected, None) is not None:
                raise Conflict("归档日志批次未完全消费")
            summary = _summary(claim.job)
            if claim.guarded:
                summary["capture_incomplete"] = claim.capture_incomplete
            payload_bytes, digest = _bundle(
                claim.job, _metrics(self.__repository.metrics(job_id)),
                b"".join(stdout_parts), b"".join(stderr_parts), summary,
                tuple((f"attempts/{handle}/late-{stream}.log",b"".join(parts)) for (handle,stream),parts in sorted(late_parts.items())),
            )
            if claim.guarded:
                if self.__dependencies.immutable_write is None or self.__dependencies.immutable_read is None:
                    raise Conflict('可靠归档保护存储不可用')
                object_key,intent,writes=build_archive_plan(job=job_id,project=str(claim.job.fields['project_id']),
                    experiment=experiment_id,claim_id=claim.id,claim_version=claim.version,data=payload_bytes)
                self.__repository.reserve_guarded_write(claim,intent)
                self._write_parts(writes)
            else:
                self.__dependencies.upload(object_key, payload_bytes, "application/gzip")
            uploaded = True
            committed = self.__repository.complete(
                claim, object_key=object_key, size_bytes=len(payload_bytes),
                digest=digest, summary=summary,
            )
            if committed.superseded:
                if claim.guarded:
                    self.__repository.abandon_guarded_write(claim,intent)
                else:
                    self.__dependencies.delete(object_key)
                return {"archived": False, "reason": "superseded", "retryable": True, "job_id": job_id}
            try:
                deleted = self._cleanup_logs(chunks)
                cleanup = {}
            except Exception as exc:
                deleted = 0
                cleanup = {"cleanup_error": _safe_error(exc)}
            return {
                "archived": True, "idempotent_skip": committed.reused,
                "archive_id": committed.archive_id, "bundle_object_key": object_key,
                "bundle_size_bytes": len(payload_bytes), "bundle_sha256": digest,
                "log_chunks_deleted": deleted, **cleanup,
            }
        except _ContinueArchive:
            self.__repository.fail(claim, error_message="等待继续归档")
            self.__dependencies.resume(job_id, claim.version)
            return {"archived": False, "reason": "continuing", "retryable": True, "job_id": job_id}
        except Exception as exc:
            if claim.guarded and intent is not None:
                try:
                    self.__repository.abandon_guarded_write(claim,intent)
                except Exception:
                    pass  # 保留持久化的意图记录交由归属方清理，这里不做通用兜底删除
            elif uploaded:
                try:
                    self.__dependencies.delete(object_key)
                except Exception:
                    pass
            try:
                self.__repository.fail(claim, error_message=_safe_error(exc))
            except Exception:
                pass
            return {
                "archived": False, "reason": "archive_failed", "retryable": True,
                "job_id": job_id, "error_message": _safe_error(exc),
            }

    def _cleanup_logs(self, chunks) -> int:
        """按保留策略清理已归档的普通日志分块，返回实际删除数量。

        保留期为正数表示需要保留日志，直接返回 0；保护（guarded）日志的
        保留由回执 / Node ACK + 墓碑协议负责，这里跳过。

        Args:
            chunks: 本次归档读取过的日志分块序列。

        Returns:
            成功删除并落库删除记录的日志分块数量。
        """
        retention = self.__dependencies.retention_days()
        if retention is None or int(retention) > 0:
            return 0
        deleted = []
        for chunk in chunks:
            if is_guarded_key(chunk.object_key):
                continue  # 保护对象的保留由精确回执 / Node ACK + 墓碑协议负责，这里不删
            try:
                self.__dependencies.delete(chunk.object_key)
            except Exception:
                continue
            deleted.append(chunk)
        if deleted:
            self.__repository.delete_log_rows(tuple(deleted))
        return len(deleted)


def enqueue_archive_on_settled(event_data: object, enqueue) -> None:
    """任务结算后按幂等键入队归档任务；载荷非法时静默跳过。

    Args:
        event_data: 结算事件载荷，应为含 job_id 的字典。
        enqueue: 宿主任务入队回调。
    """
    payload = event_data if type(event_data) is dict else None
    if payload is None or not callable(enqueue):
        return
    job_id = str(payload.get("job_id") or "").strip()
    if not job_id:
        return
    enqueue(
        "default", ARCHIVE_TASK_TYPE,
        {
            "job_id": job_id, "experiment_id": str(payload.get("experiment_id") or ""),
            "project_id": str(payload.get("project_id") or ""),
        },
        idempotency_key=f"archive:{job_id}",
    )


__all__ = (
    "ARCHIVE_TASK_TYPE", "ArchivalDependencies", "ArchivalV3Service",
    "enqueue_archive_on_settled",
)
