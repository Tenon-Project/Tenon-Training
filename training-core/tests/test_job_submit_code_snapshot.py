"""HTTP 提交任务可选 code_snapshot_id 的正反测试。

正向：项目成员可指定本项目 ready 状态的上传代码镜像提交任务；
反向：跨项目快照与未 ready 快照必须被拒绝。
"""

from __future__ import annotations

import uuid

import pytest

import training_core_test_factories as F


def _make_ready_upload_snapshot(project_id, user_id: int) -> str:
    """构造一个 ready 状态的上传代码镜像，返回其 id。"""
    Snapshot = F.get_model('CodeSnapshot')
    row = Snapshot.objects.create(
        id=uuid.uuid4(),
        project_id=project_id,
        repository_id=None,
        ref='',
        commit_sha='',
        source_kind='upload',
        upload_package_id=uuid.uuid4(),
        object_key=f'code-uploads/{project_id}/{uuid.uuid4()}/source.tar_gz',
        content_hash='a' * 64,
        size_bytes=128,
        archive_format='tar.gz',
        status='ready',
        created_by_id=user_id,
    )
    return str(row.id)


@pytest.mark.django_db(transaction=True)
def test_submit_with_project_upload_snapshot_succeeds() -> None:
    """项目成员用本项目 ready 上传快照提交任务成功，复现包回落到显式 commit_sha。"""
    F.make_user_pool(user_id=1, total='100', reserved='0', used='0')
    project = F.make_project(owner_user_id=1, pool_total='100')
    exp = F.make_experiment(project_id=project.id)
    env = F.make_env_preset_version(project_id=project.id)
    snapshot_id = _make_ready_upload_snapshot(project.id, 1)

    from backend.services.submission import JobSpec, SubmissionService

    from dataclasses import replace as _replace

    spec = F.make_job_spec(
        project_id=project.id,
        experiment_id=exp.id,
        env_version_id=env.id,
        gpu_count=1,
        runtime_seconds=3600,
    )

    result = SubmissionService.submit(F.actor(1), _replace(spec, code_snapshot_id=snapshot_id))

    assert result.state == 'queued'
    # 上传快照 commit_sha 为空，回落到提交时显式声明的 git_commit_sha
    assert result.repro_bundle['git_commit_sha'] == 'a' * 40


@pytest.mark.django_db(transaction=True)
def test_submit_with_foreign_project_snapshot_rejected() -> None:
    """引用其它项目的代码快照提交任务被拒绝（跨项目 IDOR 防护）。"""
    F.make_user_pool(user_id=1, total='100', reserved='0', used='0')
    own = F.make_project(owner_user_id=1, pool_total='100')
    other = F.make_project(owner_user_id=1, pool_total='100')
    exp = F.make_experiment(project_id=own.id)
    env = F.make_env_preset_version(project_id=own.id)
    foreign_snapshot = _make_ready_upload_snapshot(other.id, 1)

    from dataclasses import replace as _replace

    from backend.exceptions import NotFound
    from backend.services.submission import JobSpec, SubmissionService

    spec = F.make_job_spec(
        project_id=own.id,
        experiment_id=exp.id,
        env_version_id=env.id,
    )

    with pytest.raises(NotFound):
        SubmissionService.submit(F.actor(1), _replace(spec, code_snapshot_id=foreign_snapshot))
