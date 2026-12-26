"""历史日志真实请求管线与外部存储失败回归。"""
from __future__ import annotations

import io
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace
from collections.abc import Iterator

import pytest
from django.test import Client

import training_core_test_factories as F
from src.tests.storage_stub import install_storage_stub
from training_core_test_security import bootstrap_plain_user, bootstrap_super_admin, get_with_token, grant_permissions

pytestmark = [pytest.mark.security, pytest.mark.django_db(transaction=True)]


class ObjectResponse:
    """仅替代外部对象读取响应，不替代SDK或授权逻辑。"""

    def __init__(self, payload: bytes) -> None:
        self.payload = payload

    def stream(self, chunk_size: int) -> Iterator[bytes]:
        """按真实存储读取契约返回字节。"""
        yield self.payload

    def close(self) -> None:
        """测试响应不持有网络连接。"""

    def release_conn(self) -> None:
        """测试响应无连接池资源。"""


class ObjectClient:
    """保留宿主Port参数与命名空间校验的存储客户端夹具。"""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.failed = False

    def stat_object(self, bucket: str, key: str) -> SimpleNamespace:
        """返回与真实元数据相同的字段。"""
        return SimpleNamespace(size=len(self.objects[key]), content_type='text/plain', etag='fixture', last_modified=datetime.now(timezone.utc))

    def get_object(self, bucket: str, key: str) -> ObjectResponse:
        """注入外部异常时携带的敏感细节不应进入API响应。"""
        if self.failed:
            raise RuntimeError('internal-storage-private-detail')
        return ObjectResponse(self.objects[key])

    def read_file_from_s3(self, key: str) -> bytes:
        """s3Utils 门面形态的读取入口。"""
        if self.failed:
            raise RuntimeError('internal-storage-private-detail')
        return self.objects[key]

    def get_s3_object_info(self, key: str) -> SimpleNamespace | None:
        """s3Utils 门面形态的对象元数据（read_object 先 head 再读）。"""
        if self.failed:
            raise RuntimeError('internal-storage-private-detail')
        payload = self.objects.get(key)
        if payload is None:
            return None
        return SimpleNamespace(
            size=len(payload), content_type='text/plain', etag='fixture',
            last_modified=datetime.now(timezone.utc),
        )

    def open_s3_read_stream(self, key: str):
        """s3Utils 门面形态的流式读取（read_object 走这里）。"""
        if self.failed:
            raise RuntimeError('internal-storage-private-detail')
        return io.BytesIO(self.objects[key])


def test_history_http_roles_order_window_validation_and_storage_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """先空态再非空，核对管理员、成员、无权和跨项目读取及失败无副作用。"""
    F.bind_declared_worker_plugin(monkeypatch)
    from backend.services.submission import SubmissionService

    owner, admin = bootstrap_super_admin('p05-history-admin')
    member, member_token = bootstrap_plain_user('p05-history-member')
    outsider, outsider_token = bootstrap_plain_user('p05-history-outsider')
    denied, denied_token = bootstrap_plain_user('p05-history-denied')
    for user in (member, outsider):
        grant_permissions(user, ('plugin.training-core.job.read',))
    project = F.make_project(owner_user_id=owner.id, pool_total='100')
    experiment = F.make_experiment(project_id=project.id, created_by_id=owner.id)
    env = F.make_env_preset_version(project_id=project.id, created_by_id=owner.id)
    for user in (member, denied):
        F.add_member(project.id, user.id, 'viewer')
    submitted = SubmissionService.submit(F.actor(owner.id, is_superuser=True), F.make_job_spec(
        project_id=project.id, experiment_id=experiment.id, env_version_id=env.id,
    ))
    url = f'/api/plugins/training-core/jobs/{submitted.job_id}/logs'
    empty = get_with_token(Client(), url, token=member_token)
    assert empty.status_code == 200
    assert empty.json()['data']['chunks'] == []

    client = ObjectClient()
    # 历史日志读取经 util.s3Utils 门面（S3 / 本地模式分流），门面才是生产
    # 调用路径；同时覆盖旧路径直取的 _client，避免注入在实际断言里失效。
    install_storage_stub(monkeypatch, client)
    chunks = F.get_model('TrainingJobLogChunk')
    for seq, offset, text in ((1, 0, 'first\n'), (2, 6, 'second\n')):
        key = f'jobs/{submitted.job_id}/logs/stdout/{offset:020d}.bin'
        content = text.encode('utf-8')
        client.objects[f'plugin/training-core/{key}'] = content
        chunks.objects.create(job_id=submitted.job_id, project_id=project.id, seq=seq,
                              object_key=key, byte_size=len(content), lines_count=1, level='stdout',
                              idempotency_key=f'history-{submitted.job_id}-{offset}')
    for token in (admin, member_token, member_token):
        response = get_with_token(Client(), url, token=token)
        assert response.status_code == 200, response.content
        data = response.json()['data']
        assert data['job_id'] == submitted.job_id and data['stream'] == 'stdout'
        assert [item['offset'] for item in data['chunks']] == [0, 6]
        assert [item['text'] for item in data['chunks']] == ['first\n', 'second\n']
        assert all(item['available'] is True and item['stream'] == 'stdout' for item in data['chunks'])
    window = get_with_token(Client(), url + '?limit=1', token=member_token)
    assert window.status_code == 200
    assert window.json()['data']['truncated'] is True
    assert [item['text'] for item in window.json()['data']['chunks']] == ['second\n']
    key = f'jobs/{submitted.job_id}/logs/stderr/00000000000000000000.bin'
    client.objects[f'plugin/training-core/{key}'] = b'failure\n'
    chunks.objects.create(job_id=submitted.job_id, project_id=project.id, seq=3,
                          object_key=key, byte_size=8, lines_count=1, level='stderr',
                          idempotency_key=f'history-{submitted.job_id}-stderr')
    for token in (admin, member_token):
        merged = get_with_token(Client(), url + '?stream=all', token=token)
        assert merged.status_code == 200
        assert merged.json()['data']['stream'] == 'all'
        assert [(item['seq'], item['stream'], item['text']) for item in merged.json()['data']['chunks']] == [
            (1, 'stdout', 'first\n'), (2, 'stdout', 'second\n'), (3, 'stderr', 'failure\n'),
        ]
        latest = get_with_token(Client(), url + '?stream=all&limit=1', token=token)
        assert latest.json()['data']['total_chunks'] == 3
        assert latest.json()['data']['truncated'] is True
        assert latest.json()['data']['chunks'][0]['stream'] == 'stderr'
    for token in (denied_token, outsider_token):
        assert get_with_token(Client(), url + '?stream=all', token=token).status_code == 403
    assert get_with_token(Client(), url, token=denied_token).status_code == 403
    cross = get_with_token(Client(), url, token=outsider_token)
    assert cross.status_code == 403 and cross.json()['code'] == 'training.idor'
    assert get_with_token(Client(), f'/api/plugins/training-core/jobs/{uuid.uuid4()}/logs', token=admin).status_code == 404
    for query in ('?unknown=1', '?stream=invalid', '?limit=0', '?limit=bad', '?max_bytes=1'):
        invalid = get_with_token(Client(), url + query, token=admin)
        assert invalid.status_code == 400 and invalid.json()['status'] == 0
    before_events = F.get_model('JobOutboxEvent').objects.count()
    client.failed = True
    failed = get_with_token(Client(), url, token=member_token)
    assert failed.status_code == 200
    failed_data = failed.json()['data']
    assert len(failed_data['chunks']) == 2
    assert all(item['available'] is False and item['text'] == '' for item in failed_data['chunks'])
    assert b'internal-storage-private-detail' not in failed.content
    assert chunks.objects.filter(job_id=submitted.job_id).count() == 3
    assert F.get_model('JobOutboxEvent').objects.count() == before_events
