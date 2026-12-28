"""数据集 SFTP 异步提交：列举、哈希、CAS 复制、清单与幂等。"""
from __future__ import annotations

import hashlib
from types import SimpleNamespace

import pytest

import training_core_test_factories as F
from backend.dtos import ActorContext
from backend.services import dataset as ds
from backend.services import dataset_upload_operations as operations

pytestmark = pytest.mark.django_db(transaction=True)


class FakeStorage:
    """最小对象存储替身：支持 list/head/sha256/compose/write/delete。"""

    def __init__(self, objects: dict[str, bytes]):
        self.objects = dict(objects)
        self.deleted: list[str] = []

    @staticmethod
    def _relative(key: str) -> str:
        """去掉插件前缀，返回存储内相对 key。"""
        prefix = 'plugin/training-core/'
        return key[len(prefix):] if key.startswith(prefix) else key

    def list(self, prefix: str):
        """按前缀列出非目录对象，返回带完整 key 与大小的行。"""
        rows = []
        for name, data in sorted(self.objects.items()):
            if name.startswith(prefix) and not name.endswith('/'):
                rows.append(SimpleNamespace(key=f'plugin/training-core/{name}', size_bytes=len(data)))
        return tuple(rows)

    def head(self, key: str):
        """返回单个对象的元数据，不存在时返回 None。"""
        name = self._relative(key)
        data = self.objects.get(name)
        if data is None:
            return None
        return SimpleNamespace(key=f'plugin/training-core/{name}', size_bytes=len(data))

    def sha256(self, key: str) -> str:
        """计算对象内容的 SHA-256 十六进制摘要。"""
        return hashlib.sha256(self.objects[self._relative(key)]).hexdigest()

    def compose(self, destination: str, sources, *, content_type: str = 'application/octet-stream'):
        """按顺序拼接源对象写入目标 key（模拟分片合并）。"""
        data = b''.join(self.objects[self._relative(source['key'])] for source in sources)
        self.objects[self._relative(destination)] = data
        return SimpleNamespace(key=destination, size_bytes=len(data))

    def write(self, key: str, data: bytes, *, content_type: str = 'application/octet-stream'):
        """写入对象并返回 key 与大小。"""
        self.objects[self._relative(key)] = data
        return SimpleNamespace(key=key, size_bytes=len(data))

    def delete(self, key: str) -> None:
        """记录并删除对象。"""
        self.deleted.append(key)
        self.objects.pop(self._relative(key), None)


@pytest.fixture
def sftp_upload(monkeypatch):
    """准备 worker 身份、项目/数据集与可替换对象存储。"""
    plugin = F.bind_declared_worker_plugin(monkeypatch)
    actor = ActorContext(user_id=1001)
    project = F.make_project(owner_user_id=actor.user_id, pool_total='100')
    dataset = ds.reserve_dataset(actor, project_id=str(project.id), name='sftp-upload')
    monkeypatch.setattr(plugin, 'host_check_user_permission', lambda *_: True, raising=False)
    monkeypatch.setattr(plugin, 'host_issue_invocation_delegation', lambda **kw: SimpleNamespace(reference='fixture-delegation'), raising=False)
    monkeypatch.setattr(plugin, 'call_plugin_api_delegated', lambda target, api, lease, purpose, payload: operations.process(payload), raising=False)
    monkeypatch.setattr(operations, 'get_actor_user_id', lambda **_: actor.user_id)
    monkeypatch.setattr(operations, 'get_caller_plugin_id', lambda: 'training-core')
    monkeypatch.setattr(operations, 'get_invocation_project_ids', lambda: (str(project.id),))
    monkeypatch.setattr(operations, '_trusted_actor', lambda _: actor)
    monkeypatch.setattr(ds, '_resolve_storage_plugin', lambda: plugin)
    revoked: list[str] = []
    monkeypatch.setattr(plugin, 'host_sftp_revoke_upload', lambda prefix: revoked.append(prefix) or {'revoked': True}, raising=False)
    prefix = ds._sftp_staging_prefix(str(project.id), dataset['id'], 'v1')
    storage = FakeStorage({
        f'{prefix}a.txt': b'alpha',
        f'{prefix}dir/b.bin': b'beta-data',
        f'{prefix}empty.txt': b'',
    })
    monkeypatch.setattr(ds, '_sdk_storage', lambda _: storage)
    yield SimpleNamespace(
        plugin=plugin, actor=actor, project_id=str(project.id), dataset_id=dataset['id'],
        prefix=prefix, storage=storage, revoked=revoked,
    )
    F.get_model('DatasetUploadOperation').objects.filter(project_id=project.id).delete()


def _run(pending: dict, max_rounds: int = 10) -> dict:
    """反复执行 worker 直到操作进入终态。"""
    state = pending
    for _ in range(max_rounds):
        state = operations.worker({'operation_id': pending['operation_id']})
        if state['state'] in {'completed', 'failed'}:
            return state
    raise AssertionError(f'操作未在 {max_rounds} 轮内完成: {state}')


def test_sftp_commit_indexes_files_and_creates_version(sftp_upload):
    """确认后逐文件入库、写清单、创建版本并清理 staging。"""
    pending = operations.request_sftp_commit(
        sftp_upload.actor,
        project_id=sftp_upload.project_id,
        dataset_id=sftp_upload.dataset_id,
        version='v1',
    )
    assert pending['state'] == 'queued'
    state = _run(pending)
    assert state['state'] == 'completed', state['error_message']
    assert state['processed_files'] == 3
    result = state['result']
    assert result['version'] == 'v1'
    assert result['files_count'] == 3
    files = F.get_model('DatasetFile').objects.filter(version_id=result['id']).order_by('path')
    assert [row.path for row in files] == ['a.txt', 'dir/b.bin', 'empty.txt']
    assert [row.size_bytes for row in files] == [5, 9, 0]
    for row in files:
        assert row.blob_hash and len(row.blob_hash) == 64
        assert f'cas/{row.blob_hash[:2]}/{row.blob_hash}' in sftp_upload.storage.objects
    assert sftp_upload.revoked == [sftp_upload.prefix]
    assert not any(name.startswith(sftp_upload.prefix) for name in sftp_upload.storage.objects)
    assert any(name.startswith('cas/') for name in sftp_upload.storage.objects)
    assert operations.request_sftp_commit(
        sftp_upload.actor,
        project_id=sftp_upload.project_id,
        dataset_id=sftp_upload.dataset_id,
        version='v1',
    )['operation_id'] == pending['operation_id']
    assert _run(pending)['state'] == 'completed'


def test_sftp_commit_quota_failure_cleans_staging(sftp_upload, monkeypatch):
    """配额校验失败属于确定性失败：清理 staging 并吊销凭据，避免对象滞留。"""
    from backend.exceptions import ValidationError

    def reject_quota(*_args, **_kwargs):
        """注入配额校验失败。"""
        raise ValidationError('项目存储空间不足')

    monkeypatch.setattr(ds, '_assert_storage_quota', reject_quota)
    pending = operations.request_sftp_commit(
        sftp_upload.actor,
        project_id=sftp_upload.project_id,
        dataset_id=sftp_upload.dataset_id,
        version='v1',
    )
    state = _run(pending)
    assert state['state'] == 'failed'
    assert '存储空间不足' in state['error_message']
    assert sftp_upload.revoked == [sftp_upload.prefix]
    assert not any(name.startswith(sftp_upload.prefix) for name in sftp_upload.storage.objects)


def test_sftp_commit_transient_manifest_failure_keeps_staging(sftp_upload, monkeypatch):
    """瞬时存储异常保留 staging，允许用户直接重试而不必重新上传。"""
    sftp_upload.storage.objects.pop(sftp_upload.prefix + 'empty.txt')

    def fail_write(*_args, **_kwargs):
        """注入瞬时存储写失败。"""
        raise RuntimeError('transient storage failure')

    monkeypatch.setattr(sftp_upload.storage, 'write', fail_write)
    pending = operations.request_sftp_commit(
        sftp_upload.actor,
        project_id=sftp_upload.project_id,
        dataset_id=sftp_upload.dataset_id,
        version='v1',
    )
    state = _run(pending)
    assert state['state'] == 'failed'
    assert '生成数据集清单失败' in state['error_message']
    assert sftp_upload.revoked == []
    assert any(name.startswith(sftp_upload.prefix) for name in sftp_upload.storage.objects)


def test_sftp_commit_empty_prefix_fails(sftp_upload):
    """没有上传任何文件时给出可行动错误。"""
    for name in list(sftp_upload.storage.objects):
        sftp_upload.storage.objects.pop(name)
    pending = operations.request_sftp_commit(
        sftp_upload.actor,
        project_id=sftp_upload.project_id,
        dataset_id=sftp_upload.dataset_id,
        version='v1',
    )
    state = _run(pending)
    assert state['state'] == 'failed'
    assert '未检测到上传文件' in state['error_message']


def test_sftp_commit_rejects_path_traversal(sftp_upload):
    """对象名中的回溯片段必须被拒绝。"""
    sftp_upload.storage.objects[sftp_upload.prefix + '../evil.txt'] = b'x'
    pending = operations.request_sftp_commit(
        sftp_upload.actor,
        project_id=sftp_upload.project_id,
        dataset_id=sftp_upload.dataset_id,
        version='v1',
    )
    state = _run(pending)
    assert state['state'] == 'failed'
    assert '非法' in state['error_message'] or '路径' in state['error_message']


def test_sftp_commit_rejects_oversized_file(sftp_upload, monkeypatch):
    """超过 1 GiB 的单文件必须拒绝。"""
    sftp_upload.storage.objects[sftp_upload.prefix + 'huge.bin'] = b'x'
    original_head = sftp_upload.storage.head

    def oversized_head(key: str):
        """把 huge.bin 的 head 大小伪造成超过单文件上限。"""
        meta = original_head(key)
        if meta is not None and key.endswith('huge.bin'):
            return SimpleNamespace(key=meta.key, size_bytes=ds._DIRECTORY_UPLOAD_MAX_FILE_SIZE + 1)
        return meta

    monkeypatch.setattr(sftp_upload.storage, 'head', oversized_head)
    pending = operations.request_sftp_commit(
        sftp_upload.actor,
        project_id=sftp_upload.project_id,
        dataset_id=sftp_upload.dataset_id,
        version='v1',
    )
    state = _run(pending)
    assert state['state'] == 'failed'
    assert '单文件上限' in state['error_message']
