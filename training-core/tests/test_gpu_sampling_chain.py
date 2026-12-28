"""按进程加速器采样链路的集成回归测试。

覆盖审查发现的四类真实缺陷，任何一项回归都会让训练任务级加速器曲线失效：

1. 事件订阅：heartbeat 必须注册为事件订阅，否则资源样本永不落库。
2. 网关返回：``gpu_process.read`` 必须返回普通映射，且 ``enabled=False``
   能被策略层正确识别（否则关闭后无法重新开启）。
3. 下发载荷：节点动作必须携带 ``node_uuid``，否则节点端直接丢弃。
4. actor 形态：调度器信封里的 ``service_caller_plugin_id`` 不得导致拒绝。
"""
from __future__ import annotations

import pytest

from src.apps.plugin.core.sdk_adapter import _coerce_gpu_process_actor


# 采样链路测试统一使用的目标节点标识。
NODE_UUID = "11111111-2222-3333-4444-555555555555"


def test_heartbeat_is_registered_as_event_subscription():
    """heartbeat 必须在合并后的 manifest 中以事件形式声明。

    `@plugin_hook` 只能被显式触发，收不到事件总线上的心跳；一旦误改回
    hook，任务级资源曲线会永久为空。
    """
    import sys
    from pathlib import Path

    tests_dir = Path(__file__).resolve().parent
    plugin_root = tests_dir.parent
    for path in (str(plugin_root), str(tests_dir)):
        if path not in sys.path:
            sys.path.insert(0, path)

    from training_core_manifest_utils import effective_manifest

    events = {
        item.get('name')
        for item in (effective_manifest().get('events') or [])
        if isinstance(item, dict)
    }
    assert 'runner.exec.heartbeat' in events


def test_heartbeat_handler_accepts_plugin_event():
    """事件总线传 PluginEvent，处理器必须能从 data 中取出心跳字段。"""
    from src.plugin_sdk.events import PluginEvent

    from backend.services.scheduler_hooks import _heartbeat_payload

    event = PluginEvent(
        name='runner.exec.heartbeat',
        data={'job_id': 'job-1', 'handle_id': 'h-1', 'ts': 1_700_000_000_000},
        source_plugin='training-runner-docker',
    )

    payload = _heartbeat_payload((event,), {})

    assert payload == {
        'job_id': 'job-1', 'handle_id': 'h-1', 'ts': 1_700_000_000_000,
    }


def test_heartbeat_handler_accepts_plain_mapping():
    """直接调用（单元测试与 hook 触发）仍需支持映射入参。"""
    from backend.services.scheduler_hooks import _heartbeat_payload

    mapping = {'job_id': 'job-1'}
    assert _heartbeat_payload((mapping,), {}) is mapping
    assert _heartbeat_payload((), {'job_id': 'job-2'}) == {'job_id': 'job-2'}


def test_gateway_serializes_config_to_mapping():
    """网关必须把配置对象序列化为映射，避免插件依赖宿主内部类型。"""
    import inspect

    from src.apps.plugin.core.sdk_adapter import PluginCapabilityGateway

    source = inspect.getsource(PluginCapabilityGateway._gpu_process_read)
    assert '"enabled": bool(config.enabled)' in source
    assert 'return config' not in source


def test_dispatch_payload_carries_node_uuid():
    """节点端 per-proc GPU 动作必须把 node_uuid 交给 typed RPC。"""
    from src.apps.plugin.core.port_adapters import PerProcessGpuPortAdapter

    calls: list[tuple[str, dict]] = []

    class _Rpc:
        """记录 typed RPC 调用参数的替身 RPC 客户端。"""

        def configure_per_proc_gpu(self, node_uuid: str, **kwargs) -> None:
            """记录单次 per-proc GPU 配置调用的节点与参数。

            Args:
                node_uuid: 目标节点 UUID。
                **kwargs: 采样控制参数。
            """
            calls.append((node_uuid, kwargs))

    adapter = PerProcessGpuPortAdapter(process_rpc=_Rpc(), cache_backend=_FakeCache())
    from src.apps.plugin.ports.command import ActorContext

    adapter.enable(ActorContext(user_id=1, allowed_nodes=(NODE_UUID,)), NODE_UUID)

    assert calls[0][0] == NODE_UUID
    assert calls[0][1]['mode'] == 'enable'
    assert calls[0][1]['enabled'] is True


def test_dispatch_uses_typed_rpc_with_actor_identity():
    """采样控制动作经 typed RPC 下发并携带调用人，不再拼装未签名的 WS payload。"""
    from src.apps.plugin.core.port_adapters import PerProcessGpuPortAdapter

    calls: list[tuple[str, dict]] = []

    class _Rpc:
        """记录 typed RPC 调用参数的替身 RPC 客户端。"""

        def configure_per_proc_gpu(self, node_uuid: str, **kwargs) -> None:
            """记录单次 per-proc GPU 配置调用的节点与参数。

            Args:
                node_uuid: 目标节点 UUID。
                **kwargs: 采样控制参数。
            """
            calls.append((node_uuid, kwargs))

    adapter = PerProcessGpuPortAdapter(process_rpc=_Rpc(), cache_backend=_FakeCache())
    from src.apps.plugin.ports.command import ActorContext

    adapter.enable(ActorContext(user_id=7, allowed_nodes=(NODE_UUID,)), NODE_UUID)

    kwargs = calls[0][1]
    assert kwargs['actor_user_id'] == 7
    assert kwargs['sample_interval_seconds'] > 0
    assert not hasattr(adapter, '_node_command_bus')


class _FakeCache:
    """最小缓存替身。"""

    def __init__(self) -> None:
        """初始化空的键值存储。"""
        self.data: dict = {}

    def get(self, key):
        """按键读取缓存值。

        Args:
            key: 缓存键。

        Returns:
            命中时返回值，未命中返回 None。
        """
        return self.data.get(key)

    def set(self, key, value, timeout=None):
        """写入缓存值（替身实现忽略超时）。

        Args:
            key: 缓存键。
            value: 待写入的值。
            timeout: 过期秒数，替身实现不使用。

        Returns:
            None: 只写内存字典，不返回结果。
        """
        self.data[key] = value


def test_scheduler_actor_envelope_is_accepted():
    """调度器信封带 service_caller_plugin_id，必须被接受。

    信封本身不带节点授权，由 Runner 在调用采样端口前补上单节点范围。
    """
    actor = _coerce_gpu_process_actor({
        'user_id': 7,
        'is_superuser': False,
        'service_caller_plugin_id': 'training-scheduler',
        'allowed_nodes': [NODE_UUID],
    })

    assert actor.user_id == 7
    assert actor.allowed_nodes == (NODE_UUID,)
    assert actor.is_superuser is False


def test_sampling_actor_rejects_non_admin_without_node():
    """没有 user_id 的 actor 不能借采样扩大权限。"""
    with pytest.raises(ValueError):
        _coerce_gpu_process_actor({
            'user_id': 0,
            'allowed_nodes': [NODE_UUID],
        })


def test_unknown_actor_field_is_still_rejected():
    """放宽 service_caller_plugin_id 不得放行其他未知字段。"""
    with pytest.raises(ValueError):
        _coerce_gpu_process_actor({
            'user_id': 7,
            'allowed_nodes': [NODE_UUID],
            'unexpected_field': 'x',
        })