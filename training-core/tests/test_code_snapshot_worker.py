"""训练代码快照插件 Worker 与通用源码端口的测试。"""
from __future__ import annotations

import tarfile
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

import training_core_test_factories as F


class _ArchivePlugin:
    """记录源码归档端口调用的训练插件替身。"""

    def __init__(self) -> None:
        self.requests: list[dict[str, str]] = []
        self.deleted_secrets: list[tuple[object, ...]] = []

    def host_create_git_source_archive(self, **kwargs: str) -> SimpleNamespace:
        """返回固定的宿主归档结果，避免测试触碰网络和文件系统。"""
        self.requests.append(dict(kwargs))
        return SimpleNamespace(
            object_key='code-snapshots/project/snapshot/content.tar.gz',
            commit_sha='a' * 40,
            commit_subject='Train classifier', commit_author='Example Author',
            committed_at='2026-10-23T09:00:00+08:00',
            content_hash='b' * 64,
            size_bytes=123,
        )

    def host_enqueue_task(
        self,
        queue: str,
        task_type: str,
        payload: dict[str, object],
        idempotency_key: str | None = None,
    ) -> str:
        """模拟提交后入队，不触发外部 Worker。"""
        return f'{queue}:{task_type}:{idempotency_key or payload.get("snapshot_id", "")}'

    def host_delete_secret(self, namespace: str, key: str) -> bool:
        """记录按命名空间与 key 删除的 Secret 调用。"""
        self.deleted_secrets.append((namespace, key))
        return True

    def host_delete_claimed_secret(
        self, namespace: str, key: str, claim_token: str,
        claim_id: str, claim_generation: int,
    ) -> bool:
        """记录带认领令牌与代际校验的 Secret 删除调用。"""
        self.deleted_secrets.append((
            namespace, key, claim_token, claim_id, claim_generation,
        ))
        return True

    def host_storage_head(self, key: str) -> dict[str, object] | None:
        """固定返回对象不存在。"""
        return None

    def host_storage_sha256(self, key: str) -> str:
        """固定返回空哈希。"""
        return ''

    def host_storage_delete(self, key: str) -> bool:
        """固定返回删除成功。"""
        return True


def _bind_data(plugin: _ArchivePlugin) -> None:
    """把插件替身绑定为声明的数据网关。"""
    F.bind_declared_data_context(plugin)


def _delivery_service() -> object:
    """惰性加载代码交付服务。"""
    from backend.services import code_delivery
    return code_delivery


@pytest.mark.django_db(transaction=True)
def test_snapshot_worker_uses_generic_source_archive_port(monkeypatch: pytest.MonkeyPatch) -> None:
    """Git 快照仅由插件 Worker 编排，网络/归档副作用经宿主通用端口执行。"""
    from backend.services import code_snapshot_worker

    project = F.make_project(owner_user_id=8401, pool_total='100')
    plugin = _ArchivePlugin()
    _bind_data(plugin)
    monkeypatch.setattr(_delivery_service(), '_get_plugin', lambda: plugin)
    repository = F.get_model('CodeRepository').objects.create(
        project_id=project.id, created_by_id=8401,
        url='https://github.com/example/project.git',
        default_branch='main',
    )
    snapshot = _delivery_service().create_git_snapshot(
        F.actor(8401),
        repository_id=str(repository.id),
        ref='main',
    )
    monkeypatch.setattr(code_snapshot_worker, '_get_plugin', lambda: plugin)

    result = code_snapshot_worker.materialize_code_snapshot({'snapshot_id': snapshot['id']})

    assert result['status'] == 'ready'
    assert plugin.requests == [{
        'object_prefix': f'code-snapshots/{project.id}/{snapshot["id"]}/1',
        'repository_url': 'https://github.com/example/project.git',
        'ref': 'main',
        'credential_namespace': '',
        'credential_key': '',
        'egress': 'code_sources',
    }]
    CodeSnapshot = F.get_model('CodeSnapshot')
    row = CodeSnapshot.objects.get(id=snapshot['id'])
    assert row.status == 'ready'
    assert row.commit_sha == 'a' * 40
    assert row.content_hash == 'b' * 64
    assert row.commit_subject == 'Train classifier'
    assert row.commit_author == 'Example Author'
    details = _delivery_service().api_get_code_snapshot(F.actor(8401), snapshot_id=snapshot['id'])
    assert details['commit_subject'] == row.commit_subject
    assert details['commit_author'] == row.commit_author
    assert details['committed_at'] == '2026-10-23T01:00:00+00:00'


@pytest.mark.django_db(transaction=True)
def test_snapshot_worker_consumes_snapshot_scoped_credential_and_revokes_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证快照作用域凭据被 Worker 消费后按认领令牌撤销并标记 revoked。"""
    from backend.services import code_snapshot_worker

    project = F.make_project(owner_user_id=8402, pool_total='100')
    plugin = _ArchivePlugin()
    _bind_data(plugin)
    monkeypatch.setattr(_delivery_service(), '_get_plugin', lambda: plugin)
    repository = F.get_model('CodeRepository').objects.create(
        project_id=project.id, created_by_id=8402,
        url='https://git.panel.example.com/org/private.git',
        default_branch='main',
    )
    snapshot = _delivery_service().create_git_snapshot(
        F.actor(8402),
        repository_id=str(repository.id),
        ref='a' * 40,
    )
    Secret = F.get_model('TrainingProjectSecret')
    secret = Secret.objects.create(
        id=uuid.uuid4(),
        project_id=project.id,
        name='snapshot-private',
        description='ephemeral Git source archive credential',
        host_secret_ref=(
            f'plugin-secret://training-core/project-{project.id}/snapshot-private'
        ),
        masked_value='***ENCRYPTED***',
        metadata_json={'purpose': 'git-source-archive'},
        host_claim_token='snapshot-claim-token',
        host_claim_id=uuid.uuid4(),
        host_claim_generation=1,
        created_by_id=8402,
        updated_by_id=8402,
    )
    Snapshot = F.get_model('CodeSnapshot')
    Snapshot.objects.filter(id=snapshot['id']).update(
        credential_ref=secret.host_secret_ref,
    )
    monkeypatch.setattr(code_snapshot_worker, '_get_plugin', lambda: plugin)

    result = code_snapshot_worker.materialize_code_snapshot({
        'snapshot_id': snapshot['id'],
    })

    assert result['status'] == 'ready'
    assert plugin.requests[0]['credential_namespace'] == f'project-{project.id}'
    assert plugin.requests[0]['credential_key'] == 'snapshot-private'
    assert plugin.deleted_secrets == [(
        f'project-{project.id}', 'snapshot-private', 'snapshot-claim-token',
        str(secret.host_claim_id), 1,
    )]
    secret.refresh_from_db()
    assert secret.revoked_at is not None


def test_snapshot_worker_rejects_missing_identifier() -> None:
    """Worker 载荷缺少快照标识时必须失败且不得调用宿主端口。"""
    from backend.services.code_snapshot_worker import materialize_code_snapshot

    assert materialize_code_snapshot({}) == {
        'status': 'failed',
        'error_message': '缺少 snapshot_id',
    }


def test_generic_source_archive_validation_rejects_unsafe_git_inputs() -> None:
    """通用源码端口拒绝本地协议、内嵌凭据和选项形式的 ref。"""
    from src.apps.plugin.core.source_archive_adapter import _validate_ref, _validate_repository_url

    with pytest.raises(ValueError):
        _validate_repository_url('file:///tmp/repository')
    with pytest.raises(ValueError):
        _validate_repository_url('https://token@example.com/repository.git')
    with pytest.raises(ValueError):
        _validate_ref('--upload-pack=evil')


def test_generic_source_archive_excludes_git_metadata(tmp_path: Path) -> None:
    """归档只含工作树内容，绝不包含 ``.git`` 元数据。"""
    from src.apps.plugin.core.source_archive_adapter import _archive_worktree

    repository = tmp_path / 'repository'
    repository.mkdir()
    (repository / '.git').mkdir()
    (repository / '.git' / 'config').write_text('secret', encoding='utf-8')
    (repository / 'train.py').write_text('print(1)', encoding='utf-8')
    archive = tmp_path / 'source.tar.gz'

    _archive_worktree(repository, archive)

    with tarfile.open(archive, 'r:gz') as handle:
        assert handle.getnames() == ['train.py']
