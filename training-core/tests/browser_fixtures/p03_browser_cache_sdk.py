from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import uuid
import zipfile

from src.plugin_sdk.cache_namespace import CacheKey
from src.plugin_sdk.data import CreateRecord, DataFilter, DataQuery, RecordKey


PROJECT_ID = 'bc9254f3-f73e-4890-9676-833aaf23539c'
PROJECT_NAME = 'UI验收-P02-填充态-20260827'
READER_ID = 191035
FILES = {
    'README.md': b'# Image classification\n\nRun `python train.py` with config.yaml.\n',
    'train.py': b'from pathlib import Path\n\nconfig = Path("config.yaml").read_text()\nprint(config)\n',
    'config.yaml': b'model: resnet18\nbatch_size: 32\nepochs: 10\n',
    'assets/labels.bin': bytes((0, 1, 2, 255, 0, 128)),
}


def archive_bytes() -> bytes:
    result = io.BytesIO()
    with zipfile.ZipFile(result, 'w', compression=zipfile.ZIP_DEFLATED) as archive:
        for path, content in FILES.items():
            entry = zipfile.ZipInfo(path, date_time=(2026, 10, 23, 0, 0, 0))
            entry.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(entry, content)
    return result.getvalue()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument('--nonce', required=True, type=lambda value: uuid.UUID(value).hex)
    args = parser.parse_args()
    os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'Tenon.settings')
    import django
    django.setup()
    from src.apps.plugin.startup import load_plugins_once, plugin_hot_reload_monitor
    from src.apps.plugin.core.manager import plugin_manager
    load_plugins_once()
    plugin_hot_reload_monitor.stop()
    plugin = plugin_manager.registry.get_plugin('training-core')
    if plugin is None:
        raise RuntimeError('Training Core is unavailable')
    context = plugin._bound_sdk_context()
    project = context.data.repository('Project').get(
        key=RecordKey(PROJECT_ID), select=('name', 'owner_user_id'),
    )
    if project is None or project.fields['name'] != PROJECT_NAME:
        raise RuntimeError('Fixture project identity mismatch')
    membership = context.data.repository('ProjectMember').list(DataQuery(
        filters=(DataFilter('project_id', 'eq', PROJECT_ID), DataFilter('user_id', 'eq', READER_ID)),
        page_size=1, select=('user_id',),
    ))
    if project.fields['owner_user_id'] != READER_ID and not membership.records:
        raise RuntimeError('Fixture reader membership is missing')
    upload_id = str(uuid.uuid5(uuid.NAMESPACE_URL, 'training-uiux:upload:' + args.nonce))
    snapshot_id = str(uuid.uuid5(uuid.NAMESPACE_URL, 'training-uiux:snapshot:' + args.nonce))
    queue = 'uiux-code-preview-' + args.nonce[:12]
    source = f'code-uploads/{PROJECT_ID}/{upload_id}/source.zip'
    content = archive_bytes()
    digest = hashlib.sha256(content).hexdigest()
    receipt = {
        'project_id': PROJECT_ID, 'upload_id': upload_id, 'snapshot_id': snapshot_id,
        'source_key': source, 'sha256': digest, 'size_bytes': len(content), 'queue': queue,
    }

    def matching_snapshot():
        record = context.data.repository('CodeSnapshot').get(key=RecordKey(snapshot_id))
        if record is not None:
            expected = {'project_id': PROJECT_ID, 'upload_package_id': upload_id,
                        'source_kind': 'upload', 'content_hash': digest, 'object_key': source,
                        'size_bytes': len(content), 'archive_format': 'zip',
                        'status': 'ready', 'created_by_id': READER_ID}
            if any(str(record.fields[name]) != str(value) for name, value in expected.items()):
                raise RuntimeError('Existing fixture snapshot identity mismatch')
        return record

    def create():
        if matching_snapshot() is not None:
            if context.object_storage.read(source, max_bytes=len(content)) != content:
                raise RuntimeError('Existing source object mismatch')
            return {'created': False, **receipt}
        upload = context.data.repository('CodeUploadPackage').get(key=RecordKey(upload_id))
        if upload is not None:
            raise RuntimeError('Partial fixture exists; inspect without overwriting it')
        existed = context.object_storage.head(source) is not None
        if existed:
            if context.object_storage.read(source, max_bytes=len(content)) != content:
                raise RuntimeError('Source object collision')
        else:
            try:
                context.object_storage.write(source, content, content_type='application/octet-stream')
            except Exception as upload_error:
                try:
                    verified = context.object_storage.read(source, max_bytes=len(content)) == content
                except Exception:
                    raise upload_error
                if not verified:
                    raise RuntimeError('Source upload result is unknown; inspect before retrying') from upload_error
        try:
            with context.data.transaction() as transaction:
                transaction.repository('CodeUploadPackage').create(CreateRecord({
                    'project_id': PROJECT_ID, 'upload_id': upload_id, 'object_key': source,
                    'content_hash': digest, 'size_bytes': len(content),
                    'source_filename': 'UI验收-图像分类示例.zip', 'archive_format': 'zip',
                    'status': 'ready', 'created_by_id': READER_ID,
                }), key=RecordKey(upload_id), idempotency_key='uiux-preview-upload:' + args.nonce)
                transaction.repository('CodeSnapshot').create(CreateRecord({
                    'project_id': PROJECT_ID, 'upload_package_id': upload_id,
                    'source_kind': 'upload', 'content_hash': digest, 'object_key': source,
                    'size_bytes': len(content), 'archive_format': 'zip', 'status': 'ready',
                    'ref': 'UI验收-图像分类示例.zip', 'created_by_id': READER_ID,
                }), key=RecordKey(snapshot_id), idempotency_key='uiux-preview-snapshot:' + args.nonce)
        except Exception:
            if matching_snapshot() is not None:
                return {'created': False, **receipt}
            raise
        return {'created': True, **receipt}

    def cache_key(path):
        suffix = hashlib.sha256(path.encode()).hexdigest() if path else 'tree'
        return f'code-uploads/{PROJECT_ID}/{upload_id}/browser/{snapshot_id}/{digest}/{suffix}.json'

    print(json.dumps({'ready': True, **receipt}), flush=True)
    import sys
    for line in sys.stdin:
        try:
            command = json.loads(line)
            if command == {'action': 'exit'}:
                return
            if command == {'action': 'create'}:
                result = create()
            elif command == {'action': 'queue'}:
                if matching_snapshot() is None:
                    raise RuntimeError('Fixture is missing')
                tasks = []
                for path in ('', *FILES):
                    if context.object_storage.head(cache_key(path)) is not None:
                        continue
                    fingerprint = hashlib.sha256(f'{snapshot_id}:{digest}:{path}'.encode()).hexdigest()
                    acquired = context.cache.namespace('code_browser_build').add(
                        key=CacheKey({'fingerprint': fingerprint}), value='1', ttl_seconds=300,
                    )
                    if not acquired:
                        continue
                    task_id = context.workers.enqueue(
                        queue, 'training_core.code_snapshot.materialize',
                        {'snapshot_id': snapshot_id, 'preview_path': path},
                        idempotency_key=f'uiux-preview:{fingerprint}:{uuid.uuid4().hex}',
                    )
                    tasks.append({'path': path, 'task_id': str(task_id)})
                result = {'queued': tasks, 'queue': queue}
            elif command == {'action': 'inspect'}:
                result = {'snapshot_present': matching_snapshot() is not None,
                          'cached': {path: context.object_storage.head(cache_key(path)) is not None for path in ('', *FILES)}}
            else:
                raise ValueError('Unknown command')
            print(json.dumps(result, ensure_ascii=False), flush=True)
        except Exception as exc:
            print(json.dumps({'error_type': type(exc).__name__, 'error': str(exc)}), flush=True)


if __name__ == '__main__':
    main()
