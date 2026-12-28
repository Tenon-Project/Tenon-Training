"""调度器派发 Plugin API（ensure/commit）的契约测试。

覆盖真实 ensure→commit 两阶段的版本号推进、非规范载荷与不可信调用方的前置拒绝，
以及 plugin_api Hook 的固定命名声明。
"""

from __future__ import annotations

from contextlib import ExitStack
from datetime import timedelta
from types import SimpleNamespace

import pytest

from test_v3_training_job_state_repository import (
    _DISPATCH_ID,
    _TRANSITIONED_AT,
    _create_job,
    _job_host,
)


def _payload(job_id: str, version: int, *, transitioned_at=None) -> dict[str, object]:
    """组装一份字段完整的派发请求载荷，transitioned_at 缺省使用固定时间戳。"""
    timestamp = transitioned_at or _TRANSITIONED_AT
    return {
        "project_id": "project-a",
        "job_id": job_id,
        "node_uuid": "node-a",
        "expected_job_version": version,
        "dispatch_id": _DISPATCH_ID,
        "runner_kind": "docker",
        "runner_plugin_id": "training-runner-docker",
        "exec_handle_id": f"dispatch-{_DISPATCH_ID}",
        "allocation_ids": ["allocation-1", "allocation-2"],
        "transitioned_at": timestamp.isoformat(),
    }


def _bound_scheduler_call(host):
    """绑定宿主上下文与 core 进程内调度器的调用上下文，返回退出时还原的栈。"""
    from src.apps.plugin.core.invocation import (
        InvocationContextManager,
        create_invocation_context,
    )
    from src.plugin_sdk.runtime import bind_context

    stack = ExitStack()
    import backend

    previous_plugin = backend._plugin_instance
    backend._plugin_instance = SimpleNamespace(
        host_issue_invocation_delegation=lambda **_kwargs: SimpleNamespace(
            reference="delegation-ref",
        ),
    )
    stack.callback(setattr, backend, "_plugin_instance", previous_plugin)
    stack.enter_context(bind_context(host.context()))
    stack.enter_context(InvocationContextManager(create_invocation_context(
        caller_plugin_id="training-scheduler",
        target_plugin_id="training-core",
        capability="plugin.api",
        callable_name="training.job.dispatch.ensure.v3",
    )))
    return stack


def test_scheduler_dispatch_api_runs_real_ensure_then_commit_with_original_version():
    """验证 ensure 与 commit 两阶段按原始版本号推进作业状态至 dispatching。"""
    from backend.services.v3_scheduler_job_api import (
        commit_dispatch_from_plugin_api,
        ensure_dispatch_from_plugin_api,
    )

    host = _job_host()
    job = _create_job(host)
    request = _payload(str(job.key.id), job.version)

    with _bound_scheduler_call(host):
        prepared = ensure_dispatch_from_plugin_api(request)
        committed = commit_dispatch_from_plugin_api({
            **request,
            "transitioned_at": (
                _TRANSITIONED_AT + timedelta(minutes=1)
            ).isoformat(),
        })

    assert prepared == {
        "phase": "prepared",
        "replayed": False,
        "delegation_reference": "delegation-ref",
        "job": {
            "job_id": str(job.key.id),
            "project_id": "project-a",
            "state": "allocating",
            "version": job.version + 1,
            "runner_kind": "docker",
            "runner_plugin_id": "training-runner-docker",
            "dispatch_id": _DISPATCH_ID,
            "exec_handle_id": f"dispatch-{_DISPATCH_ID}",
            "node_uuid": "node-a",
            "allocation_ids": ["allocation-1", "allocation-2"],
            "state_changed_at": _TRANSITIONED_AT.isoformat(),
        },
    }
    assert committed["phase"] == "committed"
    assert committed["replayed"] is False
    assert committed["job"]["version"] == job.version + 2
    assert committed["job"]["state"] == "dispatching"


@pytest.mark.parametrize(
    "mutation",
    (
        {"extra": True},
        {"expected_job_version": True},
        {"allocation_ids": ("allocation-1",)},
        {"transitioned_at": "2026-07-16T08:30:00Z"},
    ),
)
def test_scheduler_dispatch_api_rejects_noncanonical_payloads_before_data_access(
    mutation: dict[str, object],
):
    """验证多余字段、类型错误与非单调时间戳在触达数据层之前即被拒绝。"""
    from backend.services.v3_scheduler_job_api import ensure_dispatch_from_plugin_api

    host = _job_host()
    job = _create_job(host)
    request = _payload(str(job.key.id), job.version)
    request.update(mutation)
    start = len(host.gateway.calls)

    with _bound_scheduler_call(host), pytest.raises((TypeError, ValueError)):
        ensure_dispatch_from_plugin_api(request)

    assert host.gateway.calls[start:] == []


def test_scheduler_dispatch_api_rejects_untrusted_caller_before_data_access():
    """验证非 core 进程内的调用方（如 runner 插件）被拒绝且不进入事务。"""
    from src.apps.plugin.core.invocation import (
        InvocationContextManager,
        create_invocation_context,
    )
    from backend.services.v3_scheduler_job_api import ensure_dispatch_from_plugin_api
    from src.plugin_sdk.runtime import bind_context

    host = _job_host()
    job = _create_job(host)
    with (
        bind_context(host.context()),
        InvocationContextManager(create_invocation_context(
            caller_plugin_id="training-runner-docker",
            target_plugin_id="training-core",
            capability="plugin.api",
            callable_name="training.job.dispatch.ensure.v3",
        )),
        # 合并后派发 API 只接受 core 进程内调度器身份；runner 等外部调用方一律拒绝。
        pytest.raises(PermissionError, match="core 进程内调度器调用"),
    ):
        ensure_dispatch_from_plugin_api(_payload(str(job.key.id), job.version))

    assert not [
        call
        for call in host.gateway.calls
        if call[0].startswith("data:_transaction")
    ]


def test_scheduler_dispatch_plugin_api_hooks_are_declared_with_fixed_names():
    """验证派发 ensure/commit 两个 plugin_api Hook 以固定名称完成声明。"""
    import backend.hooks  # noqa: F401
    from src.plugin_sdk.hooks import declared_hooks_for_module

    names = {
        item["name"]
        for item in declared_hooks_for_module("backend.hooks")
        if item["type"] == "plugin_api"
    }

    assert {
        "training.job.dispatch.ensure.v3",
        "training.job.dispatch.commit.v3",
    } <= names
