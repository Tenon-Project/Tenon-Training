"""公开代码快照 worker 入口，底层由 API-v2 实现支撑。"""

from __future__ import annotations

from collections.abc import Mapping

from .. import _get_plugin
from .code_snapshot_worker_v3 import CODE_SNAPSHOT_MATERIALIZE_TASK_TYPE
from .workers_live_v3 import code_snapshot_materialize_handler_v3


def materialize_code_snapshot(payload: Mapping[str, object]) -> dict[str, object]:
    """物化一份代码快照：校验入参后将任务转发给 v3 处理器。

    Args:
        payload: 任务负载，必须包含 ``snapshot_id``。

    Returns:
        处理结果字典：插件实例缺失或参数非法时返回失败状态，
        否则透传 v3 处理器的返回结果。
    """
    snapshot_id = str(payload.get("snapshot_id") or "").strip()
    if not snapshot_id:
        return {"status": "failed", "error_message": "缺少 snapshot_id"}
    plugin = _get_plugin()
    if plugin is None:
        return {
            "status": "failed",
            "error_message": "training-core plugin instance is not available",
        }
    return code_snapshot_materialize_handler_v3(plugin, payload)


__all__ = ("CODE_SNAPSHOT_MATERIALIZE_TASK_TYPE", "materialize_code_snapshot")
