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
    upload.files = [DatasetUploadFileSpec(path=f'images/{index}.png', size_bytes=123,
        content_type='image/png', sha256=f'{index:064x}') for index in range(601)]
    calls = []
    monkeypatch.setattr(ds, '_cas_hit_for_file', lambda _plugin, item, **_: calls.append(item.path) or False)
    pending = start(upload)
    assert pending['state'] == 'queued'
    assert calls == []
    assert start(upload)['operation_id'] == pending['operation_id']
    payload = {'operation_id': pending['operation_id']}
    state = operations.worker(payload)
    assert state['processed_files'] == 601
    assert len(calls) == 601
    while state['state'] != 'completed':
        state = operations.worker(payload)
    assert len(calls) == len(upload.files)
    assert len(state['result']['files']) == len(upload.files)
    assert state['result']['upload_required_bytes'] == 601 * 123
    assert state['result']['prepare_files_limit'] == 64
    assert operations.worker(payload) == state
    assert len(calls) == len(upload.files)


def test_prepare_rechecks_cumulative_quota_before_signing_session(upload, monkeypatch):
    quota_checks = []
    def quota(_actor, *, project_id, incoming_bytes, incoming_inodes):
        quota_checks.append((project_id, incoming_bytes, incoming_inodes))
        if incoming_bytes > 10_000:
            raise ValidationError('配额不足')
    monkeypatch.setattr(ds, '_assert_storage_quota', quota)
    monkeypatch.setattr(ds, '_cas_hit_for_file', lambda *_args, **_kw: False)
    state = operations.worker({'operation_id': start(upload)['operation_id']})
    assert state['state'] == 'failed' and state['result'] is None
    assert quota_checks[-1] == (upload.project_id, 129 * 123, 129)


def test_prepare_12005_small_files_preserves_all_paths_and_bounded_groups(monkeypatch):
    files = [DatasetUploadFileSpec(path=f'images/{index}.png', size_bytes=512,
        content_type='image/png', sha256=f'{index:064x}') for index in range(12005)]
    batches = []
    def prepare(_actor, **kwargs):
        group = kwargs['files']
        batches.append(len(group))
        return {'files': [{'path': item.path, 'sha256': item.sha256,
            'size_bytes': item.size_bytes, 'skip_upload': False} for item in group]}
    monkeypatch.setattr(ds, '_prepare_entries', prepare)
    monkeypatch.setattr(operations.time, 'monotonic', lambda: 0.0)
    result = []
    cursor, claims = 0, 0
    while cursor < len(files):
        processed = operations._process_web_batch(object(), ActorContext(user_id=1001),
            project_id='project', dataset_id='dataset', phase='prepare',
            request_data={'version': 'v1', 'session_id': 'a' * 32, 'branch_id': None},
            files=files, cursor=cursor, result=result)
        assert 0 < processed <= 4096
        cursor += processed
        claims += 1
    assert claims == 3
    assert len(batches) == 188 and max(batches) == 64
    assert [entry['path'] for entry in result] == [item.path for item in files]
    assert [entry['sha256'] for entry in result] == [item.sha256 for item in files]


def test_time_budget_commits_partial_cursor_and_can_resume(monkeypatch):
    files = [DatasetUploadFileSpec(path=f'images/{index}.png', size_bytes=123,
        content_type='image/png', sha256=f'{index:064x}') for index in range(130)]
    clock = [0.0]
    def prepare(_actor, **kwargs):
        clock[0] += 21
        return {'files': [{'path': item.path} for item in kwargs['files']]}
    monkeypatch.setattr(ds, '_prepare_entries', prepare)
    monkeypatch.setattr(operations.time, 'monotonic', lambda: clock[0])
    result = []
    params = dict(project_id='project', dataset_id='dataset', phase='prepare',
        request_data={'version': 'v1', 'session_id': 'a' * 32, 'branch_id': None},
        files=files, result=result)
    first = operations._process_web_batch(object(), ActorContext(user_id=1001), cursor=0, **params)
    second = operations._process_web_batch(object(), ActorContext(user_id=1001), cursor=first, **params)
    third = operations._process_web_batch(object(), ActorContext(user_id=1001), cursor=first+second, **params)
    assert (first, second, third) == (64, 64, 2)
    assert [entry['path'] for entry in result] == [item.path for item in files]


def test_batch_presign_64_files_preserves_per_file_sizes_and_chunk_limit(upload, monkeypatch):
    signed = []
    def presign(requests, **kwargs):
        signed.extend(requests)
        return [SimpleNamespace(url='https://storage.example.test/upload', expires_at=1800000000)
            for _ in requests]
    monkeypatch.setattr(ds, '_sdk_storage', lambda _: SimpleNamespace(head=lambda _: None, presigned_put_many=presign))
    files = [DatasetUploadFileSpec(path=f'images/{index}.png', size_bytes=index+1,
        content_type='image/png') for index in range(64)]
    result = ds.prepare_directory_files_upload(upload.actor, project_id=upload.project_id,
        dataset_id=upload.dataset_id, version='v1', session_id='a'*32, files=files)
    assert len(result['files']) == len(signed) == 64
    assert [entry['max_size_bytes'] for entry in signed] == list(range(1, 65))
    assert len({entry['key'] for entry in signed}) == 64
    with pytest.raises(ValidationError, match='每批文件数'):
        ds.prepare_directory_files_upload(upload.actor, project_id=upload.project_id,
            dataset_id=upload.dataset_id, version='v1', session_id='a'*32, files=files + [
                DatasetUploadFileSpec(path='one-more.png', size_bytes=1, content_type='image/png')])
    with pytest.raises(ValidationError, match='每批分块数'):
        ds.prepare_directory_files_upload(upload.actor, project_id=upload.project_id,
            dataset_id=upload.dataset_id, version='v1', session_id='a'*32, files=[
                DatasetUploadFileSpec(path='large.bin', size_bytes=1024*1024*1024, content_type='application/octet-stream'),
                DatasetUploadFileSpec(path='small.png', size_bytes=1, content_type='image/png')])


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
        content_type='image/png', sha256=f'{index:064x}') for index in range(513)]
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
    assert state['processed_files'] == 512
    assert len(calls) == 512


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
    monkeypatch.setattr(operations, "_PREPARE_GROUPS_PER_CLAIM", 8)
    upload.files = [DatasetUploadFileSpec(path=f'images/{index}.png', size_bytes=123,
        content_type='image/png', sha256=f'{index:064x}') for index in range(601)]
    monkeypatch.setattr(ds, '_cas_hit_for_file', lambda *_, **__: False)
    pending = start(upload)
    payload = {'operation_id': pending['operation_id']}
    assert operations.worker(payload)['processed_files'] == 512
    monkeypatch.setattr(upload.plugin, 'host_check_user_permission', lambda *_: False)
    failed = operations.worker(payload)
    assert failed['state'] == 'failed'
    assert failed['processed_files'] == 512
    monkeypatch.setattr(upload.plugin, 'host_check_user_permission', lambda *_: True)
    assert start(upload)['operation_id'] == pending['operation_id']
    assert operations.worker(payload)['processed_files'] == 601


def test_live_claim_blocks_duplicates_and_expired_claim_is_recovered(upload, monkeypatch):
    monkeypatch.setattr(ds, '_cas_hit_for_file', lambda *_, **__: False)
    pending = start(upload)
    row = operations._get(pending['operation_id'])
    operations._repo().update(row.key, UpdateRecord({'state': 'running', 'claim_until': 9999999999}), expected_version=row.version)
    assert operations.worker({'operation_id': pending['operation_id']})['processed_files'] == 0
    row = operations._get(pending['operation_id'])
    operations._repo().update(row.key, UpdateRecord({'claim_until': 0}), expected_version=row.version)
    assert operations.recover({})['recovered'] == 1
    assert operations.worker({'operation_id': pending['operation_id']})['processed_files'] == len(upload.files)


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
    monkeypatch.setattr(ds, '_prepare_entries', failed)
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


def test_packed_transport_scopes_credentials_to_completed_prepare(upload, monkeypatch):
    import hashlib
    upload.files = [DatasetUploadFileSpec(path=f'images/{i:04}.png', size_bytes=8,
        content_type='image/png', sha256=hashlib.sha256(i.to_bytes(8, 'big')).hexdigest()) for i in range(129)]
    signed = []
    def sign(requests, **kwargs):
        signed.extend(requests)
        return [SimpleNamespace(url='https://storage.example.test/scoped', expires_at=1800000000)]
    monkeypatch.setattr(ds, '_sdk_storage', lambda _: SimpleNamespace(head=lambda _: None, presigned_put_many=sign))
    pending = start(upload)
    while pending['state'] != 'completed':
        pending = operations.worker({'operation_id': pending['operation_id']})
        assert pending['state'] != 'failed'
    ticket = pending['result']
    assert ticket['transport'] == 'packed-v1' and len(ticket['packs']) == 1
    pack = ticket['packs'][0]
    params = dict(project_id=upload.project_id, dataset_id=upload.dataset_id, version='v1', session_id=ticket['session_id'])
    with monkeypatch.context() as scoped:
        scoped.setattr(operations, "_prepared_pack_session", lambda *_: pytest.fail("签名加载完整清单"))
        signed_pack = operations.prepare_pack(upload.actor, pack_id=pack['id'], **params)
    assert signed_pack['size_bytes'] == 129 * 8
    assert signed[0]['max_size_bytes'] == 129 * 8
    assert signed[0]['key'].endswith('/packs/' + pack['id'] + '.bin')
    with pytest.raises(ValidationError):
        operations.prepare_pack(upload.actor, pack_id='f'*64, **params)
    with pytest.raises(Exception):
        operations.prepare_pack(ActorContext(user_id=1002), pack_id=pack['id'], **params)
    with pytest.raises(Exception):
        start(upload, 'complete', session_id='a'*32, transport='packed-v1')
    complete = start(upload, 'complete', session_id=ticket['session_id'], transport='packed-v1')
    legacy = start(upload, 'complete', session_id=ticket['session_id'])
    assert complete['operation_id'] != legacy['operation_id']
    # Actual worker persist/manifest path, retry after a corrupt pack and cleanup only after durable completion.
    objects = {signed[0]['key']: b'bad' * 344}
    def read(key, *, max_bytes=None):
        return objects[key]
    def head(key):
        return SimpleNamespace(size_bytes=len(objects[key])) if key in objects else None
    def write(key, data, **kwargs):
        objects[key] = data
    def delete(key):
        objects.pop(key, None)
    monkeypatch.setattr(ds, '_sdk_storage', lambda _: SimpleNamespace(head=head, read=read, write=write, delete=delete,
        write_verified_many=lambda entries: [write(key, data) for key, data, _ in entries]))
    failed = operations.worker({'operation_id': complete['operation_id']})
    assert failed['state'] == 'failed' and signed[0]['key'] in objects
    assert not F.get_model('DatasetBlobGrant').objects.filter(project_id=upload.project_id).exists()
    objects[signed[0]['key']] = b''.join(i.to_bytes(8,'big') for i in range(129))
    retry = start(upload, 'complete', session_id=ticket['session_id'], transport='packed-v1')
    assert retry['operation_id'] == complete['operation_id']
    while retry['state'] != 'completed':
        retry = operations.worker({'operation_id': retry['operation_id']})
        assert retry['state'] != 'failed'
    manifest = retry['result']
    assert manifest['files_count'] == 129 and signed[0]['key'] not in objects
    assert F.get_model('DatasetBlobGrant').objects.filter(project_id=upload.project_id).count() == 129
    import json
    raw = json.loads(objects[manifest['manifest_object_key']])
    assert len(raw['files']) == 129
    assert all(hashlib.sha256(objects[item['object_key']]).hexdigest() == item['blob_hash'] for item in raw['files'])
    assert operations.worker({'operation_id': complete['operation_id']}) == retry
    replay = operations.prepare_pack(upload.actor, pack_id=pack['id'], **params)
    assert replay == {'id': pack['id'], 'size_bytes': 129*8, 'skip_upload': True}
    assert len(signed) == 1 and signed[0]['key'] not in objects


def bind_batch_storage(monkeypatch, storage, grant):
    def write_many(entries):
        assert 0 < len(entries) <= 64
        for key, data, digest in entries:
            if storage.head(key) is None:
                storage.write(key, data)
            elif storage.sha256(key) != digest:
                raise ValidationError('已有文件对象内容不匹配')

    storage.write_verified_many = write_many
    monkeypatch.setattr(ds, '_sdk_storage', lambda _: storage)
    repo = SimpleNamespace(create_many=lambda entries: [grant(key, record) for key, record in entries])
    from contextlib import nullcontext
    from backend.services import job_deletion
    gateway = SimpleNamespace(repository=lambda _: repo)
    gateway.transaction = lambda: nullcontext(gateway)
    monkeypatch.setattr(job_deletion, 'touch_project_scope', lambda *args, **kwargs: None)
    monkeypatch.setattr(ds, '_data', lambda: gateway)


def test_packed_transport_12005_files_integrity_and_storage_request_counts(monkeypatch):
    import hashlib
    from collections import Counter
    payloads = {f'images/{i:05}.png': i.to_bytes(4, 'big') * 128 for i in range(12005)}
    files = [DatasetUploadFileSpec(path=path, size_bytes=len(data), content_type='image/png',
        sha256=hashlib.sha256(data).hexdigest()) for path, data in payloads.items()]
    plan = ds._directory_pack_plan(files)
    assert plan == ds._directory_pack_plan(reversed(files))
    assert len(plan) == 24
    prefix = ds._directory_upload_prefix('project', 'dataset', 'v1', 'a'*32)
    objects = {}
    calls = Counter()
    for identity, group in plan:
        objects[ds._directory_pack_key(prefix, identity)] = b''.join(payloads[item.path] for item in group)
        calls['staging_put'] += 1
    def read(key, *, max_bytes):
        calls['read'] += 1
        assert len(objects[key]) <= max_bytes
        return objects[key]
    def head(key):
        calls['head'] += 1
        return SimpleNamespace(size_bytes=len(objects[key])) if key in objects else None
    def write(key, data, **_kwargs):
        calls['write'] += 1
        objects[key] = data
    bind_batch_storage(monkeypatch, SimpleNamespace(read=read, head=head, write=write), lambda *_: None)
    monkeypatch.setattr(ds, '_authorized_cas_hashes', lambda *_: frozenset())
    monkeypatch.setattr(ds, '_record_verified_blob', lambda *_: None)
    result = []
    cursor = claims = 0
    while cursor < len(files):
        cursor += operations._process_web_batch(object(), ActorContext(user_id=1001),
            project_id='project', dataset_id='dataset', phase='complete',
            request_data={'version': 'v1', 'session_id': 'a'*32, 'transport': 'packed-v1'},
            files=files, cursor=cursor, result=result)
        claims += 1
    assert claims == 24
    assert calls == {'staging_put': 24, 'read': 24, 'head': 12005, 'write': 12005}
    assert [item['path'] for item in result] == list(payloads)
    assert all(objects[item['object_key']] == payloads[item['path']] for item in result)
    assert sum(map(len, payloads.values())) == 6146560
    print('PACK BENCHMARK', dict(calls), 'claims', claims, 'bytes', 6146560)


def test_packed_transport_rejects_same_size_corruption_and_extra_bytes(monkeypatch):
    import hashlib
    files = [DatasetUploadFileSpec(path='a.png', size_bytes=1, content_type='image/png', sha256=hashlib.sha256(b'a').hexdigest()),
        DatasetUploadFileSpec(path='b.png', size_bytes=1, content_type='image/png', sha256=hashlib.sha256(b'b').hexdigest())]
    identity, group = ds._directory_pack_plan(files)[0]
    for data in (b'ac', b'abc', b'a'):
        monkeypatch.setattr(ds, '_sdk_storage', lambda _: SimpleNamespace(read=lambda *_a, **_k: data))
        with pytest.raises(ValidationError):
            ds._read_directory_pack(object(), prefix='safe', identity=identity, group=group)
    monkeypatch.setattr(ds, '_sdk_storage', lambda _: SimpleNamespace(read=lambda *_a, **_k: b'ab'))
    assert ds._read_directory_pack(object(), prefix='safe', identity=identity, group=group) == {'a.png': b'a', 'b.png': b'b'}


def test_pack_plan_mixed_zero_large_missing_hash_and_cached():
    import hashlib
    files = [DatasetUploadFileSpec(path='a.empty', size_bytes=0, content_type='application/octet-stream',sha256=hashlib.sha256(b'').hexdigest()),
        DatasetUploadFileSpec(path='b.large', size_bytes=8*1024**2, content_type='application/octet-stream',sha256='b'*64),
        DatasetUploadFileSpec(path='c.png', size_bytes=2, content_type='image/png',sha256='c'*64),
        DatasetUploadFileSpec(path='d.legacy', size_bytes=1, content_type='application/octet-stream',sha256='')]
    ticket = ds._directory_pack_ticket(files, [{'path': item.path,'skip_upload': item.path == 'a.empty'} for item in files])
    assert [(item['paths'], item['size_bytes'], item['upload_required']) for item in ticket] == [(['a.empty'],0,False),(['c.png'],2,True)]


def test_compare_legacy_and_packed_real_local_file_io(tmp_path, monkeypatch):
    import hashlib
    import time
    from collections import Counter
    payloads = {f'images/{i:05}.png': i.to_bytes(4, 'big') * 128 for i in range(12005)}
    files = [DatasetUploadFileSpec(path=path, size_bytes=len(data), content_type='image/png',
        sha256=hashlib.sha256(data).hexdigest()) for path, data in payloads.items()]
    plan = ds._directory_pack_plan(files)
    prefix = ds._directory_upload_prefix('project', 'dataset', 'v1', 'a'*32)
    results = {}
    for packed in (False, True):
        root = tmp_path / str(packed); root.mkdir()
        calls = Counter()
        def location(key):
            return root / hashlib.sha256(key.encode()).hexdigest()
        def stage(key, data):
            calls['staging_put'] += 1
            location(key).write_bytes(data)
        if packed:
            for identity, group in plan:
                stage(ds._directory_pack_key(prefix, identity), b''.join(payloads[item.path] for item in group))
        else:
            for item in files:
                stage(ds._directory_chunk_key(prefix, item.path, 0), payloads[item.path])
        def read(key, *, max_bytes):
            calls['read'] += 1
            with location(key).open('rb') as f:
                return f.read(max_bytes+1)
        def head(key):
            calls['head'] += 1
            try:
                return SimpleNamespace(size_bytes=location(key).stat().st_size)
            except FileNotFoundError:
                return None
        def write(key, data, **kwargs):
            calls['write'] += 1
            location(key).write_bytes(data)
        def compose(destination_key, sources, **kwargs):
            calls['compose'] += 1
            write_data = b''.join(location(src['key']).read_bytes() for src in sources)
            location(destination_key).write_bytes(write_data)
        def sha256(key):
            calls['sha256'] += 1
            return hashlib.sha256(location(key).read_bytes()).hexdigest()
        def delete(key):
            calls['delete'] += 1
            location(key).unlink(missing_ok=True)
        def grant(*_):
            calls['grant'] += 1
        bind_batch_storage(monkeypatch, SimpleNamespace(head=head, read=read, write=write, compose=compose, sha256=sha256, delete=delete), grant)
        monkeypatch.setattr(ds, '_authorized_cas_hashes', lambda *_: frozenset())
        monkeypatch.setattr(ds, '_record_verified_blob', grant)
        cursor, claims, manifest = 0, 0, []
        start = time.monotonic()
        while cursor < len(files):
            cursor += operations._process_web_batch(object(), ActorContext(user_id=1001),
                project_id='project', dataset_id='dataset', phase='complete',
                request_data={'version':'v1', 'session_id':'a'*32, 'transport':'packed-v1' if packed else ''},
                files=files, cursor=cursor, result=manifest)
            claims += 1
        if packed:
            for identity, _ in plan:
                delete(ds._directory_pack_key(prefix, identity))
        elapsed = time.monotonic() - start
        results[packed] = manifest
        print('PACK LOCAL FILE IO', 'packed' if packed else 'legacy', 'seconds', round(elapsed, 3), 'claims', claims, 'requests', dict(calls))
        assert calls['grant'] == 12005 and len(manifest) == 12005
        assert all(location(item['object_key']).read_bytes() == payloads[item['path']] for item in manifest)
    assert results[False] == results[True]


def test_pack_resumes_only_byte_verified_previous_transfers(upload, monkeypatch):
    import hashlib
    payloads = {f'images/{i:04}.png': i.to_bytes(8,'big') for i in range(513)}
    upload.files = [DatasetUploadFileSpec(path=path, size_bytes=len(data), content_type='image/png',
        sha256=hashlib.sha256(data).hexdigest()) for path,data in payloads.items()]
    objects, signs, reads = {}, [], []
    def head(key):
        return SimpleNamespace(size_bytes=len(objects[key])) if key in objects else None
    def read(key, *, max_bytes):
        reads.append((key, max_bytes))
        assert len(objects[key]) <= max_bytes
        return objects[key]
    def sign(requests, **kwargs):
        signs.extend(requests)
        return [SimpleNamespace(url='https://storage.example.test/scoped', expires_at=1800000000)]
    monkeypatch.setattr(ds, '_sdk_storage', lambda _: SimpleNamespace(head=head, read=read, presigned_put_many=sign))
    pending = start(upload)
    while pending['state'] != 'completed':
        pending = operations.worker({'operation_id': pending['operation_id']})
        assert pending['state'] != 'failed'
    ticket = pending['result']
    first, second = ticket['packs']
    params = dict(project_id=upload.project_id, dataset_id=upload.dataset_id, version='v1', session_id=ticket['session_id'])
    for pack in (first, second):
        assert 'presigned_put_url' in operations.prepare_pack(upload.actor, pack_id=pack['id'], **params)
    assert reads == [] and len(signs) == 2
    objects[signs[0]['key']] = b''.join(payloads[path] for path in first['paths'])
    objects[signs[1]['key']] = b'X' * second['size_bytes']
    assert operations.prepare_pack(upload.actor, pack_id=first['id'], **params) == {'id':first['id'],'size_bytes':first['size_bytes'],'skip_upload':True}
    assert 'presigned_put_url' in operations.prepare_pack(upload.actor, pack_id=second['id'], **params)
    assert len(signs) == 3 and len(reads) == 2
    assert signs[-1]['key'] == signs[1]['key']
    # Zero-length pack takes a one-byte bounded read but requires exact empty contents.
    upload.files = [DatasetUploadFileSpec(path=f'empty/{i}', size_bytes=0,
        content_type='application/octet-stream', sha256=hashlib.sha256(b'').hexdigest()) for i in range(17)]
    pending = start(upload)
    while pending['state'] != 'completed':
        pending = operations.worker({'operation_id': pending['operation_id']})
        assert pending['state'] != 'failed'
    empty = pending['result']['packs'][0]
    params['session_id'] = pending['result']['session_id']
    assert empty['size_bytes'] == 0
    assert 'presigned_put_url' in operations.prepare_pack(upload.actor, pack_id=empty['id'], **params)
    assert signs[-1]['max_size_bytes'] == 1
    objects[signs[-1]['key']] = b''
    assert operations.prepare_pack(upload.actor, pack_id=empty['id'], **params)['skip_upload'] is True
    assert reads[-1][1] == 1


def test_packed_transport_never_grants_corrupt_existing_cas(monkeypatch):
    import hashlib
    item = DatasetUploadFileSpec(path='sample.png', size_bytes=3, content_type='image/png', sha256=hashlib.sha256(b'abc').hexdigest())
    grants = []
    writes = []
    monkeypatch.setattr(ds, '_record_verified_blob', lambda *args: grants.append(args))
    storage = SimpleNamespace(head=lambda _: SimpleNamespace(size_bytes=3),
        sha256=lambda _: hashlib.sha256(b'bad').hexdigest(), write=lambda *a,**k: writes.append(a))
    monkeypatch.setattr(ds, '_sdk_storage', lambda _: storage)
    bind_batch_storage(monkeypatch, storage, lambda *args: grants.append(args))
    with pytest.raises(ValidationError, match='已有文件对象内容不匹配'):
        ds._materialize_packed_file(object(), item, project_id='project', data=b'abc')
    assert grants == writes == []
    storage.sha256 = lambda _: item.sha256
    result = ds._materialize_packed_file(object(), item, project_id='project', data=b'abc')
    assert result['blob_hash'] == item.sha256 and len(grants) == 1 and not writes


def test_batch_index_preserves_identical_legacy_idempotency_keys(upload):
    version = ds.create_dataset_version(upload.actor, dataset_id=upload.dataset_id, version='v1',
        content_hash='f'*64, total_size_bytes=8)
    model = F.get_model('DatasetFile')
    old = model.objects.create(version_id=version.id, path='legacy.png', blob_hash='a'*64,
        size_bytes=3, mime_type='image/png', idempotency_key='historical-index-key')
    entries = [{'path':'legacy.png','blob_hash':'a'*64,'size_bytes':3,'mime_type':'image/png'},
        {'path':'new.png','blob_hash':'b'*64,'size_bytes':5,'mime_type':'image/png'}]
    assert ds._batch_upsert_files(version.id, entries)==2
    assert ds._batch_upsert_files(version.id, entries)==2
    assert model.objects.get(id=old.id).idempotency_key=='historical-index-key'
    assert model.objects.filter(version_id=version.id).count()==2
    with pytest.raises(ValidationError, match='重复路径'):
        ds._batch_upsert_files(version.id,[entries[0],{**entries[0],'blob_hash':'c'*64}])
    assert model.objects.get(id=old.id).blob_hash=='a'*64


def test_batch_rebuild_preserves_legacy_blob_grant_identity(upload, monkeypatch):
    import hashlib
    a=DatasetUploadFileSpec(path='a.png',size_bytes=1,content_type='image/png',sha256=hashlib.sha256(b'a').hexdigest())
    b=DatasetUploadFileSpec(path='b.png',size_bytes=1,content_type='image/png',sha256=hashlib.sha256(b'b').hexdigest())
    model=F.get_model('DatasetBlobGrant')
    old=model.objects.create(project_id=upload.project_id,blob_hash=a.sha256,size_bytes=1,idempotency_key='historical-blob-key')
    stored={}
    def write_many(entries):
        for key,data,digest in entries:
            assert hashlib.sha256(data).hexdigest()==digest
            stored[key]=data
    monkeypatch.setattr(ds,'_sdk_storage',lambda _:SimpleNamespace(write_verified_many=write_many))
    ds._flush_packed_files(upload.plugin,upload.project_id,[(a,b'a'),(b,b'b')],authorized_hashes=frozenset({a.sha256}))
    assert stored=={ds._cas_object_key(a.sha256):b'a',ds._cas_object_key(b.sha256):b'b'}
    assert model.objects.get(id=old.id).idempotency_key=='historical-blob-key'
    assert model.objects.filter(project_id=upload.project_id).count()==2


def test_packed_batch_failure_does_not_publish_cursor_or_grants(upload, monkeypatch):
    import hashlib
    upload.files=[DatasetUploadFileSpec(path=f'images/{i:03}.png',size_bytes=1,content_type='image/png',
        sha256=hashlib.sha256(bytes([i])).hexdigest()) for i in range(65)]
    objects={}; signed=[]; fail=True
    def head(key):return SimpleNamespace(size_bytes=len(objects[key])) if key in objects else None
    def sign(requests,**kwargs):
        signed.extend(requests)
        return [SimpleNamespace(url='https://storage.example.test/object',expires_at=1800000000)]
    def write_many(entries):
        for i,(key,data,digest) in enumerate(entries):
            assert hashlib.sha256(data).hexdigest()==digest
            if key in objects:assert objects[key]==data
            else:objects[key]=data
            if fail and i==1:raise RuntimeError('simulated partial storage failure')
    storage=SimpleNamespace(head=head,presigned_put_many=sign,read=lambda key,**_:objects[key],
        write=lambda key,data,**_:objects.__setitem__(key,data),delete=lambda key:objects.pop(key,None),write_verified_many=write_many)
    monkeypatch.setattr(ds,'_sdk_storage',lambda _:storage)
    state=start(upload)
    while state['state']!='completed':state=operations.worker({'operation_id':state['operation_id']})
    ticket=state['result']; pack=ticket['packs'][0]
    operations.prepare_pack(upload.actor,project_id=upload.project_id,dataset_id=upload.dataset_id,version='v1',session_id=ticket['session_id'],pack_id=pack['id'])
    objects[signed[0]['key']]=bytes(range(65))
    op=start(upload,'complete',session_id=ticket['session_id'],transport='packed-v1')
    state=operations.worker({'operation_id':op['operation_id']})
    assert state['state']=='failed' and state['processed_files']==0 and state['result'] is None
    assert signed[0]['key'] in objects
    assert F.get_model('DatasetBlobGrant').objects.filter(project_id=upload.project_id).count()==0
    fail=False
    retry=start(upload,'complete',session_id=ticket['session_id'],transport='packed-v1')
    while retry['state']!='completed':
        retry=operations.worker({'operation_id':retry['operation_id']});assert retry['state']!='failed'
    assert retry['processed_files']==65 and F.get_model('DatasetBlobGrant').objects.filter(project_id=upload.project_id).count()==65
    assert signed[0]['key'] not in objects


def test_legacy_pending_session_resumes_existing_cursor_and_staging(upload, monkeypatch):
    import hashlib, json
    upload.files=[DatasetUploadFileSpec(path=f'old/{i:03}.png',size_bytes=1,content_type='image/png',
        sha256=hashlib.sha256(bytes([i])).hexdigest()) for i in range(70)]
    session=ds._directory_session_id(project_id=upload.project_id,dataset_id=upload.dataset_id,version='v1',files=upload.files)
    prefix=ds._directory_upload_prefix(upload.project_id,upload.dataset_id,'v1',session)
    objects={ds._directory_chunk_key(prefix,item.path,0):bytes([i]) for i,item in enumerate(upload.files)}
    def head(key):return SimpleNamespace(size_bytes=len(objects[key])) if key in objects else None
    def compose(key,sources,**kwargs):objects[key]=b''.join(objects[src['key']] for src in sources)
    storage=SimpleNamespace(head=head,compose=compose,sha256=lambda key:hashlib.sha256(objects[key]).hexdigest(),
        write=lambda key,data,**_:objects.__setitem__(key,data),delete=lambda key:objects.pop(key,None))
    monkeypatch.setattr(ds,'_sdk_storage',lambda _:storage)
    # A previous worker already durably published 64 legacy entries; recreate the
    # persisted pre-upgrade row shape, which has no transport or new batch fields.
    previous=[ds._materialize_directory_file(upload.plugin,item,project_id=upload.project_id,
        dataset_id=upload.dataset_id,version='v1',prefix=prefix,cas_verified=False) for item in upload.files[:64]]
    op=start(upload,'complete',session_id=session)
    row=operations._get(op['operation_id'])
    assert 'transport' not in row.fields['request_json']
    operations._repo().update(row.key,UpdateRecord({'processed_files':64,'result_json':previous}),expected_version=row.version)
    result=operations.worker({'operation_id':op['operation_id']})
    assert result['state']=='completed' and result['processed_files']==70
    manifest=json.loads(objects[result['result']['manifest_object_key']])
    assert manifest['files'][:64]==previous and len(manifest['files'])==70
    assert all(hashlib.sha256(objects[entry['object_key']]).hexdigest()==entry['blob_hash'] for entry in manifest['files'])
    assert all(not key.startswith(prefix) for key in objects)
    assert F.get_model('DatasetBlobGrant').objects.filter(project_id=upload.project_id).count()==70


def test_legacy_single_file_multichunk_retry_preserves_exact_bytes(upload, monkeypatch):
    import hashlib,json
    data=b'x'*ds._DIRECTORY_UPLOAD_CHUNK_SIZE+b'trailing-chunk'
    item=DatasetUploadFileSpec(path='old.bin',size_bytes=len(data),content_type='application/octet-stream',sha256=hashlib.sha256(data).hexdigest())
    objects={};signed=[]
    def head(key):return SimpleNamespace(size_bytes=len(objects[key])) if key in objects else None
    def compose(key,sources,**kwargs):objects[key]=b''.join(objects[src['key']] for src in sources)
    def sign(requests,**kwargs):
        signed.extend(requests)
        return [SimpleNamespace(url='https://storage.example.test/old',expires_at=1800000000) for _ in requests]
    storage=SimpleNamespace(head=head,compose=compose,sha256=lambda key:hashlib.sha256(objects[key]).hexdigest(),
        write=lambda key,data,**_:objects.__setitem__(key,data),delete=lambda key:objects.pop(key,None),presigned_put_many=sign)
    monkeypatch.setattr(ds,'_sdk_storage',lambda _:storage)
    ticket=ds.prepare_directory_upload(upload.actor,project_id=upload.project_id,dataset_id=upload.dataset_id,version='v1',files=[item])
    session=ticket['session_id'];prefix=ds._directory_upload_prefix(upload.project_id,upload.dataset_id,'v1',session)
    objects[ds._directory_chunk_key(prefix,item.path,0)]=data[:ds._DIRECTORY_UPLOAD_CHUNK_SIZE]
    result=ds.prepare_directory_file_upload(upload.actor,project_id=upload.project_id,dataset_id=upload.dataset_id,
        version='v1',session_id=session,path=item.path,size_bytes=item.size_bytes,content_type=item.content_type)
    assert len(result['chunks'])==2 and result['chunks'][0]['skip_upload'] is True
    assert len(signed)==1 and signed[0]['max_size_bytes']==len(data)-ds._DIRECTORY_UPLOAD_CHUNK_SIZE
    objects[signed[0]['key']]=data[ds._DIRECTORY_UPLOAD_CHUNK_SIZE:]
    receipt=ds.complete_directory_upload(upload.actor,project_id=upload.project_id,dataset_id=upload.dataset_id,
        version='v1',session_id=session,files=[item])
    manifest=json.loads(objects[receipt['manifest_object_key']]);entry=manifest['files'][0]
    assert entry['blob_hash']==item.sha256 and objects[entry['object_key']]==data
    assert not any(key.startswith(prefix) for key in objects)


def test_large_running_progress_sql_projection(upload, monkeypatch):
    """真实仓储 SQL 进度查询不选择 12,005 文件清单和部分结果。"""
    import time
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    upload.files = [DatasetUploadFileSpec(path=f"images/{index}.png", size_bytes=512,
                    content_type="image/png", sha256=f"{index:064x}") for index in range(12_005)]
    pending = start(upload)
    model = F.get_model("DatasetUploadOperation")
    model.objects.filter(id=pending["operation_id"]).update(state="running", processed_files=1024,
        result_json=[{"path": item.path, "sha256": item.sha256} for item in upload.files[:1024]])
    with CaptureQueriesContext(connection) as captured:
        before = time.perf_counter()
        result = operations.read(upload.actor, project_id=upload.project_id,
            dataset_id=upload.dataset_id, operation_id=pending["operation_id"])
        elapsed_ms = (time.perf_counter() - before) * 1000
    queries = [entry["sql"].lower() for entry in captured if "dataset_upload_operation" in entry["sql"].lower()]
    assert len(queries) == 1, queries
    assert "total_files" in queries[0] and "request_json" not in queries[0] and "result_json" not in queries[0]
    assert result["processed_files"] == 1024 and result["total_files"] == 12005 and result["result"] is None
    print(f"12005 files progress projection: {elapsed_ms:.3f} ms; operation SQL count={len(queries)}")
    with CaptureQueriesContext(connection) as captured:
        baseline_start = time.perf_counter()
        assert operations._public(operations._get(pending["operation_id"])) == result
        full_ms = (time.perf_counter() - baseline_start) * 1000
    queries = [entry["sql"].lower() for entry in captured if "dataset_upload_operation" in entry["sql"].lower()]
    assert len(queries) == 1 and "request_json" in queries[0] and "result_json" in queries[0]
    print(f"12005 files full-read comparison: {full_ms:.3f} ms")


def test_legacy_row_progress_read_only_then_worker_backfills_total(upload, monkeypatch):
    """旧操作进度兼容，GET 不写入总数，合法 worker claim 正常补齐。"""
    pending = start(upload)
    model = F.get_model("DatasetUploadOperation")
    model.objects.filter(id=pending["operation_id"]).update(total_files=None)
    before = model.objects.get(id=pending["operation_id"])
    result = operations.read(upload.actor, project_id=upload.project_id,
        dataset_id=upload.dataset_id, operation_id=pending["operation_id"])
    assert result["total_files"] == len(upload.files)
    after = model.objects.get(id=pending["operation_id"])
    assert after.total_files is None and after.row_version == before.row_version
    monkeypatch.setattr(ds, "_cas_hit_for_file", lambda *_args, **_kwargs: False)
    state = operations.worker({"operation_id": pending["operation_id"]})
    assert state["state"] == "completed"
    assert model.objects.get(id=pending["operation_id"]).total_files == len(upload.files)
    assert operations.read(upload.actor, project_id=upload.project_id, dataset_id=upload.dataset_id,
                           operation_id=pending["operation_id"])["result"] == state["result"]
