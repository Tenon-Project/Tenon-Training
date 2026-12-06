"""代码快照目录与文件预览的真实授权、归档安全和格式测试。"""
from __future__ import annotations

import hashlib
import io
import tarfile
import uuid
import zipfile

import pytest
import base64
from src.plugin_sdk.testing.fake_host import FakeHost

import training_core_test_factories as F


def _browser_cache_host() -> FakeHost:
    """声明与插件 manifest 一致的原子准备租约。"""
    return FakeHost(plugin_id='training-core').declare_cache_namespace(
        'code_browser_build', operations=('add',), key_fields=(('fingerprint', 'str'),),
        default_ttl_seconds=300, max_ttl_seconds=300, max_value_bytes=8,
        recovery='rebuild_immutable_browser_index_after_lease_expiry_or_cache_loss',
    )


class _BrowserStoragePlugin:
    """只提供对象字典，由测试 SDK context 暴露为 object_storage.read。"""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.queued: list[dict[str, object]] = []
        self.cache_host = _browser_cache_host()

    def host_enqueue_task(self, queue: str, task_type: str, payload: dict[str, object], *, idempotency_key: str) -> dict[str, object]:
        """记录经正式队列端口提交的受限索引任务。"""
        self.queued.append({"queue": queue, "task_type": task_type, "payload": payload, "idempotency_key": idempotency_key})
        return {"id": str(uuid.uuid4())}


@pytest.fixture(autouse=True)
def _declared_plugin(monkeypatch: pytest.MonkeyPatch):
    return F.bind_declared_worker_plugin(monkeypatch)


def _tar_archive(*, include_symlink: bool = False) -> bytes:
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w:gz") as archive:
        directory = tarfile.TarInfo("src/")
        directory.type = tarfile.DIRTYPE
        archive.addfile(directory)
        content = b"print('ready snapshot')\n"
        source = tarfile.TarInfo("src/train.py")
        source.size = len(content)
        archive.addfile(source, io.BytesIO(content))
        config = b"name: acceptance\n"
        config_info = tarfile.TarInfo("config.yaml")
        config_info.size = len(config)
        archive.addfile(config_info, io.BytesIO(config))
        if include_symlink:
            link = tarfile.TarInfo("src/current.py")
            link.type = tarfile.SYMTYPE
            link.linkname = "train.py"
            archive.addfile(link)
    return output.getvalue()


def _zip_archive() -> bytes:
    output = io.BytesIO()
    with zipfile.ZipFile(output, mode="w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("src/train.py", "print('zip snapshot')\n")
        archive.writestr("README.md", "# Ready\n")
    return output.getvalue()


@pytest.mark.django_db(transaction=True)
def test_uploaded_archive_uses_public_identity_and_previews_raster_image(monkeypatch):
    from backend.services import code_delivery, code_snapshot_browser, code_snapshot_browser_cache
    from backend.exceptions import NotFound

    project = F.make_project(owner_user_id=82112)
    other = F.make_project(owner_user_id=82113)
    plugin = F.bind_declared_data_context(F.bind_sdk_context(_BrowserStoragePlugin()))
    plugin.ctx.cache = plugin.cache_host.context().cache
    monkeypatch.setattr(code_delivery, '_get_plugin', lambda: plugin)
    png = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jRZkAAAAASUVORK5CYII=')
    output = io.BytesIO()
    with zipfile.ZipFile(output, 'w') as archive:
        archive.writestr('image.png', png)
    payload = output.getvalue()
    public_id = uuid.uuid4()
    key = f'code-uploads/{project.id}/{public_id}/source.zip'
    package = F.get_model('CodeUploadPackage').objects.create(
        project_id=project.id, upload_id=public_id, object_key=key,
        content_hash=hashlib.sha256(payload).hexdigest(), size_bytes=len(payload),
        source_filename='source.zip', archive_format='zip', status='ready', created_by_id=82112,
    )
    snapshot, _ = _create_ready_snapshot(project.id, 82112, payload, archive_format='zip', object_key=key)
    snapshot.source_kind = 'upload'
    snapshot.upload_package_id = package.id
    snapshot.save(update_fields=['source_kind', 'upload_package_id'])
    assert str(package.id) != str(public_id)
    plugin.objects[key] = payload
    code_snapshot_browser_cache.build_snapshot_browser_cache(str(snapshot.id), 'image.png')
    preview = code_snapshot_browser.browse_code_snapshot_files(F.actor(82112), snapshot_id=str(snapshot.id), path='image.png')['preview']
    assert preview['kind'] == 'image' and preview['mime_type'] == 'image/png'
    assert base64.b64decode(preview['content']) == png
    package.project_id = other.id
    package.save(update_fields=['project_id'])
    with pytest.raises(NotFound):
        code_snapshot_browser.browse_code_snapshot_files(F.actor(82112), snapshot_id=str(snapshot.id), path='image.png')


def test_image_preview_does_not_render_svg_or_disguised_active_content():
    from backend.services.code_snapshot_browser import _ArchiveMember, _preview_payload

    assert _preview_payload(_ArchiveMember('evil.png', 'file', 9, 'image/png'), b'<script/>')['kind'] == 'binary'
    assert _preview_payload(_ArchiveMember('evil.svg', 'file', 6, 'image/svg+xml'), b'<svg/>')['kind'] == 'binary'


def test_extensionless_repository_documents_are_text_previewable():
    """仓库根目录常见无扩展文档按实际UTF8文本预览。"""
    from backend.services.code_snapshot_browser import _ArchiveMember, _mime_type, _preview_payload

    for name in ('README', 'LICENSE', 'Dockerfile', 'Makefile'):
        mime = _mime_type(name)
        assert mime == 'text/plain'
        assert _preview_payload(_ArchiveMember(name, 'file', 6, mime), b'hello\n')['content'] == 'hello\n'


def _create_ready_snapshot(
    project_id: object,
    owner_user_id: int,
    payload: bytes,
    *,
    archive_format: str = "tar.gz",
    object_key: str | None = None,
) -> tuple[object, str]:
    snapshot_id = uuid.uuid4()
    key = object_key or f"code-snapshots/{project_id}/{snapshot_id}/source.tar.gz"
    snapshot = F.get_model("CodeSnapshot").objects.create(
        id=snapshot_id,
        project_id=project_id,
        repository_id=None,
        upload_package_id=None,
        source_kind="git",
        commit_sha="a" * 40,
        content_hash=hashlib.sha256(payload).hexdigest(),
        object_key=key,
        size_bytes=len(payload),
        branch="main",
        ref="main",
        archive_format=archive_format,
        status="ready",
        error_message="",
        created_by_id=owner_user_id,
    )
    return snapshot, key


@pytest.mark.django_db(transaction=True)
def test_ready_snapshot_browser_lists_archive_and_reads_utf8_preview(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project = F.make_project(owner_user_id=82101, pool_total="100")
    plugin = F.bind_declared_data_context(F.bind_sdk_context(_BrowserStoragePlugin()))
    plugin.ctx.cache = plugin.cache_host.context().cache
    from backend.services import code_delivery, code_snapshot_browser

    monkeypatch.setattr(code_delivery, "_get_plugin", lambda: plugin)
    payload = _tar_archive()
    snapshot, key = _create_ready_snapshot(project.id, 82101, payload)
    plugin.objects[key] = payload

    from backend.services.code_snapshot_browser_cache import build_snapshot_browser_cache
    build_snapshot_browser_cache(str(snapshot.id))
    tree = code_snapshot_browser.browse_code_snapshot_files(
        F.actor(82101), snapshot_id=str(snapshot.id), path="",
    )
    assert tree["snapshot_id"] == str(snapshot.id)
    assert {item["path"] for item in tree["entries"]} >= {"src", "src/train.py", "config.yaml"}
    assert tree["preview"] is None

    build_snapshot_browser_cache(str(snapshot.id), "src/train.py")
    preview = code_snapshot_browser.browse_code_snapshot_files(
        F.actor(82101), snapshot_id=str(snapshot.id), path="src/train.py",
    )
    assert preview["selected_path"] == "src/train.py"
    assert preview["preview"]["kind"] == "text"
    assert preview["preview"]["content"] == "print('ready snapshot')\n"


@pytest.mark.django_db(transaction=True)
def test_snapshot_browser_supports_zip_and_rejects_cross_project_or_non_ready(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project = F.make_project(owner_user_id=82102, pool_total="100")
    outsider_project = F.make_project(owner_user_id=82103, pool_total="100")
    plugin = F.bind_declared_data_context(F.bind_sdk_context(_BrowserStoragePlugin()))
    plugin.ctx.cache = plugin.cache_host.context().cache
    from backend.services import code_delivery, code_snapshot_browser
    from backend.exceptions import Conflict, IDORError

    monkeypatch.setattr(code_delivery, "_get_plugin", lambda: plugin)
    payload = _zip_archive()
    snapshot, key = _create_ready_snapshot(
        project.id,
        82102,
        payload,
        archive_format="zip",
        object_key=None,
    )
    plugin.objects[key] = payload

    from backend.services.code_snapshot_browser_cache import build_snapshot_browser_cache
    build_snapshot_browser_cache(str(snapshot.id), "README.md")
    zip_result = code_snapshot_browser.browse_code_snapshot_files(
        F.actor(82102), snapshot_id=str(snapshot.id), path="README.md",
    )
    assert zip_result["preview"]["content"] == "# Ready\n"

    with pytest.raises(IDORError):
        code_snapshot_browser.browse_code_snapshot_files(
            F.actor(82103), snapshot_id=str(snapshot.id), path="README.md",
        )

    F.get_model("CodeSnapshot").objects.filter(id=snapshot.id).update(status="pending")
    with pytest.raises(Conflict, match="尚未准备完成"):
        code_snapshot_browser.browse_code_snapshot_files(
            F.actor(82102), snapshot_id=str(snapshot.id), path="README.md",
        )
    assert str(outsider_project.id) != str(project.id)


@pytest.mark.django_db(transaction=True)
def test_snapshot_browser_rejects_tampered_archive_paths_and_hashes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project = F.make_project(owner_user_id=82104, pool_total="100")
    plugin = F.bind_declared_data_context(F.bind_sdk_context(_BrowserStoragePlugin()))
    plugin.ctx.cache = plugin.cache_host.context().cache
    from backend.services import code_delivery, code_snapshot_browser
    from backend.exceptions import Conflict, ValidationError

    monkeypatch.setattr(code_delivery, "_get_plugin", lambda: plugin)
    payload = _tar_archive(include_symlink=True)
    snapshot, key = _create_ready_snapshot(project.id, 82104, payload)
    plugin.objects[key] = payload
    from backend.services.code_snapshot_browser_cache import build_snapshot_browser_cache
    with pytest.raises(ValidationError, match="链接或特殊文件"):
        build_snapshot_browser_cache(str(snapshot.id))

    clean_payload = _tar_archive()
    clean_snapshot, clean_key = _create_ready_snapshot(project.id, 82104, clean_payload)
    plugin.objects[clean_key] = b"x" * len(clean_payload)
    with pytest.raises(Conflict, match="摘要校验失败"):
        build_snapshot_browser_cache(str(clean_snapshot.id))


@pytest.mark.django_db(transaction=True)
def test_snapshot_browser_accepts_unhyphenated_and_uppercase_snapshot_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """快照 id 的 32 位无连字符与大写变体必须等价可用，非 UUID 输入必须拒绝。"""
    project = F.make_project(owner_user_id=82105, pool_total="100")
    plugin = F.bind_declared_data_context(F.bind_sdk_context(_BrowserStoragePlugin()))
    plugin.ctx.cache = plugin.cache_host.context().cache
    from backend.services import code_delivery, code_snapshot_browser
    from backend.exceptions import ValidationError

    monkeypatch.setattr(code_delivery, "_get_plugin", lambda: plugin)
    payload = _tar_archive()
    snapshot, key = _create_ready_snapshot(project.id, 82105, payload)
    plugin.objects[key] = payload

    canonical = str(snapshot.id)
    from backend.services.code_snapshot_browser_cache import build_snapshot_browser_cache
    build_snapshot_browser_cache(canonical)
    for variant in (canonical, canonical.replace("-", ""), canonical.upper()):
        tree = code_snapshot_browser.browse_code_snapshot_files(
            F.actor(82105), snapshot_id=variant, path="",
        )
        assert tree["snapshot_id"] == canonical
        assert any(entry["path"] == "src" for entry in tree["entries"])

    with pytest.raises(ValidationError, match="snapshot_id 必须是 UUID"):
        code_snapshot_browser.browse_code_snapshot_files(
            F.actor(82105), snapshot_id="not-a-uuid", path="",
        )
