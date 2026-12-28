"""Venv Runner 生命周期服务的派发、状态与失败归类测试。"""
from __future__ import annotations

import json
import shlex

import pytest

from _venv_helpers import make_allocation, make_job_spec


def _make_deps(*, command_responses, result_responses=None, **overrides):
    """构造带预置响应序列的生命周期依赖，并返回调用记录容器。"""
    from backend.services.lifecycle import LifecycleDeps

    commands = iter(command_responses)
    result_responses = dict(result_responses or {})
    result_iters = {rid: iter(seq) for rid, seq in result_responses.items()}
    command_calls = []
    result_calls = []
    published = []
    streams_opened = []
    streams_closed = []

    def execute_command_on_node(**kwargs):
        """按预置序列返回节点命令响应，并校验清理载荷字段集合。"""
        command = json.loads(shlex.split(kwargs["shell"])[1])
        if command["action"] == "plugin:training-runner-venv:cleanup":
            assert set(command["payload"]) == {
                "request_id",
                "job_id",
                "retain_artifacts",
            }
        try:
            response = next(commands)
        except StopIteration as exc:
            raise AssertionError(f"unexpected command: {kwargs}") from exc
        command_calls.append(dict(kwargs))
        return dict(response)

    def get_result(actor, request_id):
        """按请求标识返回预置结果序列，耗尽后返回空结果。"""
        result_calls.append({"actor": dict(actor), "request_id": request_id})
        iterator = result_iters.get(request_id)
        if iterator is None:
            return {"status": "completed", "result": {}}
        try:
            return next(iterator)
        except StopIteration:
            return {"status": "completed", "result": {}}

    def publish(name, data):
        """记录发布的领域事件。"""
        published.append((name, dict(data)))

    deps = LifecycleDeps(
        actor_context=overrides.get("actor_context", {"user_id": 42, "is_superuser": True}),
        execute_command_on_node=execute_command_on_node,
        get_node_operation_result=get_result,
        publish_event=publish,
        open_realtime_stream=lambda stream_id, actor: streams_opened.append(stream_id),
        close_realtime_stream=lambda stream_id: streams_closed.append(stream_id),
        sleep=lambda s: None,
        clock=lambda: 1000.0,
    )
    return deps, {
        "command_calls": command_calls,
        "result_calls": result_calls,
        "published": published,
        "streams_opened": streams_opened,
        "streams_closed": streams_closed,
    }


def _command_payload(shell: str) -> dict:
    """从命令行中解出节点动作的 payload。"""
    raw = shlex.split(shell)[1]
    return json.loads(raw)["payload"]


@pytest.mark.parametrize(("detail", "category"), [
    ("RuntimeError: package install failed: 1; stderr_tail: fixture", "package_install"),
    ("environment create failed: 1", "venv_create"),
    ("environment Python version verification failed: 1", "venv_verify"),
    ("requirements must not reference direct URLs or local paths", "requirements_direct"),
    ("requirements artifact is not verified inside workload", "requirements_invalid"),
    ("wheel metadata missing, ambiguous or oversized", "wheel_metadata"),
    ("offline installer requires verified wheels", "wheel_unverified"),
    ("PEP508 validator unavailable", "installer_unavailable"),
    ("installer output delivery failed", "installer_output"),
    ("unexpected failure", "generic"),
])
def test_prepare_failure_log_contains_only_known_diagnostic_category(detail, category):
    """准备失败日志只输出已知诊断分类，不携带原始异常里的预签名 URL。"""
    from backend.services.lifecycle import _prepare_failure_label, _prep_record

    sensitive = "https://objects.invalid/private?token=secret-value"
    result = _prep_record(stage="prepare_failed", reason=_prepare_failure_label(RuntimeError(f"{detail}: {sensitive}")))
    assert result == '[TENON_PREP_V1] ' + json.dumps({"stage": "prepare_failed", "reason": category}, separators=(",", ":"))
    assert sensitive not in result


def test_prepare_saves_prep_state_and_dispatches(in_memory_cache):
    """准备阶段落盘 prep 状态并派发 prepare 动作，载荷不含入口命令。"""
    from backend.services import state_cache
    from backend.services.lifecycle import do_prepare
    deps, rec = _make_deps(command_responses=[{"request_id": "req-prep"}])
    prep = do_prepare(make_job_spec(), make_allocation(), deps)
    state = state_cache.load_prep_state(prep.handle_id)
    assert state["job_id"] == "job-abc-001"
    assert state["spec"]["python_version"] == "3.11"
    assert "plugin:training-runner-venv:prepare" in rec["command_calls"][0]["shell"]
    payload = _command_payload(rec["command_calls"][0]["shell"])
    assert payload["request_id"] == prep.handle_id
    assert "wheelhouse_url" in payload
    assert "entrypoint" not in payload
    assert rec["published"][0][0] == "runner.exec.state_changed"


def test_prepare_dispatches_presigned_dataset_refs(in_memory_cache):
    """数据集版本引用（含预签名 URL）原样进入 prepare 载荷。"""
    from backend.services.lifecycle import do_prepare

    dataset_refs = ({
        "version_id": "00000000-0000-0000-0000-000000000701",
        "content_hash": "d" * 64,
        "files": ({
            "path": "data.yaml",
            "sha256": "a" * 64,
            "size_bytes": 42,
            "presigned_url": "https://objects.invalid/cas/aa/blob?signature=test",
        },),
    },)
    deps, rec = _make_deps(command_responses=[{"request_id": "req-prep"}])

    do_prepare(
        make_job_spec(dataset_version_refs=dataset_refs),
        make_allocation(),
        deps,
    )

    payload = _command_payload(rec["command_calls"][0]["shell"])
    assert payload["dataset_version_refs"] == [{
        "version_id": "00000000-0000-0000-0000-000000000701",
        "content_hash": "d" * 64,
        "files": [{
            "path": "data.yaml",
            "sha256": "a" * 64,
            "size_bytes": 42,
            "presigned_url": "https://objects.invalid/cas/aa/blob?signature=test",
        }],
    }]


def test_launch_saves_exec_state_and_adds_active_exec(in_memory_cache):
    """启动阶段落盘执行状态、注册活动执行并清理 prep 状态。"""
    from backend.services import state_cache
    from backend.services.lifecycle import do_launch, do_prepare
    from backend.services.monitor import list_active_execs
    deps, rec = _make_deps(
        command_responses=[{"request_id": "req-prep"}, {"request_id": "req-launch"}],
        result_responses={"req-launch": [{"status": "completed", "result": {"pid": 123}}]},
    )
    prep = do_prepare(make_job_spec(), make_allocation(), deps)
    exec_handle = do_launch(prep.handle_id, deps)
    state = state_cache.load_exec_state(exec_handle.handle_id)
    assert state["process_id"] == "pid:123"
    assert exec_handle.handle_id in list_active_execs()
    assert state_cache.load_prep_state(prep.handle_id) is None
    assert "plugin:training-runner-venv:launch" in rec["command_calls"][-1]["shell"]
    payload = _command_payload(rec["command_calls"][-1]["shell"])
    assert payload["request_id"] == exec_handle.handle_id
    assert payload["job_id"] == "job-abc-001"
    assert "entrypoint" in payload
    assert "wheelhouse_url" not in payload
    assert payload["isolation"]["mode"] == "restricted"
    assert payload["isolation"]["allow_insecure_fallback"] is False


def test_v3_dispatch_uses_distinct_operation_request_ids_for_prepare_and_launch(in_memory_cache):
    """v3 派发下 prepare 与 launch 必须使用不同的节点 operation request_id。

    回归背景：两者共用 ``dispatch-<id>`` 时，launch 轮询会读到 prepare 遗留的
    completed/ready 结果（其中没有 pid），从而误判「process identity 不确定」，
    并把该 dispatch 写成 uncertain 永久禁止重放 —— 任务永久卡在 allocating。
    """
    from backend.services.lifecycle import do_launch, do_prepare

    deps, rec = _make_deps(
        command_responses=[{"request_id": "req-prep"}, {"request_id": "req-launch"}],
        result_responses={"req-launch": [{"status": "completed", "result": {"pid": 321}}]},
    )
    prep = do_prepare(
        make_job_spec(),
        make_allocation(),
        deps,
        handle_id="dispatch-abc",
        dispatch_id="a" * 64,
        request_digest="b" * 64,
    )
    prepare_payload = _command_payload(rec["command_calls"][0]["shell"])
    assert prepare_payload["request_id"] == "dispatch-abc-prepare"

    do_launch(prep.handle_id, deps, exec_handle_id="dispatch-abc")
    launch_payload = _command_payload(rec["command_calls"][-1]["shell"])
    assert launch_payload["request_id"] == "dispatch-abc-launch"
    assert launch_payload["request_id"] != prepare_payload["request_id"]


def test_launch_with_secret_refs_fails_closed_when_runtime_payload_missing(in_memory_cache):
    """运行时 Secret 载荷缺失时启动失败关闭，prep 状态只留脱敏占位。"""
    from backend.services import lifecycle, state_cache
    from backend.services.lifecycle import VenvDispatchError, do_launch, do_prepare

    deps, rec = _make_deps(command_responses=[{"request_id": "req-prep"}])
    job = make_job_spec(
        env_vars=(("HF_TOKEN", "hf_runtime_token"),),
        secret_refs=("HF_TOKEN",),
    )
    prep = do_prepare(job, make_allocation(), deps)
    cached = state_cache.load_prep_state(prep.handle_id)
    assert "hf_runtime_token" not in str(cached)
    env = {item["key"]: item["value"] for item in cached["spec"]["env"]}
    assert env["HF_TOKEN"] == "[REDACTED_SECRET]"

    lifecycle._RUNTIME_LAUNCH_SPECS.clear()

    with pytest.raises(VenvDispatchError, match="runtime Secret payload missing"):
        do_launch(prep.handle_id, deps)
    assert len(rec["command_calls"]) == 1


def test_launch_reports_deterministic_rejection_as_recoverable_error(in_memory_cache):
    """节点明确返回 failed 时必须归类为可补偿失败，而不是「状态不确定」。

    回归背景：节点侧 handler 抛 NameError 后只回了一条通用失败文案，插件侧
    operation 缓存拿不到终态，``_dispatch_and_wait`` 超时并把异常归为
    ``VenvDispatchUncertainError``；上层随即把 dispatch_state 写成
    ``uncertain``，该 dispatch 永久禁止重放，任务在 queued/allocating 间死循环。
    """
    from backend.services.lifecycle import (
        VenvDispatchError,
        VenvDispatchUncertainError,
        do_launch,
        do_prepare,
    )

    deps, rec = _make_deps(
        command_responses=[{"request_id": "req-prep"}, {"request_id": "req-launch"}],
        result_responses={
            "req-launch": [{"status": "failed", "error": "collect_artifacts must be a boolean"}],
        },
    )
    prep = do_prepare(make_job_spec(), make_allocation(), deps)

    with pytest.raises(VenvDispatchError) as excinfo:
        do_launch(prep.handle_id, deps, exec_handle_id="dispatch-rejected")

    assert not isinstance(excinfo.value, VenvDispatchUncertainError)
    assert "collect_artifacts must be a boolean" in str(excinfo.value)
    assert len(rec["command_calls"]) == 2


def test_launch_missing_prep_raises(in_memory_cache):
    """prep 句柄不存在时启动直接报错，不下发任何节点命令。"""
    from backend.services.lifecycle import VenvDispatchError, do_launch
    deps, _rec = _make_deps(command_responses=[])
    with pytest.raises(VenvDispatchError, match="prep handle not found"):
        do_launch("ghost", deps)


def test_signal_validates_allowed_signals(in_memory_cache):
    """不在允许集合内的信号被拒绝。"""
    from backend.services.lifecycle import do_signal
    deps, _rec = _make_deps(command_responses=[])
    with pytest.raises(ValueError):
        do_signal("handle", "HUP", deps)


def test_signal_dispatches_term(in_memory_cache):
    """TERM 信号派发到节点，且 request_id 与执行句柄区分开。"""
    from backend.services.lifecycle import do_launch, do_prepare, do_signal
    deps, rec = _make_deps(
        command_responses=[{"request_id": "req-prep"}, {"request_id": "req-launch"}, {"request_id": "req-term"}],
        result_responses={"req-launch": [{"status": "completed", "result": {"process_id": "pid:999"}}]},
    )
    exec_handle = do_launch(do_prepare(make_job_spec(), make_allocation(), deps).handle_id, deps)
    do_signal(exec_handle.handle_id, "TERM", deps)
    assert "plugin:training-runner-venv:signal" in rec["command_calls"][-1]["shell"]
    assert "TERM" in rec["command_calls"][-1]["shell"]
    payload = _command_payload(rec["command_calls"][-1]["shell"])
    assert payload["job_id"] == "job-abc-001"
    assert payload["request_id"] != exec_handle.handle_id


def test_signal_terminal_is_idempotent(in_memory_cache):
    """已处于终态的执行不再重复下发信号。"""
    from backend.services import state_cache
    from backend.services.lifecycle import do_signal
    state_cache.save_exec_state("e1", {"node_uuid": "node-1", "process_id": "pid:1", "last_known_state": "completed"})
    deps, rec = _make_deps(command_responses=[])
    do_signal("e1", "TERM", deps)
    assert rec["command_calls"] == []


def test_probe_returns_probe_result_dict(in_memory_cache):
    """probe 返回归一化的探测字典，重复调用结论一致。"""
    from backend.services import state_cache
    from backend.services.lifecycle import do_probe
    state_cache.save_exec_state("e1", {"node_uuid": "node-1", "process_id": "pid:1", "job_id": "job-1", "last_known_state": "running"})
    deps, _rec = _make_deps(
        command_responses=[{"request_id": "req-probe"}],
        result_responses={"req-probe": [{"status": "completed", "result": {"state": "completed", "exit_code": 0, "last_heartbeat_ms": 123, "finished_at": 1796830000.75}}]},
    )
    expected = {
        "state": "completed",
        "exit_code": 0,
        "last_heartbeat": 123,
        "finished_at": 1796830000,
    }
    assert do_probe("e1", deps) == expected
    assert do_probe("e1", deps) == expected


def test_probe_returns_failed_workload_result_even_when_ok_is_false(in_memory_cache):
    """probe 的 ok=false 描述工作负载失败，不得当作节点 operation 失败吞掉。"""
    from backend.services import state_cache
    from backend.services.lifecycle import do_probe

    state_cache.save_exec_state("e1", {
        "node_uuid": "node-1",
        "process_id": "pid:1",
        "job_id": "job-1",
        "last_known_state": "running",
    })
    deps, _rec = _make_deps(
        command_responses=[{"request_id": "req-probe"}],
        result_responses={
            "req-probe": [{
                "status": "completed",
                "result": {
                    "state": "failed",
                    "status": "failed",
                    "exit_code": 7,
                    "ok": False,
                },
            }],
        },
    )

    assert do_probe("e1", deps) == {
        "state": "failed",
        "exit_code": 7,
        "last_heartbeat": None,
        "finished_at": None,
    }


def test_collect_logs_returns_chunk(in_memory_cache):
    """日志采集从缓存返回分块并推进偏移游标，不额外下发节点命令。"""
    from backend.services import state_cache
    from backend.services.lifecycle import do_collect_logs
    state_cache.save_exec_state("e1", {"node_uuid": "node-1", "process_id": "pid:1", "job_id": "job-1", "last_known_state": "running"})
    state_cache.append_node_output("e1", "stdout", b"hello")
    deps, _rec = _make_deps(command_responses=[])
    assert do_collect_logs("e1", 0, deps) == {"stream": "stdout", "offset": 0, "data": b"hello"}
    assert state_cache.load_log_offset("e1", "stdout") == 5
    assert _rec["command_calls"] == []


def test_collect_logs_missing_job_id_fails_closed(in_memory_cache):
    """执行状态缺少 job_id 时日志采集失败关闭，不下发节点命令。"""
    from backend.services import state_cache
    from backend.services.lifecycle import VenvDispatchError, do_collect_logs
    state_cache.save_exec_state("e1", {"node_uuid": "node-1", "process_id": "pid:1", "last_known_state": "running"})
    deps, rec = _make_deps(command_responses=[])
    with pytest.raises(VenvDispatchError, match="job_id"):
        do_collect_logs("e1", 0, deps)
    assert rec["command_calls"] == []


def test_cleanup_removes_active_exec_and_state(in_memory_cache):
    """清理成功后摘除活动执行与执行状态，并发出带完整归属的完成事件。"""
    from backend.services import state_cache
    from backend.services.lifecycle import do_cleanup
    from backend.services.monitor import add_active_exec, list_active_execs
    state_cache.save_exec_state("e1", {"node_uuid": "node-1", "process_id": "pid:1", "job_id": "job-1"})
    add_active_exec("e1")
    deps, rec = _make_deps(command_responses=[{"request_id": "req-clean"}])
    do_cleanup("e1", retain_artifacts=True, deps=deps)
    assert "e1" not in list_active_execs()
    assert state_cache.load_exec_state("e1") is None
    assert "true" in rec["command_calls"][-1]["shell"].lower()
    payload = _command_payload(rec["command_calls"][-1]["shell"])
    request_id = payload.pop("request_id")
    assert request_id and request_id != "e1"
    assert payload == {
        "job_id": "job-1",
        "retain_artifacts": True,
    }
    cleanup_events = [
        payload
        for name, payload in rec["published"]
        if name == "runner.cleanup.completed"
    ]
    assert len(cleanup_events) == 1
    assert cleanup_events[0]["runner_kind"] == "venv"
    assert cleanup_events[0]["job_id"] == "job-1"
    assert cleanup_events[0]["process_id"] == "pid:1"
    assert cleanup_events[0]["retain_artifacts"] is True


@pytest.mark.parametrize("response", [
    {"request_id": "req-clean"},
    {"ok": False, "message": "permission denied"},
    {"status": "failed", "error": "permission denied"},
])
def test_cleanup_dispatch_failure_publishes_failed_event(in_memory_cache, response):
    """清理派发失败时保留执行状态并只发失败事件，不发完成事件。"""
    from backend.services import state_cache
    from backend.services.lifecycle import do_cleanup
    from backend.services.monitor import add_active_exec

    state_cache.save_exec_state("e1", {
        "node_uuid": "node-1",
        "process_id": "pid:1",
        "job_id": "job-1",
        "project_id": "11111111-1111-1111-1111-111111111111",
    })
    add_active_exec("e1")
    deps, rec = _make_deps(
        command_responses=[response],
        result_responses={
            "req-clean": [{"status": "failed", "error": "permission denied"}],
        },
    )

    assert do_cleanup("e1", retain_artifacts=False, deps=deps) is False
    assert not any(name == "runner.cleanup.completed" for name, _ in rec["published"])
    assert state_cache.load_exec_state("e1")["job_id"] == "job-1"
    cleanup_events = [
        payload
        for name, payload in rec["published"]
        if name == "runner.cleanup.failed"
    ]
    assert len(cleanup_events) == 1
    assert cleanup_events[0]["runner_kind"] == "venv"
    assert cleanup_events[0]["job_id"] == "job-1"
    assert cleanup_events[0]["project_id"] == "11111111-1111-1111-1111-111111111111"
    assert cleanup_events[0]["error_code"] == "runner.cleanup_failed"
    assert "node_cleanup_failed" in cleanup_events[0]["error_summary"]


def test_cleanup_unknown_handle_idempotent(in_memory_cache):
    """清理未知句柄是幂等操作，不下发命令也不发事件。"""
    from backend.services.lifecycle import do_cleanup
    deps, rec = _make_deps(command_responses=[])
    do_cleanup("ghost", retain_artifacts=False, deps=deps)
    assert rec["command_calls"] == []
    assert [
        name for name, _payload in rec["published"]
        if name.startswith("runner.cleanup.")
    ] == []


def test_replay_cleanup_uses_failed_event_payload_without_exec_state(in_memory_cache):
    """重放清理不依赖执行状态，事件带上重放标记与原审批信息。"""
    from backend.services.lifecycle import do_replay_cleanup

    deps, rec = _make_deps(command_responses=[{"request_id": "req-clean"}])
    result = do_replay_cleanup(
        {
            "job_id": "job-1",
            "project_id": "11111111-1111-1111-1111-111111111111",
            "cleanup_event_id": "22222222-2222-2222-2222-222222222222",
            "exec_handle_id": "exec-1",
            "node_uuid": "node-1",
            "process_id": "pid:123",
            "retain_artifacts": False,
            "actor_user_id": 42,
            "approval_id": "approval-1",
            "idempotency_key": "idem-1",
        },
        deps,
    )

    assert result["replayed"] is True
    payload = _command_payload(rec["command_calls"][-1]["shell"])
    request_id = payload.pop("request_id")
    assert request_id and request_id != "exec-1"
    assert payload == {
        "job_id": "job-1",
        "retain_artifacts": False,
    }
    cleanup_events = [
        payload for name, payload in rec["published"]
        if name == "runner.cleanup.completed"
    ]
    assert cleanup_events[-1]["replayed"] is True
    assert cleanup_events[-1]["process_id"] == "pid:123"
    assert cleanup_events[-1]["approval_id"] == "approval-1"
    assert cleanup_events[-1]["replay_of_event_id"] == "22222222-2222-2222-2222-222222222222"


def test_replay_cleanup_failure_publishes_failed_event(in_memory_cache):
    """重放清理失败时结论为未重放，并只发失败事件。"""
    from backend.services.lifecycle import do_replay_cleanup

    deps, rec = _make_deps(
        command_responses=[{"request_id": "req-clean"}],
        result_responses={
            "req-clean": [{"status": "failed", "error": "permission denied"}],
        },
    )
    result = do_replay_cleanup(
        {
            "job_id": "job-1",
            "project_id": "11111111-1111-1111-1111-111111111111",
            "exec_handle_id": "exec-1",
            "node_uuid": "node-1",
            "process_id": "pid:123",
            "retain_artifacts": False,
            "actor_user_id": 42,
        },
        deps,
    )

    assert result["replayed"] is False
    cleanup_events = [
        payload for name, payload in rec["published"]
        if name == "runner.cleanup.failed"
    ]
    assert cleanup_events[-1]["replayed"] is True
    assert cleanup_events[-1]["error_code"] == "runner.cleanup_failed"
    assert "node_cleanup_failed" in cleanup_events[-1]["error_summary"]


def test_prepare_dispatch_wait_covers_node_side_venv_and_pip_budget() -> None:
    """prepare 的等待上限必须覆盖节点侧 venv 创建与 pip 安装预算。

    节点侧 prepare 允许 ``venv -m venv`` 跑 600s、pip install 跑 1800s，而
    Panel 曾统一用 30s 等待：首次（无缓存）prepare 几乎必然超时，被补偿成
    可重试失败后下一轮重建 venv，甚至与仍在节点上运行的 pip 争抢同一临时
    目录。launch 只需等待进程创建，保持短超时以便尽早发现「未启动」。
    """
    from backend.services.lifecycle import _DISPATCH_TIMEOUT_BY_ACTION, NODE_VENV_LAUNCH, NODE_VENV_PREPARE

    assert _DISPATCH_TIMEOUT_BY_ACTION[NODE_VENV_PREPARE] >= 1800
    assert _DISPATCH_TIMEOUT_BY_ACTION[NODE_VENV_LAUNCH] < _DISPATCH_TIMEOUT_BY_ACTION[NODE_VENV_PREPARE]


def test_prepare_waits_past_30_seconds_when_node_still_runs_pip() -> None:
    """prepare 在节点仍处于 running 时不得按 30s 提前放弃。"""
    from backend.services.lifecycle import _dispatch_and_wait

    now = [1000.0]
    responses = iter([
        {"status": "running"},
        {"status": "running"},
        {"status": "running"},
        {"status": "completed", "result": {"ok": True, "prepared": True}},
    ])

    def get_result(_actor, _request_id):
        """按预置序列返回轮询结果。"""
        return next(responses)

    def sleep(seconds):
        """推进模拟时钟而不真正等待。"""
        now[0] += seconds

    deps, _rec = _make_deps(command_responses=[{"request_id": "req-prep"}])
    deps.get_node_operation_result = get_result
    deps.sleep = sleep
    deps.clock = lambda: now[0]
    deps.dispatch_poll_interval_seconds = 20.0

    result = _dispatch_and_wait(
        deps,
        {"user_id": 42, "is_superuser": True},
        "node-1",
        "plugin:training-runner-venv:prepare",
        {"request_id": "req-prep"},
    )

    assert result["prepared"] is True
    assert now[0] >= 1060.0


def test_process_identity_extracts_nested_action_result() -> None:
    """节点动作结果多包一层 result 时仍必须识别出进程身份。"""
    from backend.services.lifecycle import _extract_process_id, _extract_v3_process_id

    assert _extract_v3_process_id({"ok": True, "result": {"ok": True, "pid": 4321}}) == "pid:4321"
    assert _extract_process_id({"data": {"pid": 99}}) == "pid:99"
