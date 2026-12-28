"""Venv Runner 对宿主 RunnerPort 契约的实现符合性测试。"""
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
    """导入被测的 Venv Runner 类。"""
    module = importlib.import_module("backend.runner")
    return module.TrainingRunnerVenv


RunnerCls = _load_runner_class()


class _StubGateway:
    """最小网关桩，仅提供 SDK v2 标记与空插件目录。"""

    is_api_v2 = True
    plugin_dir = ""


@pytest.fixture
def runner_instance():
    """返回绑定了桩网关的 Venv Runner 实例。"""
    plugin = RunnerCls()
    plugin.set_context(PluginContext("training-runner-venv", _StubGateway()))
    return plugin


def test_runner_implements_runner_port_protocol(runner_instance):
    """Venv Runner 满足宿主 RunnerPort 协议。"""
    assert isinstance(runner_instance, RunnerPort), (
        "TrainingRunnerVenv must satisfy RunnerPort protocol"
    )


def test_capabilities_returns_venv_kind(runner_instance):
    """能力声明为 venv 类型且不带附加特性。"""
    cap = runner_instance.capabilities()
    assert isinstance(cap, RunnerCapability)
    assert cap.kind == RUNNER_KIND_VENV
    assert cap.features == frozenset()


def _valid_job_spec() -> JobSpecForRunner:
    """构造一份字段完整的合法任务规格。"""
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
    """构造一份单节点单卡的合法 GPU 分配。"""
    return GpuAllocationForRunner(
        job_id="job-1",
        assignments=(
            NodeGpuAssignment(node_uuid="node-1", gpu_indices=(0,)),
        ),
    )


def _valid_prep_handle() -> PrepHandle:
    """构造合法的准备句柄。"""
    return PrepHandle(handle_id="prep-1", runner_kind=RUNNER_KIND_VENV)


def _valid_exec_handle() -> ExecHandle:
    """构造带进程标识的执行句柄。"""
    return ExecHandle(
        handle_id="exec-1",
        runner_kind=RUNNER_KIND_VENV,
        container_ids=("pid:12345",),
        started_at=1_700_000_000_000,
    )


def _install_lifecycle_deps(runner_instance, in_memory_cache):
    """装配内存缓存与桩依赖，返回节点命令与事件记录容器。"""
    from backend.event_handlers import configure_event_handlers
    from backend.services.lifecycle import LifecycleDeps

    command_calls = []
    published = []

    def execute_command_on_node(**kwargs):
        """记录节点命令，启动动作返回专用请求标识。"""
        command_calls.append(dict(kwargs))
        if "plugin:training-runner-venv:launch" in kwargs.get("shell", ""):
            return {"request_id": "req-launch"}
        return {"request_id": "req-ok"}

    def get_result(actor, request_id):
        """启动请求返回进程号，其余请求返回运行中与日志。"""
        if request_id == "req-launch":
            return {"status": "completed", "result": {"pid": 12345}}
        return {"status": "completed", "result": {"state": "running", "stdout": "log"}}

    def build_deps(plugin, actor):
        """组装生命周期依赖集合。"""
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
    """准备阶段下发 prepare 动作并返回 venv 类型的准备句柄。"""
    rec = _install_lifecycle_deps(runner_instance, in_memory_cache)
    prep = runner_instance.prepare(_valid_job_spec(), _valid_allocation())
    assert isinstance(prep, PrepHandle)
    assert prep.runner_kind == RUNNER_KIND_VENV
    assert any("plugin:training-runner-venv:prepare" in call["shell"] for call in rec["command_calls"])


def test_launch_returns_exec_handle(runner_instance, in_memory_cache):
    """启动阶段把节点返回的进程标识封装为执行句柄。"""
    _install_lifecycle_deps(runner_instance, in_memory_cache)
    prep = runner_instance.prepare(_valid_job_spec(), _valid_allocation())
    exec_handle = runner_instance.launch(prep)
    assert isinstance(exec_handle, ExecHandle)
    assert exec_handle.runner_kind == RUNNER_KIND_VENV
    assert exec_handle.container_ids == ("pid:12345",)


def test_signal_probe_collect_logs_cleanup_positive_contract(runner_instance, in_memory_cache):
    """信号、探测、日志采集与清理的正向链路逐段可用。"""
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
    """能力声明是不可变对象，不允许运行时改写类型。"""
    cap = RunnerCapability(kind=RUNNER_KIND_VENV, features=frozenset())
    with pytest.raises(AttributeError):
        cap.kind = "docker"
