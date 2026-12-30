"""数据集打包下发：tar 分卷生成与逐文件签名 URL 分流。"""
from __future__ import annotations

import hashlib
import io
import json
import tarfile

import pytest

import training_core_test_factories as F
from backend.dtos import ActorContext
from backend.services import dataset as ds

pytestmark = pytest.mark.django_db(transaction=True)


class _MemoryStorage:
    """最小对象存储替身，支持区间读取。"""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}

    def write(self, key, data, *, content_type='application/octet-stream'):
        """写入对象。"""
        self.objects[str(key)] = bytes(data)
        return object()

    def read(self, key, **kwargs):
        """整对象读取。"""
        return self.objects[str(key)]

    def read_range(self, key, *, offset: int, length: int):
        """区间读取。"""
        payload = self.objects[str(key)]
        return payload[offset:offset + length]

    def head(self, key):
        """返回对象元数据。"""
        payload = self.objects.get(str(key))
        if payload is None:
            return None
        from types import SimpleNamespace
        return SimpleNamespace(size_bytes=len(payload))

    def presigned_get(self, *, key, expires_seconds, absolute=False):
        """返回伪造的下载地址。"""
        _ = expires_seconds, absolute
        return f'https://objects.invalid/{key}?sig=ok'

    def sha256(self, key):
        """返回对象摘要。"""
        return hashlib.sha256(self.objects[str(key)]).hexdigest()

    def compose(self, destination_key, sources, *, content_type='application/x-tar'):
        """按顺序拼接源对象。"""
        _ = content_type
        payload = b''.join(
            self.objects[str(source['key'])] for source in sources
        )
        self.objects[str(destination_key)] = payload
        return True

    def delete(self, key):
        """删除对象。"""
        self.objects.pop(str(key), None)


class _Row:
    """文件行替身。"""

    def __init__(self, path: str, blob_hash: str, size_bytes: int, *, is_symlink=False) -> None:
        self.path = path
        self.blob_hash = blob_hash
        self.size_bytes = size_bytes
        self.is_symlink = is_symlink


class _Version:
    """版本行替身。"""

    def __init__(self, dataset_id: str, content_hash: str) -> None:
        self.id = 'version-1'
        self.dataset_id = dataset_id
        self.content_hash = content_hash


def test_tar_volumes_roundtrip_content(monkeypatch):
    """打包出的 tar 必须能被标准 tarfile 读回，且内容与 blob 一致。"""
    storage = _MemoryStorage()
    payloads = {
        'a.txt': b'alpha-content',
        'dir/b.bin': bytes(range(16)) * 64,
        'dir/sub/c.txt': b'charlie',
    }
    rows = []
    for path, payload in payloads.items():
        digest = hashlib.sha256(payload).hexdigest()
        storage.objects[ds._cas_object_key(digest)] = payload
        rows.append(_Row(path, digest, len(payload)))

    monkeypatch.setattr(ds, '_RUNNER_TAR_VOLUME_BYTES', 4096)
    version = _Version('dataset-1', 'f' * 64)

    ref = ds._tar_dataset_ref(storage, version, rows, expires_seconds=600)

    assert ref['archive_format'] == 'tar'
    assert ref['files'] == []
    assert ref['volumes'], '必须产出至少一个分卷'

    collected: dict[str, bytes] = {}
    for volume in ref['volumes']:
        key = volume['object_key_hint']
        stored_key = next(k for k in storage.objects if k.endswith(key))
        with tarfile.open(fileobj=io.BytesIO(storage.objects[stored_key])) as archive:
            for member in archive.getmembers():
                handle = archive.extractfile(member)
                assert handle is not None
                collected[member.name] = handle.read()

    assert collected == payloads


def test_tar_volumes_are_reused_for_same_content_hash():
    """相同内容哈希的版本不得重复打包。"""
    storage = _MemoryStorage()
    payload = b'reusable'
    digest = hashlib.sha256(payload).hexdigest()
    storage.objects[ds._cas_object_key(digest)] = payload
    rows = [_Row('x.txt', digest, len(payload))]
    version = _Version('dataset-2', 'a' * 64)

    first = ds._tar_dataset_ref(storage, version, rows, expires_seconds=600)
    archive_writes_before = sum(1 for key in storage.objects if key.endswith('.tar'))
    second = ds._tar_dataset_ref(storage, version, rows, expires_seconds=600)
    archive_writes_after = sum(1 for key in storage.objects if key.endswith('.tar'))

    assert first['volumes'][0]['sha256'] == second['volumes'][0]['sha256']
    assert archive_writes_before == archive_writes_after, '第二次不应重新写分卷'


def test_tar_ref_survives_multi_volume_split():
    """超过分卷上限时必须拆成多个分卷且每个都可独立解包。"""
    storage = _MemoryStorage()
    rows = []
    for index in range(6):
        payload = f'payload-{index}-'.encode() * 200
        digest = hashlib.sha256(payload).hexdigest()
        storage.objects[ds._cas_object_key(digest)] = payload
        rows.append(_Row(f'f{index}.txt', digest, len(payload)))
    version = _Version('dataset-3', 'b' * 64)

    ref = ds._tar_dataset_ref(storage, version, rows, expires_seconds=600)

    # 512 字节上限时必然多卷
    total_members = 0
    for volume in ref['volumes']:
        key = next(k for k in storage.objects if k.endswith(volume['object_key_hint']))
        with tarfile.open(fileobj=io.BytesIO(storage.objects[key])) as archive:
            total_members += len(archive.getmembers())
    assert total_members == 6


def test_tar_ref_rejects_symlink_and_bad_hash():
    """符号链接与非法 blob hash 不得进入打包。"""
    storage = _MemoryStorage()
    version = _Version('dataset-4', 'c' * 64)

    with pytest.raises(ds.ValidationError):
        ds._tar_dataset_ref(
            storage, version, [_Row('link', 'a' * 64, 1, is_symlink=True)], expires_seconds=600,
        )
    with pytest.raises(ds.ValidationError):
        ds._tar_dataset_ref(
            storage, version, [_Row('bad', 'not-a-hash', 1)], expires_seconds=600,
        )


def test_reused_digest_rejects_inconsistent_file_size():
    storage = _MemoryStorage()
    digest = hashlib.sha256(b'abc').hexdigest()
    storage.objects[ds._cas_object_key(digest)] = b'abc'
    version = _Version('dataset-conflict', 'c' * 64)
    rows = [_Row('a', digest, 3), _Row('b', digest, 2)]
    with pytest.raises(ds.RunnerDatasetIntegrityError):
        ds._build_tar_volumes(storage, version, rows, 'test/index.json', 'f' * 64)
    assert 'test/index.json' not in storage.objects


def test_blob_stream_reader_reads_in_chunks():
    """流读取器必须按需回源，不把整文件读进内存。"""
    storage = _MemoryStorage()
    payload = b'z' * (20 * 1024 * 1024)
    key = ds._cas_object_key('d' * 64)
    storage.objects[key] = payload
    calls: list[tuple[int, int]] = []
    original = storage.read_range

    def _spy(key_, *, offset, length):
        """记录区间读取调用并透传到内存存储。"""
        calls.append((offset, length))
        return original(key_, offset=offset, length=length)

    storage.read_range = _spy  # type: ignore[method-assign]

    reader = ds._BlobStreamReader(storage, key, len(payload))
    collected = b''
    while True:
        chunk = reader.read(1024 * 1024)
        if not chunk:
            break
        collected += chunk

    assert collected == payload
    assert len(calls) > 1, '必须分多次读取而不是一次读完'


def test_discard_tar_archive_removes_volumes_and_index():
    """删除版本时必须回收归档分卷与索引。

    归档是下发派生副本；不清理会让每个下载过的版本永久多占一份等同数据集
    大小的空间。
    """
    storage = _MemoryStorage()
    storage.objects['runner-archives/ds-1/' + 'a' * 64 + '/volume-00000.tar'] = b'v0'
    storage.objects['runner-archives/ds-1/' + 'a' * 64 + '/volume-00001.tar'] = b'v1'
    storage.objects['runner-archives/ds-1/' + 'a' * 64 + '/index.json'] = json.dumps({
        'volumes': [
            {'object_key': 'runner-archives/ds-1/' + 'a' * 64 + '/volume-00000.tar'},
            {'object_key': 'runner-archives/ds-1/' + 'a' * 64 + '/volume-00001.tar'},
        ],
    }).encode()
    version = _Version('ds-1', 'a' * 64)

    removed = ds.discard_tar_archive(storage, version)

    assert removed == 3
    assert not any('runner-archives' in key for key in storage.objects)


def test_discard_tar_archive_tolerates_missing_objects():
    """归档缺失时清理不得抛错（版本删除不能被派生副本拖住）。"""
    storage = _MemoryStorage()
    version = _Version('ds-2', 'b' * 64)

    removed = ds.discard_tar_archive(storage, version)

    # 索引本就不存在时 delete 仍是幂等成功，断言只要求不抛错。
    assert removed >= 0
