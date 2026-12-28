"""Venv Runner 按进程加速器采样启停策略测试。

Venv 与 Docker Runner 各自持有实现，但必须遵守同一外部契约：节点已被
其他任务采样时不覆盖配置、清理时仅在节点空闲才关闭。
"""
from __future__ import annotations

import importlib

import pytest


@pytest.fixture()
def sampling():
    """按需导入被测的 Venv 采样服务模块。"""
    return importlib.import_module("backend.services.gpu_sampling")


class _Recorder:
    """记录宿主端口调用，并按需注入读配置与开关失败。"""

    def __init__(self, *, read_result=None, busy=False,
                 enable_error=None, disable_error=None):
        """保存预置的读取结果、忙碌状态与开关异常，并初始化调用记录。"""
        self.read_result = read_result
        self.busy = busy
        self.enable_error = enable_error
        self.disable_error = disable_error
        self.enables: list[tuple] = []
        self.disables: list[tuple] = []

    def read(self, actor, node_uuid):
        """返回预置的采样配置读取结果。"""
        return self.read_result

    def enable(self, actor, node_uuid, **kwargs):
        """记录开启调用，并在预置了错误时抛出。"""
        self.enables.append((node_uuid, kwargs))
        if self.enable_error is not None:
            raise self.enable_error

    def disable(self, actor, node_uuid):
        """记录关闭调用，并在预置了错误时抛出。"""
        self.disables.append((node_uuid,))
        if self.disable_error is not None:
            raise self.disable_error


NODE = "11111111-2222-3333-4444-555555555555"
JOB = "job-venv-1"
ACTOR = {"user_id": 9}


def test_plugin_id_is_venv(sampling):
    """采样策略绑定的插件标识必须是 Venv Runner。"""
    assert sampling.PLUGIN_ID == "training-runner-venv"


def test_enable_uses_host_limits(sampling):
    """首次开启使用模块默认上限，并把这些参数原样传给宿主端口。"""
    rec = _Recorder()
    assert sampling.ensure_sampling_enabled(
        actor_context=ACTOR, node_uuid=NODE, job_id=JOB,
        enable=rec.enable, read_config=rec.read, is_node_busy=lambda n, j: False,
    ) is True
    assert rec.enables == [(
        NODE,
        {
            "sample_interval_seconds": sampling.DEFAULT_SAMPLE_INTERVAL_SECONDS,
            "batch_seconds": sampling.DEFAULT_BATCH_SECONDS,
            "max_samples_per_batch": sampling.DEFAULT_MAX_SAMPLES_PER_BATCH,
        },
    )]


def test_enable_skips_when_already_enabled(sampling):
    """节点已在采样时不重复改写配置，直接返回未开启。"""
    rec = _Recorder(read_result={"enabled": True})
    assert sampling.ensure_sampling_enabled(
        actor_context=ACTOR, node_uuid=NODE, job_id=JOB,
        enable=rec.enable, read_config=rec.read, is_node_busy=lambda n, j: False,
    ) is False
    assert rec.enables == []


def test_enable_skips_when_node_busy(sampling):
    """节点被其他任务占用时跳过开启，避免干扰既有采样。"""
    rec = _Recorder(busy=True)
    assert sampling.ensure_sampling_enabled(
        actor_context=ACTOR, node_uuid=NODE, job_id=JOB,
        enable=rec.enable, read_config=rec.read, is_node_busy=lambda n, j: True,
    ) is False
    assert rec.enables == []


def test_enable_failure_is_swallowed(sampling):
    """宿主开启失败被吞掉并返回未开启，不影响任务启动。"""
    rec = _Recorder(enable_error=PermissionError("denied"))
    assert sampling.ensure_sampling_enabled(
        actor_context=ACTOR, node_uuid=NODE, job_id=JOB,
        enable=rec.enable, read_config=rec.read, is_node_busy=lambda n, j: False,
    ) is False


def test_release_requires_idle_node(sampling):
    """节点仍忙时不关闭采样，避免中断其他任务的数据采集。"""
    rec = _Recorder(busy=True)
    assert sampling.release_sampling(
        actor_context=ACTOR, node_uuid=NODE, job_id=JOB,
        disable=rec.disable, is_node_busy=lambda n, j: True,
    ) is False
    assert rec.disables == []


def test_release_when_idle(sampling):
    """节点空闲时关闭采样并向宿主端口下发一次关闭。"""
    rec = _Recorder(busy=False)
    assert sampling.release_sampling(
        actor_context=ACTOR, node_uuid=NODE, job_id=JOB,
        disable=rec.disable, is_node_busy=lambda n, j: False,
    ) is True
    assert rec.disables == [(NODE,)]


def test_release_failure_is_swallowed(sampling):
    """节点离线导致关闭失败时被吞掉并返回未关闭。"""
    rec = _Recorder(disable_error=RuntimeError("offline"))
    assert sampling.release_sampling(
        actor_context=ACTOR, node_uuid=NODE, job_id=JOB,
        disable=rec.disable, is_node_busy=lambda n, j: False,
    ) is False


def test_sampling_parameters_match_docker_runner(sampling, monkeypatch):
    """两个 Runner 必须使用相同的采样参数，避免同节点行为不一致。"""
    assert sampling.DEFAULT_SAMPLE_INTERVAL_SECONDS == 1
    assert sampling.DEFAULT_BATCH_SECONDS == 1
    assert sampling.DEFAULT_MAX_SAMPLES_PER_BATCH == 60