"""按进程加速器采样启停策略测试（docker 与 venv 共用同一策略契约）。"""
from __future__ import annotations

import pytest


@pytest.fixture(params=[0], ids=["docker"])
def docker_sampling(request, monkeypatch):
    """在 docker runner 插件包内导入 gpu_sampling。"""
    import importlib

    return importlib.import_module("backend.services.gpu_sampling")


class _Recorder:
    """记录宿主端口调用。"""

    def __init__(self, *, read_result=None, read_error=None,
                 enable_error=None, disable_error=None, busy=False):
        """初始化记录器并设定读取结果与各类失败注入。"""
        self.read_result = read_result
        self.read_error = read_error
        self.enable_error = enable_error
        self.disable_error = disable_error
        self.busy = busy
        self.reads: list[tuple] = []
        self.enables: list[tuple] = []
        self.disables: list[tuple] = []
        self.busy_checks: list[tuple] = []

    def read(self, actor, node_uuid):
        """记录读取调用并按需抛出注入的异常。"""
        self.reads.append((actor, node_uuid))
        if self.read_error is not None:
            raise self.read_error
        return self.read_result

    def enable(self, actor, node_uuid, **kwargs):
        """记录启用调用并按需抛出注入的异常。"""
        self.enables.append((actor, node_uuid, kwargs))
        if self.enable_error is not None:
            raise self.enable_error

    def disable(self, actor, node_uuid):
        """记录关闭调用并按需抛出注入的异常。"""
        self.disables.append((actor, node_uuid))
        if self.disable_error is not None:
            raise self.disable_error

    def busy_check(self, node_uuid, job_id):
        """记录忙闲检查调用并返回预设结果。"""
        self.busy_checks.append((node_uuid, job_id))
        return self.busy


NODE = "11111111-2222-3333-4444-555555555555"
JOB = "job-1"
ACTOR = {"user_id": 7}


def test_enable_when_not_yet_sampling(docker_sampling):
    """节点尚未采样时按标准参数开启。"""
    rec = _Recorder(read_result=None)
    started = docker_sampling.ensure_sampling_enabled(
        actor_context=ACTOR, node_uuid=NODE, job_id=JOB,
        enable=rec.enable, read_config=rec.read, is_node_busy=rec.busy_check,
    )

    assert started is True
    assert len(rec.enables) == 1
    _, node_uuid, kwargs = rec.enables[0]
    assert node_uuid == NODE
    assert kwargs == {
        "sample_interval_seconds": 1,
        "batch_seconds": 1,
        "max_samples_per_batch": 60,
    }


def test_enable_is_idempotent_when_already_on(docker_sampling):
    """已有采样开启时不覆盖参数，避免改动其他任务的配置。"""
    rec = _Recorder(read_result={"enabled": True, "sample_interval_seconds": 10})
    started = docker_sampling.ensure_sampling_enabled(
        actor_context=ACTOR, node_uuid=NODE, job_id=JOB,
        enable=rec.enable, read_config=rec.read, is_node_busy=rec.busy_check,
    )

    assert started is False
    assert rec.enables == []


def test_enable_skipped_when_node_busy(docker_sampling):
    """节点仍有其他任务时不开采样，交由既有状态。"""
    rec = _Recorder(read_result=None, busy=True)
    started = docker_sampling.ensure_sampling_enabled(
        actor_context=ACTOR, node_uuid=NODE, job_id=JOB,
        enable=rec.enable, read_config=rec.read, is_node_busy=rec.busy_check,
    )

    assert started is False
    assert rec.enables == []


def test_enable_tolerates_read_failure(docker_sampling):
    """读取配置失败时按未开启处理并继续尝试启用。"""
    rec = _Recorder(read_error=RuntimeError("port unavailable"))
    started = docker_sampling.ensure_sampling_enabled(
        actor_context=ACTOR, node_uuid=NODE, job_id=JOB,
        enable=rec.enable, read_config=rec.read, is_node_busy=rec.busy_check,
    )

    assert started is True
    assert len(rec.enables) == 1


def test_enable_failure_is_non_blocking(docker_sampling):
    """节点未开启安全开关时启用失败只记录，不抛出。"""
    rec = _Recorder(read_result=None, enable_error=PermissionError("denied"))
    started = docker_sampling.ensure_sampling_enabled(
        actor_context=ACTOR, node_uuid=NODE, job_id=JOB,
        enable=rec.enable, read_config=rec.read, is_node_busy=rec.busy_check,
    )

    assert started is False


def test_enable_without_adapters_is_noop(docker_sampling):
    """缺少宿主适配器时静默跳过。"""
    assert docker_sampling.ensure_sampling_enabled(
        actor_context=ACTOR, node_uuid=NODE, job_id=JOB,
        enable=None, read_config=None, is_node_busy=lambda n, j: False,
    ) is False
    assert docker_sampling.ensure_sampling_enabled(
        actor_context=ACTOR, node_uuid="", job_id=JOB,
        enable=lambda *a, **k: None, read_config=lambda a, n: None,
        is_node_busy=lambda n, j: False,
    ) is False


def test_release_when_node_free(docker_sampling):
    """节点已无其他任务时关闭采样，并使用收窄到单节点的 actor。"""
    rec = _Recorder(busy=False)
    released = docker_sampling.release_sampling(
        actor_context=ACTOR, node_uuid=NODE, job_id=JOB,
        disable=rec.disable, is_node_busy=rec.busy_check,
    )

    assert released is True
    assert len(rec.disables) == 1
    scoped_actor, node_uuid = rec.disables[0]
    assert node_uuid == NODE
    # 宿主端口按 actor 的节点范围做 IDOR 校验，Runner 必须自带该范围。
    assert scoped_actor == {
        'user_id': ACTOR['user_id'],
        'is_superuser': False,
        'allowed_nodes': [NODE],
    }


def test_release_keeps_sampling_when_other_job_runs(docker_sampling):
    """仍有其他任务时必须保留采样，否则会打断他人曲线。"""
    rec = _Recorder(busy=True)
    released = docker_sampling.release_sampling(
        actor_context=ACTOR, node_uuid=NODE, job_id=JOB,
        disable=rec.disable, is_node_busy=rec.busy_check,
    )

    assert released is False
    assert rec.disables == []


def test_release_failure_is_non_blocking(docker_sampling):
    """关闭采样失败只返回未释放，不向任务派发链路抛错。"""
    rec = _Recorder(busy=False, disable_error=RuntimeError("node offline"))
    released = docker_sampling.release_sampling(
        actor_context=ACTOR, node_uuid=NODE, job_id=JOB,
        disable=rec.disable, is_node_busy=rec.busy_check,
    )

    assert released is False


def test_release_without_adapter_is_noop(docker_sampling):
    """缺少关闭适配器时静默跳过。"""
    assert docker_sampling.release_sampling(
        actor_context=ACTOR, node_uuid=NODE, job_id=JOB,
        disable=None, is_node_busy=lambda n, j: False,
    ) is False


def test_node_has_other_active_job_detects_same_node_other_job(docker_sampling, monkeypatch):
    """同节点上存在其它活跃任务时判定为占用。"""
    from backend.services import state_cache

    states = {
        "h-1": {"node_uuid": NODE, "job_id": "other-job"},
        "h-2": {"node_uuid": NODE, "job_id": JOB},
    }
    monkeypatch.setattr(state_cache, "list_active_execs", lambda: ["h-1", "h-2"])
    monkeypatch.setattr(state_cache, "load_exec_state", lambda h: states.get(h))

    assert docker_sampling.node_has_other_active_job(NODE, JOB) is True


def test_node_has_other_active_job_ignores_other_nodes(docker_sampling, monkeypatch):
    """其它节点上的活跃任务不影响本节点的占用判定。"""
    from backend.services import state_cache

    states = {"h-1": {"node_uuid": "other-node", "job_id": "job-x"}}
    monkeypatch.setattr(state_cache, "list_active_execs", lambda: ["h-1"])
    monkeypatch.setattr(state_cache, "load_exec_state", lambda h: states.get(h))

    assert docker_sampling.node_has_other_active_job(NODE, JOB) is False


def test_node_has_other_active_job_fails_closed(docker_sampling, monkeypatch):
    """读不到活跃索引时按占用处理，宁可保留采样也不误关。"""
    from backend.services import state_cache

    def boom():
        """模拟活跃索引缓存不可读。"""
        raise RuntimeError("cache unavailable")

    monkeypatch.setattr(state_cache, "list_active_execs", boom)

    assert docker_sampling.node_has_other_active_job(NODE, JOB) is True