"""TensorBoard 事件扫描 — 周期性发现并上传节点上的 TB 事件文件。

每 60 秒扫描一次所有 running 状态的 job，对每个 job：
1. 在节点上执行 find 命令发现新的 TB 事件文件
2. 通过 artifact upload 端口上传到 S3存储
3. 记录已扫描时间戳避免重复上传

Worker handler for task_type='training_core.agent_optimizer_tensorboard_scan'.
"""
from __future__ import annotations

import json
import shlex
import time
from typing import Any, Mapping

from src.plugin_sdk import Log
from src.plugin_sdk.cache_namespace import CacheKey, CacheNamespace
from src.plugin_sdk.runtime import get_context

# Default TTL for scan markers (24 hours; avoids unbounded key growth).
_MARKER_TTL_SECONDS = 86400
# Default TB logs directory inside the training container/workspace.
_TB_LOGS_DIR = '/workspace/tb-logs'
# Storage namespace prefix for uploaded TB event files.
_TB_EVENTS_KEY_PREFIX = 'tb-events'


def _resolve_plugin():
    """Return the loaded training-agent-optimizer plugin instance (or None)."""
    try:
        from src.plugin_sdk import get_plugin
        return get_plugin('training-agent-optimizer')
    except Exception:
        return None


def _scan_cache_key(job_id: str, node_uuid: str) -> CacheKey:
    """构造声明式 per-job+per-node 扫描游标键。

    多节点分布式训练 job 的每个节点独立扫描，避免第一个节点上传后
    后续节点被 60 秒去重窗口跳过。
    """
    return CacheKey({"job_id": str(job_id), "node_uuid": str(node_uuid)})


def _scan_cache_namespace() -> CacheNamespace:
    """解析清单声明的扫描游标命名空间。"""
    return get_context().cache.namespace("tensorboard_scan")


def _get_last_scan_ts(namespace: CacheNamespace, job_id: str, node_uuid: str) -> float:
    """读取 job+node 的声明式扫描游标。"""
    try:
        val = namespace.get(key=_scan_cache_key(job_id, node_uuid), default=None)
        return float(val) if val else 0.0
    except Exception:
        return 0.0


def _set_last_scan_ts(namespace: CacheNamespace, job_id: str, node_uuid: str, ts: float) -> None:
    """写入 job+node 的声明式扫描游标。"""
    try:
        namespace.set(
            key=_scan_cache_key(job_id, node_uuid),
            value=str(ts),
            ttl_seconds=_MARKER_TTL_SECONDS,
        )
    except Exception as exc:
        # Non-fatal; next scan will re-upload (idempotent at S3 storage level).
        Log.warning(
            f'[training-agent-optimizer] failed to store tensorboard scan '
            f'marker job={job_id} node={node_uuid}: {exc}'
        )


def scan_tensorboard_jobs(payload: Mapping[str, object] | None = None) -> dict:
    """Scan running training jobs for new TensorBoard event files.

    For each running job with assigned nodes:
      1. Execute ``find <TB_LOGS_DIR> -name 'events.out.tfevents.*'`` on each node.
      2. If new event files are found, request artifact upload to S3 storage.
      3. Record the scan timestamp in Redis (per job+node).

    Returns: {scanned, uploaded, skipped, errors}.
    """
    plugin = _resolve_plugin()
    if plugin is None:
        Log.warning('[training-agent-optimizer/tb-scan] plugin instance not available')
        return {'scanned': 0, 'uploaded': 0, 'skipped': 0, 'errors': 0}

    try:
        scan_cache = _scan_cache_namespace()
    except RuntimeError:
        # Worker Port 在生产调用中绑定 SDK context。测试或故障恢复中的
        # 无上下文调用允许重新扫描，但绝不退回到物理 Redis API。
        scan_cache = None

    # 通过 training-core 的插件 API 取运行中的任务。
    # 不能再用 user_id:0 去列全部项目任务，改为以 service_caller_plugin_id 身份
    # 走已注册的 observer 通道，并限定只返回与 actor 可见项目关联的 running 任务。
    # payload 指定 project_ids 时只扫这些项目；未指定则扫全部项目，
    # 但该路径仅限具备 observer 权限的系统级周期任务使用。
    actor_ctx = {
        'service_caller_plugin_id': 'training-agent-optimizer',
    }
    project_ids = None
    if payload and isinstance(payload, dict):
        project_ids = payload.get('project_ids')
    filters = {'state': 'running'}
    if project_ids and isinstance(project_ids, (list, tuple)):
        filters['project_ids'] = [str(p) for p in project_ids]
    try:
        from ...inprocess_api import call_core_api

        jobs = call_core_api(
            'training.job.list',
            actor_context=actor_ctx,
            filters=filters,
        )
    except Exception as exc:
        Log.warning(f'[training-agent-optimizer/tb-scan] failed to list running jobs: {exc}')
        return {'scanned': 0, 'uploaded': 0, 'skipped': 0, 'errors': 1}

    if not jobs:
        return {'scanned': 0, 'uploaded': 0, 'skipped': 0, 'errors': 0}

    scanned = 0
    uploaded = 0
    skipped = 0
    errors = 0

    for job in jobs:
        job_id = str(job.get('id', ''))
        assigned_nodes = _extract_node_uuids(job)

        if not assigned_nodes:
            skipped += 1
            continue

        for node_uuid in assigned_nodes:
            scanned += 1
            try:
                result = _scan_node_for_job(
                    plugin, scan_cache, job_id, str(node_uuid),
                )
                if result.get('uploaded'):
                    uploaded += 1
                if result.get('error'):
                    errors += 1
            except Exception as exc:
                errors += 1
                Log.warning(
                    f'[training-agent-optimizer/tb-scan] error scanning node {node_uuid} '
                    f'for job {job_id}: {exc}'
                )

    Log.info(
        f'[training-agent-optimizer/tb-scan] scan complete: '
        f'scanned={scanned}, uploaded={uploaded}, skipped={skipped}, errors={errors}'
    )
    return {'scanned': scanned, 'uploaded': uploaded, 'skipped': skipped, 'errors': errors}


def _extract_node_uuids(job: dict) -> list[str]:
    """Extract assigned node UUIDs from a job dict."""
    raw = job.get('assigned_node_uuids_json')
    if isinstance(raw, list):
        return [str(n) for n in raw]
    if isinstance(raw, str) and raw:
        try:
            parsed = json.loads(raw)
            return [str(n) for n in parsed] if isinstance(parsed, list) else []
        except (json.JSONDecodeError, ValueError):
            return []
    return []


def _scan_node_for_job(
    plugin: Any,
    scan_cache: CacheNamespace | None,
    job_id: str,
    node_uuid: str,
) -> dict:
    """Scan a single node for a single job's TB event files.

    Returns: {uploaded: bool, file_count: int, error: bool}.
    """
    # Find TB event files on the node.
    # 使用 shlex.quote 防止路径注入（当前 _TB_LOGS_DIR 是常量，但防御性编码）。
    find_cmd = (
        f'find {shlex.quote(_TB_LOGS_DIR)} -name "events.out.tfevents.*" 2>/dev/null'
    )
    try:
        handle = plugin.host_execute_command_on_node(
            node_uuid=node_uuid,
            shell=find_cmd,
            base_path='/',
            timeout_seconds=30,
            capture_stdout=True,
        )
    except Exception as exc:
        Log.debug(
            f'[training-agent-optimizer/tb-scan] find command failed for node {node_uuid}: {exc}'
        )
        return {'uploaded': False, 'file_count': 0, 'error': True}

    # 检查命令退出码，区分"无文件"与"命令失败"
    stdout, exit_ok = _get_command_output(plugin, handle)
    if not exit_ok:
        # 命令执行失败（权限错误、路径不存在等），不当作"无文件"处理
        return {'uploaded': False, 'file_count': 0, 'error': True}
    if stdout is None:
        return {'uploaded': False, 'file_count': 0}

    event_files = [line.strip() for line in stdout.strip().splitlines() if line.strip()]
    if not event_files:
        return {'uploaded': False, 'file_count': 0}

    # Check if we already scanned these files recently (per job+node).
    now = time.time()
    if scan_cache is not None:
        last_ts = _get_last_scan_ts(scan_cache, job_id, node_uuid)
        # If we scanned less than 60 seconds ago, skip re-upload.
        if last_ts > 0 and (now - last_ts) < 60:
            return {'uploaded': False, 'file_count': len(event_files)}

    # Request artifact upload for the TB logs directory.
    namespace_key = f'{_TB_EVENTS_KEY_PREFIX}/{job_id}/{node_uuid}/'
    try:
        plugin.host_request_node_artifact_upload(
            node_uuid=node_uuid,
            local_path=_TB_LOGS_DIR,
            namespace_key=namespace_key,
            content_type='application/octet-stream',
            max_size_bytes=10 * 1024 ** 3,  # 10 GB
            expires_seconds=3600,
        )
    except Exception as exc:
        Log.warning(
            f'[training-agent-optimizer/tb-scan] artifact upload request failed '
            f'for job {job_id} node {node_uuid}: {exc}'
        )
        return {'uploaded': False, 'file_count': len(event_files), 'error': True}

    if scan_cache is not None:
        _set_last_scan_ts(scan_cache, job_id, node_uuid, now)

    Log.info(
        f'[training-agent-optimizer/tb-scan] uploaded {len(event_files)} '
        f'TB event file(s) for job {job_id} from node {node_uuid}'
    )
    return {'uploaded': True, 'file_count': len(event_files)}


def _get_command_output(plugin: Any, handle: Any) -> tuple[str | None, bool]:
    """Extract stdout from a command handle and check exit status.

    Returns (stdout, exit_ok):
        stdout: 命令输出字符串，或 None
        exit_ok: 命令是否成功完成（退出码为 0 或无退出码信息时视为 True）
    """
    try:
        status = plugin.host_get_command_handle(handle.handle_id)
        if status is not None:
            stdout = str(status.stdout or '')
            return stdout, _exit_code_ok(status.exit_code)
    except Exception as exc:
        Log.warning(
            f'[training-agent-optimizer] failed to read command handle '
            f'for tensorboard scan: {exc}'
        )
    return None, False


def _exit_code_ok(code) -> bool:
    """退出码为 0 或 None 时视为成功。"""
    if code is None:
        return True
    try:
        return int(code) == 0
    except (ValueError, TypeError):
        return True


def tensorboard_scan_handler(payload: Mapping[str, object]) -> dict:
    """Worker handler entry point for task_type='training_agent_optimizer.tensorboard_scan'."""
    return scan_tensorboard_jobs(payload)


__all__ = (
    'scan_tensorboard_jobs',
    'tensorboard_scan_handler',
    '_TB_LOGS_DIR',
    '_TB_EVENTS_KEY_PREFIX',
)
