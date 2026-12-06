"""Venv Runner 按进程加速器采样启停策略测试。

Venv 与 Docker Runner 各自持有实现，但必须遵守同一外部契约：节点已被
其他任务采样时不覆盖配置、清理时仅在节点空闲才关闭。
"""
from __future__ import annotations

import importlib

import pytest


@pytest.fixture()
def sampling():
    return importlib.import_module("backend.services.gpu_sampling")


class _Recorder:
    """记录宿主端口调用。"""

    def __init__(self, *, read_result=None, busy=False,
                 enable_error=None, disable_error=None):
        self.read_result = read_result
        self.busy = busy
        self.enable_error = enable_error
        self.disable_error = disable_error
        self.enables: list[tuple] = []
        self.disables: list[tuple] = []

    def read(self, actor, node_uuid):
        return self.read_result

    def enable(self, actor, node_uuid, **kwargs):
        self.enables.append((node_uuid, kwargs))
        if self.enable_error is not None:
            raise self.enable_error

    def disable(self, actor, node_uuid):
        self.disables.append((node_uuid,))
        if self.disable_error is not None:
            raise self.disable_error


NODE = "11111111-2222-3333-4444-555555555555"
JOB = "job-venv-1"
ACTOR = {"user_id": 9}


def test_plugin_id_is_venv(sampling):
    assert sampling.PLUGIN_ID == "training-runner-venv"


def test_enable_uses_host_limits(sampling):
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
    rec = _Recorder(read_result={"enabled": True})
    assert sampling.ensure_sampling_enabled(
        actor_context=ACTOR, node_uuid=NODE, job_id=JOB,
        enable=rec.enable, read_config=rec.read, is_node_busy=lambda n, j: False,
    ) is False
    assert rec.enables == []


def test_enable_skips_when_node_busy(sampling):
    rec = _Recorder(busy=True)
    assert sampling.ensure_sampling_enabled(
        actor_context=ACTOR, node_uuid=NODE, job_id=JOB,
        enable=rec.enable, read_config=rec.read, is_node_busy=lambda n, j: True,
    ) is False
    assert rec.enables == []


def test_enable_failure_is_swallowed(sampling):
    rec = _Recorder(enable_error=PermissionError("denied"))
    assert sampling.ensure_sampling_enabled(
        actor_context=ACTOR, node_uuid=NODE, job_id=JOB,
        enable=rec.enable, read_config=rec.read, is_node_busy=lambda n, j: False,
    ) is False


def test_release_requires_idle_node(sampling):
    rec = _Recorder(busy=True)
    assert sampling.release_sampling(
        actor_context=ACTOR, node_uuid=NODE, job_id=JOB,
        disable=rec.disable, is_node_busy=lambda n, j: True,
    ) is False
    assert rec.disables == []


def test_release_when_idle(sampling):
    rec = _Recorder(busy=False)
    assert sampling.release_sampling(
        actor_context=ACTOR, node_uuid=NODE, job_id=JOB,
        disable=rec.disable, is_node_busy=lambda n, j: False,
    ) is True
    assert rec.disables == [(NODE,)]


def test_release_failure_is_swallowed(sampling):
    rec = _Recorder(disable_error=RuntimeError("offline"))
    assert sampling.release_sampling(
        actor_context=ACTOR, node_uuid=NODE, job_id=JOB,
        disable=rec.disable, is_node_busy=lambda n, j: False,
    ) is False


def test_sampling_parameters_match_docker_runner(sampling, monkeypatch):
    """两个 Runner 必须使用相同的采样参数，避免同节点行为不一致。"""
    assert sampling.DEFAULT_SAMPLE_INTERVAL_SECONDS == 5
    assert sampling.DEFAULT_BATCH_SECONDS == 30
    assert sampling.DEFAULT_MAX_SAMPLES_PER_BATCH == 60