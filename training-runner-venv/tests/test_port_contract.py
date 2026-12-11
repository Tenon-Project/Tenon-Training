from __future__ import annotations

import importlib

import pytest

from src.apps.plugin.ports.workload_runner import (
    RUNNER_KIND_VENV,
    ExecHandle,
    GpuAllocationForRunner,
    JobSpecForRunner,
    NodeGpuAssignment,
    PrepHandle,
    RunnerCapability,
    RunnerPort,
)
from src.plugin_sdk.context import PluginContext


def _load_runner_class():
    module = importlib.import_module("backend.runner")
    return module.TrainingRunnerVenv


RunnerCls = _load_runner_class()


class _StubGateway:
    is_api_v2 = True
    plugin_dir = ""


@pytest.fixture
def runner_instance():
    plugin = RunnerCls()
    plugin.set_context(PluginContext("training-runner-venv", _StubGateway()))
    return plugin


def test_runner_implements_runner_port_protocol(runner_instance):
    assert isinstance(runner_instance, RunnerPort), (
        "TrainingRunnerVenv must satisfy RunnerPort protocol"
    )


def test_capabilities_returns_venv_kind(runner_instance):
    cap = runner_instance.capabilities()
    assert isinstance(cap, RunnerCapability)
    assert cap.kind == RUNNER_KIND_VENV
    assert cap.features == frozenset()


def _valid_job_spec() -> JobSpecForRunner:
    return JobSpecForRunner(
        job_id="job-1",
        project_id="proj-1",
        env_preset_version_spec={
            "kind": "venv",
            "python_version": "3.11",
            "requirements_url": "https://s3.test/requirements.txt",
            "requirements_sha256": "b" * 64,
            "wheelhouse_url": "https://s3.test/wheelhouse.tar.gz",
            "wheelhouse_sha256": "c" * 64,
        },
        entrypoint="python",
        args=("-m", "train"),
        env_vars=(("FOO", "bar"),),
        working_dir="workspace",
        timeout_seconds=60,
        repro_bundle={"git_commit_sha": "abc"},
        dataset_version_refs=(),
    )


def _valid_allocation() -> GpuAllocationForRunner:
    return GpuAllocationForRunner(
        job_id="job-1",
        assignments=(
            NodeGpuAssignment(node_uuid="node-1", gpu_indices=(0,)),
        ),
    )


def _valid_prep_handle() -> PrepHandle:
    return PrepHandle(handle_id="prep-1", runner_kind=RUNNER_KIND_VENV)


def _valid_exec_handle() -> ExecHandle:
    return ExecHandle(
        handle_id="exec-1",
        runner_kind=RUNNER_KIND_VENV,
        container_ids=("pid:12345",),
        started_at=1_700_000_000_000,
    )


def _install_lifecycle_deps(runner_instance, in_memory_cache):
    from backend.event_handlers import configure_event_handlers
    from backend.services.lifecycle import LifecycleDeps

    command_calls = []
    published = []

    def execute_command_on_node(**kwargs):
        command_calls.append(dict(kwargs))
        if "plugin:training-runner-venv:launch" in kwargs.get("shell", ""):
            return {"request_id": "req-launch"}
        return {"request_id": "req-ok"}

    def get_result(actor, request_id):
        if request_id == "req-launch":
            return {"status": "completed", "result": {"pid": 12345}}
        return {"status": "completed", "result": {"state": "running", "stdout": "log"}}

    def build_deps(plugin, actor):
        return LifecycleDeps(
            actor_context={"user_id": 1, "is_superuser": True},
            execute_command_on_node=execute_command_on_node,
            get_node_operation_result=get_result,
            publish_event=lambda name, data: published.append((name, dict(data))),
            sleep=lambda s: None,
            clock=lambda: 1000.0,
        )

    configure_event_handlers(build_deps)
    return {"command_calls": command_calls, "published": published}


def test_prepare_returns_prep_handle(runner_instance, in_memory_cache):
    rec = _install_lifecycle_deps(runner_instance, in_memory_cache)
    prep = runner_instance.prepare(_valid_job_spec(), _valid_allocation())
    assert isinstance(prep, PrepHandle)
    assert prep.runner_kind == RUNNER_KIND_VENV
    assert any("plugin:training-runner-venv:prepare" in call["shell"] for call in rec["command_calls"])


def test_launch_returns_exec_handle(runner_instance, in_memory_cache):
    _install_lifecycle_deps(runner_instance, in_memory_cache)
    prep = runner_instance.prepare(_valid_job_spec(), _valid_allocation())
    exec_handle = runner_instance.launch(prep)
    assert isinstance(exec_handle, ExecHandle)
    assert exec_handle.runner_kind == RUNNER_KIND_VENV
    assert exec_handle.container_ids == ("pid:12345",)


def test_signal_probe_collect_logs_cleanup_positive_contract(runner_instance, in_memory_cache):
    from backend.services import state_cache

    rec = _install_lifecycle_deps(runner_instance, in_memory_cache)
    prep = runner_instance.prepare(_valid_job_spec(), _valid_allocation())
    exec_handle = runner_instance.launch(prep)
    state_cache.append_node_output(exec_handle.handle_id, "stdout", b"log")
    runner_instance.signal(exec_handle, "TERM")
    state_cache.update_exec_state(
        exec_handle.handle_id,
        last_known_state="completed",
        exit_code=0,
        finished_at=1_700_000_010,
    )
    probe = runner_instance.probe(exec_handle)
    logs = runner_instance.collect_logs(exec_handle, 0)
    runner_instance.cleanup(exec_handle, retain_artifacts=False)
    assert probe.state == "completed"
    assert probe.finished_at == 1_700_000_010
    assert logs.data == b"log"
    assert any("plugin:training-runner-venv:signal" in call["shell"] for call in rec["command_calls"])
    assert any("plugin:training-runner-venv:cleanup" in call["shell"] for call in rec["command_calls"])


def test_runner_capability_is_frozen():
    cap = RunnerCapability(kind=RUNNER_KIND_VENV, features=frozenset())
    with pytest.raises(AttributeError):
        cap.kind = "docker"
