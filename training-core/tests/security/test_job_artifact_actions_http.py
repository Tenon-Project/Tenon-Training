"""任务产出物操作的真实 HTTP、权限与幂等回归。"""
from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import timedelta
from types import SimpleNamespace

import pytest
from django.test import Client

import training_core_test_factories as F
from src.tests.storage_stub import install_storage_stub
from training_core_test_security import bootstrap_plain_user, bootstrap_super_admin, get_with_token, grant_permissions, post_json

pytestmark = [pytest.mark.security, pytest.mark.django_db(transaction=True)]


@dataclass
class StorageStub:
    """替换存储客户端网络边界，保留 Port 的作用域及参数校验。"""

    unavailable: bool = False
    removed: list[str] = field(default_factory=list)
    missing: bool = False

    def get_s3_object_info(self, key: str) -> SimpleNamespace | None:
        if self.missing:
            return None
        return SimpleNamespace(size=5, etag='test', content_type='application/octet-stream')

    def presigned_get_object(self, bucket_name: str, key: str, *, expires: timedelta) -> str:
        """返回既有下载响应契约使用的短期地址。"""
        if self.unavailable:
            return ''
        return f'https://objects.example.test/{key}?expires={int(expires.total_seconds())}'

    def remove_object(self, bucket_name: str, key: str) -> None:
        """记录对象删除次数，不访问本机 S3存储。"""
        self.removed.append(key)

    def delete_file_from_s3(self, key: str) -> bool:
        """s3Utils 门面形态的删除入口（delete_object 走这里）。"""
        self.removed.append(key)
        return True

    def get_presigned_url(self, key: str, expires: int = 3600, **kwargs) -> str:
        """s3Utils 门面形态的预签名入口（download-url 走这里）。"""
        if self.unavailable:
            return ''
        return f'https://objects.example.test/{key}?expires={int(expires)}'


@dataclass(frozen=True)
class ArtifactCase:
    """隔离测试库中的资源身份与四种权限身份。"""

    admin: str = field(repr=False)
    reader: str = field(repr=False)
    writer: str = field(repr=False)
    outsider: str = field(repr=False)
    denied: str = field(repr=False)
    project: str
    job: str
    artifact: str
    checkpoint: str
    storage: StorageStub


@pytest.fixture
def artifact_case(monkeypatch: pytest.MonkeyPatch) -> ArtifactCase:
    """通过现有提交服务建立资源，外部存储仅替换为确定性适配器。"""
    F.bind_declared_worker_plugin(monkeypatch)
    from backend.services.submission import SubmissionService

    owner, admin = bootstrap_super_admin('p05-artifact-admin')
    reader, reader_token = bootstrap_plain_user('p05-artifact-reader')
    writer, writer_token = bootstrap_plain_user('p05-artifact-writer')
    outsider, outsider_token = bootstrap_plain_user('p05-artifact-outsider')
    denied, denied_token = bootstrap_plain_user('p05-artifact-denied')
    grant_permissions(reader, ('plugin.training-core.artifact.read',))
    for user in (writer, outsider):
        grant_permissions(user, ('plugin.training-core.artifact.read', 'plugin.training-core.artifact.write', 'plugin.training-core.artifact.delete'))
    project = F.make_project(owner_user_id=owner.id, pool_total='100')
    experiment = F.make_experiment(project_id=project.id, created_by_id=owner.id)
    env = F.make_env_preset_version(project_id=project.id, created_by_id=owner.id)
    for user in (reader, writer, denied):
        F.add_member(project.id, user.id, 'viewer')
    submitted = SubmissionService.submit(F.actor(owner.id, is_superuser=True), F.make_job_spec(
        project_id=project.id, experiment_id=experiment.id, env_version_id=env.id,
    ))
    job = F.get_model('TrainingJob').objects.get(id=submitted.job_id)
    artifact = F.make_artifact(job=job, created_by_user_id=owner.id)
    checkpoint = F.make_checkpoint(artifact=artifact)
    # runner 也会把日志分片登记成 artifact（artifact_type='log'）；它不该出现在
    # 产出物列表里，否则失败任务会显示 stdout-000…000.bin 这类采集物。
    F.make_artifact(
        job=job,
        artifact_type='log',
        object_key=f'jobs/{job.id}/executions/handle/logs/stdout/{0:020d}.bin',
        created_by_user_id=owner.id,
    )

    storage = StorageStub()
    # delete_object 与 download-url 都经 util.s3Utils 门面（S3 / 本地模式分流），
    # 门面才是生产路径；只 patch _client 会让对象删除不落到替身，断言 observed==0。
    install_storage_stub(monkeypatch, storage)
    return ArtifactCase(admin, reader_token, writer_token, outsider_token, denied_token,
                        str(project.id), str(job.id), str(artifact.id), str(checkpoint.id), storage)


def test_artifact_actions_enforce_roles_scope_and_missing_resources(artifact_case: ArtifactCase) -> None:
    """管理员与受权成员可读，未受权和跨项目调用不能获取下载或写入。"""
    case = artifact_case
    download = f'/api/plugins/training-core/artifacts/{case.artifact}/download-url'
    for token in (case.admin, case.reader, case.reader):
        response = post_json(Client(), download, {}, token=token)
        assert response.status_code == 200, response.content
        payload = response.json()['data']
        assert response.json()['status'] == 1
        assert payload['artifact']['id'] == case.artifact
        assert payload['artifact']['project_id'] == case.project
        assert payload['artifact']['job_id'] == case.job
        assert payload['artifact']['deleted'] is False
        assert payload['expires_seconds'] == 600
    listing = get_with_token(Client(), f'/api/plugins/training-core/jobs/{case.job}/artifacts', token=case.reader)
    assert listing.status_code == 200
    listed = listing.json()['data']['list']
    assert [item['id'] for item in listed] == [case.artifact]
    assert all(item['artifact_type'] != 'log' for item in listed)
    for suffix in ('mark-latest', 'mark-best'):
        url = f'/api/plugins/training-core/checkpoints/{case.checkpoint}/{suffix}'
        assert post_json(Client(), url, {}, token=case.reader).status_code == 403
        forbidden = post_json(Client(), url, {}, token=case.outsider)
        assert forbidden.status_code == 403
        assert forbidden.json()['code'] == 'training.idor'
    for suffix in ('download-url', 'delete'):
        url = f'/api/plugins/training-core/artifacts/{case.artifact}/{suffix}'
        denied = post_json(Client(), url, {}, token=case.denied)
        assert denied.status_code == 403 and denied.json()['status'] == 0
        forbidden = post_json(Client(), url, {}, token=case.outsider)
        assert forbidden.status_code == 403 and forbidden.json()['code'] == 'training.idor'
        missing = post_json(Client(), f'/api/plugins/training-core/artifacts/{uuid.uuid4()}/{suffix}', {}, token=case.admin)
        assert missing.status_code == 404 and missing.json()['code'] == 'training.not_found'
    assert not F.get_model('TrainingArtifact').objects.get(id=case.artifact).deleted
    assert F.get_model('Checkpoint').objects.get(id=case.checkpoint).is_best is False


def test_missing_object_fails_before_presigning_or_registering(artifact_case: ArtifactCase) -> None:
    case = artifact_case
    case.storage.missing = True
    for path, payload in (
        (f'artifacts/{case.artifact}/download-url', {}),
        (f'jobs/{case.job}/artifacts/register', {'artifact_type': 'model', 'object_key': f'jobs/{case.job}/missing'}),
    ):
        response = post_json(Client(), f'/api/plugins/training-core/{path}', payload, token=case.admin)
        assert response.status_code == 404, response.content
        assert response.json()['code'] == 'training.artifact.object_missing'


def test_artifact_actions_validate_fields_and_are_idempotent(artifact_case: ArtifactCase) -> None:
    """非法字段不写入，重复标记保持幂等，任务产物不可单独删除。"""
    case = artifact_case
    download = f'/api/plugins/training-core/artifacts/{case.artifact}/download-url'
    for body in ({'expires_seconds': False}, {'expires_seconds': 'bad'}, {'expires_seconds': 59},
                 {'expires_seconds': 3601}, {'unknown': True}):
        response = post_json(Client(), download, body, token=case.admin)
        assert response.status_code == 400, (body, response.content)
        assert response.json()['status'] == 0
        assert response.json()['message']
    mark = f'/api/plugins/training-core/checkpoints/{case.checkpoint}/mark-best'
    invalid_mark = post_json(Client(), mark, {'is_latest': True}, token=case.writer)
    assert invalid_mark.status_code == 400
    assert invalid_mark.json()['code'] == 'training.unknown_fields'
    for _ in range(2):
        response = post_json(Client(), mark, {}, token=case.writer)
        assert response.status_code == 200, response.content
        assert response.json()['data']['is_best'] is True
    events = F.get_model('JobOutboxEvent')
    assert events.objects.filter(aggregate_id=case.checkpoint, event_type='training.checkpoint.marked').count() == 1
    delete = f'/api/plugins/training-core/artifacts/{case.artifact}/delete'
    for _ in range(2):
        response = post_json(Client(), delete, {}, token=case.writer)
        assert response.status_code == 409, response.content
        assert response.json()['code'] == 'training.conflict'
    assert events.objects.filter(aggregate_id=case.artifact, event_type='training.artifact.deleted').count() == 0
    assert case.storage.removed == []
    assert F.get_model('TrainingArtifact').objects.get(id=case.artifact).deleted is False
    assert F.get_model('Checkpoint').objects.filter(id=case.checkpoint, is_best=True).exists()
    assert post_json(Client(), download, {}, token=case.reader).status_code == 200


def test_artifact_download_storage_failure_has_no_database_side_effects(artifact_case: ArtifactCase) -> None:
    """存储服务异常返回真实503，不能修改资源状态或发布删除事件。"""
    case = artifact_case
    case.storage.unavailable = True
    response = post_json(Client(), f'/api/plugins/training-core/artifacts/{case.artifact}/download-url', {}, token=case.reader)
    assert response.status_code == 503, response.content
    assert response.json()['status'] == 0 and response.json()['code'] == 'training.storage_unavailable'
    assert F.get_model('TrainingArtifact').objects.get(id=case.artifact).deleted is False
    assert F.get_model('Checkpoint').objects.filter(id=case.checkpoint).exists()
    assert not F.get_model('JobOutboxEvent').objects.filter(aggregate_id=case.artifact, event_type='training.artifact.deleted').exists()
