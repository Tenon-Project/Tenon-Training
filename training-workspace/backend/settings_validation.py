"""工作区运行时池策略设置的保存前校验。"""
from __future__ import annotations

import uuid
from collections.abc import Mapping

from .runtime_host import workspace_runtime_host
from src.plugin_sdk.runtime import get_plugin


_TARGET_KINDS = frozenset({
    "panel_local",
    "dedicated_hosts",
    "fixed_node",
    "node_group",
})
_REQUEST_FIELDS = frozenset({"values", "changed_keys", "actor_user_id"})


def validate_runtime_pool_policy_settings(value: object) -> dict[str, bool]:
    """校验管理员提交的运行时池策略设置能否安全落盘。

    除字段形状外，还会向运行时宿主核对默认池确实存在、类型落在允许范围内且
    当前可用，避免把指向失效池的配置写进设置。

    Args:
        value: 设置校验请求，须恰含 values、changed_keys 与 actor_user_id。

    Returns:
        含 valid 标志为 True 的字典；校验不通过时以异常形式失败。

    Raises:
        ValueError: 请求字段、变更键、操作者、允许的运行位置、默认池标识或
            默认池可用性与目录响应不符时抛出。
    """
    if not isinstance(value, Mapping) or set(value) != _REQUEST_FIELDS:
        raise ValueError("Workspace Runtime Pool 设置验证请求无效")
    values = value["values"]
    changed_keys = value["changed_keys"]
    actor_user_id = value["actor_user_id"]
    if not isinstance(values, Mapping):
        raise ValueError("Workspace Runtime Pool 设置候选值无效")
    if (
        not isinstance(changed_keys, list)
        or any(type(item) is not str for item in changed_keys)
    ):
        raise ValueError("Workspace Runtime Pool 设置变更键无效")
    if (
        actor_user_id is not None
        and (
            isinstance(actor_user_id, bool)
            or not isinstance(actor_user_id, int)
            or actor_user_id < 1
        )
    ):
        raise ValueError("Workspace Runtime Pool 设置操作者无效")

    allowed = values.get("allowed_runtime_target_kinds")
    default_pool_id = values.get("default_runtime_pool_id")
    allow_selection = values.get("allow_project_pool_selection")
    if (
        not isinstance(allowed, list)
        or not allowed
        or any(type(item) is not str or item not in _TARGET_KINDS for item in allowed)
        or len(set(allowed)) != len(allowed)
    ):
        raise ValueError("Workspace 允许的运行位置必须是非空且不重复的合法列表")
    if type(allow_selection) is not bool:
        raise ValueError("允许项目选择 Runtime Pool 必须是布尔值")
    if default_pool_id == "":
        # 空值表示管理员尚未选择默认 Pool。创建服务会在没有显式项目选择
        # 时返回可识别的配置冲突；设置校验不应让插件初始状态无法保存。
        return {"valid": True}
    try:
        normalized_pool_id = str(uuid.UUID(str(default_pool_id)))
    except (AttributeError, TypeError, ValueError) as error:
        raise ValueError("Workspace 默认 Runtime Pool 必须是 UUID") from error
    if normalized_pool_id != default_pool_id:
        raise ValueError("Workspace 默认 Runtime Pool 必须是规范 UUID")

    plugin = get_plugin("training-workspace")
    system_user_id = int(plugin.host_get_system_audit_user_id())
    pools = workspace_runtime_host(plugin).list_pools({
        "user_id": actor_user_id or system_user_id,
        "username": "workspace-settings-validator",
        "is_superuser": True,
    })
    if not isinstance(pools, (tuple, list)):
        raise ValueError("Runtime Pool 目录响应无效")
    default_pool = None
    for item in pools:
        if not isinstance(item, Mapping):
            raise ValueError("Runtime Pool 目录条目无效")
        if str(item.get("id") or "") == normalized_pool_id:
            default_pool = item
            break
    if default_pool is None:
        raise ValueError("Workspace 默认 Runtime Pool 不存在或已停用")
    if str(default_pool.get("target_kind") or "") not in set(allowed):
        raise ValueError("Workspace 默认 Runtime Pool 类型不在允许范围")
    if (
        default_pool.get("available") is not True
        or default_pool.get("draining") is not False
    ):
        raise ValueError("Workspace 默认 Runtime Pool 当前不可用")
    return {"valid": True}


__all__ = ["validate_runtime_pool_policy_settings"]
