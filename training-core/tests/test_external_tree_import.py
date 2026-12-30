"""外部数据集树导入测试，覆盖租约签发、回执校验、派生条目物化与 GC 回收。"""
from __future__ import annotations

import hashlib
import json
import base64
import uuid
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from backend.dtos import ExternalTreeImportStart
from backend.services import external_tree_import as service
from backend.services.external_tree_import import normalize_import_entries
from training_core_manifest_utils import effective_manifest

import training_core_test_factories as F


@pytest.fixture(autouse=True)
def _declared_plugin(monkeypatch):
    """绑定已声明插件，并接入真实的外部归档结果验签适配器。

    Args:
        monkeypatch: pytest 的补丁夹具，用于在测试结束后自动还原改动。

    Returns:
        已绑定 SDK 上下文并挂载验签能力的插件对象。
    """
    from src.apps.plugin.ports.external_archive_import import ExternalArchiveResultVerification
    plugin = F.bind_declared_worker_plugin(monkeypatch)
    monkeypatch.setattr(plugin, 'host_verify_external_archive_result',
        lambda **kwargs: _proof_adapter().verify_result(ExternalArchiveResultVerification(
            target_plugin_id='training-core', **kwargs)), raising=False)
    return plugin


def _proof_adapter():
    """构造使用固定测试密钥的外部归档导入端口适配器。

    Returns:
        ExternalArchiveImportPortAdapter: 用于编解码结果回执的适配器实例。
    """
    from src.apps.plugin.core.external_archive_import_adapter import ExternalArchiveImportPortAdapter
    return ExternalArchiveImportPortAdapter(downloader=None, storage=None,
        signing_key=b'external-import-test-proof-key', clock=time.time)


def _attest(payload):
    """为导入载荷附加与租约绑定的合法结果回执。

    Args:
        payload: 含 lease_id、entries 与 created_blob_hashes 的导入载荷。

    Returns:
        dict: 追加 original_entries 与签名 receipt 后的载荷副本。
    """
    lease = F.get_model('DatasetExternalImportLease').objects.get(id=payload['lease_id'])
    originals = normalize_import_entries(payload['entries'])
    def digest(value):
        """对任意可 JSON 序列化的值计算规范化摘要。"""
        return hashlib.sha256(json.dumps(value, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()
    proof = {'purpose': 'external-archive-result-v1', 'lease_id': str(lease.id),
        'caller_plugin_id': lease.caller_plugin_id, 'target_plugin_id': 'training-core',
        'project_id': str(lease.project_id), 'expires_at': int(lease.expires_at.timestamp()),
        'entries_digest': digest([[item.path, item.blob_hash, item.size_bytes, item.object_key] for item in originals]),
        'created_hashes_digest': digest(sorted(set(payload.get('created_blob_hashes') or ())))}
    return {**payload, 'original_entries': payload['entries'],
        'receipt': _proof_adapter()._result_codec.encode(proof)}


def test_external_tree_import_models_are_declared():
    """清单声明了租约与 blob 引用模型，且关键字段的唯一性与主键约束正确。"""
    models = {
        item["name"]: item
        for item in effective_manifest().get("database_models") or []
    }

    assert "DatasetExternalImportLease" in models
    assert "DatasetBlobReference" in models
    assert models["DatasetExternalImportLease"]["fields"]["lease_token_hash"]["unique"] is True
    assert models["DatasetBlobReference"]["fields"]["blob_hash"]["primary_key"] is True


def test_external_tree_import_plugin_apis_and_contract_are_declared():
    """清单声明了四个导入插件 API，且 JSON Schema 契约的操作集合一致。"""
    manifest = effective_manifest()
    api_names = {item["name"] for item in manifest.get("plugin_apis") or []}
    assert {
        "training.dataset.external_tree_import.inspect",
        "training.dataset.external_tree_import.start",
        "training.dataset.external_tree_import.finalize",
        "training.dataset.external_tree_import.abort",
    }.issubset(api_names)
    contract_path = (
        Path(__file__).resolve().parents[1]
        / "contracts/plugin-api/training-external-tree-import.schema.json"
    )
    contract = json.loads(contract_path.read_text(encoding="utf-8"))
    assert contract["$schema"] == "https://json-schema.org/draft/2020-12/schema"
    assert set(contract["operations"]) == {
        "training.dataset.external_tree_import.inspect",
        "training.dataset.external_tree_import.source",
        "training.dataset.external_tree_import.start",
        "training.dataset.external_tree_import.finalize",
        "training.dataset.external_tree_import.abort",
    }


def test_external_tree_import_start_is_strict_and_frozen():
    """导入启动请求为冻结 DTO，构造后不可再修改字段。"""
    request = ExternalTreeImportStart(
        project_id="11111111-1111-1111-1111-111111111111",
        dataset_name="external-cars",
        version="v1",
        caller_plugin_id="sample-connector",
        actor_user_id=801,
        source_uri="external://connection/1/task/2",
    )

    with pytest.raises(Exception):
        request.dataset_name = "mutated"


def test_normalize_import_entries_rejects_duplicate_and_unsafe_paths():
    """条目归一化拒绝重复路径与含回溯的非法路径。"""
    valid = {
        "path": "labels/train/a.txt",
        "sha256": "a" * 64,
        "size_bytes": 10,
        "object_key": "plugin/training-core/cas/aa/" + "a" * 64,
    }

    with pytest.raises(ValueError, match="duplicate_import_path"):
        normalize_import_entries((valid, dict(valid)))

    with pytest.raises(ValueError, match="unsafe_import_path"):
        normalize_import_entries((dict(valid, path="../escape.txt"),))


def test_materialize_derived_text_entry_appends_inside_training_core_cas():
    """派生条目在源文本后追加内容，并写入 training-core 自己的 CAS 前缀。"""
    source = b"path: ./\ntrain: train.txt\nnames:\n  0: road-sign\n"
    source_hash = hashlib.sha256(source).hexdigest()

    class _StoragePlugin:
        """替身存储插件：只放行源对象的 CAS 读取并记录写入。"""

        def __init__(self):
            """初始化写入记录列表。"""
            self.writes = []

        def host_storage_read(self, key, **_kwargs):
            """断言只读取指定源对象并返回其原始字节。"""
            assert key == f"cas/{source_hash[:2]}/{source_hash}"
            return source

        def host_storage_head(self, _key):
            """始终返回 None，表示目标对象尚不存在。"""
            return None

        def host_storage_write(self, key, data, **kwargs):
            """记录一次对象写入的键、内容与元数据。"""
            self.writes.append((key, bytes(data), kwargs))

    plugin = _StoragePlugin()
    entries, created = service.materialize_derived_import_entries(({
        "path": "data.yaml",
        "source_sha256": source_hash,
        "source_object_key": f"plugin/training-core/cas/{source_hash[:2]}/{source_hash}",
        "append_text_base64": base64.b64encode(b"val: train.txt\n").decode("ascii"),
        "mime_type": "text/yaml",
    },), plugin=plugin)

    expected = source + b"val: train.txt\n"
    expected_hash = hashlib.sha256(expected).hexdigest()
    assert entries == ({
        "path": "data.yaml",
        "sha256": expected_hash,
        "size_bytes": len(expected),
        "object_key": f"plugin/training-core/cas/{expected_hash[:2]}/{expected_hash}",
        "mime_type": "text/yaml",
    },)
    assert created == (expected_hash,)
    assert plugin.writes == [(
        f"cas/{expected_hash[:2]}/{expected_hash}",
        expected,
        {"content_type": "text/yaml"},
    )]


def test_materialize_derived_text_entry_applies_exact_replacements_before_append():
    """派生条目先执行精确文本替换，再追加内容，顺序不可颠倒。"""
    source = b"names:\n  0: road-sign\npath: .\ntrain: train.txt\n"
    source_hash = hashlib.sha256(source).hexdigest()

    class _StoragePlugin:
        """替身存储插件：只放行源对象的 CAS 读取并记录写入。"""

        def __init__(self):
            """初始化写入记录列表。"""
            self.writes = []

        def host_storage_read(self, key, **_kwargs):
            """断言只读取指定源对象并返回其原始字节。"""
            assert key == f"cas/{source_hash[:2]}/{source_hash}"
            return source

        def host_storage_head(self, _key):
            """始终返回 None，表示目标对象尚不存在。"""
            return None

        def host_storage_write(self, key, data, **kwargs):
            """记录一次对象写入的键、内容与元数据。"""
            self.writes.append((key, bytes(data), kwargs))

    plugin = _StoragePlugin()
    entries, _created = service.materialize_derived_import_entries(({
        "path": "data.yaml",
        "source_sha256": source_hash,
        "source_object_key": f"plugin/training-core/cas/{source_hash[:2]}/{source_hash}",
        "text_replacements": [{
            "old_text_base64": base64.b64encode(b"path: .\n").decode("ascii"),
            "new_text_base64": base64.b64encode(b"").decode("ascii"),
        }],
        "append_text_base64": base64.b64encode(b"val: train.txt\n").decode("ascii"),
        "mime_type": "text/yaml",
    },), plugin=plugin)

    expected = b"names:\n  0: road-sign\ntrain: train.txt\nval: train.txt\n"
    expected_hash = hashlib.sha256(expected).hexdigest()
    assert entries[0]["sha256"] == expected_hash
    assert plugin.writes[0][1] == expected


def test_materialize_derived_text_entry_replaces_exact_declared_count():
    """替换次数与声明的 expected_count 不符时按精确计数校验通过。"""
    source = b"data/images/train/a.jpg\ndata/images/train/b.jpg\n"
    source_hash = hashlib.sha256(source).hexdigest()

    class _StoragePlugin:
        """替身存储插件：无条件返回源内容并记录写入。"""

        def __init__(self):
            """初始化写入记录列表。"""
            self.writes = []

        def host_storage_read(self, _key, **_kwargs):
            """返回源对象的原始字节，不校验键名。"""
            return source

        def host_storage_head(self, _key):
            """始终返回 None，表示目标对象尚不存在。"""
            return None

        def host_storage_write(self, key, data, **kwargs):
            """记录一次对象写入的键、内容与元数据。"""
            self.writes.append((key, bytes(data), kwargs))

    plugin = _StoragePlugin()
    entries, _created = service.materialize_derived_import_entries(({
        "path": "train.txt",
        "source_sha256": source_hash,
        "source_object_key": f"plugin/training-core/cas/{source_hash[:2]}/{source_hash}",
        "text_replacements": [{
            "old_text_base64": base64.b64encode(b"data/images/").decode("ascii"),
            "new_text_base64": base64.b64encode(b"./images/").decode("ascii"),
            "expected_count": 2,
        }],
        "mime_type": "text/plain",
    },), plugin=plugin)

    expected = b"./images/train/a.jpg\n./images/train/b.jpg\n"
    assert entries[0]["sha256"] == hashlib.sha256(expected).hexdigest()
    assert plugin.writes[0][1] == expected


def _entry(path: str, blob_hash: str = "a" * 64, size_bytes: int = 10):
    """构造一条指向 CAS 对象key 的导入条目。

    Args:
        path: 条目在数据集中的相对路径。
        blob_hash: 内容的 SHA-256 十六进制串。
        size_bytes: 内容字节数。

    Returns:
        dict: 含路径、哈希、大小、对象 key 与 MIME 类型的条目字典。
    """
    return {
        "path": path,
        "sha256": blob_hash,
        "size_bytes": size_bytes,
        "object_key": f"plugin/training-core/cas/{blob_hash[:2]}/{blob_hash}",
        "mime_type": "text/plain",
    }


def _content_hash(entries) -> str:
    """按路径排序聚合条目，计算导入内容的整体哈希。

    Args:
        entries: 导入条目序列。

    Returns:
        str: 聚合后的 SHA-256 十六进制串。
    """
    digest = hashlib.sha256()
    for item in sorted(entries, key=lambda row: row["path"]):
        digest.update(item["path"].encode("utf-8"))
        digest.update(b"\0")
        digest.update(item["sha256"].encode("ascii"))
        digest.update(b"\0")
        digest.update(str(item["size_bytes"]).encode("ascii"))
        digest.update(b"\n")
    return digest.hexdigest()


@pytest.mark.django_db(transaction=True)
def test_finalize_creates_one_version_and_deduplicated_blob_refs(monkeypatch):
    """完成导入只建一个版本，blob 引用去重计数，各类伪造回执均被拒。"""
    project = F.make_project(owner_user_id=801, pool_total="10")
    monkeypatch.setattr(service, "_issue_external_archive_lease", lambda **kwargs: {
        "token": "signed-lease-token",
        "lease_id": kwargs["lease_id"],
        "caller_plugin_id": kwargs["caller_plugin_id"],
        "target_plugin_id": "training-core",
        "project_id": kwargs["project_id"],
        "expires_at": kwargs["expires_at"],
    })
    monkeypatch.setattr(
        service,
        "_write_import_manifest",
        lambda **kwargs: f"manifests/external/{kwargs['content_hash']}.json",
    )
    started = service.start_external_tree_import(
        F.actor(801),
        ExternalTreeImportStart(
            project_id=str(project.id),
            dataset_name="external-cars",
            version="v1",
            caller_plugin_id="sample-connector",
            actor_user_id=801,
            source_uri="external://connection/1/task/2",
        ),
    )
    entries = (_entry("data/a.txt"), _entry("data/b.txt"))
    payload = {
        "lease_id": started["lease_id"],
        "content_hash": _content_hash(entries),
        "total_size_bytes": 20,
        "entries": entries,
        "created_blob_hashes": ["a" * 64],
    }

    payload = _attest(payload)
    foreign = _entry('private.txt', 'b' * 64)
    for malicious in (
        {**payload, 'entries': (foreign,), 'total_size_bytes': 10, 'content_hash': _content_hash((foreign,))},
        {**payload, 'original_entries': (foreign,)},
        {**payload, 'receipt': started['lease']},
        {**payload, 'entries': ({'path': 'derived.txt', 'source_sha256': 'b' * 64,
            'source_object_key': foreign['object_key'], 'append_text_base64': 'eA=='},)},
    ):
        with pytest.raises((PermissionError, ValueError, service.ValidationError)):
            service.finalize_external_tree_import(F.actor(801), malicious)
        assert not F.get_model('DatasetVersion').objects.filter(project_id=project.id).exists()
        assert not F.get_model('DatasetFile').objects.exists()
    with pytest.raises((PermissionError, ValueError, service.ValidationError)):
        service.abort_external_tree_import(F.actor(801), started['lease_id'],
            created_blob_hashes=('b' * 64,), original_entries=payload['original_entries'], receipt=payload['receipt'])
    assert F.get_model('DatasetExternalImportLease').objects.get(id=started['lease_id']).status == 'issued'
    first = service.finalize_external_tree_import(F.actor(801), payload)
    second = service.finalize_external_tree_import(F.actor(801), payload)

    DatasetFile = F.get_model("DatasetFile")
    DatasetBlobReference = F.get_model("DatasetBlobReference")
    DatasetVersion = F.get_model("DatasetVersion")
    assert first.id == second.id
    assert DatasetVersion.objects.filter(id=first.id).count() == 1
    assert DatasetFile.objects.filter(version_id=first.id).count() == 2
    assert DatasetBlobReference.objects.get(blob_hash="a" * 64).ref_count == 2


@pytest.mark.django_db(transaction=True)
def test_finalize_rejects_wrong_actor_and_content_hash(monkeypatch):
    """完成导入校验发起用户身份与 content_hash 一致性，不符即拒绝。"""
    project = F.make_project(owner_user_id=802, pool_total="10")
    monkeypatch.setattr(service, "_issue_external_archive_lease", lambda **kwargs: {
        "token": "signed-lease-token",
        "lease_id": kwargs["lease_id"],
        "caller_plugin_id": kwargs["caller_plugin_id"],
        "target_plugin_id": "training-core",
        "project_id": kwargs["project_id"],
        "expires_at": kwargs["expires_at"],
    })
    started = service.start_external_tree_import(
        F.actor(802),
        ExternalTreeImportStart(
            project_id=str(project.id),
            dataset_name="external-cars",
            version="v1",
            caller_plugin_id="sample-connector",
            actor_user_id=802,
            source_uri="external://connection/1/task/2",
        ),
    )
    payload = {
        "lease_id": started["lease_id"],
        "content_hash": "f" * 64,
        "total_size_bytes": 10,
        "entries": (_entry("data/a.txt"),),
        "created_blob_hashes": ["a" * 64],
    }

    payload = _attest(payload)
    with pytest.raises(Exception, match="导入发起用户"):
        service.finalize_external_tree_import(F.actor(803), payload)
    with pytest.raises(Exception, match="content_hash"):
        service.finalize_external_tree_import(F.actor(802), payload)


@pytest.mark.django_db(transaction=True)
def test_delete_version_decrements_blob_refs_and_removes_file_rows(monkeypatch):
    """删除数据集版本时同步删除文件行并把 blob 引用计数减到零。"""
    project = F.make_project(owner_user_id=805, pool_total="10")
    monkeypatch.setattr(service, "_issue_external_archive_lease", lambda **kwargs: {
        "token": f"signed-{kwargs['lease_id']}",
        "lease_id": kwargs["lease_id"],
        "caller_plugin_id": kwargs["caller_plugin_id"],
        "target_plugin_id": "training-core",
        "project_id": kwargs["project_id"],
        "expires_at": kwargs["expires_at"],
    })
    monkeypatch.setattr(
        service,
        "_write_import_manifest",
        lambda **kwargs: f"manifests/external/{kwargs['content_hash']}.json",
    )
    started = service.start_external_tree_import(
        F.actor(805),
        ExternalTreeImportStart(
            project_id=str(project.id),
            dataset_name="external-delete",
            version="v1",
            caller_plugin_id="sample-connector",
            actor_user_id=805,
            source_uri="external://connection/1/task/3",
        ),
    )
    entries = (_entry("data/a.txt"),)
    version = service.finalize_external_tree_import(F.actor(805), _attest({
        "lease_id": started["lease_id"],
        "content_hash": _content_hash(entries),
        "total_size_bytes": 10,
        "entries": entries,
        "created_blob_hashes": ["a" * 64],
    }))
    from backend.services import dataset as dataset_service
    monkeypatch.setattr(
        dataset_service,
        "_gate_decision",
        lambda **kwargs: ("approved", SimpleNamespace(approval_id="approval-1")),
    )
    monkeypatch.setattr(dataset_service, "_enqueue_external_import_gc", lambda hashes: None)

    dataset_service.delete_dataset_version(F.actor(805), version.id)

    DatasetFile = F.get_model("DatasetFile")
    DatasetBlobReference = F.get_model("DatasetBlobReference")
    assert DatasetFile.objects.filter(version_id=version.id).count() == 0
    assert DatasetBlobReference.objects.get(blob_hash="a" * 64).ref_count == 0


@pytest.mark.django_db(transaction=True)
def test_finalize_rolls_back_rows_and_retains_gc_candidates_on_file_conflict(monkeypatch):
    """写文件行冲突时整体回滚，租约转 aborted 并保留待回收的 blob 候选。"""
    project = F.make_project(owner_user_id=806, pool_total="10")
    monkeypatch.setattr(service, "_issue_external_archive_lease", lambda **kwargs: {
        "token": f"signed-{kwargs['lease_id']}",
        "lease_id": kwargs["lease_id"],
        "caller_plugin_id": kwargs["caller_plugin_id"],
        "target_plugin_id": "training-core",
        "project_id": kwargs["project_id"],
        "expires_at": kwargs["expires_at"],
    })
    monkeypatch.setattr(service, "_write_import_manifest", lambda **kwargs: "manifests/external/test.json")
    enqueued = []
    monkeypatch.setattr(service, "_enqueue_gc", enqueued.append)
    started = service.start_external_tree_import(
        F.actor(806),
        ExternalTreeImportStart(
            project_id=str(project.id),
            dataset_name="external-rollback",
            version="v1",
            caller_plugin_id="sample-connector",
            actor_user_id=806,
            source_uri="external://connection/1/task/4",
        ),
    )
    from src.apps.plugin.core.data_repository import PluginDataRepository

    original_create = PluginDataRepository._create

    def fail_dataset_file_create(repository, grant, request):
        """让 DatasetFile 的落库抛错，其余授权照常走原实现。"""
        if grant.name == "DatasetFile":
            raise RuntimeError("file conflict")
        return original_create(repository, grant, request)

    monkeypatch.setattr(PluginDataRepository, "_create", fail_dataset_file_create)
    entries = (_entry("data/a.txt"),)

    with pytest.raises(RuntimeError, match="file conflict"):
        service.finalize_external_tree_import(F.actor(806), _attest({
            "lease_id": started["lease_id"],
            "content_hash": _content_hash(entries),
            "total_size_bytes": 10,
            "entries": entries,
            "created_blob_hashes": ["a" * 64],
        }))

    DatasetVersion = F.get_model("DatasetVersion")
    DatasetBlobReference = F.get_model("DatasetBlobReference")
    Lease = F.get_model("DatasetExternalImportLease")
    lease = Lease.objects.get(id=started["lease_id"])
    assert DatasetVersion.objects.filter(project_id=project.id).count() == 0
    assert DatasetBlobReference.objects.count() == 0
    assert lease.status == "aborted"
    assert lease.candidate_blob_hashes_json == ["a" * 64]
    assert enqueued == [started["lease_id"]]


@pytest.mark.django_db(transaction=True)
def test_gc_retries_only_failed_keys(monkeypatch, _declared_plugin):
    hashes = [f'{i:064x}' for i in range(130)]
    queued, deleted = [], []

    def delete(key):
        if key.endswith(hashes[1]) and len(deleted) == 1:
            raise OSError()
        deleted.append(key.split('/')[-1])

    monkeypatch.setattr(_declared_plugin, 'host_storage_delete', delete, raising=False)
    monkeypatch.setattr(_declared_plugin, 'host_enqueue_task',
                        lambda queue, kind, payload, **kwargs: queued.append(payload), raising=False)
    service.dataset_external_import_gc_handler({'blob_hashes': hashes})
    assert [len(item['blob_hashes']) for item in queued] == [64, 2, 1]
    assert queued[-1] == {'blob_hashes': [hashes[1]], 'retry': 1}
    for item in tuple(queued):
        service.dataset_external_import_gc_handler(item)
    assert sorted(deleted) == hashes
    with pytest.raises(service.ValidationError):
        service.dataset_external_import_gc_handler({'blob_hashes': hashes, 'retry': True})


@pytest.mark.django_db(transaction=True)
def test_gc_never_deletes_blob_still_referenced_by_dataset_file(monkeypatch, _declared_plugin):
    """GC 不删除仍被 DatasetFile 引用的 blob，仅计为保留。"""
    DatasetFile = F.get_model("DatasetFile")
    DatasetFile.objects.create(
        id=uuid.uuid4(),
        version_id=uuid.uuid4(),
        path="data/a.txt",
        blob_hash="a" * 64,
        size_bytes=10,
        mime_type="text/plain",
        is_symlink=False,
        link_target="",
    )
    deleted = []
    monkeypatch.setattr(
        _declared_plugin, "host_storage_delete", deleted.append, raising=False,
    )

    result = service.dataset_external_import_gc_handler({"blob_hashes": ["a" * 64]})

    assert result == {"deleted": 0, "retained": 1}
    assert deleted == []


@pytest.mark.django_db(transaction=True)
def test_gc_deletes_unreferenced_aborted_lease_candidates(monkeypatch, _declared_plugin):
    """已中止且无引用的租约候选 blob 被 GC 删除并清空候选列表。"""
    project = F.make_project(owner_user_id=807, pool_total="10")
    monkeypatch.setattr(service, "_issue_external_archive_lease", lambda **kwargs: {
        "token": f"signed-{kwargs['lease_id']}",
        "lease_id": kwargs["lease_id"],
        "caller_plugin_id": kwargs["caller_plugin_id"],
        "target_plugin_id": "training-core",
        "project_id": kwargs["project_id"],
        "expires_at": kwargs["expires_at"],
    })
    monkeypatch.setattr(service, "_enqueue_gc", lambda _lease_id: None)
    started = service.start_external_tree_import(
        F.actor(807),
        ExternalTreeImportStart(
            project_id=str(project.id),
            dataset_name="external-gc",
            version="v1",
            caller_plugin_id="sample-connector",
            actor_user_id=807,
            source_uri="external://connection/1/task/5",
        ),
    )
    blob_hash = "b" * 64
    from datetime import timedelta
    F.get_model('DatasetExternalImportLease').objects.filter(id=started['lease_id']).update(
        expires_at=service._utcnow() - timedelta(seconds=1))
    proof = _attest({'lease_id': started['lease_id'], 'entries': (_entry('data/b.txt', blob_hash),),
        'created_blob_hashes': [blob_hash]})
    with pytest.raises(service.Conflict, match='已过期'):
        service.finalize_external_tree_import(F.actor(807), {**proof,
            'total_size_bytes': 10, 'content_hash': _content_hash(proof['entries'])})
    service.abort_external_tree_import(
        F.actor(807),
        started["lease_id"],
        caller_plugin_id="sample-connector",
        created_blob_hashes=(blob_hash,),
        original_entries=proof['original_entries'], receipt=proof['receipt'],
    )
    deleted = []
    monkeypatch.setattr(
        _declared_plugin, "host_storage_delete", deleted.append, raising=False,
    )

    result = service.dataset_external_import_gc_handler({"lease_id": started["lease_id"]})

    Lease = F.get_model("DatasetExternalImportLease")
    lease = Lease.objects.get(id=started["lease_id"])
    assert result == {"deleted": 1, "retained": 0}
    assert deleted == [f"cas/{blob_hash[:2]}/{blob_hash}"]
    assert lease.candidate_blob_hashes_json == []

    candidates = [f'{n:064x}' for n in range(65)]
    Lease.objects.filter(pk=lease.pk).update(candidate_blob_hashes_json=candidates)
    queued, attempts = [], []

    def unavailable(key):
        attempts.append(key)
        raise OSError()

    monkeypatch.setattr(_declared_plugin, 'host_storage_delete', unavailable)
    monkeypatch.setattr(_declared_plugin, 'host_enqueue_task',
                        lambda queue, kind, payload, **kwargs: queued.append(payload), raising=False)
    task = {'lease_id': str(lease.pk)}
    for _ in range(7):
        service.dataset_external_import_gc_handler(task)
        task = queued.pop()
    with pytest.raises(service.Conflict, match='回收失败'):
        service.dataset_external_import_gc_handler(task)
    lease.refresh_from_db()
    assert not queued and len(attempts) == 65 * 4
    assert lease.candidate_blob_hashes_json == candidates


@pytest.mark.django_db(transaction=True)
def test_update_external_import_keeps_dataset_branch_and_old_version(monkeypatch):
    """更新导入沿用同一数据集与分支，保留旧版本文件并推进分支头。"""
    project = F.make_project(owner_user_id=801, pool_total="10")
    monkeypatch.setattr(service, "_issue_external_archive_lease", lambda **kwargs: {
        "token": f"signed-lease-token-{kwargs['lease_id']}", "lease_id": kwargs["lease_id"],
        "caller_plugin_id": kwargs["caller_plugin_id"], "target_plugin_id": "training-core",
        "project_id": kwargs["project_id"], "expires_at": kwargs["expires_at"],
    })
    monkeypatch.setattr(service, "_write_import_manifest",
        lambda **kwargs: f"manifests/external/{kwargs['content_hash']}.json")
    monkeypatch.setattr(service, "_enqueue_gc", lambda *args, **kwargs: None)
    actor = F.actor(801)
    common = dict(project_id=str(project.id), dataset_name="external-update",
        caller_plugin_id="training-cvat", actor_user_id=801,
        source_uri="cvat://connection/00000000-0000-0000-0000-000000000123/task/47")

    def complete(version, entries, **target):
        """串起申请租约、构造证明载荷到 finalize 落库的完整流程。"""
        start = service.start_external_tree_import(actor, ExternalTreeImportStart(
            version=version, **common, **target))
        payload = _attest({"lease_id": start["lease_id"], "entries": entries,
            "content_hash": _content_hash(entries), "total_size_bytes": sum(x["size_bytes"] for x in entries),
            "created_blob_hashes": [x["sha256"] for x in entries]})
        return service.finalize_external_tree_import(actor, payload)

    old_entries = (_entry("data/a.txt"),)
    first = complete("v1", old_entries)
    Branch = F.get_model("DatasetBranch")
    branch = Branch.objects.create(dataset_id=first.dataset_id, name="main",
        head_version_id=first.id, created_by_id=801)
    target = dict(target_dataset_id=first.dataset_id, target_branch_id=str(branch.id),
                  source_version_id=first.id)
    assert service._repository().verified_source(service._data(), project_id=str(project.id),
        dataset_id=first.dataset_id, version_id=first.id, source_uri=common["source_uri"],
        caller_plugin_id="training-cvat")
    with pytest.raises(service.Conflict, match="暂无变化"):
        complete("v2", old_entries, **target)
    changed = (_entry("data/a.txt", blob_hash="b" * 64),)
    update = complete("v2", changed, **target)
    assert update.dataset_id == first.dataset_id and update.id != first.id
    assert update.branch_id == str(branch.id) and update.parent_version_id == first.id
    branch.refresh_from_db()
    assert str(branch.head_version_id) == update.id
    assert F.get_model("DatasetVersion").objects.filter(dataset_id=first.dataset_id).count() == 2
    assert F.get_model("DatasetFile").objects.filter(version_id=first.id, blob_hash="a"*64).exists()
    assert F.get_model("DatasetFile").objects.filter(version_id=update.id, blob_hash="b"*64).exists()
    with pytest.raises(service.Conflict, match="最新版本已变化"):
        service.start_external_tree_import(actor, ExternalTreeImportStart(
            version="v3", **common, **target))
    branch.is_locked = True
    branch.save(update_fields=["is_locked"])
    with pytest.raises(service.Conflict, match="锁定"):
        service.start_external_tree_import(actor, ExternalTreeImportStart(
            version="v3", **common, **dict(target, source_version_id=update.id)))


@pytest.mark.django_db(transaction=True)
def test_update_external_import_bootstraps_branch_atomically(monkeypatch):
    """无分支的历史数据集在首次更新时原子地引导出 main 分支。"""
    project = F.make_project(owner_user_id=801, pool_total="10")
    monkeypatch.setattr(service, "_issue_external_archive_lease", lambda **kwargs: {
        "token": f"signed-lease-token-{kwargs['lease_id']}", "lease_id": kwargs["lease_id"],
        "caller_plugin_id": kwargs["caller_plugin_id"], "target_plugin_id": "training-core",
        "project_id": kwargs["project_id"], "expires_at": kwargs["expires_at"],
    })
    monkeypatch.setattr(service, "_write_import_manifest",
        lambda **kwargs: f"manifests/external/{kwargs['content_hash']}.json")
    monkeypatch.setattr(service, "_enqueue_gc", lambda *args, **kwargs: None)
    actor = F.actor(801)
    common = dict(project_id=str(project.id), dataset_name="external-legacy-branchless",
        caller_plugin_id="training-cvat", actor_user_id=801,
        source_uri="cvat://connection/00000000-0000-0000-0000-000000000123/task/47")

    def complete(version, entries, **target):
        """串起申请租约、构造证明载荷到 finalize 落库的完整流程。"""
        start = service.start_external_tree_import(actor, ExternalTreeImportStart(
            version=version, **common, **target))
        payload = _attest({"lease_id": start["lease_id"], "entries": entries,
            "content_hash": _content_hash(entries), "total_size_bytes": sum(x["size_bytes"] for x in entries),
            "created_blob_hashes": [x["sha256"] for x in entries]})
        return service.finalize_external_tree_import(actor, payload)

    old_entries = (_entry("data/a.txt"),)
    first = complete("v1", old_entries)
    Branch = F.get_model("DatasetBranch")
    assert not Branch.objects.filter(dataset_id=first.dataset_id).exists()
    branch_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"training-core:dataset-main:{first.dataset_id}"))
    target = dict(target_dataset_id=first.dataset_id, target_branch_id=branch_id,
                  source_version_id=first.id, bootstrap_main=True)
    assert service._repository().verified_source(service._data(), project_id=str(project.id),
        dataset_id=first.dataset_id, version_id=first.id, source_uri=common["source_uri"],
        caller_plugin_id="training-cvat")
    with pytest.raises(service.Conflict, match="暂无变化"):
        complete("v2", old_entries, **target)
    assert not Branch.objects.filter(dataset_id=first.dataset_id).exists()
    changed = (_entry("data/a.txt", blob_hash="b" * 64),)
    update = complete("v2", changed, **target)
    assert update.dataset_id == first.dataset_id and update.id != first.id
    assert update.branch_id == branch_id and update.parent_version_id == first.id
    branch = Branch.objects.get(id=branch_id)
    assert branch.name == "main" and str(branch.parent_version_id) == first.id
    assert str(branch.head_version_id) == update.id
    assert F.get_model("DatasetVersion").objects.filter(dataset_id=first.dataset_id).count() == 2
    assert F.get_model("DatasetFile").objects.filter(version_id=first.id, blob_hash="a"*64).exists()
    assert F.get_model("DatasetFile").objects.filter(version_id=update.id, blob_hash="b"*64).exists()
    with pytest.raises(service.Conflict, match="已有分支"):
        service.start_external_tree_import(actor, ExternalTreeImportStart(
            version="v3", **common, **target))
    branch.is_locked = True
    branch.save(update_fields=["is_locked"])
    with pytest.raises(service.Conflict, match="锁定"):
        service.start_external_tree_import(actor, ExternalTreeImportStart(
            version="v3", **common, **dict(target, source_version_id=update.id, bootstrap_main=False)))
