"""把排队中的自动停止预警与当前工作区/运行时事实做一致性校验。

入队与预警标记 CAS 之间存在竞态，因此只接受完全匹配的原始版本或恰好一次
标记更新，其余情况一律 fail closed，避免对已变化的租约发出误导预警。
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Mapping

from src.plugin_sdk.data import DataClient, DataFilter, DataQuery, RecordKey


def _aware(value: object) -> datetime | None:
    """把取值归一为带时区的 datetime，无法确定时区时返回 None。"""
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    return value if isinstance(value, datetime) and value.utcoffset() is not None else None


def current_automatic_stop_notice(
    data: DataClient, *, workspace_id: str, project_id: str, expected_version: int,
    reason: str, lease: Mapping[str, object], now: datetime,
) -> bool:
    """尽力型预警只允许投向仍然有效的活跃租约。

    入队与预警标记 CAS 可能发生竞态：接受完全一致的原始版本，或恰好一次
    标记更新；其余变化一律 fail closed。

    Args:
        data: 数据客户端，用于在事务内读取工作区与绑定事实。
        workspace_id: 目标工作区标识。
        project_id: 目标项目标识，用于核对归属未变。
        expected_version: 入队时观察到的工作区版本号。
        reason: 预警原因，限 idle_timeout 与 max_runtime。
        lease: 入队时的租约快照。
        now: 当前判定时刻。

    Returns:
        事实仍然一致返回 True；任一条件不满足返回 False。
    """
    if type(data) is not DataClient or reason not in {"idle_timeout", "max_runtime"}:
        return False
    if (type(expected_version) is not int or expected_version < 1
            or lease.get("workspace_id") != workspace_id or lease.get("active") is not True
            or type(lease.get("fencing_epoch")) is not int or lease["fencing_epoch"] < 1
            or type(lease.get("placement_version")) is not int or lease["placement_version"] < 1
            or type(lease.get("lease_id")) is not str):
        return False
    expiry = _aware(lease.get("expires_at"))
    if expiry is None or expiry <= now:
        return False
    with data.transaction() as tx:
        row = tx.repository("Workspace").get(key=RecordKey(workspace_id))
        if row is None or type(row.version) is not int:
            return False
        fields = row.fields
        wanted_states = {"idle"} if reason == "idle_timeout" else {"running", "idle"}
        if (fields.get("project_id") != project_id or fields.get("state") not in wanted_states
                or fields.get("desired_state") != "running" or fields.get("deleted_at") is not None):
            return False
        deadline = _aware(fields.get("idle_deadline" if reason == "idle_timeout" else "max_run_deadline"))
        if deadline is None or not now < deadline <= now + timedelta(seconds=120):
            return False
        marker = fields.get("stop_notice_sent_at")
        if row.version == expected_version:
            if marker is not None:
                return False
        elif row.version == expected_version + 1:
            marked_at = _aware(marker)
            if marked_at is None or not now - timedelta(seconds=120) <= marked_at <= now:
                return False
        else:
            return False
        page = tx.repository("WorkspaceRuntimeBinding").list(DataQuery(
            filters=(DataFilter("workspace_id", "eq", workspace_id),), page_size=2,
        ))
        if page.total != 1 or len(page.records) != 1:
            return False
        binding = page.records[0].fields
        return (
            binding.get("workspace_id") == workspace_id and binding.get("runtime_state") == "active"
            and binding.get("lease_id") == lease["lease_id"]
            and binding.get("placement_version") == lease["placement_version"]
        )
