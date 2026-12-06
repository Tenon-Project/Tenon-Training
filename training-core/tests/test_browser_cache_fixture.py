from __future__ import annotations

import importlib
import importlib.util
import hashlib
import json
import sys
import uuid
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from zipfile import ZipFile

import pytest
import training_core_test_factories as F
from src.plugin_sdk.data import RepositoryClient
from test_code_snapshot_browser import _BrowserStoragePlugin


def _load_fixture_loader():
    """按文件路径加载本插件自己的 ``_fixture_loader``。

    不能写 ``from _fixture_loader import ...``：``tests/`` 目录在 ``sys.path``
    上，多个插件都发布同名模块，裸名导入会命中先加载的另一个插件，导致夹具
    从错误的插件目录解析。
    """
    path = Path(__file__).resolve().parent / 'training_core_fixture_loader.py'
    module_name = 'training_core_fixture_loader'
    cached = sys.modules.get(module_name)
    if cached is not None:
        return cached
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f'cannot load fixture loader: {path}')
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


fixture = _load_fixture_loader().load_fixture_module('browser_fixtures/p03_browser_cache_sdk')
NONCE = '92fdb288b9fa4d73a904b3ee321af32a'


@pytest.fixture
def sdk_driver(monkeypatch):
    from src.apps.plugin import startup
    from src.apps.plugin.core.manager import plugin_manager

    F.bind_declared_worker_plugin(monkeypatch)
    project = F.make_project(owner_user_id=fixture.READER_ID)
    plugin = F.bind_declared_data_context(F.bind_sdk_context(_BrowserStoragePlugin()))
    plugin.ctx.cache = plugin.cache_host.context().cache
    plugin.ctx.workers = SimpleNamespace(enqueue=plugin.host_enqueue_task)
    adapter = SimpleNamespace(_bound_sdk_context=lambda: plugin.ctx)
    monkeypatch.setattr(startup, 'load_plugins_once', lambda: None)
    monkeypatch.setattr(startup.plugin_hot_reload_monitor, 'stop', lambda: None)
    monkeypatch.setattr(plugin_manager.registry, 'get_plugin', lambda _name: adapter)
    monkeypatch.setattr(fixture, 'PROJECT_ID', str(project.id))
    monkeypatch.setattr(fixture, 'PROJECT_NAME', project.name)
    monkeypatch.setattr(sys, 'argv', ['fixture', '--nonce', NONCE])
    return plugin


def run_commands(monkeypatch, capsys, commands):
    monkeypatch.setattr(sys, 'stdin', commands)
    fixture.main()
    return [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith('{')]


def test_archive_fixture_is_deterministic_and_bounded():
    first = fixture.archive_bytes()
    assert first == fixture.archive_bytes()
    assert len(first) < 2048
    with ZipFile(BytesIO(first)) as archive:
        assert archive.namelist() == list(fixture.FILES)
        for entry in archive.infolist():
            assert not entry.filename.startswith('/')
            assert '..' not in entry.filename.split('/')
            assert entry.date_time == (2026, 10, 23, 0, 0, 0)
            assert archive.read(entry) == fixture.FILES[entry.filename]


def test_archive_fixture_contains_real_text_and_binary_content():
    with ZipFile(BytesIO(fixture.archive_bytes())) as archive:
        assert 'python train.py' in archive.read('README.md').decode('utf-8')
        assert 'batch_size: 32' in archive.read('config.yaml').decode('utf-8')
        assert b'\x00' in archive.read('assets/labels.bin')


@pytest.mark.django_db(transaction=True)
def test_upload_acknowledgement_loss_reconciles_before_committing(monkeypatch, capsys, sdk_driver):
    write = sdk_driver.ctx.object_storage.write

    def timeout_after_write(key, content, *, content_type):
        assert content_type == 'application/octet-stream'
        write(key, content, content_type=content_type)
        raise TimeoutError('response lost')

    monkeypatch.setattr(sdk_driver.ctx.object_storage, 'write', timeout_after_write)
    rows = run_commands(monkeypatch, capsys, ['{"action":"create"}\n', '{"action":"create"}\n'])
    assert rows[1]['created'] is True
    assert rows[2]['created'] is False
    assert len(sdk_driver.objects) == 1
    assert F.get_model('CodeSnapshot').objects.count() == 1
    assert F.get_model('CodeUploadPackage').objects.count() == 1


@pytest.mark.django_db(transaction=True)
def test_transaction_failure_keeps_owned_source_recoverable(monkeypatch, capsys, sdk_driver):
    create = RepositoryClient.create
    failed = False

    def fail_snapshot_once(client, record, **kwargs):
        nonlocal failed
        if record.values.get('source_kind') == 'upload' and not failed:
            failed = True
            raise RuntimeError('snapshot insert failed')
        return create(client, record, **kwargs)

    monkeypatch.setattr(RepositoryClient, 'create', fail_snapshot_once)
    rows = run_commands(monkeypatch, capsys, ['{"action":"create"}\n', '{"action":"create"}\n'])
    assert rows[1]['error_type'] == 'RuntimeError'
    assert rows[2]['created'] is True
    assert len(sdk_driver.objects) == 1
    assert F.get_model('CodeSnapshot').objects.count() == 1
    assert F.get_model('CodeUploadPackage').objects.count() == 1


@pytest.mark.django_db(transaction=True)
def test_peer_committed_source_is_not_deleted_on_late_transaction_failure(monkeypatch, capsys, sdk_driver):
    write = sdk_driver.ctx.object_storage.write
    create = RepositoryClient.create

    def peer_commits_after_source_write(key, content, *, content_type):
        write(key, content, content_type=content_type)
        upload_id = uuid.uuid5(uuid.NAMESPACE_URL, 'training-uiux:upload:' + NONCE)
        snapshot_id = uuid.uuid5(uuid.NAMESPACE_URL, 'training-uiux:snapshot:' + NONCE)
        fields = {'project_id': fixture.PROJECT_ID, 'object_key': key,
                  'content_hash': hashlib.sha256(content).hexdigest(), 'size_bytes': len(content),
                  'status': 'ready', 'created_by_id': fixture.READER_ID}
        F.get_model('CodeUploadPackage').objects.create(
            id=upload_id, upload_id=str(upload_id), source_filename='UI验收-图像分类示例.zip',
            archive_format='zip', idempotency_key='uiux-preview-upload:' + NONCE, **fields,
        )
        F.get_model('CodeSnapshot').objects.create(
            id=snapshot_id, upload_package_id=upload_id, source_kind='upload', archive_format='zip', **fields,
        )

    def fail_snapshot(client, record, **kwargs):
        if record.values.get('source_kind') == 'upload':
            raise RuntimeError('late transaction failure')
        return create(client, record, **kwargs)

    monkeypatch.setattr(sdk_driver.ctx.object_storage, 'write', peer_commits_after_source_write)
    monkeypatch.setattr(RepositoryClient, 'create', fail_snapshot)
    rows = run_commands(monkeypatch, capsys, ['{"action":"create"}\n'])
    assert rows[1]['created'] is False
    assert len(sdk_driver.objects) == 1
    assert F.get_model('CodeSnapshot').objects.count() == 1
    assert F.get_model('CodeUploadPackage').objects.count() == 1


@pytest.mark.django_db(transaction=True)
def test_queue_coalesces_lease_and_rebuild_uses_fresh_idempotency(monkeypatch, capsys, sdk_driver):
    def commands():
        yield '{"action":"create"}\n'
        yield '{"action":"queue"}\n'
        yield '{"action":"queue"}\n'
        sdk_driver.cache_host.clear_cache()
        yield '{"action":"queue"}\n'

    rows = run_commands(monkeypatch, capsys, commands())
    assert len(rows[2]['queued']) == len(rows[4]['queued']) == 5
    assert rows[3]['queued'] == []
    assert len(sdk_driver.queued) == 10
    keys = [item['idempotency_key'] for item in sdk_driver.queued]
    assert len(set(keys)) == 10
    assert all(len(key) <= 128 for key in keys)
    assert all(item['queue'].startswith('uiux-code-preview-') for item in sdk_driver.queued)
