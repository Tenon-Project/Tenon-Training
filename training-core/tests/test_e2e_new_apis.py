"""端到端：通过 service 层走完整数据流，验证新增的 5 个功能（B1-B5）可用。

覆盖：
1. 数据集版本列表 (B1)
2. 环境预设版本列表 (B2)
3. 数据集 prepare-upload + commit-upload web 直传，以及 SFTP/Git S3存储 临时账号直传 (B3)
4. 项目成员列表 (B4)
5. 项目成员角色更新 (B5)
"""
from __future__ import annotations

import uuid
from decimal import Decimal
from types import SimpleNamespace

import pytest
from django.test import TestCase

pytestmark = pytest.mark.usefixtures("enabled_env_preset_runners")

import training_core_test_factories as F


@pytest.fixture
def actor():
    """构造带用户池的超管操作者上下文。

    Args:
        无（夹具不接收外部参数）。

    Returns:
        ActorContext: 用户标识为 1001 的超管操作者上下文。
    """
    from backend.dtos import ActorContext
    pool = F.make_user_pool(user_id=1001, total='1000')
    return ActorContext(user_id=1001, username='e2e-user', is_superuser=True)


@pytest.fixture
def project(actor):
    """为操作者创建一个配额 100 的测试项目。

    Args:
        actor: 项目归属的操作者夹具。

    Returns:
        Project: 归属该操作者的项目模型实例。
    """
    return F.make_project(owner_user_id=actor.user_id, pool_total='100')


@pytest.fixture(autouse=True)
def declared_project_plugin(monkeypatch):
    """绑定已声明的项目插件，并把数据集服务的数据网关指向该插件上下文。

    Args:
        monkeypatch: pytest 的补丁夹具，用于在测试结束后自动还原改动。

    Returns:
        已绑定 SDK 上下文的插件对象。
    """
    plugin = F.bind_declared_worker_plugin(monkeypatch)
    from backend.services import dataset

    monkeypatch.setattr(dataset, '_data', lambda: plugin.ctx.data)
    return plugin


@pytest.mark.django_db(transaction=True)
def test_large_directory_pages(actor, project, django_assert_max_num_queries):
    """万级文件目录的分页、搜索、大小写前缀与跨项目校验均按预期工作。"""
    from backend.services import dataset as ds

    version = F.make_dataset_version(project_id=project.id)
    entries = [dict(path=f'images/{i:05}.png', size_bytes=2, mime_type='image/png', blob_hash=f'{i:064x}') for i in range(12005)]
    with django_assert_max_num_queries(500):
        assert ds._batch_upsert_files(version.id, entries) == 12005
    metadata = {}
    root = ds.list_version_tree(actor, str(version.id), summary=True, overview=True, metadata=metadata)
    assert [item['path'] for item in root] == ['images']
    assert metadata.pop('formats') == [{'extension': 'png', 'mime_type': 'image/png', 'count': 12005}]
    assert metadata.pop('formats_truncated') is False
    assert [row['path'] for row in metadata.pop('images')] == [entry['path'] for entry in entries[:5]]
    assert metadata == dict(total=1, files=12005, bytes=24010, page=1, page_size=200)
    metadata = {}
    last = ds.list_version_tree(actor, str(version.id), prefix='images/', page=61, metadata=metadata)
    assert metadata == dict(total=12005, page=61, page_size=200)
    matches = ds.list_version_tree(actor, str(version.id), prefix='images/', search='12004.PNG')
    assert [item['path'] for item in matches] == ['images/12004.png']
    assert not ds.list_version_tree(actor, str(version.id), prefix='Images/')
    assert not ds.list_version_tree(actor, str(version.id), prefix='image/')
    with pytest.raises(ds.ValidationError):
        ds.list_version_tree(actor, str(version.id), expected_project_id=str(uuid.uuid4()))
    assert [item['path'] for item in last] == [entry['path'] for entry in entries[-5:]]


@pytest.mark.django_db(transaction=True)
def test_dataset_version_with_manifest_enqueues_index_worker(actor, project, monkeypatch):
    """带清单的数据集版本在事务提交后入队索引任务，且幂等键稳定不泄漏长 key。"""
    import backend as training_backend
    from backend.services import dataset as ds

    class FakePlugin:
        """替身插件：记录入队的 worker 任务参数。"""

        def __init__(self):
            """初始化入队记录列表。"""
            self.enqueued = []

        def host_enqueue_task(self, queue, task_type, payload, idempotency_key=None):
            """记录一次任务入队并返回固定任务标识。

            Args:
                queue: 目标队列名。
                task_type: 任务类型。
                payload: 任务载荷。
                idempotency_key: 幂等键。

            Returns:
                str: 固定的任务标识。
            """
            self.enqueued.append((queue, task_type, dict(payload), idempotency_key))
            return 'task-dataset-index'

    plugin = F.bind_declared_data_context(F.bind_sdk_context(FakePlugin()))
    monkeypatch.setattr(training_backend, '_get_plugin', lambda: plugin)

    with TestCase.captureOnCommitCallbacks(execute=True):
        version = ds.create_dataset(
            actor,
            project_id=str(project.id),
            name='ds-index-queue',
            version='v1',
            content_hash='e' * 64,
            manifest_object_key=f'datasets/{project.id}/queued/v1/dataset-manifest.json',
            total_size_bytes=3,
        )

    assert plugin.enqueued
    queue, task_type, payload, idem = plugin.enqueued[0]
    assert queue == 'default'
    assert task_type == ds.DATASET_INDEX_TASK_TYPE
    assert payload['version_id'] == version.id
    assert payload['manifest_object_key'].endswith('/dataset-manifest.json')
    assert idem == ds.stable_key(f"dataset-index:{version.id}", payload["manifest_object_key"])
    assert len(idem) < 128
    long_manifest = "upload-manifests/" + "a" * 180 + "/dataset-manifest.json"
    assert ds._enqueue_dataset_index(version.id, long_manifest) == "task-dataset-index"
    assert ds._enqueue_dataset_index(version.id, long_manifest) == "task-dataset-index"
    assert ds._enqueue_dataset_index(version.id, long_manifest + ".different") == "task-dataset-index"
    first, duplicate, other = [entry[3] for entry in plugin.enqueued[-3:]]
    assert first == duplicate and first != other
    assert len(first) < 128 and long_manifest not in first


@pytest.mark.django_db(transaction=True)
def test_b1_list_dataset_versions(actor, project):
    """列出数据集的全部版本，且版本号与创建顺序一致。"""
    from backend.services import dataset as ds

    v1 = ds.create_dataset(
        actor, project_id=str(project.id), name='ds-1', version='v1',
        content_hash='a' * 64, total_size_bytes=100,
    )
    v2 = ds.create_dataset_version(
        actor, dataset_id=v1.dataset_id, version='v2',
        content_hash='b' * 64, total_size_bytes=200,
    )

    versions = list(ds.list_dataset_versions(actor, v1.dataset_id))
    assert len(versions) == 2
    versions_by_v = {v.version: v for v in versions}
    assert 'v1' in versions_by_v and 'v2' in versions_by_v


@pytest.mark.django_db(transaction=True)
def test_dataset_file_preview_returns_presigned_url_without_backend_stream(actor, project, monkeypatch):
    """文件预览返回预签名 URL，后端不得代为读取对象内容。"""
    from backend.services import dataset as ds

    class FakePlugin:
        """替身插件：只发放预签名 URL，并让后端直读立刻失败。"""

        def __init__(self):
            """初始化预签名记录与直读标记。"""
            self.presigned_keys = []
            self.read_called = False

        def host_storage_presigned_get(self, key, *, expires_seconds):
            """记录预签名请求并返回指向对象存储的签名 URL。

            Args:
                key: 对象键。
                expires_seconds: 签名有效期秒数。

            Returns:
                str: 预签名下载 URL。
            """
            self.presigned_keys.append((key, expires_seconds))
            return f'http://s3:9000/file-distribution/plugin/training-core/{key}?X-Amz-SignedHeaders=host'

        def host_storage_read(self, key, *, max_bytes=None):
            """标记后端尝试直读并抛错，用于证明预览不走后端流。

            Args:
                key: 对象键。
                max_bytes: 最大读取字节数。

            Raises:
                AssertionError: 预览接口不应通过后端读取对象内容。
            """
            self.read_called = True
            raise AssertionError('文件预览接口不应通过后端读取对象内容')

    import backend as training_backend
    plugin = F.bind_sdk_context(FakePlugin())
    monkeypatch.setattr(training_backend, '_get_plugin', lambda: plugin)

    version = ds.create_dataset(
        actor, project_id=str(project.id), name='ds-presigned-preview', version='v1',
        content_hash='1' * 64, total_size_bytes=11,
    )
    DatasetFile = F.get_model('DatasetFile')
    DatasetFile.objects.create(
        id=uuid.uuid4(),
        version_id=version.id,
        path='images/a.txt',
        blob_hash='a' * 64,
        size_bytes=11,
        mime_type='text/plain',
        is_symlink=False,
        link_target='',
    )

    result = ds.get_version_file(actor, version.id, 'images/a.txt')

    assert result['mode'] == 'presigned'
    assert result['presigned_url'].startswith('http://s3:9000/')
    assert result['created_at']
    assert plugin.presigned_keys == [(ds._cas_object_key('a' * 64), 600)]
    assert plugin.read_called is False


@pytest.mark.django_db(transaction=True)
def test_reserve_dataset_allows_first_committed_version(actor, project, monkeypatch):
    """预留的数据集可以提交首个版本，版本号与数据集归属正确。"""
    from backend.services import dataset as ds

    class FakePlugin:
        """替身插件：对任意对象 HEAD 都返回已存在元数据。"""

        def host_storage_head(self, key):
            """返回伪造的对象头部元数据，表示对象已存在。

            Args:
                key: 对象键。

            Returns:
                SimpleNamespace: 含键名、大小、内容类型、ETag 与修改时间的头部。
            """
            return SimpleNamespace(
                key=f'plugin/training-core/{key}',
                size_bytes=5,
                content_type='application/octet-stream',
                etag='"1234567890abcdef1234567890abcdef"',
                last_modified=123456,
            )

    import backend as training_backend
    monkeypatch.setattr(training_backend, '_get_plugin', lambda: F.bind_sdk_context(FakePlugin()))

    reserved = ds.reserve_dataset(actor, project_id=str(project.id), name='ds-reserved')
    assert reserved['name'] == 'ds-reserved'

    v1 = ds.commit_upload(
        actor,
        project_id=str(project.id),
        dataset_id=reserved['id'],
        version='v1',
        upload_type='web',
        manifest_object_key=f"datasets/{project.id}/{reserved['id']}/v1/data.bin",
        total_size_bytes=5,
    )
    assert v1.dataset_id == reserved['id']
    assert v1.version == 'v1'


@pytest.mark.django_db(transaction=True)
def test_b2_list_preset_versions(actor, project, monkeypatch):
    """环境预设版本按序号倒序列出，且各版本的镜像配置完整保留。"""
    from backend.services import envpreset as ep
    F.bind_declared_worker_plugin(monkeypatch)

    v1 = ep.create_env_preset(
        actor, project_id=str(project.id), name='preset-1', kind='docker',
        spec_json={'image': 'pytorch/pytorch:2.0'}, idempotency_key=str(uuid.uuid4()),
    )
    v2 = ep.create_env_preset_version(
        actor, preset_id=v1.preset_id, kind='docker',
        spec_json={'image': 'pytorch/pytorch:2.1'}, idempotency_key=str(uuid.uuid4()),
    )

    versions = list(ep.list_preset_versions(actor, v1.preset_id).records)
    assert len(versions) == 2
    assert [version.version for version in versions] == [2, 1]
    images = {v.spec_json.get('image') for v in versions}
    assert 'pytorch/pytorch:2.0' in images
    assert 'pytorch/pytorch:2.1' in images


@pytest.mark.django_db(transaction=True)
def test_b3_prepare_upload_web_normalizes_storage_port_result(actor, project, monkeypatch):
    """Web 直传预签名地址按对外端口归一，提交后用 etag 推导内容哈希。"""
    from backend.services import dataset as ds

    class FakePlugin:
        """替身插件：返回固定预签名信息与固定大小的对象头部。"""

        def host_storage_presigned_put(self, **kwargs):
            """返回指向 demo.bin 的固定预签名上传信息。

            Returns:
                SimpleNamespace: 含上传 URL、请求头、有效期与对象键。
            """
            return SimpleNamespace(
                url='http://localhost:9000/tenon/plugin/training-core/datasets/demo.bin?signature=ok',
                headers=(('Content-Type', kwargs['content_type']),),
                fields=(),
                expires_at=123456,
                object_key='plugin/training-core/datasets/demo.bin',
                max_size_bytes=kwargs['max_size_bytes'],
                content_type=kwargs['content_type'],
            )

        def host_storage_head(self, key):
            """返回大小 42 字节、etag 可推导内容哈希的头部元数据。

            Args:
                key: 对象键。

            Returns:
                SimpleNamespace: 伪造的对象头部元数据。
            """
            return SimpleNamespace(
                key=f'plugin/training-core/{key}',
                size_bytes=42,
                content_type='application/octet-stream',
                etag='"1234567890abcdef1234567890abcdef"',
                last_modified=123456,
            )

    v1 = ds.create_dataset(
        actor, project_id=str(project.id), name='ds-web', version='v1',
        content_hash='2' * 64,
    )
    import backend as training_backend
    monkeypatch.setattr(training_backend, '_get_plugin', lambda: F.bind_sdk_context(FakePlugin()))

    info = ds.prepare_upload(
        actor, project_id=str(project.id), dataset_id=v1.dataset_id,
        version='v2', upload_type='web', file_name='data.bin',
        content_type='application/octet-stream',
    )

    assert info['upload_type'] == 'web'
    assert info['presigned_put_url'].startswith('http://localhost:9000/')
    assert info['object_key'] == f'datasets/{project.id}/{v1.dataset_id}/v2/data.bin'

    v2 = ds.commit_upload(
        actor, project_id=str(project.id), dataset_id=v1.dataset_id,
        version='v2', upload_type='web',
        manifest_object_key=info['object_key'],
        total_size_bytes=42,
    )
    assert v2.content_hash.startswith('1234567890abcdef1234567890abcdef')
    assert len(v2.content_hash) == 64


@pytest.mark.django_db(transaction=True)
def test_b3_directory_upload_prepares_chunks_completes_manifest_and_indexes(actor, project, monkeypatch):
    """目录上传全链路：分片预签名、大文件分片、清单合并、提交后索引可见。"""
    from backend.dtos import DatasetUploadFileSpec
    from backend.services import dataset as ds

    class FakePlugin:
        """替身存储插件：以内存字典模拟对象存储的读写、合并与摘要能力。"""

        def __init__(self):
            """初始化内存对象表与预签名键记录。"""
            self.objects: dict[str, bytes] = {}
            self.presigned_keys: list[str] = []

        def _key(self, key: str) -> str:
            """剥掉插件前缀还原为存储内部对象键。

            Args:
                key: 可能带插件前缀的对象键。

            Returns:
                str: 去掉前缀后的对象键。
            """
            prefix = 'plugin/training-core/'
            return key[len(prefix):] if key.startswith(prefix) else key

        def host_storage_presigned_put(self, **kwargs):
            """记录预签名 PUT 请求并返回可直接上传的签名信息。

            Returns:
                SimpleNamespace: 含上传 URL、请求头、表单字段、有效期与对象键。
            """
            key = kwargs['key']
            self.presigned_keys.append(key)
            return SimpleNamespace(
                url=f'http://localhost:9000/tenon/plugin/training-core/{key}?signature=ok',
                headers=(('Content-Type', kwargs['content_type']),),
                fields=(),
                expires_at=123456,
                object_key=f'plugin/training-core/{key}',
                max_size_bytes=kwargs['max_size_bytes'],
                content_type=kwargs['content_type'],
            )

        def host_storage_head(self, key):
            """对象存在时返回头部元数据，否则返回 None。

            Args:
                key: 对象键。

            Returns:
                SimpleNamespace | None: 对象头部元数据或不存在标记。
            """
            key = self._key(key)
            if key not in self.objects:
                return None
            return SimpleNamespace(
                key=f'plugin/training-core/{key}',
                size_bytes=len(self.objects[key]),
                content_type='application/octet-stream',
                etag='etag',
                last_modified=123456,
            )

        def host_storage_read(self, key, *, max_bytes=None):
            """读取对象内容，超过上限时抛错。

            Args:
                key: 对象键。
                max_bytes: 允许的最大读取字节数。

            Returns:
                bytes: 对象内容。

            Raises:
                RuntimeError: 对象大小超过 max_bytes 时抛出。
            """
            key = self._key(key)
            payload = self.objects[key]
            if max_bytes is not None and len(payload) > max_bytes:
                raise RuntimeError('too large')
            return payload

        def host_storage_write(self, key, data, *, content_type):
            """把数据整体写入内存对象表。

            Args:
                key: 目标对象键。
                data: 待写入内容。
                content_type: 内容类型。
            """
            key = self._key(key)
            self.objects[key] = bytes(data)

        def host_storage_compose(self, destination_key, sources, *, content_type):
            """按顺序拼接多个源对象并写入目标对象键。

            Args:
                destination_key: 目标对象键。
                sources: 源对象描述序列。
                content_type: 合并后的内容类型。
            """
            self.objects[self._key(destination_key)] = b''.join(
                self.objects[self._key(source.get('key'))] for source in sources
            )

        def host_storage_sha256(self, key):
            """计算内存中指定对象的 SHA-256 摘要。

            Args:
                key: 对象键。

            Returns:
                str: 十六进制摘要。
            """
            import hashlib
            key = self._key(key)
            return hashlib.sha256(self.objects[key]).hexdigest()

    v1 = ds.create_dataset(
        actor, project_id=str(project.id), name='ds-dir', version='v1',
        content_hash='6' * 64,
    )
    fake = F.bind_sdk_context(FakePlugin())
    monkeypatch.setattr(ds, '_resolve_storage_plugin', lambda: fake)

    large_payload = b'x' * (8 * 1024 * 1024 + 9)
    files = [
        DatasetUploadFileSpec(path='images/a.txt', size_bytes=3, content_type='text/plain'),
        DatasetUploadFileSpec(path='labels/b.txt', size_bytes=4, content_type='text/plain'),
        DatasetUploadFileSpec(path='大文件/train.csv', size_bytes=len(large_payload), content_type='text/csv'),
    ]
    session = ds.prepare_directory_upload(
        actor,
        project_id=str(project.id),
        dataset_id=v1.dataset_id,
        version='v2',
        files=files,
    )
    assert session['upload_mode'] == 'directory'
    assert len(session['files']) == 3

    for item, payload in zip(files, (b'abc', b'defg', large_payload)):
        chunk_info = ds.prepare_directory_file_upload(
            actor,
            project_id=str(project.id),
            dataset_id=v1.dataset_id,
            version='v2',
            session_id=session['session_id'],
            path=item.path,
            size_bytes=item.size_bytes,
            content_type=item.content_type,
        )
        assert chunk_info['chunks'][0]['presigned_put_url'].startswith('http://localhost:9000/')
        if item.path == '大文件/train.csv':
            assert len(chunk_info['chunks']) == 2
        for index, chunk in enumerate(chunk_info['chunks']):
            start = index * chunk_info['chunk_size_bytes']
            fake.objects[fake._key(chunk['object_key'])] = payload[start:start + chunk_info['chunk_size_bytes']]

    completed = ds.complete_directory_upload(
        actor,
        project_id=str(project.id),
        dataset_id=v1.dataset_id,
        version='v2',
        session_id=session['session_id'],
        files=files,
    )
    assert completed['manifest_object_key'].endswith('/dataset-manifest.json')
    assert completed['content_hash'] and len(completed['content_hash']) == 64
    assert completed['total_size_bytes'] == 7 + len(large_payload)

    v2 = ds.commit_upload(
        actor,
        project_id=str(project.id),
        dataset_id=v1.dataset_id,
        version='v2',
        upload_type='web',
        manifest_object_key=completed['manifest_object_key'],
        total_size_bytes=completed['total_size_bytes'],
        content_hash=completed['content_hash'],
    )
    tree = ds.list_version_tree(actor, v2.id, recursive=True)
    assert {row['path'] for row in tree} == {'images/a.txt', 'labels/b.txt', '大文件/train.csv'}
    assert all(row['blob_hash'] for row in tree)


@pytest.mark.django_db(transaction=True)
def test_directory_presign_failure_is_retryable_without_exposing_storage_details(actor, project, monkeypatch):
    """存储预签名失败时返回 503 可重试错误，且不泄漏内部地址与凭据。"""
    from backend.exceptions import UpstreamUnavailable
    from backend.services import dataset as ds

    dataset = ds.reserve_dataset(actor, project_id=str(project.id), name='storage-outage')

    class UnavailableStorage:
        """替身存储插件：模拟存储不可用且错误信息含内部凭据。"""

        def host_storage_head(self, _key):
            """始终返回 None，表示对象不存在。"""
            return None

        def host_storage_presigned_put(self, **_kwargs):
            """抛出含内部地址与凭据的运行时错误，用于验证脱敏。

            Raises:
                RuntimeError: 模拟存储端返回的内部错误详情。
            """
            raise RuntimeError('http://private-user:private-password@storage.internal:9000')

    storage = F.bind_sdk_context(UnavailableStorage())
    monkeypatch.setattr(ds, '_resolve_storage_plugin', lambda: storage)
    with pytest.raises(UpstreamUnavailable) as failure:
        ds.prepare_directory_file_upload(actor, project_id=str(project.id), dataset_id=dataset['id'],
            version='v1', session_id='a' * 32, path='sample.csv', size_bytes=12, content_type='text/csv')
    assert failure.value.http_status == 503
    assert failure.value.code == 'training.upstream_unavailable'
    assert str(failure.value) == '对象存储暂不可用，请稍后重试'
    assert 'private-password' not in str(failure.value)


@pytest.mark.django_db(transaction=True)
def test_b3_directory_upload_skips_file_when_sha256_matches_cas(actor, project, monkeypatch):
    """文件 SHA-256 命中 CAS 时标记跳过上传，且不签发任何分块地址。"""
    from backend.dtos import DatasetUploadFileSpec
    from backend.services import dataset as ds

    class FakePlugin:
        """替身存储插件：支持秒传判重，并对任何分块签发直接失败。"""

        def __init__(self):
            """初始化内存对象表与预签名调用计数。"""
            self.objects: dict[str, bytes] = {}
            self.presigned_count = 0

        def _key(self, key: str) -> str:
            """剥掉插件前缀还原为存储内部对象键。

            Args:
                key: 可能带插件前缀的对象键。

            Returns:
                str: 去掉前缀后的对象键。
            """
            prefix = 'plugin/training-core/'
            return key[len(prefix):] if key.startswith(prefix) else key

        def host_storage_presigned_put(self, **kwargs):
            """计数并抛错，用于证明秒传命中时不签发上传地址。

            Raises:
                AssertionError: 秒传命中不应生成分块上传 URL。
            """
            self.presigned_count += 1
            raise AssertionError('秒传命中不应生成分块上传 URL')

        def host_storage_head(self, key):
            """对象存在时返回头部元数据，否则返回 None。

            Args:
                key: 对象键。

            Returns:
                SimpleNamespace | None: 对象头部元数据或不存在标记。
            """
            key = self._key(key)
            if key not in self.objects:
                return None
            return SimpleNamespace(
                key=f'plugin/training-core/{key}',
                size_bytes=len(self.objects[key]),
                content_type='application/octet-stream',
                etag='etag',
                last_modified=123456,
            )

        def host_storage_read(self, key, *, max_bytes=None):
            """读取对象内容，超过上限时抛错。

            Args:
                key: 对象键。
                max_bytes: 允许的最大读取字节数。

            Returns:
                bytes: 对象内容。

            Raises:
                RuntimeError: 对象大小超过 max_bytes 时抛出。
            """
            key = self._key(key)
            payload = self.objects[key]
            if max_bytes is not None and len(payload) > max_bytes:
                raise RuntimeError('too large')
            return payload

        def host_storage_write(self, key, data, *, content_type):
            """把数据整体写入内存对象表。

            Args:
                key: 目标对象键。
                data: 待写入内容。
                content_type: 内容类型。
            """
            self.objects[self._key(key)] = bytes(data)

        def host_storage_compose(self, destination_key, sources, *, content_type):
            """按顺序拼接多个源对象并写入目标对象键。

            Args:
                destination_key: 目标对象键。
                sources: 源对象描述序列。
                content_type: 合并后的内容类型。
            """
            self.objects[self._key(destination_key)] = b''.join(
                self.objects[self._key(source.get('key'))] for source in sources
            )

        def host_storage_sha256(self, key):
            """计算内存中指定对象的 SHA-256 摘要。

            Args:
                key: 对象键。

            Returns:
                str: 十六进制摘要。
            """
            import hashlib
            return hashlib.sha256(self.objects[self._key(key)]).hexdigest()

    fake = F.bind_sdk_context(FakePlugin())
    monkeypatch.setattr(ds, '_resolve_storage_plugin', lambda: fake)

    payload = b'abc'
    import hashlib
    sha = hashlib.sha256(payload).hexdigest()
    fake.objects[ds._cas_object_key(sha)] = payload

    v1 = ds.create_dataset(
        actor, project_id=str(project.id), name='ds-dir-dedupe', version='v1',
        content_hash='1' * 64,
    )
    ds._batch_upsert_files(v1.id, [{'path': 'images/a.txt', 'size_bytes': 3, 'blob_hash': sha}])
    files = [DatasetUploadFileSpec(path='images/a.txt', size_bytes=3, content_type='text/plain', sha256=sha)]
    session = ds.prepare_directory_upload(
        actor,
        project_id=str(project.id),
        dataset_id=v1.dataset_id,
        version='v2',
        files=files,
    )
    assert session['files'][0]['skip_upload'] is True
    assert session['upload_required_bytes'] == 0

    completed = ds.complete_directory_upload(
        actor,
        project_id=str(project.id),
        dataset_id=v1.dataset_id,
        version='v2',
        session_id=session['session_id'],
        files=files,
    )
    assert completed['files_count'] == 1
    assert fake.presigned_count == 0

    v2 = ds.commit_upload(
        actor,
        project_id=str(project.id),
        dataset_id=v1.dataset_id,
        version='v2',
        upload_type='web',
        manifest_object_key=completed['manifest_object_key'],
        total_size_bytes=completed['total_size_bytes'],
        content_hash=completed['content_hash'],
    )
    tree = ds.list_version_tree(actor, v2.id, recursive=True)
    assert tree[0]['blob_hash'] == sha


@pytest.mark.django_db(transaction=True)
def test_b3_directory_tree_reads_worker_indexed_manifest(actor, project, monkeypatch):
    """索引任务未执行时目录树为空，执行后按清单回填文件行。"""
    from backend.services import dataset as ds

    class FakePlugin:
        """替身存储插件：以内存字典提供清单读取与头部查询。"""

        def __init__(self):
            """初始化内存对象表。"""
            self.objects: dict[str, bytes] = {}

        def _key(self, key: str) -> str:
            """剥掉插件前缀还原为存储内部对象键。

            Args:
                key: 可能带插件前缀的对象键。

            Returns:
                str: 去掉前缀后的对象键。
            """
            prefix = 'plugin/training-core/'
            return key[len(prefix):] if key.startswith(prefix) else key

        def host_storage_read(self, key, *, max_bytes=None):
            """读取对象内容，超过上限时抛错。

            Args:
                key: 对象键。
                max_bytes: 允许的最大读取字节数。

            Returns:
                bytes: 对象内容。

            Raises:
                RuntimeError: 对象大小超过 max_bytes 时抛出。
            """
            payload = self.objects[self._key(key)]
            if max_bytes is not None and len(payload) > max_bytes:
                raise RuntimeError('too large')
            return payload

        def host_storage_head(self, key):
            """对象存在时返回 JSON 类型的头部元数据，否则返回 None。

            Args:
                key: 对象键。

            Returns:
                SimpleNamespace | None: 对象头部元数据或不存在标记。
            """
            key = self._key(key)
            if key not in self.objects:
                return None
            return SimpleNamespace(
                key=f'plugin/training-core/{key}',
                size_bytes=len(self.objects[key]),
                content_type='application/json',
                etag='etag',
                last_modified=123456,
            )

    fake = F.bind_sdk_context(FakePlugin())
    monkeypatch.setattr(ds, '_resolve_storage_plugin', lambda: fake)

    import hashlib
    import json
    reserved = ds.reserve_dataset(actor, project_id=str(project.id), name='ds-lazy-tree')
    manifest = json.dumps({'format': ds._DATASET_MANIFEST_FORMAT,
        'project_id': str(project.id), 'dataset_id': reserved['id'], 'version': 'v1',
        'files': [
            {'path': 'images/a.txt', 'size_bytes': 3, 'blob_hash': hashlib.sha256(b'abc').hexdigest()},
            {'path': 'labels/b.txt', 'size_bytes': 4, 'blob_hash': hashlib.sha256(b'defg').hexdigest()},
        ]}).encode()
    manifest_key = f"upload-manifests/{project.id}/{reserved['id']}/{hashlib.sha256(manifest).hexdigest()}/dataset-manifest.json"
    fake.objects[manifest_key] = manifest
    version = ds.create_dataset_version(actor, dataset_id=reserved['id'], version='v1',
        content_hash='8' * 64, manifest_object_key=manifest_key, total_size_bytes=7)

    DatasetFile = F.get_model('DatasetFile')
    DatasetFile.objects.filter(version_id=version.id).delete()

    tree = ds.list_version_tree(actor, version.id, recursive=True)
    assert tree == []

    result = ds.dataset_index_handler({
        'version_id': version.id,
        'manifest_object_key': manifest_key,
    })
    assert result['indexed'] == 2
    tree = ds.list_version_tree(actor, version.id, recursive=True)
    assert {row['path'] for row in tree} == {'images/a.txt', 'labels/b.txt'}


@pytest.mark.django_db(transaction=True)
def test_b3_directory_manifest_index_does_not_require_tempfile(actor, project, monkeypatch):
    """清单索引在临时目录不可用时仍能流式解析并落库文件行。"""
    from backend.services import dataset as ds

    import hashlib
    import json
    reserved = ds.reserve_dataset(actor, project_id=str(project.id), name='ds-temp-free-manifest')
    manifest = json.dumps({'format': ds._DATASET_MANIFEST_FORMAT,
        'project_id': str(project.id), 'dataset_id': reserved['id'], 'version': 'v1',
        'files': [{'path': 'images/a.txt', 'size_bytes': 3,
            'blob_hash': hashlib.sha256(b'abc').hexdigest()}]}).encode()
    manifest_key = f"upload-manifests/{project.id}/{reserved['id']}/{hashlib.sha256(manifest).hexdigest()}/dataset-manifest.json"

    class FakePlugin:
        """替身插件：只允许读取指定清单对象。"""

        def host_storage_read(self, key, *, max_bytes=None):
            """断言只读取该清单对象并返回其字节内容。

            Args:
                key: 对象键。
                max_bytes: 最大读取字节数。

            Returns:
                bytes: 清单对象内容。
            """
            assert key == manifest_key
            return manifest

    def fail_tempfile(*args, **kwargs):
        """模拟临时目录不可用，任何调用都抛 FileNotFoundError。

        Raises:
            FileNotFoundError: 表示没有可用的临时目录。
        """
        raise FileNotFoundError('No usable temporary directory found')

    monkeypatch.setattr(ds, '_resolve_storage_plugin', lambda: F.bind_sdk_context(FakePlugin()))
    monkeypatch.setattr(ds.tempfile, 'NamedTemporaryFile', fail_tempfile)

    version = ds.create_dataset_version(actor, dataset_id=reserved['id'], version='v1',
        content_hash='9' * 64, manifest_object_key=manifest_key, total_size_bytes=3)

    ds.dataset_index_handler({'version_id': version.id, 'manifest_object_key': manifest_key})
    tree = ds.list_version_tree(actor, version.id, recursive=True)
    assert [row['path'] for row in tree] == ['images/a.txt']


@pytest.mark.django_db(transaction=True)
def test_b3_directory_upload_rejects_path_traversal(actor, project):
    """目录上传拒绝含路径回溯的文件名，抛出校验错误。"""
    from backend.dtos import DatasetUploadFileSpec
    from backend.exceptions import ValidationError
    from backend.services import dataset as ds

    v1 = ds.create_dataset(
        actor, project_id=str(project.id), name='ds-dir-bad', version='v1',
        content_hash='7' * 64,
    )

    with pytest.raises(ValidationError):
        ds.prepare_directory_upload(
            actor,
            project_id=str(project.id),
            dataset_id=v1.dataset_id,
            version='v2',
            files=[DatasetUploadFileSpec(path='../escape.txt', size_bytes=1)],
        )


@pytest.mark.django_db(transaction=True)
def test_b3_prepare_upload_git_issues_push_token(actor, project, monkeypatch):
    """Git 上传只签发推送 Token/URL，不返回任何 S3 凭据或对象 key。"""
    from backend.services import dataset as ds

    v1 = ds.create_dataset(
        actor, project_id=str(project.id), name='ds-git', version='v1',
        content_hash='c' * 64,
    )

    class FakePlugin:
        """替身插件：签发 Git 推送 Token 并记录签发参数。"""

        def __init__(self):
            """初始化签发参数记录列表。"""
            self.issued = []

        def host_git_push_issue(self, **kwargs):
            """记录签发请求并返回短期推送 Token 与容量上限。

            Returns:
                dict: 含推送路径、Token、授权标识与有效期等信息。
            """
            self.issued.append(dict(kwargs))
            return {
                'path': f"/git/datasets/{v1.dataset_id}/v2.git",
                'token': 'temporary-push-token',
                'grant_id': 'grant-1',
                'expires_at': 1760000000,
                'expires_in_seconds': 900,
                'max_bytes': 1024,
            }

    import backend as training_backend
    plugin = F.bind_sdk_context(FakePlugin())
    monkeypatch.setattr(training_backend, '_get_plugin', lambda: plugin)

    info = ds.prepare_upload(
        actor, project_id=str(project.id), dataset_id=v1.dataset_id,
        version='v2', upload_type='git', file_name='ignored.tar.gz',
        public_origin='https://panel.example.com',
    )

    assert info == {
        'upload_type': 'git',
        'upload_mode': 'git_push',
        'credential_type': 'git_push_token',
        'git_push_url': f'https://panel.example.com/git/datasets/{v1.dataset_id}/v2.git',
        'token': 'temporary-push-token',
        'expires_at': 1760000000,
        'branch': 'main',
        'max_bytes': 1024,
    }
    forbidden = {
        's3', 'endpoint', 'bucket', 'access_key', 'secret_key', 'session_token',
        's3_uri', 'storage_object_key', 'object_key', 'manifest_object_key',
        'prefix', 'storage_prefix',
    }
    assert forbidden.isdisjoint(info)
    call = plugin.issued[0]
    assert call['namespace'] == 'datasets'
    assert call['resource_id'] == str(v1.dataset_id)
    assert call['repo'] == 'v2'
    assert call['object_key'] == f'datasets/{project.id}/{v1.dataset_id}/v2/v2.bundle'
    assert call['scope'] == {
        'project_id': str(project.id),
        'dataset_id': str(v1.dataset_id),
        'version': 'v2',
    }
    assert call['ttl_seconds'] == 900


@pytest.mark.django_db(transaction=True)
def test_b3_prepare_upload_git_rejects_unsafe_or_existing_version(actor, project, monkeypatch):
    """Git 版本号进入 URL/对象 key，必须拒绝路径字符与已存在版本。"""
    from backend.exceptions import Conflict, ValidationError
    from backend.services import dataset as ds

    v1 = ds.create_dataset(
        actor, project_id=str(project.id), name='ds-git-guard', version='v1',
        content_hash='c' * 64,
    )

    with pytest.raises(ValidationError, match='版本号'):
        ds.prepare_upload(
            actor, project_id=str(project.id), dataset_id=v1.dataset_id,
            version='../escape', upload_type='git',
        )
    with pytest.raises(Conflict, match='已存在'):
        ds.prepare_upload(
            actor, project_id=str(project.id), dataset_id=v1.dataset_id,
            version='v1', upload_type='git',
        )


@pytest.mark.django_db(transaction=True)
def test_b3_prepare_upload_sftp_issues_host_credentials(actor, project, monkeypatch):
    """SFTP 签发只返回连接信息，不返回任何 S3 凭据。"""
    from backend.services import dataset as ds

    v1 = ds.create_dataset(
        actor, project_id=str(project.id), name='ds-sftp', version='v1',
        content_hash='c' * 64,
    )
    prefix = f'datasets/{project.id}/{v1.dataset_id}/v2/'

    class FakePlugin:
        """替身插件：签发 SFTP 上传账号并记录签发参数。"""

        def __init__(self):
            """初始化签发调用记录列表。"""
            self.calls = []

        def host_sftp_issue_upload(self, upload_prefix, **kwargs):
            """记录签发请求并返回临时 SFTP 账号与配额信息。

            Args:
                upload_prefix: 上传目录前缀。
                **kwargs: 授权范围与对外主机等参数。

            Returns:
                dict: 含主机、端口、临时账号、有效期与存储前缀。
            """
            self.calls.append((upload_prefix, dict(kwargs)))
            return {
                'host': 'sftp.example.com',
                'port': 2022,
                'username': 'up_0123456789abcdef',
                'password': 'temporary-password',
                'expires_at': 1760000000,
                'expires_in_seconds': 1800,
                'storage_prefix': f'plugin/training-core/{upload_prefix}',
                'relative_prefix': upload_prefix,
                'quota_size': 0,
                'quota_files': 50000,
            }

    import backend as training_backend
    plugin = F.bind_sdk_context(FakePlugin())
    monkeypatch.setattr(training_backend, '_get_plugin', lambda: plugin)

    info = ds.prepare_upload(
        actor, project_id=str(project.id), dataset_id=v1.dataset_id,
        version='v2', upload_type='sftp', public_host='192.168.1.32:8000',
    )

    assert info == {
        'upload_type': 'sftp',
        'host': 'sftp.example.com',
        'port': 2022,
        'username': 'up_0123456789abcdef',
        'password': 'temporary-password',
        'expires_at': 1760000000,
        'expires_in_seconds': 1800,
        's3_key_prefix': f'plugin/training-core/{prefix}',
        'staging_prefix': prefix,
    }
    assert 's3' not in info
    upload_prefix, kwargs = plugin.calls[0]
    assert upload_prefix == prefix
    assert kwargs['scope'] == {
        'project_id': str(project.id),
        'dataset_id': str(v1.dataset_id),
        'version': 'v2',
    }
    assert kwargs['public_host'] == '192.168.1.32:8000'


@pytest.mark.django_db(transaction=True)
def test_b3_prepare_upload_sftp_rejects_unsafe_version(actor, project):
    """版本号会进入 S3 前缀，拒绝路径分隔符与回溯片段。"""
    from backend.exceptions import ValidationError
    from backend.services import dataset as ds

    v1 = ds.create_dataset(
        actor, project_id=str(project.id), name='ds-sftp-version', version='v1',
        content_hash='c' * 64,
    )
    with pytest.raises(ValidationError, match='版本号'):
        ds.prepare_upload(
            actor, project_id=str(project.id), dataset_id=v1.dataset_id,
            version='../escape', upload_type='sftp',
        )


@pytest.mark.django_db(transaction=True)
def test_b3_prepare_upload_invalid_type(actor, project):
    """不支持的上传类型被拒绝，抛出校验错误。"""
    from backend.services import dataset as ds
    from backend.exceptions import ValidationError
    v1 = ds.create_dataset(
        actor, project_id=str(project.id), name='ds-bad', version='v1',
        content_hash='e' * 64,
    )
    with pytest.raises(ValidationError):
        ds.prepare_upload(
            actor, project_id=str(project.id), dataset_id=v1.dataset_id,
            version='v2', upload_type='ftp', file_name='x',  # 非法上传类型
        )


@pytest.mark.django_db(transaction=True)
def test_b3_commit_upload_git_requires_push_receipt(actor, project, monkeypatch):
    """Git 确认只信任数据面回执，并用回执的 key/size/sha256 创建版本。"""
    from backend.exceptions import Conflict, ValidationError
    from backend.services import dataset as ds

    v1 = ds.create_dataset(
        actor, project_id=str(project.id), name='ds-commit-git', version='v1',
        content_hash='d' * 64,
    )
    object_key = f'datasets/{project.id}/{v1.dataset_id}/v2/v2.bundle'
    commit = 'b' * 40
    sha256 = 'a' * 64

    class MissingPlugin:
        """替身插件：报告 Git 推送状态为 none 且无回执。"""

        def host_git_push_status(self, **kwargs):
            """返回未收到推送的状态回执。

            Returns:
                dict: state 为 none、receipt 为空的状态字典。
            """
            return {'state': 'none', 'expires_at': 0, 'received_bytes': 0, 'receipt': None}

    import backend as training_backend
    monkeypatch.setattr(training_backend, '_get_plugin', lambda: F.bind_sdk_context(MissingPlugin()))
    with pytest.raises(Conflict, match='尚未收到'):
        ds.commit_upload(
            actor, project_id=str(project.id), dataset_id=v1.dataset_id,
            version='v2', upload_type='git',
        )

    class MissingObjectPlugin:
        """替身插件：回执声称已上传，但对象存储中并不存在该对象。"""

        def host_git_push_status(self, **kwargs):
            """返回 state 为 uploaded 且带完整回执的状态字典。

            Returns:
                dict: 含相对对象键、引用、提交号与摘要的回执状态。
            """
            return {
                'state': 'uploaded',
                'expires_at': 0,
                'received_bytes': 0,
                'receipt': {
                    'relative_object_key': object_key,
                    'ref': 'refs/heads/main',
                    'commit': commit,
                    'size_bytes': 42,
                    'bundle_sha256': sha256,
                    'uploaded_at': 1760000000,
                },
            }

        def host_storage_head(self, key):
            """始终返回 None，模拟回执指向的对象不存在。"""
            return None

    monkeypatch.setattr(training_backend, '_get_plugin', lambda: F.bind_sdk_context(MissingObjectPlugin()))
    with pytest.raises(ValidationError, match='上传对象不存在'):
        ds.commit_upload(
            actor, project_id=str(project.id), dataset_id=v1.dataset_id,
            version='v2', upload_type='git',
        )

    class UploadedPlugin:
        """替身插件：回执与对象存储头部均齐备，代表推送已完成。"""

        def host_git_push_status(self, **kwargs):
            """返回 state 为 uploaded 且带完整回执的状态字典。

            Returns:
                dict: 含相对对象键、引用、提交号与摘要的回执状态。
            """
            return {
                'state': 'uploaded',
                'expires_at': 0,
                'received_bytes': 0,
                'receipt': {
                    'relative_object_key': object_key,
                    'ref': 'refs/heads/main',
                    'commit': commit,
                    'size_bytes': 42,
                    'bundle_sha256': sha256,
                    'uploaded_at': 1760000000,
                },
            }

        def host_storage_head(self, key):
            """断言只查询回执指向的对象并返回其头部元数据。

            Args:
                key: 对象键。

            Returns:
                SimpleNamespace: 大小 42 字节的 bundle 对象头部。
            """
            assert key == object_key
            return SimpleNamespace(
                key=f'plugin/training-core/{key}',
                size_bytes=42,
                content_type='application/x-git-bundle',
                etag='"multipart-etag-1"',
                last_modified=123456,
            )

        def write_audit(self, *args, **kwargs):
            """吞掉审计写入，避免测试触发真实审计副作用。"""
            return None

    monkeypatch.setattr(training_backend, '_get_plugin', lambda: F.bind_sdk_context(UploadedPlugin()))
    v2 = ds.commit_upload(
        actor, project_id=str(project.id), dataset_id=v1.dataset_id,
        version='v2', upload_type='git',
    )
    assert v2.version == 'v2'
    assert v2.manifest_object_key == object_key
    assert v2.total_size_bytes == 42
    assert v2.source_uri == f'git-bundle://{commit}/refs/heads/main'
    assert v2.content_hash == sha256

    class MismatchedReceiptPlugin(UploadedPlugin):
        """替身插件：把回执对象键改指到别的版本，制造归属不匹配。"""

        def host_git_push_status(self, **kwargs):
            """在父类回执基础上把相对对象键改写为其它版本路径。

            Returns:
                dict: 对象键与请求版本不一致的回执状态。
            """
            payload = super().host_git_push_status(**kwargs)
            payload['receipt']['relative_object_key'] = (
                f'datasets/{project.id}/{v1.dataset_id}/v3/other.bundle'
            )
            return payload

    monkeypatch.setattr(training_backend, '_get_plugin', lambda: F.bind_sdk_context(MismatchedReceiptPlugin()))
    with pytest.raises(Conflict, match='不匹配'):
        ds.commit_upload(
            actor, project_id=str(project.id), dataset_id=v1.dataset_id,
            version='v3', upload_type='git',
        )


@pytest.mark.django_db(transaction=True)
def test_b3_commit_upload_rejects_sftp_single_object(actor, project):
    """旧 SFTP 单对象提交被明确拒绝，引导走异步 sftp-commit。"""
    from backend.exceptions import ValidationError
    from backend.services import dataset as ds

    v1 = ds.create_dataset(
        actor, project_id=str(project.id), name='ds-commit-sftp', version='v1',
        content_hash='d' * 64,
    )
    with pytest.raises(ValidationError, match='sftp-commit'):
        ds.commit_upload(
            actor, project_id=str(project.id), dataset_id=v1.dataset_id,
            version='v2', upload_type='sftp',
            manifest_object_key=f'datasets/{project.id}/{v1.dataset_id}/v2/data.tar.gz',
        )


@pytest.mark.django_db(transaction=True)
def test_b3_commit_upload(actor, project):
    """commit_upload 按显式传入的内容哈希与体积创建 DatasetVersion 记录。"""
    from backend.services import dataset as ds
    v1 = ds.create_dataset(
        actor, project_id=str(project.id), name='ds-commit', version='v1',
        content_hash='f' * 64,
    )
    v2 = ds.commit_upload(
        actor, project_id=str(project.id), dataset_id=v1.dataset_id,
        version='v2', upload_type='web',
        manifest_object_key=f'datasets/{project.id}/{v1.dataset_id}/v2/data.tar.gz',
        total_size_bytes=1024,
        content_hash='1' * 64,
    )
    assert v2.version == 'v2'
    assert v2.content_hash == '1' * 64
    assert v2.total_size_bytes == 1024


@pytest.mark.django_db(transaction=True)
def test_b4_list_members(actor, project, monkeypatch, declared_project_plugin):
    """成员列表包含项目归属人与新增成员，且携带用户摘要信息。"""
    from backend.services import project as proj
    import backend

    monkeypatch.setattr(backend, 'get_user_summaries', lambda user_ids, *, presentation_only=True: {user_id: {
        'id': int(user_id),
        'userName': f'user-{user_id}',
        'realName': f'User {user_id}',
        'email': '' if presentation_only else f'user-{user_id}@example.com',
        'avatar': f'/media/avatar-{user_id}.png',
    } for user_id in user_ids})
    proj.add_member(actor, str(project.id), user_id=2001, role='developer')
    proj.add_member(actor, str(project.id), user_id=3001, role='viewer')

    members = proj.list_members(actor, str(project.id))
    assert len(members) >= 3  # 归属人 + 2 名新增成员
    user_ids = {m['user_id'] for m in members}
    assert 1001 in user_ids  # 项目归属人
    assert 2001 in user_ids
    assert 3001 in user_ids
    role_by_uid = {m['user_id']: m['role'] for m in members}
    assert role_by_uid[2001] == 'developer'
    assert role_by_uid[3001] == 'viewer'
    member_by_uid = {m['user_id']: m for m in members}
    assert member_by_uid[2001]['user']['display_name'] == 'User 2001'
    assert member_by_uid[2001]['user']['avatar'] == '/media/avatar-2001.png'
    assert member_by_uid[2001]['user']['email'] == 'user-2001@example.com'


@pytest.mark.django_db(transaction=True)
def test_b5_update_member_role(actor, project, declared_project_plugin):
    """更新成员角色返回变更前后角色，且列表查询同步生效。"""
    from backend.services import project as proj
    proj.add_member(actor, str(project.id), user_id=4001, role='viewer')

    result = proj.update_member_role(actor, str(project.id), user_id=4001, new_role='admin')
    assert result['changed'] is True
    assert result['previous_role'] == 'viewer'
    assert result['role'] == 'admin'

    members = proj.list_members(actor, str(project.id))
    role_by_uid = {m['user_id']: m['role'] for m in members}
    assert role_by_uid[4001] == 'admin'


@pytest.mark.django_db(transaction=True)
def test_b5_update_member_role_no_op(actor, project, declared_project_plugin):
    """目标角色与当前角色相同时视为空操作，changed 为 False。"""
    from backend.services import project as proj
    proj.add_member(actor, str(project.id), user_id=5001, role='developer')
    result = proj.update_member_role(actor, str(project.id), user_id=5001, new_role='developer')
    assert result['changed'] is False


@pytest.mark.django_db(transaction=True)
def test_b5_update_member_role_invalid(actor, project, declared_project_plugin):
    """未定义的角色名被拒绝，抛出校验错误。"""
    from backend.services import project as proj
    from backend.exceptions import ValidationError
    proj.add_member(actor, str(project.id), user_id=6001, role='developer')
    with pytest.raises(ValidationError):
        proj.update_member_role(actor, str(project.id), user_id=6001, new_role='god-mode')


@pytest.mark.django_db(transaction=True)
def test_member_management_cannot_assign_or_downgrade_owner(actor, project, declared_project_plugin):
    """禁止指派或降级项目归属人，且越权改角色被拒后成员版本与角色不变。"""
    from backend.services import project as proj
    from backend.exceptions import Conflict, IDORError
    from backend.dtos import ActorContext
    project_id = str(project.id)
    owner_id = project.owner_user_id
    member_id = 6301
    proj.add_member(actor, project_id, user_id=member_id, role='developer')
    project.refresh_from_db()
    version = project.membership_version
    for action in (
        lambda: proj.update_member_role(actor, project_id, user_id=owner_id, new_role='viewer'),
        lambda: proj.add_member(actor, project_id, user_id=owner_id, role='admin'),
        lambda: proj.update_member_role(actor, project_id, user_id=member_id, new_role='owner'),
        lambda: proj.add_member(actor, project_id, user_id=6302, role='owner'),
        lambda: proj.remove_member(actor, project_id, user_id=owner_id),
    ):
        with pytest.raises(Conflict):
            action()
    with pytest.raises(IDORError):
        proj.update_member_role(ActorContext(user_id=member_id), project_id, user_id=owner_id, new_role='admin')
    project.refresh_from_db()
    assert project.membership_version == version
    roles = {row['user_id']: row['role'] for row in proj.list_members(actor, project_id)}
    assert roles[owner_id] == 'owner'
    assert roles[member_id] == 'developer'
    assert 6302 not in roles
    assert proj.update_member_role(actor, project_id, user_id=member_id, new_role='viewer')['changed'] is True
    assert proj.update_member_role(actor, project_id, user_id=member_id, new_role='admin')['changed'] is True
    assert proj.remove_member(actor, project_id, user_id=member_id) is True


@pytest.mark.django_db(transaction=True)
def test_b3_directory_upload_reuses_unchanged_blobs(actor, project, monkeypatch):
    """未变更文件在新版本里只增加引用行，不重复占用对象存储。

    这是 50G 级数据集能被反复改版的前提：第二版若全量复制，存储会按版本数
    线性膨胀。判定依据是 ``upload_required_bytes`` 只统计 CAS 未命中的字节。
    """
    import hashlib

    from backend.dtos import DatasetUploadFileSpec
    from backend.services import dataset as ds

    class FakePlugin:
        """替身存储插件：以内存字典模拟对象存储并记录合并调用。"""

        def __init__(self):
            """初始化内存对象表与合并调用记录。"""
            self.objects: dict[str, bytes] = {}
            self.compose_calls: list[str] = []

        def _key(self, key: str) -> str:
            """剥掉插件前缀还原为存储内部对象键。

            Args:
                key: 可能带插件前缀的对象键。

            Returns:
                str: 去掉前缀后的对象键。
            """
            prefix = 'plugin/training-core/'
            return key[len(prefix):] if key.startswith(prefix) else key

        def host_storage_presigned_put(self, **kwargs):
            """返回可直接上传的预签名 PUT 信息。

            Returns:
                SimpleNamespace: 含上传 URL、有效期、对象键与容量上限。
            """
            key = kwargs['key']
            return SimpleNamespace(
                url=f'http://localhost:9000/b/{key}?sig=ok',
                headers=(),
                fields=(),
                expires_at=123456,
                object_key=f'plugin/training-core/{key}',
                max_size_bytes=kwargs['max_size_bytes'],
                content_type=kwargs['content_type'],
            )

        def host_storage_head(self, key):
            """对象存在时返回头部元数据，否则返回 None。

            Args:
                key: 对象键。

            Returns:
                SimpleNamespace | None: 对象头部元数据或不存在标记。
            """
            key = self._key(key)
            if key not in self.objects:
                return None
            return SimpleNamespace(
                key=f'plugin/training-core/{key}',
                size_bytes=len(self.objects[key]),
                content_type='application/octet-stream',
                etag='etag',
                last_modified=123456,
            )

        def host_storage_read(self, key, *, max_bytes=None):
            """返回内存中指定对象的内容。

            Args:
                key: 对象键。
                max_bytes: 形参占位，本实现不做大小限制。

            Returns:
                bytes: 对象内容。
            """
            key = self._key(key)
            return self.objects[key]

        def host_storage_write(self, key, data, *, content_type):
            """把数据整体写入内存对象表。

            Args:
                key: 目标对象键。
                data: 待写入内容。
                content_type: 内容类型。
            """
            self.objects[self._key(key)] = bytes(data)

        def host_storage_compose(self, destination_key, sources, *, content_type):
            """记录合并调用并把多个源对象拼接写入目标对象键。

            Args:
                destination_key: 目标对象键。
                sources: 源对象描述序列。
                content_type: 合并后的内容类型。
            """
            self.compose_calls.append(destination_key)
            self.objects[self._key(destination_key)] = b''.join(
                self.objects[self._key(source.get('key'))] for source in sources
            )

        def host_storage_sha256(self, key):
            """计算内存中指定对象的 SHA-256 摘要。

            Args:
                key: 对象键。

            Returns:
                str: 十六进制摘要。
            """
            return hashlib.sha256(self.objects[self._key(key)]).hexdigest()

    v1 = ds.create_dataset(
        actor, project_id=str(project.id), name='ds-dedupe', version='v1',
        content_hash='7' * 64,
    )
    fake = F.bind_sdk_context(FakePlugin())
    monkeypatch.setattr(ds, '_resolve_storage_plugin', lambda: fake)

    stable = b'stable-content'
    stable_hash = hashlib.sha256(stable).hexdigest()
    files = [
        DatasetUploadFileSpec(
            path='a.txt', size_bytes=len(stable), content_type='text/plain', sha256=stable_hash,
        ),
        DatasetUploadFileSpec(
            path='b.txt', size_bytes=len(stable), content_type='text/plain', sha256=stable_hash,
        ),
    ]

    # 走真实两段式：v2 必须先上传并落库，v3 才能从已有 DatasetFile 行获得
    # CAS 授权（不能凭任意 hash 探测对象是否存在）。
    first = ds.prepare_directory_upload(
        actor, project_id=str(project.id), dataset_id=v1.dataset_id, version='v2', files=files,
    )
    assert first['upload_required_bytes'] == len(stable) * 2, '首版必须全量上传'

    for item in first['files']:
        chunk_info = ds.prepare_directory_file_upload(
            actor,
            project_id=str(project.id),
            dataset_id=v1.dataset_id,
            version='v2',
            session_id=first['session_id'],
            path=item['path'],
            size_bytes=len(stable),
            content_type='text/plain',
        )
        for index, chunk in enumerate(chunk_info['chunks']):
            start = index * chunk_info['chunk_size_bytes']
            fake.objects[fake._key(chunk['object_key'])] = stable[
                start:start + chunk_info['chunk_size_bytes']
            ]
    ds.complete_directory_upload(
        actor,
        project_id=str(project.id),
        dataset_id=v1.dataset_id,
        version='v2',
        session_id=first['session_id'],
        files=files,
    )

    second = ds.prepare_directory_upload(
        actor, project_id=str(project.id), dataset_id=v1.dataset_id, version='v3', files=files,
    )

    assert second['total_size_bytes'] == len(stable) * 2, '逻辑大小不变'
    assert second['upload_required_bytes'] == 0, '未变更文件不得重复占用存储'
    assert all(entry['skip_upload'] for entry in second['files'])
    assert all(entry['dedupe_object_key'] for entry in second['files'])


@pytest.mark.django_db(transaction=True)
def test_b3_directory_session_is_order_independent(project, monkeypatch):
    """同一份文件清单换顺序必须算出同一个 session。

    session 决定上传前缀；若顺序参与哈希，前端分批/并发提交同一清单时会
    落到不同前缀，complete 阶段就会报「缺少上传分块」。
    """
    from backend.dtos import DatasetUploadFileSpec
    from backend.services import dataset as ds

    specs = [
        DatasetUploadFileSpec(path='b/z.txt', size_bytes=3, content_type='text/plain'),
        DatasetUploadFileSpec(path='a/y.txt', size_bytes=4, content_type='text/plain'),
    ]

    forward = ds._directory_session_id(
        project_id='p-1', dataset_id='d-1', version='v1', files=specs,
    )
    backward = ds._directory_session_id(
        project_id='p-1', dataset_id='d-1', version='v1', files=list(reversed(specs)),
    )

    assert forward == backward
