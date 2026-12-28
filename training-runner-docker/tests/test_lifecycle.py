"""Tests for backend.services.lifecycle — orchestration via mocked deps."""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from _docker_helpers import make_allocation, make_job_spec


def _make_deps(*, dispatch_responses, result_responses=None, **overrides):
    """Build LifecycleDeps with deterministic dispatch + polling responses.

    - dispatch_responses: list of dicts returned by dispatch_docker_action
      (each must include request_id).
    - result_responses: dict mapping request_id -> sequence of get_node_operation_result
      responses (will iterate, last value sticks). Defaults to completed/empty.
    """
    from backend.services.lifecycle import LifecycleDeps

    dispatches = iter(dispatch_responses)
    result_responses = dict(result_responses or {})

    dispatch_calls = []
    result_calls = []
    published = []
    streams_opened = []
    streams_closed = []

    result_iters = {
        rid: iter(seq) for rid, seq in result_responses.items()
    }

    def dispatch_fn(actor, node_uuid, resource, operation, payload):
        try:
            resp = next(dispatches)
        except StopIteration as exc:
            raise AssertionError(
                f"unexpected dispatch call: {resource}.{operation}"
            ) from exc
        dispatch_calls.append({
            "actor": dict(actor),
            "node_uuid": node_uuid,
            "resource": resource,
            "operation": operation,
            "payload": dict(payload),
            "response": dict(resp),
        })
        return dict(resp)

    def result_fn(actor, request_id):
        result_calls.append({"actor": dict(actor), "request_id": request_id})
        it = result_iters.get(request_id)
        if it is None:
            return {"status": "completed", "result": {}}
        try:
            return next(it)
        except StopIteration:
            # stick on last completed
            return {"status": "completed", "result": {}}

    def publish(name, data):
        published.append((name, dict(data)))

    def open_stream(stream_id, owner):
        streams_opened.append(stream_id)
        return {"stream_id": stream_id}

    def close_stream(stream_id):
        streams_closed.append(stream_id)

    deps = LifecycleDeps(
        actor_context=overrides.get("actor_context", {"user_id": 42, "is_superuser": True}),
        dispatch_docker_action=dispatch_fn,
        get_node_operation_result=result_fn,
        publish_event=publish,
        open_realtime_stream=open_stream,
        close_realtime_stream=close_stream,
        sleep=lambda s: None,
        clock=lambda: 1000.0,
    )
    return deps, {
        "dispatch_calls": dispatch_calls,
        "result_calls": result_calls,
        "published": published,
        "streams_opened": streams_opened,
        "streams_closed": streams_closed,
    }


def test_prepare_saves_state_and_publishes_preparing(in_memory_cache):
    from backend.services.lifecycle import do_prepare
    from backend.services import state_cache

    deps, rec = _make_deps(dispatch_responses=[])
    job = make_job_spec()
    alloc = make_allocation()
    prep = do_prepare(job, alloc, deps)

    assert prep.handle_id
    assert prep.node_uuid == "node-uuid-1"
    state = state_cache.load_prep_state(prep.handle_id)
    assert state is not None
    assert state["job_id"] == job.job_id
    assert state["node_uuid"] == "node-uuid-1"
    assert state["spec"]["image"].startswith("pytorch/pytorch")
    events = [n for n, _ in rec["published"]]
    assert events == ["runner.exec.state_changed"]


def test_prepare_state_redacts_dataset_presigned_urls(in_memory_cache):
    from backend.services.lifecycle import do_prepare
    from backend.services import state_cache

    deps, _rec = _make_deps(dispatch_responses=[])
    job = make_job_spec(dataset_version_refs=({
        "version_id": "version-1",
        "content_hash": "a" * 64,
        "files": [{
            "path": "data.yaml",
            "sha256": "b" * 64,
            "size_bytes": 12,
            "presigned_url": "https://objects.invalid/data.yaml?signature=secret",
        }],
    },))

    prep = do_prepare(job, make_allocation(), deps)
    state = state_cache.load_prep_state(prep.handle_id)

    assert "signature=secret" not in str(state)
    assert (
        state["spec"]["dataset_version_refs"][0]["files"][0]["presigned_url"]
        == "[REDACTED_SECRET]"
    )


def test_launch_dispatches_create_then_start(in_memory_cache):
    from backend.services.lifecycle import do_launch, do_prepare
    from backend.services import state_cache

    deps, rec = _make_deps(
        dispatch_responses=[
            {"request_id": "req-create", "status": "dispatched"},
            {"request_id": "req-start", "status": "dispatched"},
        ],
        result_responses={
            "req-create": [{"status": "completed", "result": {"container_id": "c-xyz"}}],
            "req-start": [{"status": "completed", "result": {"ok": True}}],
        },
    )
    prep = do_prepare(make_job_spec(), make_allocation(), deps, handle_id="dispatch-" + "a" * 64, dispatch_id="a" * 64, request_digest="b" * 64)
    rec["published"].clear()

    exec_handle = do_launch(prep.handle_id, deps, exec_handle_id="dispatch-" + "a" * 64)
    assert exec_handle.container_id == "c-xyz"
    assert exec_handle.node_uuid == "node-uuid-1"
    assert exec_handle.job_id == "job-abc-001"

    ops = [(c["resource"], c["operation"]) for c in rec["dispatch_calls"]]
    assert ops == [("container", "create"), ("container", "start")]

    state = state_cache.load_exec_state(exec_handle.handle_id)
    assert state["container_id"] == "c-xyz"
    assert state["last_known_state"] == "preparing"
    assert state["launch_phase"] == "started"

    assert state_cache.load_prep_state(prep.handle_id) is None

    names = [n for n, _ in rec["published"]]
    assert names == []


def test_v3_launch_defers_running_event_until_scheduler_commit(in_memory_cache):
    from backend.services.lifecycle import do_launch, do_prepare
    from backend.services import state_cache

    dispatch_id = "a" * 64
    deps, rec = _make_deps(
        dispatch_responses=[
            {"request_id": "req-create", "status": "dispatched"},
            {"request_id": "req-start", "status": "dispatched"},
        ],
        result_responses={
            "req-create": [{"status": "completed", "result": {"container_id": "c-v3"}}],
            "req-start": [{"status": "completed", "result": {"ok": True}}],
        },
    )
    prep = do_prepare(
        make_job_spec(),
        make_allocation(),
        deps,
        handle_id=f"dispatch-{dispatch_id}",
        dispatch_id=dispatch_id,
        request_digest="b" * 64,
    )
    rec["published"].clear()

    exec_handle = do_launch(
        prep.handle_id,
        deps,
        exec_handle_id=f"dispatch-{dispatch_id}",
    )

    state = state_cache.load_exec_state(exec_handle.handle_id)
    assert state["last_known_state"] == "preparing"
    assert rec["published"] == []


@pytest.mark.parametrize("has_code", [False, True])
@pytest.mark.parametrize("create_ok", [False, True])
def test_formal_docker_preparation_logs_only_confirmed_rpc_results(in_memory_cache, has_code, create_ok):
    import json
    from backend.services.lifecycle import DockerDispatchUncertainError, do_launch, do_prepare

    dispatch_id = "d" * 64
    handle = "dispatch-" + dispatch_id
    events = []
    deps, _ = _make_deps(
        dispatch_responses=[
            {"request_id": "req-create", "status": "dispatched"},
            {"request_id": "req-start", "status": "dispatched"},
        ],
        result_responses={
            "req-create": [{"status": "completed", "result": {"container_id": "c-v3"}}]
                if create_ok else [{"status": "failed", "error": "private-url-secret"}],
            "req-start": [{"status": "completed", "result": {"ok": True}}],
        },
    )
    deps.publish_preparation_log = lambda *args: events.append(args)
    code = {"snapshot_id": "snapshot-1", "content_hash": "a" * 64, "archive_format": "zip",
            "presigned_url": "https://objects.invalid/code.zip?secret=private-url-secret"} if has_code else {}
    prep = do_prepare(make_job_spec(code_repo_ref=code), make_allocation(), deps,
        handle_id=handle, dispatch_id=dispatch_id, request_digest="e" * 64)
    if create_ok:
        assert do_launch(prep.handle_id, deps, exec_handle_id=handle).container_id == "c-v3"
    else:
        with pytest.raises(DockerDispatchUncertainError):
            do_launch(prep.handle_id, deps, exec_handle_id=handle)
    stages = [json.loads(event[-1].split(" ", 1)[1])["stage"] for event in events]
    assert stages[0] == ("docker_code_requested" if has_code else "docker_container_requested")
    assert stages[1] == (("docker_code_ready" if has_code else "docker_container_ready")
                         if create_ok else "docker_prepare_unconfirmed")
    assert events[1][2] == ("stdout" if create_ok else "stderr")
    assert all(event[1] == handle for event in events)
    assert "private-url-secret" not in str(events)


def test_v1_launch_rejected_before_node_dispatch(in_memory_cache):
    from backend.services.lifecycle import DockerDispatchError, do_launch, do_prepare
    from backend.services import state_cache

    deps, rec = _make_deps(dispatch_responses=[])
    prep = do_prepare(make_job_spec(), make_allocation(), deps)
    with pytest.raises(DockerDispatchError, match="必须通过正式 V3 派发"):
        do_launch(prep.handle_id, deps)
    assert rec["dispatch_calls"] == []
    assert state_cache.load_exec_state(prep.handle_id) is None


def test_launch_accepts_node_container_summary_id(in_memory_cache):
    from backend.services.lifecycle import do_launch, do_prepare

    deps, rec = _make_deps(
        dispatch_responses=[
            {"request_id": "req-create", "status": "dispatched"},
            {"request_id": "req-start", "status": "dispatched"},
        ],
        result_responses={
            "req-create": [{
                "status": "completed",
                "result": {"ok": True, "data": {"id": "container-from-node-summary"}},
            }],
            "req-start": [{"status": "completed", "result": {"ok": True}}],
        },
    )
    prep = do_prepare(make_job_spec(), make_allocation(), deps, handle_id="dispatch-" + "a" * 64, dispatch_id="a" * 64, request_digest="b" * 64)

    exec_handle = do_launch(prep.handle_id, deps, exec_handle_id="dispatch-" + "a" * 64)

    assert exec_handle.container_id == "container-from-node-summary"
    start_call = rec["dispatch_calls"][-1]
    assert start_call["operation"] == "start"
    assert start_call["payload"]["container_id"] == "container-from-node-summary"


def test_launch_publishes_resolved_service_endpoints(in_memory_cache):
    """容器启动后必须把 Docker 动态宿主端口发布给领域插件。"""
    from src.apps.plugin.ports.workload_runner import ServiceEndpointForRunner
    from backend.services.lifecycle import do_launch, do_prepare

    deps, rec = _make_deps(
        dispatch_responses=[
            {"request_id": "req-create", "status": "dispatched"},
            {"request_id": "req-start", "status": "dispatched"},
        ],
        result_responses={
            "req-create": [{
                "status": "completed",
                "result": {"container_id": "container-service"},
            }],
            "req-start": [{
                "status": "completed",
                "result": {
                    "ok": True,
                    "data": {
                        "ports": {
                            "8888/tcp": [{"HostIp": "0.0.0.0", "HostPort": "31000"}],
                        },
                    },
                },
            }],
        },
    )
    endpoint = ServiceEndpointForRunner(
        name="ide",
        protocol="http",
        container_port=8888,
        base_path="/api/plugins/training-core/workspaces/ws-1/proxy/",
    )
    prep = do_prepare(
        make_job_spec(service_endpoints=(endpoint,), timeout_seconds=0),
        make_allocation(),
        deps, handle_id="dispatch-" + "a" * 64, dispatch_id="a" * 64, request_digest="b" * 64,
    )
    rec["published"].clear()

    exec_handle = do_launch(prep.handle_id, deps, exec_handle_id="dispatch-" + "a" * 64)

    assert exec_handle.service_endpoints == ({
        "name": "ide",
        "protocol": "http",
        "container_port": 8888,
        "host_port": 31000,
        "base_path": "/api/plugins/training-core/workspaces/ws-1/proxy/",
    },)
    from backend.services import state_cache
    saved = state_cache.load_exec_state(exec_handle.handle_id)
    assert saved["node_uuid"] == "node-uuid-1"
    assert saved["service_endpoints"] == list(exec_handle.service_endpoints)
    assert rec["published"] == []  # Scheduler has not registered the execution yet.


def test_launch_with_secret_refs_fails_closed_when_runtime_payload_missing(in_memory_cache):
    from backend.services import state_cache
    from backend.services.lifecycle import DockerDispatchError, do_launch, do_prepare

    deps, rec = _make_deps(dispatch_responses=[])
    job = make_job_spec(
        env_vars=(("HF_TOKEN", "hf_runtime_token"),),
        secret_refs=("HF_TOKEN",),
    )
    prep = do_prepare(job, make_allocation(), deps, handle_id="dispatch-" + "a" * 64, dispatch_id="a" * 64, request_digest="b" * 64)
    cached = state_cache.load_prep_state(prep.handle_id)
    assert "hf_runtime_token" not in str(cached)
    cached_env = {item["key"]: item["value"] for item in cached["spec"]["env"]}
    assert cached_env["HF_TOKEN"] == "[REDACTED_SECRET]"

    from backend.services import lifecycle
    lifecycle._RUNTIME_LAUNCH_SPECS.clear()

    with pytest.raises(DockerDispatchError, match="runtime Secret payload missing"):
        do_launch(prep.handle_id, deps, exec_handle_id="dispatch-" + "a" * 64)
    assert rec["dispatch_calls"] == []


def test_launch_polling_until_completed(in_memory_cache):
    from backend.services.lifecycle import do_launch, do_prepare

    deps, rec = _make_deps(
        dispatch_responses=[
            {"request_id": "req-create"},
            {"request_id": "req-start"},
        ],
        result_responses={
            "req-create": [
                {"status": "pending"},
                {"status": "pending"},
                {"status": "completed", "result": {"container_id": "c-1"}},
            ],
            "req-start": [{"status": "completed", "result": {}}],
        },
    )
    prep = do_prepare(make_job_spec(), make_allocation(), deps, handle_id="dispatch-" + "a" * 64, dispatch_id="a" * 64, request_digest="b" * 64)
    exec_handle = do_launch(prep.handle_id, deps, exec_handle_id="dispatch-" + "a" * 64)
    assert exec_handle.container_id == "c-1"
    create_polls = [r for r in rec["result_calls"] if r["request_id"] == "req-create"]
    assert len(create_polls) >= 3


def test_launch_timeout_raises(in_memory_cache):
    from backend.services.lifecycle import DockerDispatchError, DockerDispatchUncertainError, LifecycleDeps, do_launch, do_prepare

    # Build deps with a clock that keeps advancing past the timeout.
    now = [1000.0]
    def clock():
        now[0] += 5
        return now[0]

    # Use a stateful result_fn that ALWAYS returns pending so the polling loop
    # must rely on the clock-based timeout.
    def pending_result_fn(actor, request_id):
        return {"status": "pending"}

    base_deps, _rec = _make_deps(dispatch_responses=[
        {"request_id": "req-create"},
    ])
    deps = LifecycleDeps(
        actor_context=base_deps.actor_context,
        dispatch_docker_action=base_deps.dispatch_docker_action,
        get_node_operation_result=pending_result_fn,
        publish_event=base_deps.publish_event,
        dispatch_timeout_seconds=10,
        sleep=lambda s: None,
        clock=clock,
    )
    prep = do_prepare(make_job_spec(), make_allocation(), base_deps, handle_id="dispatch-" + "a" * 64, dispatch_id="a" * 64, request_digest="b" * 64)
    with pytest.raises(DockerDispatchUncertainError, match="formal create and cleanup unconfirmed") as caught:
        do_launch(prep.handle_id, deps, exec_handle_id="dispatch-" + "a" * 64)
    cause = caught.value.__cause__
    details = []
    while cause is not None:
        details.append(f"{type(cause).__name__}: {cause}")
        cause = cause.__cause__
    assert 'timeout' in " | ".join(details)


def test_launch_failed_result_raises(in_memory_cache):
    from backend.services.lifecycle import DockerDispatchError, DockerDispatchUncertainError, do_launch, do_prepare

    deps, _rec = _make_deps(
        dispatch_responses=[{"request_id": "req-create"}],
        result_responses={
            "req-create": [{"status": "completed", "result": {"ok": False, "message": "no image"}}],
        },
    )
    prep = do_prepare(make_job_spec(), make_allocation(), deps, handle_id="dispatch-" + "a" * 64, dispatch_id="a" * 64, request_digest="b" * 64)
    with pytest.raises(DockerDispatchUncertainError, match="formal create and cleanup unconfirmed") as caught:
        do_launch(prep.handle_id, deps, exec_handle_id="dispatch-" + "a" * 64)
    cause = caught.value.__cause__
    details = []
    while cause is not None:
        details.append(f"{type(cause).__name__}: {cause}")
        cause = cause.__cause__
    assert 'no image' in " | ".join(details)


def test_formal_launch_start_failure_preserves_container_for_signed_recovery(in_memory_cache):
    """A formal start may have succeeded remotely; keep exact evidence for recovery.
    """
    from backend.services.lifecycle import DockerDispatchUncertainError, do_launch, do_prepare
    from backend.services import state_cache

    deps, rec = _make_deps(
        dispatch_responses=[
            {"request_id": "req-create"},   # create succeeds
            {"request_id": "req-start"},    # start fails
        ],
        result_responses={
            "req-create": [{"status": "completed", "result": {"container_id": "c-leak"}}],
            "req-start": [{"status": "completed", "result": {"ok": False, "message": "OOM killed"}}],
        },
    )
    prep = do_prepare(make_job_spec(), make_allocation(), deps, handle_id="dispatch-" + "a" * 64, dispatch_id="a" * 64, request_digest="b" * 64)
    with pytest.raises(DockerDispatchUncertainError, match="保留实际容器和日志") as caught:
        do_launch(prep.handle_id, deps, exec_handle_id="dispatch-" + "a" * 64)

    assert "OOM killed" in str(caught.value.__cause__)
    assert [(c["resource"], c["operation"]) for c in rec["dispatch_calls"]] == [
        ("container", "create"), ("container", "start")
    ]
    state = state_cache.load_exec_state(prep.handle_id)
    assert state["container_id"] == "c-leak"
    assert state["launch_phase"] == "start_uncertain"


def test_launch_missing_prep_raises(in_memory_cache):
    from backend.services.lifecycle import DockerDispatchError, do_launch

    deps, _rec = _make_deps(dispatch_responses=[])
    with pytest.raises(DockerDispatchError, match="prep handle not found"):
        do_launch("nonexistent-handle", deps)


def _restore_existing_legacy_execution(in_memory_cache, deps):
    """Seed an old execution receipt; the legacy creation path is no longer allowed."""
    from backend.services import state_cache
    from backend.services.docker_spec import build_docker_run_spec
    from backend.services.lifecycle import ExecHandleData

    job = make_job_spec()
    spec = build_docker_run_spec(job, make_allocation()).to_node_payload()
    handle = ExecHandleData("legacy-restored-exec", "c-1", "node-uuid-1", job.job_id, 1000)
    state_cache.save_exec_state(handle.handle_id, {
        "handle_id": handle.handle_id, "container_id": handle.container_id,
        "node_uuid": handle.node_uuid, "job_id": handle.job_id,
        "project_id": job.project_id, "actor_context": dict(deps.actor_context),
        "started_at_ms": handle.started_at_ms, "last_known_state": "running",
        "exit_code": None, "spec": spec, "service_endpoints": [],
    })
    return handle


def test_signal_term_dispatches_stop(in_memory_cache):
    from backend.services.lifecycle import do_signal

    deps, rec = _make_deps(
        dispatch_responses=[


            {"request_id": "req-stop"},
        ],
        result_responses={

        },
    )
    exec_handle = _restore_existing_legacy_execution(in_memory_cache, deps)
    do_signal(exec_handle.handle_id, "TERM", deps)
    last = rec["dispatch_calls"][-1]
    assert (last["resource"], last["operation"]) == ("container", "stop")
    assert last["payload"]["timeout"] == 10


def test_signal_kill_dispatches_kill(in_memory_cache):
    from backend.services.lifecycle import do_signal

    deps, rec = _make_deps(
        dispatch_responses=[


            {"request_id": "req-kill"},
        ],
        result_responses={

        },
    )
    exec_handle = _restore_existing_legacy_execution(in_memory_cache, deps)
    do_signal(exec_handle.handle_id, "KILL", deps)
    last = rec["dispatch_calls"][-1]
    assert (last["resource"], last["operation"]) == ("container", "kill")


def test_signal_pause_dispatches_pause(in_memory_cache):
    from backend.services.lifecycle import do_signal

    deps, rec = _make_deps(
        dispatch_responses=[


            {"request_id": "req-pause"},
        ],
        result_responses={

        },
    )
    exec_handle = _restore_existing_legacy_execution(in_memory_cache, deps)
    do_signal(exec_handle.handle_id, "PAUSE", deps)
    last = rec["dispatch_calls"][-1]
    assert (last["resource"], last["operation"]) == ("container", "pause")


def test_signal_resume_dispatches_unpause(in_memory_cache):
    from backend.services.lifecycle import do_signal

    deps, rec = _make_deps(
        dispatch_responses=[


            {"request_id": "req-resume"},
        ],
        result_responses={

        },
    )
    exec_handle = _restore_existing_legacy_execution(in_memory_cache, deps)
    do_signal(exec_handle.handle_id, "RESUME", deps)
    last = rec["dispatch_calls"][-1]
    assert (last["resource"], last["operation"]) == ("container", "unpause")


def test_signal_invalid_signal_rejected(in_memory_cache):
    from backend.services.lifecycle import do_signal

    deps, _rec = _make_deps(dispatch_responses=[])
    with pytest.raises(ValueError):
        do_signal("any-handle", "HUP", deps)


def test_signal_unknown_handle_is_idempotent(in_memory_cache):
    from backend.services.lifecycle import do_signal

    deps, rec = _make_deps(dispatch_responses=[])
    do_signal("ghost-handle", "TERM", deps)
    assert rec["dispatch_calls"] == []  # no dispatch attempted


def test_signal_on_already_terminal_state_is_idempotent(in_memory_cache):
    from backend.services.lifecycle import do_signal
    from backend.services import state_cache

    deps, rec = _make_deps(dispatch_responses=[


    ], result_responses={

    })
    exec_handle = _restore_existing_legacy_execution(in_memory_cache, deps)
    state_cache.update_exec_state(exec_handle.handle_id, last_known_state="completed")
    rec["dispatch_calls"].clear()
    do_signal(exec_handle.handle_id, "TERM", deps)
    assert rec["dispatch_calls"] == []  # no-op


def test_signal_absorbs_no_such_container_error(in_memory_cache):
    from backend.services.lifecycle import do_signal

    deps, rec = _make_deps(
        dispatch_responses=[


            {"request_id": "req-stop"},
        ],
        result_responses={

            "req-stop": [{"status": "completed", "result": {
                "ok": False, "message": "No such container: c-1",
            }}],
        },
    )
    exec_handle = _restore_existing_legacy_execution(in_memory_cache, deps)
    do_signal(exec_handle.handle_id, "TERM", deps)


def test_probe_uses_cached_terminal_state_without_dispatch(in_memory_cache):
    from backend.services.lifecycle import do_probe
    from backend.services import state_cache

    deps, rec = _make_deps(
        dispatch_responses=[


        ],
        result_responses={

        },
    )
    exec_handle = _restore_existing_legacy_execution(in_memory_cache, deps)
    state_cache.update_exec_state(
        exec_handle.handle_id, last_known_state="completed", exit_code=0,
    )
    rec["dispatch_calls"].clear()
    result = do_probe(exec_handle.handle_id, deps)
    assert result["state"] == "completed"
    assert result["exit_code"] == 0
    assert rec["dispatch_calls"] == []


def test_probe_dispatches_inspect_for_running(in_memory_cache):
    from backend.services.lifecycle import do_probe

    deps, rec = _make_deps(
        dispatch_responses=[


            {"request_id": "req-inspect"},
        ],
        result_responses={

            "req-inspect": [{"status": "completed", "result": {
                "State": {
                    "Status": "exited",
                    "ExitCode": 0,
                    "FinishedAt": datetime.now(timezone.utc).isoformat(),
                },
                "state": "exited",
                "exit_code": 0,
            }}],
        },
    )
    exec_handle = _restore_existing_legacy_execution(in_memory_cache, deps)
    assert rec["dispatch_calls"] == []
    result = do_probe(exec_handle.handle_id, deps)
    assert result["state"] == "completed"
    assert result["exit_code"] == 0
    assert result["finished_at"] > 0
    assert rec["dispatch_calls"][0]["operation"] == "inspect"


def test_probe_missing_state_returns_killed(in_memory_cache):
    from backend.services.lifecycle import do_probe

    deps, _rec = _make_deps(dispatch_responses=[])
    result = do_probe("ghost-handle", deps)
    assert result["state"] == "killed"


def test_cleanup_removes_container_and_clears_cache(in_memory_cache):
    from backend.services.lifecycle import do_cleanup
    from backend.services import state_cache

    deps, rec = _make_deps(
        dispatch_responses=[


            {"request_id": "req-rm"},
        ],
        result_responses={

        },
    )
    exec_handle = _restore_existing_legacy_execution(in_memory_cache, deps)
    do_cleanup(exec_handle.handle_id, retain_artifacts=True, deps=deps)
    last = rec["dispatch_calls"][-1]
    assert (last["resource"], last["operation"]) == ("container", "remove")
    assert last["payload"]["force"] is True
    assert state_cache.load_exec_state(exec_handle.handle_id) is None
    cleanup_events = [
        payload
        for name, payload in rec["published"]
        if name == "runner.cleanup.completed"
    ]
    assert len(cleanup_events) == 1
    assert cleanup_events[0]["runner_kind"] == "docker"
    assert cleanup_events[0]["job_id"] == "job-abc-001"
    assert cleanup_events[0]["container_id"] == "c-1"
    assert cleanup_events[0]["retain_artifacts"] is True


def test_cleanup_retain_artifacts_skips_workspace_remove(in_memory_cache):
    from backend.services.lifecycle import do_cleanup

    deps, rec = _make_deps(
        dispatch_responses=[


            {"request_id": "req-rm"},
        ],
        result_responses={

        },
    )
    exec_handle = _restore_existing_legacy_execution(in_memory_cache, deps)
    do_cleanup(exec_handle.handle_id, retain_artifacts=True, deps=deps)
    assert not any(
        call["resource"] == "workspace"
        for call in rec["dispatch_calls"]
    )


def test_cleanup_without_retain_removes_managed_workspace(in_memory_cache):
    from backend.services.lifecycle import do_cleanup

    deps, rec = _make_deps(
        dispatch_responses=[


            {"request_id": "req-rm"},
            {"request_id": "req-workspace"},
        ],
        result_responses={

        },
    )
    exec_handle = _restore_existing_legacy_execution(in_memory_cache, deps)
    do_cleanup(exec_handle.handle_id, retain_artifacts=False, deps=deps)
    workspace_call = rec["dispatch_calls"][-1]
    assert (workspace_call["resource"], workspace_call["operation"]) == (
        "workspace",
        "remove",
    )
    assert workspace_call["payload"] == {"workspace_id": "job-abc-001"}


def test_cleanup_workspace_rejection_publishes_failed_event(in_memory_cache):
    """节点拒绝工作区删除时不得提前发布 cleanup.completed。"""
    from backend.services.lifecycle import do_cleanup

    deps, rec = _make_deps(
        dispatch_responses=[


            {"request_id": "req-rm"},
            {"request_id": "req-workspace"},
        ],
        result_responses={

            "req-workspace": [{
                "status": "completed",
                "result": {"ok": False, "message": "permission denied"},
            }],
        },
    )
    exec_handle = _restore_existing_legacy_execution(in_memory_cache, deps)
    rec["published"].clear()

    do_cleanup(exec_handle.handle_id, retain_artifacts=False, deps=deps)

    event_names = [name for name, _payload in rec["published"]]
    assert "runner.cleanup.completed" not in event_names
    assert "runner.cleanup.failed" in event_names
    failed_payload = next(
        payload
        for name, payload in rec["published"]
        if name == "runner.cleanup.failed"
    )
    assert "workspace_cleanup_failed" in failed_payload["error_summary"]


def test_cleanup_workspace_failure_publishes_failed_event(in_memory_cache):
    from backend.services.lifecycle import do_cleanup

    deps, rec = _make_deps(
        dispatch_responses=[


            {"request_id": "req-rm"},
            {},
        ],
        result_responses={

        },
    )

    exec_handle = _restore_existing_legacy_execution(in_memory_cache, deps)
    rec["published"].clear()

    do_cleanup(exec_handle.handle_id, retain_artifacts=False, deps=deps)

    cleanup_events = [
        payload
        for name, payload in rec["published"]
        if name == "runner.cleanup.failed"
    ]
    assert len(cleanup_events) == 1
    assert cleanup_events[0]["runner_kind"] == "docker"
    assert cleanup_events[0]["job_id"] == "job-abc-001"
    assert cleanup_events[0]["error_code"] == "runner.cleanup_failed"
    assert "workspace_cleanup_failed" in cleanup_events[0]["error_summary"]


def test_cleanup_idempotent_on_unknown_handle(in_memory_cache):
    from backend.services.lifecycle import do_cleanup

    deps, rec = _make_deps(dispatch_responses=[])
    do_cleanup("ghost-handle", retain_artifacts=False, deps=deps)
    assert rec["dispatch_calls"] == []
    assert [
        name for name, _payload in rec["published"]
        if name.startswith("runner.cleanup.")
    ] == []


def test_replay_cleanup_uses_failed_event_payload_without_exec_state(in_memory_cache):
    from backend.services.lifecycle import do_replay_cleanup

    deps, rec = _make_deps(dispatch_responses=[
        {"request_id": "req-rm"},
        {"request_id": "req-workspace"},
    ])
    result = do_replay_cleanup(
        {
            "job_id": "job-abc-001",
            "project_id": "11111111-1111-1111-1111-111111111111",
            "cleanup_event_id": "22222222-2222-2222-2222-222222222222",
            "exec_handle_id": "exec-1",
            "node_uuid": "node-uuid-1",
            "container_id": "c-1",
            "retain_artifacts": False,
            "actor_user_id": 42,
            "approval_id": "approval-1",
            "idempotency_key": "idem-1",
        },
        deps,
    )

    assert result["replayed"] is True
    assert rec["dispatch_calls"][-2]["payload"]["container_id"] == "c-1"
    assert (rec["dispatch_calls"][-1]["resource"], rec["dispatch_calls"][-1]["operation"]) == (
        "workspace",
        "remove",
    )
    assert rec["dispatch_calls"][-1]["payload"] == {"workspace_id": "job-abc-001"}
    cleanup_events = [
        payload for name, payload in rec["published"]
        if name == "runner.cleanup.completed"
    ]
    assert cleanup_events[-1]["replayed"] is True
    assert cleanup_events[-1]["approval_id"] == "approval-1"
    assert cleanup_events[-1]["replay_of_event_id"] == "22222222-2222-2222-2222-222222222222"


def test_replay_cleanup_failure_publishes_failed_event(in_memory_cache):
    from backend.services.lifecycle import do_replay_cleanup

    deps, rec = _make_deps(
        dispatch_responses=[
            {"request_id": "req-rm"},
            {"request_id": "req-workspace"},
        ],
        result_responses={
            "req-workspace": [{
                "status": "completed",
                "result": {"ok": False, "message": "permission denied"},
            }],
        },
    )
    result = do_replay_cleanup(
        {
            "job_id": "job-abc-001",
            "project_id": "11111111-1111-1111-1111-111111111111",
            "exec_handle_id": "exec-1",
            "node_uuid": "node-uuid-1",
            "container_id": "c-1",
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
    assert "workspace_cleanup_failed" in cleanup_events[-1]["error_summary"]


def test_collect_logs_returns_data_chunk(in_memory_cache):
    from backend.services.lifecycle import do_collect_logs

    deps, rec = _make_deps(
        dispatch_responses=[


            {"request_id": "req-logs"},
        ],
        result_responses={

            "req-logs": [{"status": "completed", "result": {"data": b"abc"}}],
        },
    )
    exec_handle = _restore_existing_legacy_execution(in_memory_cache, deps)
    chunk = do_collect_logs(exec_handle.handle_id, since_offset=0, deps=deps)
    assert chunk["stream"] == "stdout"
    assert chunk["data"] == b"abc"


def test_collect_logs_empty_for_unknown_handle(in_memory_cache):
    from backend.services.lifecycle import do_collect_logs

    deps, _rec = _make_deps(dispatch_responses=[])
    chunk = do_collect_logs("ghost", 0, deps)
    assert chunk["data"] == b""


def test_signal_mapping_table():
    """Sanity check that signal table covers all ALLOWED_SIGNALS."""
    from src.apps.plugin.ports.workload_runner import ALLOWED_SIGNALS
    from backend.services.lifecycle import SIGNAL_TO_DOCKER_OP

    assert set(SIGNAL_TO_DOCKER_OP) == set(ALLOWED_SIGNALS)


def test_launch_failed_status_preserves_node_message(in_memory_cache):
    """节点回包 status='failed' 时必须保留 message。

    宿主端口把内层 ``result.ok=false`` 投影成顶层 ``status="failed"``。
    早期实现只认 ``status == "completed"``，其余走「unexpected status」分支，
    节点给出的真实原因（镜像缺失、参数非法…）全部丢失，线上只剩一句
    ``docker container.create unexpected status: 'failed'``。
    """
    from backend.services.lifecycle import DockerDispatchError, DockerDispatchUncertainError, do_launch, do_prepare

    deps, _rec = _make_deps(
        dispatch_responses=[{"request_id": "req-create"}],
        result_responses={
            "req-create": [{
                "status": "failed",
                "result": {"ok": False, "message": "no such image"},
            }],
        },
    )
    prep = do_prepare(make_job_spec(), make_allocation(), deps, handle_id="dispatch-" + "a" * 64, dispatch_id="a" * 64, request_digest="b" * 64)
    with pytest.raises(DockerDispatchUncertainError, match="formal create and cleanup unconfirmed") as caught:
        do_launch(prep.handle_id, deps, exec_handle_id="dispatch-" + "a" * 64)
    cause = caught.value.__cause__
    details = []
    while cause is not None:
        details.append(f"{type(cause).__name__}: {cause}")
        cause = cause.__cause__
    assert 'no such image' in " | ".join(details)


def test_v3_launch_node_disconnect_is_uncertain_not_rejected(in_memory_cache):
    """节点在 create 途中断连必须判 uncertain，不能当确定性拒绝。

    断连/超时这类传输级失败发生时，create 很可能已经在节点上建出了容器。
    若按「确定性拒绝」处理，上层会认为资源已清理并按可重试推进，重试再建
    一次 → 孤儿容器 + GPU 双占（实测 7 个孤儿容器）。
    """
    from backend.services.lifecycle import (
        DockerDispatchUncertainError,
        do_launch,
        do_prepare,
    )

    deps, _rec = _make_deps(
        dispatch_responses=[{"request_id": "req-create"}],
        result_responses={
            "req-create": [{
                "status": "failed",
                "result": {
                    "ok": False,
                    "code": "NODE_DISCONNECTED",
                    "message": "节点断开(3501)",
                },
            }],
        },
    )
    prep = do_prepare(make_job_spec(), make_allocation(), deps, handle_id="dispatch-" + "a" * 64, dispatch_id="a" * 64, request_digest="b" * 64)
    with pytest.raises(DockerDispatchUncertainError, match="formal create and cleanup unconfirmed") as caught:
        do_launch(prep.handle_id, deps, exec_handle_id="dispatch-" + "a" * 64)
    cause = caught.value.__cause__
    details = []
    while cause is not None:
        details.append(f"{type(cause).__name__}: {cause}")
        cause = cause.__cause__
    assert '节点断开' in " | ".join(details)


def test_formal_business_rejection_requires_cleanup_evidence(in_memory_cache):
    """即使节点业务拒绝，也不能证明已准备的工作目录完全回收；保留恢复证据。"""
    from backend.services.lifecycle import (
        DockerDispatchError,
        DockerDispatchUncertainError,
        do_launch,
        do_prepare,
    )

    deps, _rec = _make_deps(
        dispatch_responses=[{"request_id": "req-create"}],
        result_responses={
            "req-create": [{
                "status": "failed",
                "result": {"ok": False, "message": "no image"},
            }],
        },
    )
    prep = do_prepare(make_job_spec(), make_allocation(), deps, handle_id="dispatch-" + "a" * 64, dispatch_id="a" * 64, request_digest="b" * 64)
    with pytest.raises(DockerDispatchUncertainError, match="formal create and cleanup unconfirmed") as caught:
        do_launch(prep.handle_id, deps, exec_handle_id="dispatch-" + "a" * 64)
    cause = caught.value.__cause__
    details = []
    while cause is not None:
        details.append(f"{type(cause).__name__}: {cause}")
        cause = cause.__cause__
    assert 'no image' in " | ".join(details)


def test_launch_timeout_uncertain_carries_cause_type(in_memory_cache):
    """v3 路径下 create 超时必须判 uncertain，但原因类型不能丢。

    create 请求发出后无法证明节点没有建出容器，因此保守判 uncertain 是
    正确的（容器确实会在节点上留下，实测 7 个孤儿容器）。缺少的是**事后
    恢复能力**，不是把超时降级成可重试——那会导致重复启动。这里只固化
    「uncertain 的消息带上真实异常类型」，便于运维定位。
    """
    from backend.services.lifecycle import (
        DockerDispatchUncertainError,
        LifecycleDeps,
        do_launch,
        do_prepare,
    )

    now = [1000.0]

    def clock():
        now[0] += 5
        return now[0]

    base_deps, _rec = _make_deps(dispatch_responses=[{"request_id": "req-create"}])
    deps = LifecycleDeps(
        actor_context=base_deps.actor_context,
        dispatch_docker_action=base_deps.dispatch_docker_action,
        get_node_operation_result=lambda actor, request_id: {"status": "pending"},
        publish_event=base_deps.publish_event,
        dispatch_timeout_seconds=10,
        sleep=lambda s: None,
        clock=clock,
    )
    prep = do_prepare(make_job_spec(), make_allocation(), base_deps, handle_id="dispatch-" + "a" * 64, dispatch_id="a" * 64, request_digest="b" * 64)
    with pytest.raises(DockerDispatchUncertainError, match="formal create and cleanup unconfirmed") as caught:
        do_launch(prep.handle_id, deps, exec_handle_id="dispatch-" + "a" * 64)
    cause = caught.value.__cause__
    details = []
    while cause is not None:
        details.append(f"{type(cause).__name__}: {cause}")
        cause = cause.__cause__
    assert 'DockerDispatchError' in " | ".join(details)


def test_launch_unknown_poll_error_still_uncertain(in_memory_cache):
    """v3 派发路径下真正的未知异常仍必须判 uncertain。

    只有 ``uncertain_after_dispatch_attempt`` 生效时才存在「容器可能已建但无法
    确认」的风险；因此这里显式传入 ``exec_handle_id`` 走 v3 语义。
    """
    from backend.services.lifecycle import (
        DockerDispatchUncertainError,
        LifecycleDeps,
        do_launch,
        do_prepare,
    )

    base_deps, _rec = _make_deps(dispatch_responses=[{"request_id": "req-create"}])

    def exploding_result(actor, request_id):
        raise RuntimeError("transport collapsed")

    deps = LifecycleDeps(
        actor_context=base_deps.actor_context,
        dispatch_docker_action=base_deps.dispatch_docker_action,
        get_node_operation_result=exploding_result,
        publish_event=base_deps.publish_event,
    )
    prep = do_prepare(make_job_spec(), make_allocation(), deps, handle_id="dispatch-" + "a" * 64, dispatch_id="a" * 64, request_digest="b" * 64)
    with pytest.raises(DockerDispatchUncertainError, match="formal create and cleanup unconfirmed") as caught:
        do_launch(prep.handle_id, deps, exec_handle_id="dispatch-" + "a" * 64)
    cause = caught.value.__cause__
    details = []
    while cause is not None:
        details.append(f"{type(cause).__name__}: {cause}")
        cause = cause.__cause__
    assert 'transport collapsed' in " | ".join(details)
