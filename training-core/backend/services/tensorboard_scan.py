"""通过声明式插件数据对 TensorBoard event 文件做有界扫描与上传。"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping

from src.plugin_sdk import Log
from src.plugin_sdk.runtime import get_plugin

from ..repositories.tensorboard_scan import TensorBoardScanJob, TensorBoardScanRepository
from .dataset import _metadata_size_value
from .tensorboard_ingest import register_event_file
from .tensorboard_ingest_v3 import MAX_OBJECT_READ_BYTES
from .tracking import _presigned_put_to_response


class TensorBoardScanService:
    """TensorBoard 扫描服务：遍历运行中的扫描任务，收集并上传节点上的 event 文件。"""

    __slots__ = ("_repository", "_plugin")

    def __init__(self, repository: TensorBoardScanRepository, plugin) -> None:
        """初始化扫描服务。

        Args:
            repository: 扫描任务仓储（精确 TensorBoardScanRepository）。
            plugin: training-core 插件实例。

        Raises:
            TypeError: 仓储类型不匹配时抛出。
        """
        if type(repository) is not TensorBoardScanRepository:
            raise TypeError("repository must be exact TensorBoardScanRepository")
        self._repository = repository
        self._plugin = plugin

    def scan(self, payload: object) -> dict[str, int]:
        """扫描一轮运行中的 TensorBoard 任务并收集节点 event 文件。

        Args:
            payload: 必须是空对象。

        Returns:
            含 scanned、uploaded、skipped、errors 计数的字典。

        Raises:
            ValueError: payload 非空对象时抛出。
        """
        if not isinstance(payload, Mapping) or payload:
            raise ValueError("TensorBoard scan payload must be an empty object")
        jobs = self._repository.list_running(limit=500)
        jobs_with_nodes: list[tuple[TensorBoardScanJob, tuple[str, ...]]] = []
        skipped = 0
        for job in jobs:
            if not job.assigned_node_uuids or job.runner_kind not in {"venv", "docker"} or not job.runner_exec_handle:
                skipped += 1
                continue
            jobs_with_nodes.append((job, job.assigned_node_uuids))
        if not jobs_with_nodes:
            return {"scanned": 0, "uploaded": 0, "skipped": skipped, "errors": 0}

        scanned = uploaded = errors = 0
        for job, assigned_nodes in jobs_with_nodes:
            for node_uuid in assigned_nodes:
                scanned += 1
                try:
                    result = _scan_node_for_job(
                        self._plugin, job, node_uuid, self._repository
                    )
                    uploaded += result["uploaded"]
                except Exception as error:
                    errors += 1
                    Log.warning(
                        f"[training-core/tb-scan] node scan failed "
                        f"job={job.id} node={node_uuid}: {type(error).__name__}"
                    )
        return {
            "scanned": scanned,
            "uploaded": uploaded,
            "skipped": skipped,
            "errors": errors,
        }


def _scan_node_for_job(plugin, job: TensorBoardScanJob, node_uuid: str, repository: TensorBoardScanRepository) -> dict[str, int]:
    """在单个节点上收集并上传该任务的 event 文件，返回上传计数。"""
    def collect(files):
        """调用 runner 插件的 tensorboard.collect action 收集清单或执行上传。"""
        # 调用 runner 插件的 tensorboard.collect action 收集文件清单或执行单文件上传。
        result = plugin.call_plugin_api(
            f"training-runner-{job.runner_kind}", "training.runner.tensorboard.collect",
            {"job_id": job.id, "node_uuid": node_uuid, "handle": job.runner_exec_handle, "files": files},
        )
        rows = result["files"]
        if not isinstance(rows, list) or len(rows) > 64:
            raise ValueError("节点事件文件列表无效")
        return rows

    uploaded = 0
    for item in collect([]):
        path, size = item["path"], item["size_bytes"]
        if not isinstance(path, str) or len(path) > 500 or not re.fullmatch(
            r"(?:[\w.-]+/){0,4}events\.out\.tfevents\.[\w.-]+", path,
        ) or any(part in {".", ".."} for part in path.split("/")):
            continue
        if type(size) is not int or not 0 < size <= MAX_OBJECT_READ_BYTES:
            continue
        identity = hashlib.sha256(f"{job.runner_exec_handle}/{node_uuid}/{path}".encode()).hexdigest()
        key = f"tb-events/{job.id}/events.out.tfevents.{identity}"
        if _metadata_size_value(plugin.host_storage_head(key)) != size:
            claim = repository.start_upload(job, key)
            signed = plugin.host_storage_presigned_put(
                key, expires_seconds=600, max_size_bytes=MAX_OBJECT_READ_BYTES,
                content_type="application/octet-stream", absolute=True,
            )
            repository.record_upload_url(job, claim)
            grant = _presigned_put_to_response(signed)
            receipt, = collect([{
                "index": 0, "path": path, "presigned_url": grant["presigned_put_url"],
                "headers": grant["headers"], "max_size_bytes": MAX_OBJECT_READ_BYTES,
            }])
            if receipt.get("status") != "uploaded" or receipt.get("index") != 0:
                raise ValueError("事件上传失败")
            size = receipt["size_bytes"]
            if type(size) is not int or not 0 < size <= MAX_OBJECT_READ_BYTES or _metadata_size_value(plugin.host_storage_head(key)) != size:
                raise ValueError("事件文件大小不匹配")
            digest = plugin.host_storage_sha256(key)
            if digest != receipt.get("sha256") or not re.fullmatch("[0-9a-f]{64}", digest):
                raise ValueError("事件文件摘要不匹配")
            uploaded += 1
        else:
            digest = ""
        register_event_file(
            job_id=job.id, project_id=job.project_id, object_key=key,
            node_uuid=node_uuid, size_bytes=size, sha256=digest,
        )
    return {"uploaded": uploaded}


def scan_tensorboard_jobs(
    repository: TensorBoardScanRepository,
    plugin,
    payload: object | None = None,
) -> dict[str, int]:
    """执行一轮 TensorBoard 任务扫描（payload 为空时默认空对象）。

    Args:
        repository: 扫描任务仓储。
        plugin: training-core 插件实例。
        payload: 扫描参数。

    Returns:
        各项扫描计数结果字典。
    """
    return TensorBoardScanService(repository, plugin).scan({} if payload is None else payload)


def tensorboard_scan_handler(payload: object) -> dict[str, int]:
    """后台任务处理器：从插件运行时取实例并执行扫描。"""
    plugin = get_plugin("training-core")
    return scan_tensorboard_jobs(
        TensorBoardScanRepository(plugin.ctx.data),
        plugin,
        payload,
    )


__all__ = (
    "TensorBoardScanService",
    "scan_tensorboard_jobs",
    "tensorboard_scan_handler",
)
