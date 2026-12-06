from types import SimpleNamespace

import pytest

import training_core_test_factories as F
from backend.dtos import ActorContext, DatasetUploadFileSpec
from backend.exceptions import IDORError, ValidationError
from backend.services import dataset as ds
from backend.services import dataset_upload_operations as operations
from src.plugin_sdk.data import UpdateRecord

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def upload(monkeypatch):
    plugin = F.bind_declared_worker_plugin(monkeypatch)
    actor = ActorContext(user_id=1001)
    project = F.make_project(owner_user_id=actor.user_id, pool_total='100')
    dataset = ds.reserve_dataset(actor, project_id=str(project.id), name='batch-upload')
    monkeypatch.setattr(plugin, 'host_check_user_permission', lambda *_: True, raising=False)
    monkeypatch.setattr(plugin, 'host_issue_invocation_delegation', lambda **kw: SimpleNamespace(reference='fixture-delegation'), raising=False)
    monkeypatch.setattr(plugin, 'call_plugin_api_delegated', lambda target, api, lease, purpose, payload: operations.process(payload), raising=False)
    monkeypatch.setattr(operations, 'get_actor_user_id', lambda **_: actor.user_id)
    monkeypatch.setattr(operations, 'get_caller_plugin_id', lambda: 'training-core')
    monkeypatch.setattr(operations, 'get_invocation_project_ids', lambda: (str(project.id),))
    monkeypatch.setattr(operations, '_trusted_actor', lambda _: actor)
    monkeypatch.setattr(ds, '_resolve_storage_plugin', lambda: plugin)
    files = [DatasetUploadFileSpec(path=f'images/{index}.png', size_bytes=123, content_type='image/png', sha256=f'{index:064x}') for index in range(129)]
    yield SimpleNamespace(plugin=plugin, actor=actor, project_id=str(project.id), dataset_id=dataset['id'], files=files)
    F.get_model('DatasetUploadOperation').objects.filter(project_id=project.id).delete()


def start(upload, phase='prepare', **kwargs):
    return operations.request(upload.actor, phase=phase, project_id=upload.project_id,
        dataset_id=upload.dataset_id, version='v1', files=upload.files, **kwargs)


def test_prepare_persists_before_storage_and_processes_bounded_batches(upload, monkeypatch):
    calls = []
    monkeypatch.setattr(ds, '_cas_hit_for_file', lambda _plugin, item, **_: calls.append(item.path) or False)
    pending = start(upload)
    assert pending['state'] == 'queued'
    assert calls == []
    assert start(upload)['operation_id'] == pending['operation_id']
    payload = {'operation_id': pending['operation_id']}
    state = operations.worker(payload)
    assert state['processed_files'] == 64
    assert len(calls) == 64
    while state['state'] != 'completed':
        state = operations.worker(payload)
    assert len(calls) == len(upload.files)
    assert len(state['result']['files']) == len(upload.files)
    assert state['result']['upload_required_bytes'] == 129 * 123
    assert operations.worker(payload) == state
    assert len(calls) == len(upload.files)


def test_complete_uses_persisted_cursor_and_preserves_manifest(upload, monkeypatch):
    session = ds._directory_session_id(project_id=upload.project_id, dataset_id=upload.dataset_id, version='v1', files=upload.files)
    calls = []
    def materialize(_plugin, item, **kwargs):
        calls.append(item.path)
        assert kwargs['prefix'].endswith(session)
        return {'path': item.path, 'size_bytes': item.size_bytes, 'blob_hash': item.sha256}
    monkeypatch.setattr(ds, '_materialize_directory_file', materialize)
    monkeypatch.setattr(ds, '_write_directory_manifest', lambda _plugin, **kw: {'files_count': len(kw['manifest_files'])})
    pending = start(upload, 'complete', session_id=session)
    assert not calls
    state = pending
    while state['state'] != 'completed':
        state = operations.worker({'operation_id': pending['operation_id']})
    assert state['result'] == {'files_count': 129}
    assert calls == [item.path for item in upload.files]


def test_complete_limits_batch_bytes_for_large_images(upload, monkeypatch):
    upload.files = [DatasetUploadFileSpec(path=f'images/{index}.png', size_bytes=5 * 1024 * 1024,
        content_type='image/png', sha256=f'{index:064x}') for index in range(4)]
    session = ds._directory_session_id(project_id=upload.project_id, dataset_id=upload.dataset_id, version='v1', files=upload.files)
    calls = []
    monkeypatch.setattr(ds, '_materialize_directory_file', lambda _plugin, item, **_: calls.append(item.path) or {'path': item.path})
    pending = start(upload, 'complete', session_id=session)
    state = operations.worker({'operation_id': pending['operation_id']})
    assert state['state'] == 'queued'
    assert state['processed_files'] == 1
    assert calls == ['images/0.png']


def test_cached_images_do_not_consume_transfer_byte_budget(upload, monkeypatch):
    upload.files = [DatasetUploadFileSpec(path=f'images/{index}.png', size_bytes=5 * 1024 * 1024,
        content_type='image/png', sha256=f'{index:064x}') for index in range(129)]
    session = ds._directory_session_id(project_id=upload.project_id, dataset_id=upload.dataset_id, version='v1', files=upload.files)
    calls = []
    monkeypatch.setattr(ds, '_cas_hit_for_file', lambda *_, **__: True)
    def materialize(_plugin, item, **kwargs):
        assert kwargs['cas_verified'] is True
        calls.append(item.path)
        return {'path': item.path}
    monkeypatch.setattr(ds, '_materialize_directory_file', materialize)
    pending = start(upload, 'complete', session_id=session)
    state = operations.worker({'operation_id': pending['operation_id']})
    assert state['state'] == 'queued'
    assert state['processed_files'] == 64
    assert len(calls) == 64


def test_single_chunk_copy_stays_in_object_storage(monkeypatch):
    objects = {'chunk': b'image-data'}
    def compose(destination, sources, **_):
        objects[destination] = b''.join(objects[source['key']] for source in sources)
    def forbidden_read(*_, **__):
        pytest.fail('copy must not transfer file bytes through the plugin process')
    storage = SimpleNamespace(compose=compose, read=forbidden_read)
    monkeypatch.setattr(ds, '_sdk_storage', lambda _: storage)
    ds._compose_uploaded_file(object(), destination_key='image', chunk_keys=['chunk'],
        chunk_sizes=[len(objects['chunk'])], content_type='image/png')
    assert objects['image'] == objects['chunk']


@pytest.mark.parametrize('cached', [False, True])
def test_directory_file_references_verified_cas_without_version_copy(monkeypatch, cached):
    import hashlib
    payload = b'png-source-bytes'
    digest = hashlib.sha256(payload).hexdigest()
    item = DatasetUploadFileSpec(path='images/sample.png', size_bytes=len(payload), content_type='image/png', sha256=digest)
    source = ds._directory_chunk_key('session-prefix', item.path, 0)
    cas = ds._cas_object_key(digest)
    objects = {source: payload, **({cas: payload} if cached else {})}
    monkeypatch.setattr(ds, '_record_verified_blob', lambda project, sha, size:
        None if (project, sha, size) == ('project', digest, len(payload)) else pytest.fail('invalid grant'))
    copies, hashes = [], []
    def head(key):
        return SimpleNamespace(size_bytes=len(objects[key])) if key in objects else None
    def compose(destination, sources, **_):
        copies.append(destination)
        objects[destination] = b''.join(objects[entry['key']] for entry in sources)
    def sha256(key):
        hashes.append(key)
        return hashlib.sha256(objects[key]).hexdigest()
    monkeypatch.setattr(ds, '_sdk_storage', lambda _: SimpleNamespace(head=head, compose=compose, sha256=sha256,
        delete=lambda key: objects.pop(key, None)))
    result = ds._materialize_directory_file(object(), item, project_id='project', dataset_id='dataset', version='v1', prefix='session-prefix', cas_verified=cached)
    assert result['object_key'] == cas
    assert result['blob_hash'] == digest
    if cached:
        assert copies == hashes == []
    else:
        assert len(copies) == 2
        assert copies[0].startswith('upload-snapshots/')
        assert copies[1] == cas
        assert hashes == [copies[0]]
        assert copies[0] not in objects
    assert objects[cas] == payload
    assert source not in objects


def test_upload_writer_cannot_change_content_between_hash_and_cas_copy(monkeypatch):
    import hashlib
    original, replaced = b'original', b'replaced'
    digest = hashlib.sha256(original).hexdigest()
    item = DatasetUploadFileSpec(path='sample.png', size_bytes=len(original), content_type='image/png', sha256=digest)
    source = ds._directory_chunk_key('prefix', item.path, 0)
    cas = ds._cas_object_key(digest)
    objects = {source: original}
    monkeypatch.setattr(ds, '_record_verified_blob', lambda project, sha, size:
        None if (project, sha, size) == ('project', digest, len(original)) else pytest.fail('invalid grant'))
    def head(key):
        return SimpleNamespace(size_bytes=len(objects[key])) if key in objects else None
    def compose(destination, sources, **_):
        objects[destination] = b''.join(objects[value['key']] for value in sources)
    def sha256(key):
        value = hashlib.sha256(objects[key]).hexdigest()
        objects[source] = replaced
        return value
    storage = SimpleNamespace(head=head, compose=compose, sha256=sha256, delete=lambda key: objects.pop(key, None))
    monkeypatch.setattr(ds, '_sdk_storage', lambda _: storage)
    ds._materialize_directory_file(object(), item, project_id='project', dataset_id='dataset', version='v1', prefix='prefix', cas_verified=False)
    assert objects[cas] == original


def test_failed_cas_copy_cannot_publish_a_file_reference(monkeypatch):
    item = DatasetUploadFileSpec(path='sample.png', size_bytes=3, content_type='image/png', sha256='a' * 64)
    def compose(destination, *_args, **_kwargs):
        if destination.startswith('cas/'):
            raise RuntimeError('storage unavailable')
    storage = SimpleNamespace(head=lambda key: None if '/cas/' in '/' + key else SimpleNamespace(size_bytes=3),
        sha256=lambda _: item.sha256, compose=compose)
    monkeypatch.setattr(ds, '_sdk_storage', lambda _: storage)
    with pytest.raises(RuntimeError, match='storage unavailable'):
        ds._materialize_directory_file(object(), item, project_id='project', dataset_id='dataset', version='v1', prefix='prefix', cas_verified=False)


@pytest.mark.parametrize('actual_hash', [None, 'broken', 'b' * 64])
def test_unverified_or_mismatched_content_cannot_enter_cas(monkeypatch, actual_hash):
    item = DatasetUploadFileSpec(path='sample.png', size_bytes=3, content_type='image/png', sha256='a' * 64)
    def compose(destination, *_args, **_kwargs):
        assert destination.startswith('upload-snapshots/')
    storage = SimpleNamespace(head=lambda key: None if key.startswith('cas/') else SimpleNamespace(size_bytes=3),
        sha256=lambda _: actual_hash, compose=compose, delete=lambda _: None)
    monkeypatch.setattr(ds, '_sdk_storage', lambda _: storage)
    with pytest.raises(ValidationError, match='sha256'):
        ds._materialize_directory_file(object(), item, project_id='project', dataset_id='dataset', version='v1', prefix='prefix', cas_verified=False)


def test_reselected_directory_only_signs_missing_or_wrong_size_chunks(upload, monkeypatch):
    signed = []
    def head(key):
        if key.endswith('00000000.part'):
            return SimpleNamespace(size_bytes=8 * 1024**2)
        if key.endswith('00000001.part'):
            return SimpleNamespace(size_bytes=1)
        return None
    def presign(**kwargs):
        signed.append(kwargs['key'])
        return SimpleNamespace(url='https://storage.example.test/upload', expires_at=1800000000)
    monkeypatch.setattr(ds, '_sdk_storage', lambda _: SimpleNamespace(head=head,
        presigned_put_many=lambda requests, **kwargs: tuple(presign(**item, **kwargs) for item in requests)))
    result = ds.prepare_directory_file_upload(upload.actor, project_id=upload.project_id,
        dataset_id=upload.dataset_id, version='v1', session_id='a' * 32, path='samples.bin',
        size_bytes=16 * 1024**2 + 13, content_type='application/octet-stream')
    assert result['chunks'][0]['skip_upload'] is True
    assert 'presigned_put_url' not in result['chunks'][0]
    assert [item['index'] for item in result['chunks'] if item.get('skip_upload') is not True] == [1, 2]
    assert len(signed) == 2


def test_large_directory_index_respects_sdk_filter_limits_and_is_repeatable(upload):
    version = ds.create_dataset_version(upload.actor, dataset_id=upload.dataset_id, version='v1',
        content_hash='e' * 64, total_size_bytes=1677)
    entries = [{'path': f'images/{index}.png', 'size_bytes': 1, 'blob_hash': f'{index:064x}'} for index in range(1677)]
    assert ds._batch_upsert_files(version.id, entries) == 1677
    assert ds._batch_upsert_files(version.id, entries) == 1677
    rows = F.get_model('DatasetFile').objects.filter(version_id=version.id)
    assert rows.count() == 1677
    assert set(rows.values_list('path', flat=True)) == {item['path'] for item in entries}


def test_failed_operation_retries_without_repeating_completed_files(upload, monkeypatch):
    monkeypatch.setattr(ds, '_cas_hit_for_file', lambda *_, **__: False)
    pending = start(upload)
    payload = {'operation_id': pending['operation_id']}
    assert operations.worker(payload)['processed_files'] == 64
    monkeypatch.setattr(upload.plugin, 'host_check_user_permission', lambda *_: False)
    failed = operations.worker(payload)
    assert failed['state'] == 'failed'
    assert failed['processed_files'] == 64
    monkeypatch.setattr(upload.plugin, 'host_check_user_permission', lambda *_: True)
    assert start(upload)['operation_id'] == pending['operation_id']
    assert operations.worker(payload)['processed_files'] == 128


def test_live_claim_blocks_duplicates_and_expired_claim_is_recovered(upload, monkeypatch):
    monkeypatch.setattr(ds, '_cas_hit_for_file', lambda *_, **__: False)
    pending = start(upload)
    row = operations._get(pending['operation_id'])
    operations._repo().update(row.key, UpdateRecord({'state': 'running', 'claim_until': 9999999999}), expected_version=row.version)
    assert operations.worker({'operation_id': pending['operation_id']})['processed_files'] == 0
    row = operations._get(pending['operation_id'])
    operations._repo().update(row.key, UpdateRecord({'claim_until': 0}), expected_version=row.version)
    assert operations.recover({})['recovered'] == 1
    assert operations.worker({'operation_id': pending['operation_id']})['processed_files'] == 64


def test_recovery_budget_allows_one_batch_per_large_file(upload):
    upload.files = [DatasetUploadFileSpec(path=f'images/{index}.png', size_bytes=5 * 1024 * 1024,
        content_type='image/png', sha256=f'{index:064x}') for index in range(1001)]
    pending = start(upload)
    row = operations._get(pending['operation_id'])
    operations._repo().update(row.key, UpdateRecord({'state': 'running', 'claim_until': 0,
        'attempts': 1000}), expected_version=row.version)
    assert operations.recover({})['recovered'] == 1
    row = operations._get(pending['operation_id'])
    assert row.fields['state'] == 'queued'
    operations._repo().update(row.key, UpdateRecord({'claim_until': 0,
        'attempts': len(upload.files) + 128}), expected_version=row.version)
    assert operations.recover({})['recovered'] == 0
    assert operations._get(pending['operation_id']).fields['state'] == 'failed'


def test_cross_project_and_different_actor_cannot_read_operation(upload):
    pending = start(upload)
    with pytest.raises(IDORError):
        operations.read(ActorContext(user_id=999), project_id=upload.project_id, dataset_id=upload.dataset_id, operation_id=pending['operation_id'])
    second = F.make_project(owner_user_id=upload.actor.user_id, pool_total='100')
    with pytest.raises(Exception) as error:
        operations.read(upload.actor, project_id=str(second.id), dataset_id=upload.dataset_id, operation_id=pending['operation_id'])
    assert type(error.value).__name__ in {'NotFound', 'IDORError'}


def test_bad_worker_payload_and_mismatched_session_rejected(upload):
    with pytest.raises(ValidationError):
        start(upload, 'complete', session_id='0' * 32)
    for payload in ({'operation_id': 'bad'}, {'operation_id': 'bad', 'actor_user_id': 1}, []):
        with pytest.raises(ValidationError):
            operations.worker(payload)


def test_storage_error_does_not_leak_diagnostics(upload, monkeypatch):
    def failed(*_args, **_kwargs):
        raise RuntimeError('password=private-fixture-value')
    monkeypatch.setattr(ds, 'prepare_directory_upload', failed)
    state = operations.worker({'operation_id': start(upload)['operation_id']})
    assert state['state'] == 'failed'
    assert state['error_message'] == '上传文件处理失败，请重试'
    assert 'password' not in str(state)


@pytest.mark.parametrize('boundary', ['caller', 'actor', 'project'])
def test_process_rejects_forged_invocation_context(upload, monkeypatch, boundary):
    pending = start(upload)
    if boundary == 'caller':
        monkeypatch.setattr(operations, 'get_caller_plugin_id', lambda: 'other-plugin')
    elif boundary == 'actor':
        monkeypatch.setattr(operations, 'get_actor_user_id', lambda **_: 999)
    else:
        monkeypatch.setattr(operations, 'get_invocation_project_ids', lambda: ())
    with pytest.raises(IDORError):
        operations.process({'operation_id': pending['operation_id']})
    assert operations._get(pending['operation_id']).fields['processed_files'] == 0


@pytest.mark.parametrize('raw', [
    'password=private-fixture-value',
    'postgres://user:secret123@db.internal/x',
    'token: abc123',
    'api_key=sk-live-xxx',
])
def test_error_log_text_redacts_credentials(raw):
    """日志文本必须对常见凭据形态打码。

    异常消息常把上游连接配置原样拼进来，未脱敏的日志等于把密码写进磁盘。
    """
    from backend.services.dataset_upload_operations import _redact_error_text

    text = _redact_error_text(RuntimeError(raw))

    for secret in ('private-fixture-value', 'secret123', 'abc123', 'sk-live-xxx'):
        assert secret not in text


def test_error_log_text_keeps_diagnosable_type():
    """脱敏不得抹掉异常类型，否则日志失去定位价值。"""
    from backend.services.dataset_upload_operations import _redact_error_text

    text = _redact_error_text(RuntimeError('storage unavailable'))

    assert text.startswith('RuntimeError: ')
    assert 'storage unavailable' in text
