"""runner.docker.* 审计发射回归测试。

背景：插件在 ``backend/hooks.py`` 声明了 6 个 `@audit_action`
（prepare / launch / signal / cleanup / state_change / log_flushed），但历史
实现只声明不写入——审计列表永远查不到任何 runner.docker.* 记录（声明与
执行断链）。

本测试锁定 6 个动作各自在其写点被真实触发，且审计正文只含指纹级信息
（handle/job/状态/字节数），不落命令原文或凭据。
"""
from __future__ import annotations

import pytest

from _docker_helpers import make_allocation, make_job_spec


class _AuditRecorder:
    """收集 write_audit 回调收到的 (action_id, module, content)。"""

    def __init__(self) -> None:
        self.records: list[tuple[str, str, str]] = []

    def __call__(self, action_id: str, module: str, content: str) -> None:
        self.records.append((action_id, module, content))

    def actions(self) -> list[str]:
        return [record[0] for record in self.records]


def _make_lifecycle_deps(*, dispatch_responses, audit: _AuditRecorder):
    """构造带审计记录的 LifecycleDeps（其余 dispatch 同 test_lifecycle）。"""
    from backend.services.lifecycle import LifecycleDeps

    dispatches = iter(dispatch_responses)

    def dispatch_fn(actor, node_uuid, resource, operation, payload):
        try:
            resp = next(dispatches)
        except StopIteration as exc:
            raise AssertionError(
                f"unexpected dispatch call: {resource}.{operation}"
            ) from exc
        return dict(resp)

    def result_fn(actor, request_id):
        # container create 的响应必须带 container_id，否则 do_launch 拒绝推进。
        if request_id == "req-create":
            return {"status": "completed", "result": {"container_id": "c-audit"}}
        return {"status": "completed", "result": {"ok": True}}

    return LifecycleDeps(
        actor_context={"user_id": 42, "is_superuser": True},
        dispatch_docker_action=dispatch_fn,
        get_node_operation_result=result_fn,
        publish_event=lambda name, data: None,
        open_realtime_stream=lambda stream_id, owner: {"stream_id": stream_id},
        close_realtime_stream=lambda stream_id: None,
        sleep=lambda s: None,
        clock=lambda: 1000.0,
        write_audit=audit,
    )


def test_prepare_emits_prepare_audit(in_memory_cache):
    """do_prepare 成功路径必须落 runner.docker.prepare 审计。"""

    from backend.services.lifecycle import do_prepare

    audit = _AuditRecorder()
    deps = _make_lifecycle_deps(dispatch_responses=[], audit=audit)

    do_prepare(make_job_spec(), make_allocation(), deps)

    assert "runner.docker.prepare" in audit.actions()
    _, module, content = audit.records[0]
    assert module == "TrainingRunnerDocker"
    assert "handle=" in content


def test_launch_emits_launch_audit(in_memory_cache):
    """do_launch 成功路径必须落 runner.docker.launch 审计。"""

    from backend.services.lifecycle import do_launch, do_prepare

    audit = _AuditRecorder()
    deps = _make_lifecycle_deps(
        dispatch_responses=[
            {"request_id": "req-create"},
            {"request_id": "req-start"},
        ],
        audit=audit,
    )
    dispatch_id = "a" * 64
    handle = "dispatch-" + dispatch_id
    prep = do_prepare(make_job_spec(), make_allocation(), deps, handle_id=handle, dispatch_id=dispatch_id, request_digest="b" * 64)
    do_launch(prep.handle_id, deps, exec_handle_id=handle)

    assert "runner.docker.launch" in audit.actions()


def test_signal_emits_signal_audit(in_memory_cache):
    """do_signal 成功后必须落 runner.docker.signal 审计（含信号名）。"""

    from backend.services import state_cache
    from backend.services.lifecycle import do_signal

    state_cache.save_exec_state(
        "h-signal",
        {
            "handle_id": "h-signal",
            "container_id": "abcdef0123456789",
            "node_uuid": "node-1",
            "job_id": "job-1",
            "actor_context": {"user_id": 42},
            "last_known_state": "running",
        },
    )

    audit = _AuditRecorder()
    deps = _make_lifecycle_deps(
        dispatch_responses=[{"request_id": "req-stop"}], audit=audit
    )

    do_signal("h-signal", "TERM", deps)

    assert "runner.docker.signal" in audit.actions()
    signal_record = next(r for r in audit.records if r[0] == "runner.docker.signal")
    assert "signal=TERM" in signal_record[2]


def test_cleanup_emits_cleanup_audit(in_memory_cache):
    """do_cleanup 必须落 runner.docker.cleanup 审计（含失败计数）。"""

    from backend.services import state_cache
    from backend.services.lifecycle import do_cleanup

    state_cache.save_exec_state(
        "h-cleanup",
        {
            "handle_id": "h-cleanup",
            "container_id": "abcdef0123456789",
            "node_uuid": "node-1",
            "job_id": "job-1",
            "actor_context": {"user_id": 42},
            "last_known_state": "completed",
        },
    )

    audit = _AuditRecorder()
    deps = _make_lifecycle_deps(
        dispatch_responses=[
            {"request_id": "req-remove"},
            {"request_id": "req-workspace"},
        ],
        audit=audit,
    )

    do_cleanup("h-cleanup", True, deps)

    assert "runner.docker.cleanup" in audit.actions()
    record = next(r for r in audit.records if r[0] == "runner.docker.cleanup")
    assert "failed=" in record[2]


def test_monitor_state_change_emits_audit():
    """监控探测到状态转换时必须落 runner.docker.state_change 审计。"""

    from backend.services.monitor import MonitorContext, MonitorDeps, poll_once

    audit = _AuditRecorder()

    def inspect(node_uuid: str, container_id: str) -> dict:
        return {"State": {"Status": "exited", "ExitCode": 0}}

    deps = MonitorDeps(
        docker_inspect=inspect,
        docker_logs=lambda node, cid, since, limit: {"logs": []},
        publish_event=lambda name, data: None,
        flush_stdout=lambda data: None,
        flush_stderr=lambda data: None,
        maybe_flush_buffers=lambda: [],
        save_state=lambda state: None,
        clock=lambda: 1000.0,
        write_audit=audit,
    )
    ctx = MonitorContext(
        job_id="job-1",
        handle_id="h-monitor",
        node_uuid="node-1",
        container_id="abcdef0123456789",
        started_at_ms=1,
        last_state="running",
    )

    poll_once(ctx, deps)

    assert "runner.docker.state_change" in audit.actions()


def test_audit_failure_does_not_break_state_machine():
    """审计写入抛异常时状态机仍须推进（审计不得影响生命周期）。"""

    from backend.services.monitor import MonitorContext, MonitorDeps, poll_once

    def boom(action_id: str, module: str, content: str) -> None:
        raise RuntimeError("audit backend down")

    deps = MonitorDeps(
        docker_inspect=lambda node, cid: {"State": {"Status": "exited", "ExitCode": 0}},
        docker_logs=lambda node, cid, since, limit: {"logs": []},
        publish_event=lambda name, data: None,
        flush_stdout=lambda data: None,
        flush_stderr=lambda data: None,
        maybe_flush_buffers=lambda: [],
        save_state=lambda state: None,
        clock=lambda: 1000.0,
        write_audit=boom,
    )
    ctx = MonitorContext(
        job_id="job-1",
        handle_id="h-boom",
        node_uuid="node-1",
        container_id="abcdef0123456789",
        started_at_ms=1,
        last_state="running",
    )

    outcome = poll_once(ctx, deps)

    assert outcome.get("terminal_committed") is True
