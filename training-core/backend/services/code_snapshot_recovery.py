"""代码快照恢复：重投超时物化任务并补建托管仓库的首个默认分支快照。"""
from src.plugin_sdk.errors import PluginConflictError
from src.plugin_sdk.logger import Log
from src.plugin_sdk.time import system_now

from .. import _get_plugin
from ..exceptions import ValidationError
from ..repositories.code_delivery import CodeDeliveryRepository, CodeSnapshotRecord
from .code_snapshot_worker_v3 import CODE_SNAPSHOT_CLAIM_TIMEOUT, CODE_SNAPSHOT_MATERIALIZE_TASK_TYPE

CODE_SNAPSHOT_RECOVERY_TASK_TYPE = 'training_core.recover_code_snapshots'


def reconcile_code_snapshots(payload: dict[str, object] | None = None) -> dict[str, int]:
    """恢复超时物化任务，并补建托管仓库的首个默认分支快照。

    遍历超过认领超时窗口的过期快照候选并重新入队物化任务；
    另对托管仓库首个快照失败的候选补建。以幂等键去重，
    认领冲突（已被其他 worker 领取）的候选直接跳过。

    Args:
        payload: 可选负载，仅允许 ``limit`` 键控制单轮处理上限（1-100，默认 100）。

    Returns:
        包含 ``claimed``（认领数）、``enqueued``（入队成功数）与
        ``failed``（入队失败数）的统计字典。

    Raises:
        ValidationError: 负载类型非法或 limit 超出 1-100 范围时抛出。
    """
    value = {} if payload is None else payload
    if type(value) is not dict or set(value) - {'limit'}:
        raise ValidationError('代码镜像恢复参数无效')
    limit = value.get('limit', 100)
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValidationError('代码镜像恢复 limit 必须在 1 到 100 之间')
    plugin = _get_plugin()
    repository = CodeDeliveryRepository(plugin.ctx.data)
    now = system_now()
    cutoff = now - CODE_SNAPSHOT_CLAIM_TIMEOUT
    result = {'claimed': 0, 'enqueued': 0, 'failed': 0}

    def enqueue(current: CodeSnapshotRecord) -> None:
        """认领单条代码镜像恢复记录并投递物化任务（幂等键去重）。"""
        result['claimed'] += 1
        try:
            plugin.host_enqueue_task('default', CODE_SNAPSHOT_MATERIALIZE_TASK_TYPE,
                {'snapshot_id': current.id},
                idempotency_key=f'code-snapshot-recovery:{current.id}:{current.version}')
        except Exception as exc:
            result['failed'] += 1
            Log.warning(f'[training-core/code-snapshot] 恢复任务入队失败：{type(exc).__name__}')
        else:
            result['enqueued'] += 1

    for candidate in repository.stale_snapshot_candidates(cutoff=cutoff, limit=limit):
        try:
            current = repository.claim_snapshot_recovery(candidate, cutoff=cutoff)
        except PluginConflictError:
            continue
        if current is not None:
            enqueue(current)

    remaining = min(10, limit - result['claimed'])
    if remaining:
        for candidate in repository.failed_bootstrap_candidates(now=now, limit=remaining):
            try:
                current = repository.retry_first_snapshot(candidate, now=now)
            except PluginConflictError:
                continue
            if current is not None:
                enqueue(current)
    return result
