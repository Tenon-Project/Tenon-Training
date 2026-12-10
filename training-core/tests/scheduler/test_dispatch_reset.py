"""``uncertain`` 派发缓存的管理重置出口。

``uncertain`` 表示「上次派发可能已经启动了执行资源」，正常流程永久禁止
自动重放——没有管理出口时任务只能卡在 allocating。这里验证输入校验、
跨 runner 清理与重新入队行为。
"""
from __future__ import annotations

import pytest

from src.plugin_sdk.errors import PluginValidationError

pytestmark = pytest.mark.security


DISPATCH_ID = 'a' * 64


@pytest.mark.parametrize('dispatch_id', ['', 'abc', 'A' * 64, 'z' * 64, 'a' * 63])
def test_strict_dispatch_id_rejects_malformed_values(dispatch_id: str):
    """dispatch_id 必须是 64 位小写十六进制。"""
    from backend.scheduler.services.plugin_apis_v3 import _strict_dispatch_id

    with pytest.raises(ValueError):
        _strict_dispatch_id(dispatch_id)


def test_strict_dispatch_id_accepts_sha256_hex():
    """合法 SHA-256 十六进制串原样返回。"""
    from backend.scheduler.services.plugin_apis_v3 import _strict_dispatch_id

    assert _strict_dispatch_id(DISPATCH_ID) == DISPATCH_ID


def test_reset_clears_runner_cache_and_requeues(monkeypatch):
    """命中缓存的 runner 被记录，队列条目按默认 requeue 重新入队。"""
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.plugin_apis_v3 import SchedulerPluginApiV3
    from compute_test_helpers import compute_test_host

    host = compute_test_host()
    repository = SchedulerDataRepository(host.context().data)
    calls: list[tuple[str, str, object]] = []
    requeued: list[str] = []

    def call_runner(plugin_id: str, api_name: str, *, payload: object) -> object:
        calls.append((plugin_id, api_name, payload))
        return {'cleared': plugin_id == 'training-runner-docker'}

    api = SchedulerPluginApiV3(
        repository,
        call_training_core=lambda *_a, **_k: None,
        call_runner=call_runner,
        write_audit=lambda *_a, **_k: None,
    )
    # 重新入队涉及 GPU 分配守卫等真实仓储写入；这里只验证「调用被编排」，
    # 入队本身的行为由 requeue 用例覆盖。类带 __slots__，只能 patch 类方法。
    monkeypatch.setattr(
        SchedulerPluginApiV3, 'requeue_queue_entry',
        lambda _self, _actor, *, job_id: requeued.append(job_id) or {'job_id': job_id, 'new_state': 'waiting'},
    )
    result = api.reset_job_dispatch(
        {'user_id': 7, 'is_superuser': True},
        job_id='job-reset',
        dispatch_id=DISPATCH_ID,
    )
    assert result['cleared'] is True
    assert result['cleared_by'] == ['training-runner-docker']
    assert {item[0] for item in calls} == {'training-runner-docker', 'training-runner-venv'}
    assert all(item[1] == 'training.runner.dispatch.reset' for item in calls)
    assert requeued == ['job-reset']
    assert result['requeue']['job_id'] == 'job-reset'


def test_reset_targets_single_runner_and_skips_requeue():
    """指定 runner_kind 时只通知一个 runner；requeue=False 不重新入队。"""
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.plugin_apis_v3 import SchedulerPluginApiV3
    from compute_test_helpers import compute_test_host

    repository = SchedulerDataRepository(compute_test_host().context().data)
    calls: list[str] = []
    api = SchedulerPluginApiV3(
        repository,
        call_training_core=lambda *_a, **_k: None,
        call_runner=lambda plugin_id, _api, *, payload: calls.append(plugin_id) or {'cleared': False},
        write_audit=lambda *_a, **_k: None,
    )
    result = api.reset_job_dispatch(
        {'user_id': 7, 'is_superuser': True},
        job_id='job-x',
        dispatch_id=DISPATCH_ID,
        runner_kind='venv',
        requeue=False,
    )
    assert calls == ['training-runner-venv']
    assert result['requeue'] == {}
    assert result['cleared'] is False


def test_reset_rejects_malformed_dispatch_id_before_any_call():
    """非法 dispatch_id 在触达 runner 之前就被拒绝。"""
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.plugin_apis_v3 import SchedulerPluginApiV3
    from compute_test_helpers import compute_test_host

    calls: list[str] = []
    api = SchedulerPluginApiV3(
        SchedulerDataRepository(compute_test_host().context().data),
        call_training_core=lambda *_a, **_k: None,
        call_runner=lambda plugin_id, _api, *, payload: calls.append(plugin_id) or {},
        write_audit=lambda *_a, **_k: None,
    )
    with pytest.raises(PluginValidationError):
        api.reset_job_dispatch(
            {'user_id': 7, 'is_superuser': True},
            job_id='job-x',
            dispatch_id='not-a-hash',
        )
    assert calls == []


def test_reset_requires_admin_role():
    """普通用户不得重置派发状态。"""
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.plugin_apis_v3 import SchedulerPluginApiV3
    from compute_test_helpers import compute_test_host

    api = SchedulerPluginApiV3(
        SchedulerDataRepository(compute_test_host().context().data),
        call_training_core=lambda *_a, **_k: None,
        call_runner=lambda *_a, **_k: {},
        write_audit=lambda *_a, **_k: None,
    )
    with pytest.raises(Exception) as error:
        api.reset_job_dispatch(
            {'user_id': 9, 'is_superuser': False},
            job_id='job-x',
            dispatch_id=DISPATCH_ID,
        )
    message = str(error.value)
    assert 'admin' in message.lower() or '权限' in message
