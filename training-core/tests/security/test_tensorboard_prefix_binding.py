"""TensorBoard 事件目录必须绑定到本会话的训练执行。

事件文件按 ``tb-events/{job_id}/`` 落盘，preview 会整目录枚举并读入内容。
若只凭 ``run_id`` 就接受任意子目录前缀，项目成员即可构造指向他人任务目录
的会话，读走不属于自己的 event 文件。以下用例锁定该边界。
"""
from __future__ import annotations

import pytest

from src.plugin_sdk.data import CreateRecord
from src.plugin_sdk.testing import FakeHost


def _host() -> FakeHost:
    """复用 TensorBoard 会话测试的主机夹具构建函数。"""
    from test_v3_tensorboard_sessions import _host as build_host
    return build_host(None)


def _ports():
    """复用 TensorBoard 会话测试的端口桩集合。"""
    from test_v3_tensorboard_sessions import _Ports
    return _Ports()


def _service(host: FakeHost, ports):
    """构建绑定固定时钟与端口桩的 TensorBoard 会话 v3 服务。"""
    from backend.services.tensorboard_session_v3 import (
        TensorBoardSessionDependencies, TensorBoardSessionV3Service,
    )
    from test_v3_tensorboard_sessions import NOW

    return TensorBoardSessionV3Service(host.context().data, TensorBoardSessionDependencies(
        now=lambda: NOW, enqueue_prepare=ports.enqueue, stop_runtime=ports.stop,
        runtime_running=lambda _session_id: ports.running, audit=ports.audit,
    ))


def _project_with_run() -> tuple[FakeHost, str, str, str]:
    """建立项目、本会话 job、以及属于该 job 的 TrackingRun。"""
    host = _host()
    data = host.context().data
    project = data.repository("Project").create(
        CreateRecord({"owner_user_id": 7}), idempotency_key="project",
    )
    project_id = str(project.key.id)
    job = data.repository("TrainingJob").create(
        CreateRecord({"project_id": project_id}), idempotency_key="job",
    )
    run = data.repository("TrackingRun").create(
        CreateRecord({"project_id": project_id, "job_id": str(job.key.id)}),
        idempotency_key="run",
    )
    return host, project_id, str(job.key.id), str(run.key.id)


def test_prefix_must_match_the_sessions_own_job() -> None:
    """前缀指向其他 job 目录时必须拒绝，避免跨任务读取。"""
    from backend.dtos import ActorContext
    from backend.exceptions import ValidationError

    host, project_id, job_id, run_id = _project_with_run()
    service = _service(host, _ports())

    with pytest.raises(ValidationError):
        service.create(
            ActorContext(user_id=7), project_id=project_id, job_id=job_id, run_id=run_id,
            logdir_object_prefix="tb-events/11111111-1111-1111-1111-111111111111/",
            idempotency_key="foreign-prefix",
        )


def test_prefix_rejects_nested_subdirectory_of_the_job() -> None:
    """即使是本 job 目录，也不接受额外层级，防止前缀扩张到其他内容。"""
    from backend.dtos import ActorContext
    from backend.exceptions import ValidationError

    host, project_id, job_id, _run_id = _project_with_run()
    service = _service(host, _ports())

    with pytest.raises(ValidationError):
        service.create(
            ActorContext(user_id=7), project_id=project_id, job_id=job_id,
            logdir_object_prefix=f"tb-events/{job_id}/nested/",
            idempotency_key="nested-prefix",
        )


def test_run_only_session_binds_the_runs_job() -> None:
    """只传 run_id 时，会话回填该 run 的 job 并接受正确前缀。"""
    from backend.dtos import ActorContext

    host, project_id, job_id, run_id = _project_with_run()
    service = _service(host, _ports())

    row = service.create(
        ActorContext(user_id=7), project_id=project_id, run_id=run_id,
        logdir_object_prefix=f"tb-events/{job_id}/",
        idempotency_key="run-only-binding",
    )

    assert row["job_id"] == job_id
    assert row["run_id"] == run_id
    assert row["logdir_object_prefix"] == f"tb-events/{job_id}/"


def test_run_without_job_cannot_open_a_session() -> None:
    """run 未绑定训练任务时无法定位事件目录，必须拒绝而不是放行任意前缀。"""
    from backend.dtos import ActorContext
    from backend.exceptions import ValidationError

    host = _host()
    data = host.context().data
    project = data.repository("Project").create(
        CreateRecord({"owner_user_id": 7}), idempotency_key="project",
    )
    project_id = str(project.key.id)
    detached = data.repository("TrackingRun").create(
        CreateRecord({"project_id": project_id, "job_id": None}),
        idempotency_key="detached-run",
    )
    service = _service(host, _ports())

    with pytest.raises(ValidationError):
        service.create(
            ActorContext(user_id=7), project_id=project_id, run_id=str(detached.key.id),
            logdir_object_prefix="tb-events/anything/",
            idempotency_key="detached-session",
        )
