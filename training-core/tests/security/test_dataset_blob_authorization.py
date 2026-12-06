import hashlib
import json
import time
from types import SimpleNamespace

import pytest

import training_core_test_factories as F
from backend.dtos import ActorContext, DatasetUploadFileSpec
from backend.exceptions import ValidationError
from backend.services import dataset as ds

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def blobs(monkeypatch):
    plugin = F.bind_declared_worker_plugin(monkeypatch)
    actor = ActorContext(user_id=1001)
    own = F.make_project(owner_user_id=actor.user_id, pool_total='100')
    other = F.make_project(owner_user_id=1002, pool_total='100')
    target = ds.reserve_dataset(actor, project_id=str(own.id), name='target')
    digest = hashlib.sha256(b'private-image').hexdigest()
    item = DatasetUploadFileSpec(path='image.png', size_bytes=13, content_type='image/png', sha256=digest)
    victim = ds.create_dataset(ActorContext(user_id=1002), project_id=str(other.id),
        name='private', version='v1', content_hash='e' * 64)
    ds._batch_upsert_files(victim.id, [{'path': item.path, 'blob_hash': digest, 'size_bytes': 13}])
    storage = SimpleNamespace(head=lambda key: SimpleNamespace(size_bytes=13) if key == ds._cas_object_key(digest) else None)
    monkeypatch.setattr(ds, '_sdk_storage', lambda _: storage)
    monkeypatch.setattr(ds, '_resolve_storage_plugin', lambda: plugin)
    return SimpleNamespace(plugin=plugin, actor=actor, project_id=str(own.id), dataset_id=target['id'], item=item)


def test_foreign_hash_is_not_an_upload_credential(blobs):
    prepared = ds.prepare_directory_upload(blobs.actor, project_id=blobs.project_id,
        dataset_id=blobs.dataset_id, version='v1', files=[blobs.item])
    assert prepared['files'][0]['skip_upload'] is False
    assert prepared['files'][0]['dedupe_object_key'] == ''
    with pytest.raises(ValidationError, match='缺少上传分块'):
        ds.complete_directory_upload(blobs.actor, project_id=blobs.project_id,
            dataset_id=blobs.dataset_id, version='v1', session_id=prepared['session_id'], files=[blobs.item])


def test_same_project_reuses_existing_file(blobs):
    source = ds.create_dataset(blobs.actor, project_id=blobs.project_id,
        name='source', version='v1', content_hash='f' * 64)
    ds._batch_upsert_files(source.id, [{'path': blobs.item.path, 'blob_hash': blobs.item.sha256, 'size_bytes': 13}])
    prepared = ds.prepare_directory_upload(blobs.actor, project_id=blobs.project_id,
        dataset_id=blobs.dataset_id, version='v1', files=[blobs.item])
    assert prepared['files'][0]['skip_upload'] is True


def test_legacy_reuse_filters_project_before_grouping_more_than_500_references(blobs):
    victim = F.get_model('DatasetFile').objects.get(blob_hash=blobs.item.sha256)
    F.get_model('DatasetFile').objects.bulk_create([
        F.get_model('DatasetFile')(version_id=victim.version_id, path=f'private/{index}.png',
            blob_hash=blobs.item.sha256, size_bytes=13) for index in range(700)])
    source = ds.create_dataset(blobs.actor, project_id=blobs.project_id,
        name='legacy-source', version='v1', content_hash='d' * 64)
    F.get_model('DatasetFile').objects.bulk_create([
        F.get_model('DatasetFile')(version_id=source.id, path=f'own/{index}.png',
            blob_hash=blobs.item.sha256, size_bytes=13) for index in range(700)])
    assert not F.get_model('DatasetBlobGrant').objects.filter(project_id=blobs.project_id).exists()
    from django.db import connection
    from django.test.utils import CaptureQueriesContext
    with CaptureQueriesContext(connection) as queries:
        assert ds._authorized_cas_hashes(blobs.project_id, [blobs.item]) == frozenset({blobs.item.sha256})
    assert len(queries) <= 4


def test_client_manifest_cannot_introduce_foreign_blob(blobs):
    target = ds.create_dataset_version(blobs.actor, dataset_id=blobs.dataset_id,
        version='v1', content_hash='a' * 64)
    manifest = {'format': ds._DATASET_MANIFEST_FORMAT, 'project_id': blobs.project_id,
        'dataset_id': blobs.dataset_id, 'version': 'v1', 'files': [
            {'path': blobs.item.path, 'blob_hash': blobs.item.sha256, 'size_bytes': 13}]}
    with pytest.raises(ValidationError):
        ds._index_dataset_manifest_payload(target.id, json.dumps(manifest).encode(), time.time() + 60)
    assert not F.get_model('DatasetFile').objects.filter(version_id=target.id).exists()


def test_verified_upload_recovers_before_version_commit_without_source_chunks(blobs, monkeypatch):
    payload = b'private-image'
    source = ds._directory_chunk_key('prefix', blobs.item.path, 0)
    objects = {source: payload}
    def compose(destination, sources, **_):
        objects[destination] = b''.join(objects[item['key']] for item in sources)
    storage = SimpleNamespace(head=lambda key: SimpleNamespace(size_bytes=len(objects[key])) if key in objects else None,
        compose=compose, sha256=lambda key: hashlib.sha256(objects[key]).hexdigest(),
        delete=lambda key: objects.pop(key, None))
    monkeypatch.setattr(ds, '_sdk_storage', lambda _: storage)
    first = ds._materialize_directory_file(blobs.plugin, blobs.item, project_id=blobs.project_id,
        dataset_id=blobs.dataset_id, version='v1', prefix='prefix')
    assert source not in objects
    assert not F.get_model('DatasetVersion').objects.filter(dataset_id=blobs.dataset_id).exists()
    assert F.get_model('DatasetBlobGrant').objects.filter(project_id=blobs.project_id,
        blob_hash=blobs.item.sha256, size_bytes=13).count() == 1
    second = ds._materialize_directory_file(blobs.plugin, blobs.item, project_id=blobs.project_id,
        dataset_id=blobs.dataset_id, version='v1', prefix='prefix')
    assert first == second
    assert F.get_model('DatasetBlobGrant').objects.filter(project_id=blobs.project_id).count() == 1
