"""显式启用的本机真实对象存储与产出物 HTTP 集成验收。"""
from __future__ import annotations

import hashlib
import os
import socket
import uuid
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlsplit, urlunsplit
from urllib.request import urlopen

import pytest
from django.conf import settings
from django.test import Client

import training_core_test_factories as F
from training_core_test_security import bootstrap_plain_user, bootstrap_super_admin, get_with_token, grant_permissions, post_json

pytestmark = [
    pytest.mark.security,
    pytest.mark.django_db(transaction=True),
    pytest.mark.skipif(os.environ.get('TRAINING_CORE_TEST_LIVE_STORAGE') != '1', reason='需要显式启用本机对象存储验收'),
]


@pytest.mark.parametrize('degrade', [False, True], ids=['s3', 'fallback'])
def test_real_storage_artifact_download_permissions_and_deletion(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, degrade: bool,
) -> None:
    """隔离业务库，真实 SDK 写对象、HTTP 签名下载、权限拒绝及物理删除。"""
    access_key = os.environ.get('TRAINING_CORE_TEST_STORAGE_ACCESS_KEY', '')
    secret_key = os.environ.get('TRAINING_CORE_TEST_STORAGE_SECRET_KEY', '')
    assert access_key and secret_key, '需要显式提供一次性对象存储凭据'
    endpoint = os.environ.get('TRAINING_CORE_TEST_STORAGE_ENDPOINT', '127.0.0.1:9000')
    origin = urlsplit('http://' + endpoint)
    assert origin.hostname in ('localhost', '127.0.0.1') and origin.port in (9000, 18331), '仅允许本机对象存储'
    assert origin.netloc == endpoint and not origin.path and not origin.query and not origin.fragment
    assert origin.username is None and origin.password is None
    s3_config = {**settings.S3,
        'ENDPOINT': endpoint, 'PUBLIC_ENDPOINT': endpoint,
        'ACCESS_KEY': access_key, 'SECRET_KEY': secret_key,
        'SECURE': False, 'PUBLIC_SECURE': False, 'BUCKET': 'training-artifact-acceptance',
        'LOCAL_ROOT': str(tmp_path / 'objectstore'), 'PUBLIC_BASE': 'https://panel.example.test'}
    monkeypatch.setattr(settings, 'S3', s3_config.copy())
    from src.apps.s3_storage import recovery, state

    state._cache_clear_degraded()
    from minio import Minio
    client = Minio(endpoint, access_key=access_key, secret_key=secret_key, secure=False)
    if not client.bucket_exists(settings.S3['BUCKET']):
        client.make_bucket(settings.S3['BUCKET'])
    F.bind_declared_worker_plugin(monkeypatch)
    from src.apps.plugin.core.manager import plugin_manager
    from src.apps.plugin.core.sdk_adapter import PluginServiceAdapter
    from backend.services.submission import SubmissionService

    owner, admin = bootstrap_super_admin('p05-live-storage-admin')
    member, member_token = bootstrap_plain_user('p05-live-storage-member')
    outsider, outsider_token = bootstrap_plain_user('p05-live-storage-outsider')
    denied, denied_token = bootstrap_plain_user('p05-live-storage-denied')
    for user in (member, outsider):
        grant_permissions(user, ('plugin.training-core.artifact.read',))
    project = F.make_project(owner_user_id=owner.id, pool_total='100')
    experiment = F.make_experiment(project_id=project.id, created_by_id=owner.id)
    env = F.make_env_preset_version(project_id=project.id, created_by_id=owner.id)
    for user in (member, denied):
        F.add_member(project.id, user.id, 'viewer')
    submitted = SubmissionService.submit(F.actor(owner.id, is_superuser=True), F.make_job_spec(
        project_id=project.id, experiment_id=experiment.id, env_version_id=env.id,
    ))
    job = F.get_model('TrainingJob').objects.get(id=submitted.job_id)
    empty = get_with_token(Client(), f'/api/plugins/training-core/jobs/{job.id}/artifacts', token=member_token)
    assert empty.status_code == 200
    assert empty.json()['data']['list'] == []

    plugin = plugin_manager.registry.get_plugin('training-core')
    assert isinstance(plugin, PluginServiceAdapter)
    storage = plugin.sdk_service.ctx.object_storage
    key = f'artifacts/uiux-live/{uuid.uuid4()}/acceptance.txt'
    content = b'Training artifact object-storage acceptance\n'
    digest = hashlib.sha256(content).hexdigest()
    try:
        if degrade:
            with socket.socket() as unavailable:
                unavailable.bind(('127.0.0.1', 0))
                monkeypatch.setattr(settings, 'S3', {**s3_config, 'ENDPOINT': f'127.0.0.1:{unavailable.getsockname()[1]}'})
                storage.write(key, content, content_type='text/plain')
            assert state.current_mode().degraded
            put = storage.presigned_put(key, max_size_bytes=len(content), content_type='text/plain', absolute=True)
            put_url = urlsplit(put.url)
            assert put_url.scheme == 'https' and put_url.netloc == 'panel.example.test'
            assert Client().put(put_url.path, content + b'x', content_type='text/plain').status_code == 413
            assert Client().put(put_url.path, content, content_type='text/plain').status_code == 200
            get_url = urlsplit(storage.presigned_get(key, absolute=True))
            assert get_url.scheme == 'https' and get_url.netloc == 'panel.example.test'
            assert b''.join(Client().get(get_url.path).streaming_content) == content
        else:
            storage.write(key, content, content_type='text/plain')
        assert storage.read(key, max_bytes=1024) == content
        artifact = F.make_artifact(job=job, artifact_type='other', object_key=key, created_by_user_id=owner.id)
        F.get_model('TrainingArtifact').objects.filter(id=artifact.id).update(size_bytes=len(content), sha256=digest, content_type='text/plain')
        url = f'/api/plugins/training-core/artifacts/{artifact.id}/download-url'
        for token in (denied_token, outsider_token):
            forbidden = post_json(Client(), url, {'expires_seconds': 60}, token=token)
            assert forbidden.status_code == 403
            assert forbidden.json()['status'] == 0
            assert 'download_url' not in forbidden.json().get('data', {})
        for token in (admin, member_token, member_token):
            response = post_json(Client(), url, {'expires_seconds': 60}, token=token)
            assert response.status_code == 200
            data = response.json()['data']
            assert data['artifact']['id'] == str(artifact.id)
            assert data['artifact']['job_id'] == str(job.id)
            assert data['artifact']['project_id'] == str(project.id)
            assert data['expires_seconds'] == 60
            if degrade:
                assert data['download_url'].startswith('/api/s3/storage/object/')
                local = Client().get(data['download_url'])
                assert local.status_code == 200
                assert b''.join(local.streaming_content) == content
                continue
            parts = urlsplit(data['download_url'])
            assert parts.hostname == origin.hostname and parts.port == origin.port
            with urlopen(data['download_url'], timeout=10) as downloaded:
                assert downloaded.status == 200
                payload = downloaded.read(1024)
                assert payload == content
                assert hashlib.sha256(payload).hexdigest() == digest

        if degrade:
            monkeypatch.setattr(settings, 'S3', s3_config.copy())
            assert recovery.run_recovery_job()['migrated'] == 1
            migrated = Client().get(data['download_url'])
            assert migrated.status_code == 302
            data['download_url'] = migrated['Location']
            parts = urlsplit(data['download_url'])
            assert parts.hostname == origin.hostname and parts.port == origin.port
            with urlopen(data['download_url'], timeout=10) as downloaded:
                assert downloaded.read(1024) == content

        assert F.get_model('TrainingArtifact').objects.filter(job_id=job.id).count() == 1

        unsigned = urlunsplit((parts.scheme, parts.netloc, parts.path, '', ''))
        with pytest.raises(HTTPError) as unsigned_error:
            urlopen(unsigned, timeout=10)
        assert unsigned_error.value.code == 403
        unsigned_error.value.close()
        tampered = data['download_url'].replace('X-Amz-Signature=', 'X-Amz-Signature=0')
        with pytest.raises(HTTPError) as tampered_error:
            urlopen(tampered, timeout=10)
        assert tampered_error.value.code == 403
        tampered_error.value.close()
        delete = f'/api/plugins/training-core/artifacts/{artifact.id}/delete'
        for _ in range(2):
            deleted = post_json(Client(), delete, {}, token=admin)
            assert deleted.status_code == 200
            assert deleted.json()['data']['deleted'] is True
        with pytest.raises(FileNotFoundError):
            storage.read(key, max_bytes=1024)
        assert F.get_model('TrainingArtifact').objects.get(id=artifact.id).deleted is True
        assert F.get_model('JobOutboxEvent').objects.filter(aggregate_id=artifact.id, event_type='training.artifact.deleted').count() == 1
        assert post_json(Client(), url, {}, token=member_token).status_code == 404
        remaining = get_with_token(Client(), f'/api/plugins/training-core/jobs/{job.id}/artifacts', token=member_token)
        assert remaining.status_code == 200
        assert remaining.json()['data']['list'] == []
        with pytest.raises(HTTPError) as missing_error:
            urlopen(data['download_url'], timeout=10)
        assert missing_error.value.code == 404
        missing_error.value.close()
    finally:
        monkeypatch.setattr(settings, 'S3', s3_config.copy())
        state._cache_clear_degraded()
        storage.delete(key)
        with pytest.raises(FileNotFoundError):
            storage.read(key, max_bytes=1024)
