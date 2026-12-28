"""声明式数据（declared-data）训练任务调和入口，转发到 SDK V3 调和实现。"""

from __future__ import annotations

from collections.abc import Mapping

from src.plugin_sdk.time import system_now

from .workers_live_v3 import reconcile_job_states_handler_v3


def _plugin():
    """获取 training-core 插件实例，不可用时抛出 RuntimeError。"""
    from .. import _get_plugin

    value = _get_plugin()
    if value is None:
        raise RuntimeError("training-core 插件实例不可用")
    return value


def _default_has_runner_for_kind(kind: str) -> bool:
    """查询宿主是否能为指定运行环境类型解析出可用 runner。"""
    return bool(_plugin().host_resolve_runner(str(kind)))


# 可被测试替换的 runner 可用性判断钩子。
_has_runner_for_kind = _default_has_runner_for_kind


def reconcile_job_states_handler(payload: Mapping[str, object]) -> dict[str, int]:
    """调和训练任务状态，委托给 SDK V3 实现并注入 runner 可用性判断。

    Args:
        payload: 调和参数（须为空对象）。

    Returns:
        各项调和计数结果字典。
    """
    return reconcile_job_states_handler_v3(
        _plugin(),
        payload,
        has_runner=_has_runner_for_kind,
    )


__all__ = (
    "_has_runner_for_kind",
    "reconcile_job_states_handler",
    "system_now",
)
