"""训练调度 GPU 清单节点选择回归测试。"""
from __future__ import annotations

from typing import cast

from src.plugin_sdk import PluginService
from src.plugin_sdk.system.nodes import NodeSummary


class _SchedulerPlugin:
    """用于验证调度器节点查询参数的最小插件替身。"""

    def __init__(self, nodes: tuple[NodeSummary, ...]) -> None:
        self._nodes = nodes
        self.online_only_requests: list[bool] = []

    def get_inventory_nodes(self) -> tuple[NodeSummary, ...]:
        """记录在线筛选参数并返回已模拟的在线节点。"""
        self.online_only_requests.append(True)
        return self._nodes


class _FailingSchedulerPlugin:
    """模拟节点目录暂不可用的调度器插件。"""

    def get_inventory_nodes(self) -> tuple[NodeSummary, ...]:
        """模拟节点查询失败。"""
        raise RuntimeError("node directory unavailable")


def test_inventory_targets_only_online_nodes() -> None:
    """GPU 清单刷新只能请求 NodePort 标记为在线的节点。"""
    from backend.scheduler import _list_online_node_uuids

    plugin = _SchedulerPlugin((
        NodeSummary("node-online", "online", "online"),
        NodeSummary("node-no-action", "no-action", "online"),
        NodeSummary("node-command-disabled", "command-disabled", "online"),
        NodeSummary("", "invalid", "online"),
    ))

    node_uuids = _list_online_node_uuids(cast(PluginService, plugin))

    assert node_uuids == ("node-online", "node-no-action", "node-command-disabled")
    assert plugin.online_only_requests == [True]


def test_command_probe_defers_authorization_to_host_command_port() -> None:
    """SDK 节点摘要不泄漏命令能力，最终授权由 Host 命令端口执行。"""
    from backend.scheduler import _list_command_probe_node_uuids

    plugin = _SchedulerPlugin((
        NodeSummary("node-online", "online", "online"),
        NodeSummary("node-no-action", "no-action", "online"),
        NodeSummary("node-command-disabled", "command-disabled", "online"),
    ))

    node_uuids = _list_command_probe_node_uuids(cast(PluginService, plugin))

    assert node_uuids == ("node-online", "node-no-action", "node-command-disabled")
    assert plugin.online_only_requests == [True]


def test_inventory_skips_probe_when_online_node_query_fails() -> None:
    """节点在线状态不可得时不得回退到全部登记节点。"""
    from backend.scheduler import _list_online_node_uuids

    node_uuids = _list_online_node_uuids(cast(PluginService, _FailingSchedulerPlugin()))

    assert node_uuids == ()


def test_inventory_queries_declared_telemetry_port() -> None:
    """在线节点库存优先经宿主 TelemetryPort 查询，不能直接访问 TDengine。"""
    from src.plugin_sdk.telemetry import TelemetryRow

    from backend.scheduler import _query_node_accelerator_telemetry

    class _TelemetryPlugin:
        """记录遥测查询参数并返回固定加速器行的替身插件。"""

        def __init__(self) -> None:
            """初始化调用记录容器。"""
            self.calls = []

        def host_query_telemetry(self, actor_context, super_table, filters=(), time_range=None, aggregation=None):
            """记录入参并返回一行模拟的加速器遥测数据。"""
            self.calls.append((actor_context, super_table, filters, time_range, aggregation))
            return (
                TelemetryRow(
                    ts=123000,
                    tags=(
                        ('node_uuid', 'node-online'),
                        ('accelerator_id', 'GPU-aaa'),
                        ('vendor', 'NVIDIA'),
                        ('name', 'Tesla V100-SXM2-16GB'),
                    ),
                    values=(('memory_total', 17179869184),),
                ),
            )

    plugin = _TelemetryPlugin()
    rows = _query_node_accelerator_telemetry(cast(PluginService, plugin), 'node-online', now_ts=500)

    assert rows == ({
        'ts': 123000,
        'node_uuid': 'node-online',
        'accelerator_id': 'GPU-aaa',
        'vendor': 'NVIDIA',
        'name': 'Tesla V100-SXM2-16GB',
        'memory_total': 17179869184,
    },)
    actor_context, super_table, filters, time_range, aggregation = plugin.calls[0]
    assert actor_context.is_superuser is True
    assert super_table == 'st_node_accelerator'
    assert filters[0].field == 'node_uuid'
    assert filters[0].value == 'node-online'
    # 窗口必须覆盖节点遥测采样间隔；只固定上界与有效区间，不锁死具体宽度。
    assert time_range.start_ts <= 500
    assert time_range.end_ts == 500
    assert aggregation is None
