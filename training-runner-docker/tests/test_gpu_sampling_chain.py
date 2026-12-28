"""按进程加速器采样链路中属于 Runner 侧的回归测试。

覆盖审查发现的真实缺陷：配置对象真值误判（关闭后无法重新开启）与
actor 节点范围收窄（否则非超管 Runner 永远无法通过宿主节点校验）。
"""
from __future__ import annotations

from types import SimpleNamespace

import importlib

import pytest

from src.apps.plugin.core.sdk_adapter import _coerce_gpu_process_actor
from src.apps.plugin.ports.per_process_gpu import PerProcessGpuConfig


NODE_UUID = "11111111-2222-3333-4444-555555555555"


@pytest.fixture()
def sampling():
    """导入并返回 Runner 侧的 GPU 采样服务模块。"""
    return importlib.import_module('backend.services.gpu_sampling')


def test_disable_then_enable_roundtrip_uses_plain_mapping(sampling):
    """关闭后必须能重新开启：策略层依赖 enabled 布尔值而非对象真值。"""
    assert sampling._is_enabled({'enabled': False}) is False
    assert sampling._is_enabled({'enabled': True}) is True
    assert sampling._is_enabled(None) is False


def test_per_process_config_object_is_not_treated_as_enabled(sampling):
    """宿主配置对象不能被当作真值，否则关闭后无法恢复采样。"""
    disabled = PerProcessGpuConfig(
        enabled=False,
        sample_interval_seconds=5,
        batch_seconds=30,
        max_samples_per_batch=60,
    )
    assert sampling._is_enabled(disabled) is False


def test_non_mapping_config_is_unknown_not_enabled(sampling):
    """非映射形态按未知处理，交由策略层重新启用。"""
    assert sampling._is_enabled(SimpleNamespace(enabled=True)) is False


def test_sampling_actor_scopes_to_single_node(sampling):
    """Runner 必须把 actor 的节点范围收窄到本任务分配的节点。"""
    actor = sampling._sampling_actor({'user_id': 9, 'is_superuser': False}, NODE_UUID)

    assert actor == {
        'user_id': 9,
        'is_superuser': False,
        'allowed_nodes': [NODE_UUID],
    }
    coerced = _coerce_gpu_process_actor(actor)
    assert coerced.allowed_nodes == (NODE_UUID,)


def test_sampling_actor_is_accepted_by_host_port(sampling):
    """收窄后的 actor 必须能通过宿主端口校验，否则采样永不生效。"""
    actor = sampling._sampling_actor({'user_id': 9}, NODE_UUID)
    coerced = _coerce_gpu_process_actor(actor)
    assert coerced.user_id == 9
    assert NODE_UUID in coerced.allowed_nodes


def test_sampling_actor_requires_positive_user(sampling):
    """没有有效 user_id 时不得构造出可用的采样 actor。"""
    actor = sampling._sampling_actor({}, NODE_UUID)
    with pytest.raises(ValueError):
        _coerce_gpu_process_actor(actor)


def test_enable_uses_scoped_actor(sampling):
    """启用调用必须使用收窄后的 actor，而不是哨兵原始信封。"""
    seen: list = []

    def read(actor, node_uuid):
        """记录读配置时收到的 actor，返回空配置。"""
        seen.append(('read', actor))
        return None

    def enable(actor, node_uuid, **kwargs):
        """记录启用采样时收到的 actor。"""
        seen.append(('enable', actor))

    sampling.ensure_sampling_enabled(
        actor_context={'user_id': 5, 'service_caller_plugin_id': 'training-scheduler'},
        node_uuid=NODE_UUID,
        job_id='job-1',
        enable=enable,
        read_config=read,
        is_node_busy=lambda node, job: False,
    )

    for _, actor in seen:
        assert actor['allowed_nodes'] == [NODE_UUID]
        assert actor['user_id'] == 5
        # 来源标记不得透传给端口
        assert 'service_caller_plugin_id' not in actor


def test_release_uses_scoped_actor(sampling):
    """关闭调用同样必须使用收窄后的 actor。"""
    seen: list = []

    def disable(actor, node_uuid):
        """记录关闭采样时收到的 actor。"""
        seen.append(actor)

    sampling.release_sampling(
        actor_context={'user_id': 6},
        node_uuid=NODE_UUID,
        job_id='job-1',
        disable=disable,
        is_node_busy=lambda node, job: False,
    )

    assert seen[0]['allowed_nodes'] == [NODE_UUID]
    assert seen[0]['user_id'] == 6