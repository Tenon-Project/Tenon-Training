"""归档浏览缓存的 HTTP 执行边界及零信任校验。"""
from __future__ import annotations

import json
import base64
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import pytest
import training_core_test_factories as F
from test_code_snapshot_browser import _BrowserStoragePlugin, _create_ready_snapshot, _tar_archive, _zip_archive


@pytest.mark.django_db(transaction=True)
def test_cached_image_rejects_active_content_and_mismatched_magic(monkeypatch):
    from backend.services import code_delivery, code_snapshot_browser_cache, code_snapshot_browser
    from backend.repositories.code_snapshot_reads import CodeSnapshotReadRepository
    from backend.exceptions import Conflict
    import io
    import zipfile

    project = F.make_project(owner_user_id=82118)
    plugin = F.bind_declared_data_context(F.bind_sdk_context(_BrowserStoragePlugin()))
    plugin.ctx.cache = plugin.cache_host.context().cache
    monkeypatch.setattr(code_delivery, '_get_plugin', lambda: plugin)
    png = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jRZkAAAAASUVORK5CYII=')
    output = io.BytesIO()
    with zipfile.ZipFile(output, 'w') as archive:
        archive.writestr('image.png', png)
    snapshot, key = _create_ready_snapshot(project.id, 82118, output.getvalue(), archive_format='zip')
    plugin.objects[key] = output.getvalue()
    code_snapshot_browser_cache.build_snapshot_browser_cache(str(snapshot.id), 'image.png')
    record = CodeSnapshotReadRepository(code_delivery._data()).get_ready_for_project(str(project.id), str(snapshot.id))
    cache_key = code_snapshot_browser_cache._key(record, 'image.png')
    original = plugin.objects[cache_key]
    for content in ('<svg onload="alert(1)"/>', base64.b64encode(b'not an image').decode(), 'a' * 349532):
        document = json.loads(original)
        document['preview']['content'] = content
        plugin.objects[cache_key] = json.dumps(document).encode()
        with pytest.raises(Conflict):
            code_snapshot_browser.browse_code_snapshot_files(F.actor(82118), snapshot_id=str(snapshot.id), path='image.png')


@pytest.fixture(autouse=True)
def _declared_plugin(monkeypatch: pytest.MonkeyPatch):
    """为缓存安全测试绑定插件声明的数据与 Worker 能力。"""
    return F.bind_declared_worker_plugin(monkeypatch)


@pytest.mark.django_db(transaction=True)
def test_http_browser_queues_missing_index_without_reading_or_parsing_archive(monkeypatch: pytest.MonkeyPatch) -> None:
    """HTTP 缓存缺失只排队，缓存命中不触及源码归档或散列器。"""
    project = F.make_project(owner_user_id=82106, pool_total="100")
    plugin = F.bind_declared_data_context(F.bind_sdk_context(_BrowserStoragePlugin()))
    plugin.ctx.cache = plugin.cache_host.context().cache
    from backend.services import code_delivery, code_snapshot_browser, code_snapshot_browser_cache
    from backend.exceptions import Conflict, NotFound

    monkeypatch.setattr(code_delivery, "_get_plugin", lambda: plugin)
    payload = _tar_archive()
    snapshot, key = _create_ready_snapshot(project.id, 82106, payload)
    plugin.objects[key] = payload

    def forbidden_read(_snapshot: object) -> bytes:
        """拒绝 HTTP 路径调用 Worker 归档读取。"""
        raise AssertionError("HTTP attempted archive IO")

    with monkeypatch.context() as isolated:
        isolated.setattr(code_snapshot_browser, "_read_snapshot_archive", forbidden_read)
        with pytest.raises(Conflict) as pending:
            code_snapshot_browser.browse_code_snapshot_files(F.actor(82106), snapshot_id=str(snapshot.id))
        assert pending.value.code == "training.code_snapshot_browser_pending"
        assert plugin.queued[-1]["payload"] == {"snapshot_id": str(snapshot.id), "preview_path": ""}
        assert len(str(plugin.queued[-1]["idempotency_key"])) <= 128

    code_snapshot_browser_cache.build_snapshot_browser_cache(str(snapshot.id), "src/train.py")
    with monkeypatch.context() as isolated:
        isolated.setattr(code_snapshot_browser, "_read_snapshot_archive", forbidden_read)
        result = code_snapshot_browser.browse_code_snapshot_files(F.actor(82106), snapshot_id=str(snapshot.id), path="src/train.py")
        assert result["preview"]["content"] == "print('ready snapshot')\n"
        before = len(plugin.queued)
        with pytest.raises(NotFound):
            code_snapshot_browser.browse_code_snapshot_files(F.actor(82106), snapshot_id=str(snapshot.id), path="unknown.py")
        assert len(plugin.queued) == before


@pytest.mark.django_db(transaction=True)
def test_declared_worker_builds_ready_browser_cache_without_materializing_or_changing_snapshot(monkeypatch: pytest.MonkeyPatch) -> None:
    """缓存任务复用正式 Worker，且不执行 Git 物化或改写快照状态。"""
    project = F.make_project(owner_user_id=82108, pool_total="100")
    plugin = F.bind_declared_data_context(F.bind_sdk_context(_BrowserStoragePlugin()))
    plugin.ctx.cache = plugin.cache_host.context().cache
    from backend.services import code_delivery, code_snapshot_browser, workers_live_v3
    from backend.exceptions import Conflict, ValidationError

    monkeypatch.setattr(code_delivery, "_get_plugin", lambda: plugin)
    payload = _tar_archive()
    snapshot, key = _create_ready_snapshot(project.id, 82108, payload)
    plugin.objects[key] = payload
    result = workers_live_v3.code_snapshot_materialize_handler_v3(plugin, {"snapshot_id": str(snapshot.id), "preview_path": "src/train.py"})
    assert result == {"snapshot_id": str(snapshot.id), "status": "ready"}
    snapshot.refresh_from_db()
    assert snapshot.status == "ready"
    assert code_snapshot_browser.browse_code_snapshot_files(F.actor(82108), snapshot_id=str(snapshot.id), path="src/train.py")["preview"]["content"] == "print('ready snapshot')\n"
    with pytest.raises(ValidationError):
        workers_live_v3.code_snapshot_materialize_handler_v3(plugin, {"snapshot_id": str(snapshot.id), "preview_path": "../train.py"})
    with pytest.raises(ValidationError):
        workers_live_v3.code_snapshot_materialize_handler_v3(plugin, {"snapshot_id": str(snapshot.id), "preview_path": "\ud800"})
    F.get_model("CodeSnapshot").objects.filter(id=snapshot.id).update(status="pending")
    with pytest.raises(Conflict):
        workers_live_v3.code_snapshot_materialize_handler_v3(plugin, {"snapshot_id": str(snapshot.id), "preview_path": ""})


@pytest.mark.django_db(transaction=True)
def test_browser_cache_rejects_foreign_identity_unknown_fields_and_malformed_preview(monkeypatch: pytest.MonkeyPatch) -> None:
    """有界 JSON 也必须验证资源身份、字段集合和文本类型。"""
    project = F.make_project(owner_user_id=82107, pool_total="100")
    plugin = F.bind_declared_data_context(F.bind_sdk_context(_BrowserStoragePlugin()))
    plugin.ctx.cache = plugin.cache_host.context().cache
    from backend.services import code_delivery, code_snapshot_browser, code_snapshot_browser_cache
    from backend.exceptions import Conflict
    from backend.repositories.code_snapshot_reads import CodeSnapshotReadRepository

    monkeypatch.setattr(code_delivery, "_get_plugin", lambda: plugin)
    payload = _zip_archive()
    snapshot, key = _create_ready_snapshot(project.id, 82107, payload, archive_format="zip")
    plugin.objects[key] = payload
    code_snapshot_browser_cache.build_snapshot_browser_cache(str(snapshot.id), "README.md")
    record = CodeSnapshotReadRepository(code_delivery._data()).get_ready_for_project(str(project.id), str(snapshot.id))
    assert record is not None
    cache_key = code_snapshot_browser_cache._key(record, "README.md")
    original = plugin.objects[cache_key]
    tree_key = code_snapshot_browser_cache._key(record, "")
    original_tree = plugin.objects[tree_key]
    for mode in ("foreign", "unknown", "content", "json", "entry", "future", "failed_fields", "identity_type", "old_version"):
        target = tree_key if mode in {"json", "entry", "future", "failed_fields"} else cache_key
        document = json.loads(original_tree if target == tree_key else original)
        if mode == 'old_version':
            document['version'] = 1
        elif mode == "foreign":
            document["identity"]["project_id"] = str(uuid.uuid4())
        elif mode == "unknown":
            document["extra"] = True
        elif mode == "content":
            document["preview"]["content"] = {"text": "invalid"}
        elif mode == "entry":
            document["entries"][0]["path"] = "../outside"
        elif mode == "future":
            document["status"] = "failed"
            document["created_at"] = int(code_snapshot_browser_cache.system_now().timestamp()) + 10 ** 12
        elif mode == "failed_fields":
            document["status"] = "failed"
            document["preview"] = {"invalid": True}
        elif mode == "identity_type":
            document["identity"]["size_bytes"] = float(document["identity"]["size_bytes"])
        plugin.objects[target] = b"{" if mode == "json" else json.dumps(document).encode()
        with pytest.raises(Conflict) as rebuilding:
            code_snapshot_browser.browse_code_snapshot_files(F.actor(82107), snapshot_id=str(snapshot.id), path="README.md")
        assert rebuilding.value.code == "training.code_snapshot_browser_pending"
        code_snapshot_browser_cache.build_snapshot_browser_cache(str(snapshot.id), "README.md")
        assert code_snapshot_browser.browse_code_snapshot_files(F.actor(82107), snapshot_id=str(snapshot.id), path="README.md")["preview"]["content"] == "# Ready\n"
    assert code_snapshot_browser.browse_code_snapshot_files(F.actor(82107), snapshot_id=str(snapshot.id), path="README.md")["preview"]["content"] == "# Ready\n"


@pytest.mark.django_db(transaction=True)
def test_oversized_cache_is_rebuilt_without_reading_the_large_document(monkeypatch: pytest.MonkeyPatch) -> None:
    """先检查真实对象大小，超限缓存通过受限 Worker 恢复而非永久 503。"""
    project = F.make_project(owner_user_id=82113, pool_total="100")
    plugin = F.bind_declared_data_context(F.bind_sdk_context(_BrowserStoragePlugin()))
    plugin.ctx.cache = plugin.cache_host.context().cache
    from backend.services import code_delivery, code_snapshot_browser, code_snapshot_browser_cache, workers_live_v3
    from backend.repositories.code_snapshot_reads import CodeSnapshotReadRepository
    from backend.exceptions import Conflict

    monkeypatch.setattr(code_delivery, "_get_plugin", lambda: plugin)
    payload = _tar_archive()
    snapshot, key = _create_ready_snapshot(project.id, 82113, payload)
    plugin.objects[key] = payload
    record = CodeSnapshotReadRepository(code_delivery._data()).get_ready_for_project(str(project.id), str(snapshot.id))
    assert record is not None
    cache_key = code_snapshot_browser_cache._key(record, "")
    plugin.objects[cache_key] = b"x" * (code_snapshot_browser_cache.MAX_DOCUMENT_BYTES + 1)
    original_read = plugin.ctx.object_storage.read

    def bounded(key: str, *, max_bytes: int | None = None) -> bytes:
        """拒绝在 HTTP 中读取已知超限对象。"""
        assert key != cache_key
        return original_read(key, max_bytes=max_bytes)

    with monkeypatch.context() as isolated:
        isolated.setattr(plugin.ctx.object_storage, "read", bounded)
        for _ in range(3):
            with pytest.raises(Conflict):
                code_snapshot_browser.browse_code_snapshot_files(F.actor(82113), snapshot_id=str(snapshot.id))
    assert len(plugin.queued) == 1
    workers_live_v3.code_snapshot_materialize_handler_v3(plugin, {"snapshot_id": str(snapshot.id), "preview_path": ""})
    assert code_snapshot_browser.browse_code_snapshot_files(F.actor(82113), snapshot_id=str(snapshot.id))["entries"]


@pytest.mark.django_db(transaction=True)
def test_browser_index_admission_coalesces_reads_and_recovers_after_expiry(monkeypatch: pytest.MonkeyPatch) -> None:
    """Worker 暂停时同一索引只入队一次，租约到期后恢复新的准备机会。"""
    project = F.make_project(owner_user_id=82109, pool_total="100")
    plugin = F.bind_declared_data_context(F.bind_sdk_context(_BrowserStoragePlugin()))
    plugin.ctx.cache = plugin.cache_host.context().cache
    from backend.services import code_delivery, code_snapshot_browser
    from backend.exceptions import Conflict

    monkeypatch.setattr(code_delivery, "_get_plugin", lambda: plugin)
    payload = _tar_archive()
    snapshot, key = _create_ready_snapshot(project.id, 82109, payload)
    plugin.objects[key] = payload
    for _ in range(8):
        with pytest.raises(Conflict):
            code_snapshot_browser.browse_code_snapshot_files(F.actor(82109), snapshot_id=str(snapshot.id))
    assert len(plugin.queued) == 1
    first_key = plugin.queued[0]["idempotency_key"]
    plugin.cache_host.gateway.fixed_time += 301
    with pytest.raises(Conflict):
        code_snapshot_browser.browse_code_snapshot_files(F.actor(82109), snapshot_id=str(snapshot.id))
    assert len(plugin.queued) == 2
    assert plugin.queued[1]["idempotency_key"] != first_key


@pytest.mark.django_db(transaction=True)
def test_browser_admission_uses_atomic_host_gateway_under_concurrent_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    """真实 SDK 与宿主缓存网关在并发读取下只允许一次入队。"""
    from django.test import override_settings
    from src.apps.plugin.core.data_contracts import CacheKeyFieldGrant, CacheNamespaceGrant
    from src.apps.plugin.core.plugin_cache import PluginCacheGateway
    from src.plugin_sdk.cache_namespace import CacheClient, CacheRead, CacheWrite
    from backend.services import code_delivery, code_snapshot_browser_cache
    from backend.repositories.code_snapshot_reads import CodeSnapshotReadRepository
    from backend.exceptions import Conflict

    project = F.make_project(owner_user_id=82111, pool_total="100")
    plugin = F.bind_declared_data_context(F.bind_sdk_context(_BrowserStoragePlugin()))
    monkeypatch.setattr(code_delivery, "_get_plugin", lambda: plugin)
    snapshot, _key = _create_ready_snapshot(project.id, 82111, _tar_archive())
    record = CodeSnapshotReadRepository(code_delivery._data()).get_ready_for_project(str(project.id), str(snapshot.id))
    assert record is not None
    grant = CacheNamespaceGrant(
        name="code_browser_build", operations=frozenset({"add"}),
        key_fields=(CacheKeyFieldGrant(name="fingerprint", value_type="str", max_length=64),),
        default_ttl_seconds=300, max_ttl_seconds=300, max_value_bytes=8,
        loss_tolerance="acceptable", recovery="rebuild_after_expiry", sensitive=False,
    )
    gateway = PluginCacheGateway(plugin_id="training-core", grants=(grant,))

    class Gateway:
        """将公开 SDK 请求交给真实宿主原子缓存操作。"""

        def call_cache(self, namespace: str, operation: str, request: object) -> object:
            """拒绝非 DTO 缓存请求并调用真实网关。"""
            if not isinstance(request, (CacheRead, CacheWrite)):
                raise TypeError("invalid cache request")
            return gateway.call(namespace, operation, request)

    plugin.ctx.cache = CacheClient(Gateway())

    def acquire(_index: int) -> str:
        """模拟并发 HTTP 读取触发同一准备请求。"""
        try:
            code_snapshot_browser_cache._prepare(record, "")
        except Conflict as exc:
            return exc.code
        raise AssertionError("missing pending response")

    with override_settings(CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": str(uuid.uuid4())}}):
        with ThreadPoolExecutor(max_workers=8) as executor:
            results = list(executor.map(acquire, range(16)))
    assert results == ["training.code_snapshot_browser_pending"] * 16
    assert len(plugin.queued) == 1


@pytest.mark.django_db(transaction=True)
def test_failed_browser_cache_recovers_after_cooldown_and_cache_loss(monkeypatch: pytest.MonkeyPatch) -> None:
    """失败索引不伪装空目录，冷却期或协调缓存丢失后可以恢复。"""
    project = F.make_project(owner_user_id=82112, pool_total="100")
    plugin = F.bind_declared_data_context(F.bind_sdk_context(_BrowserStoragePlugin()))
    plugin.ctx.cache = plugin.cache_host.context().cache
    from backend.services import code_delivery, code_snapshot_browser, code_snapshot_browser_cache, workers_live_v3
    from backend.exceptions import Conflict, UpstreamUnavailable

    monkeypatch.setattr(code_delivery, "_get_plugin", lambda: plugin)
    payload = _tar_archive()
    snapshot, key = _create_ready_snapshot(project.id, 82112, payload)
    plugin.objects[key] = b"x" * len(payload)
    with pytest.raises(Conflict):
        code_snapshot_browser_cache.build_snapshot_browser_cache(str(snapshot.id))
    with pytest.raises(UpstreamUnavailable):
        code_snapshot_browser.browse_code_snapshot_files(F.actor(82112), snapshot_id=str(snapshot.id))
    assert plugin.queued == []
    plugin.objects[key] = payload
    later = code_snapshot_browser_cache.system_now() + timedelta(seconds=301)
    monkeypatch.setattr(code_snapshot_browser_cache, "system_now", lambda: later)
    with pytest.raises(Conflict):
        code_snapshot_browser.browse_code_snapshot_files(F.actor(82112), snapshot_id=str(snapshot.id))
    assert len(plugin.queued) == 1
    plugin.cache_host.clear_cache()
    with pytest.raises(Conflict):
        code_snapshot_browser.browse_code_snapshot_files(F.actor(82112), snapshot_id=str(snapshot.id))
    assert len(plugin.queued) == 2
    workers_live_v3.code_snapshot_materialize_handler_v3(plugin, {"snapshot_id": str(snapshot.id), "preview_path": ""})
    assert code_snapshot_browser.browse_code_snapshot_files(F.actor(82112), snapshot_id=str(snapshot.id))["entries"]


@pytest.mark.django_db(transaction=True)
def test_browser_index_enqueue_failure_recovers_without_unbounded_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    """入队失败保留有界租约，等待超时后可以再次提交，不产生重试风暴。"""
    project = F.make_project(owner_user_id=82110, pool_total="100")
    plugin = F.bind_declared_data_context(F.bind_sdk_context(_BrowserStoragePlugin()))
    plugin.ctx.cache = plugin.cache_host.context().cache
    from backend.services import code_delivery, code_snapshot_browser
    from backend.exceptions import Conflict, UpstreamUnavailable

    monkeypatch.setattr(code_delivery, "_get_plugin", lambda: plugin)
    payload = _tar_archive()
    snapshot, key = _create_ready_snapshot(project.id, 82110, payload)
    plugin.objects[key] = payload
    with monkeypatch.context() as isolated:
        def unavailable(*_args: object, **_kwargs: object) -> None:
            """模拟不可用队列，不接受任务。"""
            raise RuntimeError("queue unavailable")
        isolated.setattr(plugin, "host_enqueue_task", unavailable)
        with pytest.raises(UpstreamUnavailable):
            code_snapshot_browser.browse_code_snapshot_files(F.actor(82110), snapshot_id=str(snapshot.id))
        for _ in range(3):
            with pytest.raises(Conflict):
                code_snapshot_browser.browse_code_snapshot_files(F.actor(82110), snapshot_id=str(snapshot.id))
    assert plugin.queued == []
    plugin.cache_host.gateway.fixed_time += 301
    with pytest.raises(Conflict):
        code_snapshot_browser.browse_code_snapshot_files(F.actor(82110), snapshot_id=str(snapshot.id))
    assert len(plugin.queued) == 1
