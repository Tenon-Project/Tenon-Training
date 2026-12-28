"""运行时启动清理工作进程：取消悬挂的启动请求并回收其租约。"""
from __future__ import annotations

from datetime import datetime, timezone

from ..repositories.runtime_start_cleanup import WorkspaceRuntimeStartCleanupRepository, RuntimeStartCancellation, canonical_id


def runtime_start_cleanup_worker(plugin, payload: object) -> dict[str, object]:
    """按游标分批取消待清理的运行时启动，并自投递下一页任务。

    Args:
        plugin: 插件宿主对象，提供数据网关、运行时宿主与任务入队能力。
        payload: 任务载荷，可含 after_id 游标，不接受其它字段。

    Returns:
        含 completed、pending 计数与 next_cursor 的字典。

    Raises:
        ValueError: 载荷形状非法时抛出。
        RuntimeError: 本批次存在处理失败项时抛出，交由调度器重试。
    """
    if type(payload) is not dict or set(payload) - {'after_id'}:
        raise ValueError('runtime start cleanup payload is invalid')
    after_id = canonical_id(payload['after_id']) if 'after_id' in payload else None
    from ..api._helpers import capability_service
    from ..runtime_host import workspace_runtime_host

    repository = WorkspaceRuntimeStartCleanupRepository(plugin.ctx.data)
    host = workspace_runtime_host(plugin)
    capabilities = capability_service()
    batch = repository.pending(after_id=after_id)
    completed = pending = failed = 0
    for item in batch.items:
        try:
            result = RuntimeStartCancellation.parse(host.cancel_runtime_start(item.request), workspace_id=item.workspace_id, operation_id=item.operation_id)
            if result.lease_id is not None:
                capabilities.revoke_workspace(item.workspace_id, reason='workspace_start_failed', lease_id=result.lease_id)
            if result.state == 'cancelled':
                repository.complete(item, result, now=datetime.now(timezone.utc))
                completed += 1
            else:
                pending += 1
        except Exception:
            failed += 1
    if batch.next_cursor is not None:
        plugin.host_enqueue_task('default', 'training_workspace.runtime_start_cleanup', {'after_id': batch.next_cursor},
            idempotency_key=f"runtime-start-cleanup:{int(datetime.now(timezone.utc).timestamp()) // 60}:{batch.next_cursor}")
    if failed:
        raise RuntimeError('runtime start cleanup is incomplete')
    return {'completed': completed, 'pending': pending, 'next_cursor': batch.next_cursor}
