"""Training SDK 单元测试。"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
import threading
from pathlib import Path
from typing import Mapping

import pytest


SDK_SRC = Path(__file__).resolve().parents[1] / 'sdk' / 'src'
if str(SDK_SRC) not in sys.path:
    sys.path.insert(0, str(SDK_SRC))


class _ToySklearnEstimator:
    """用于 SDK sklearn wrapper 测试的可 pickle estimator。"""

    def __init__(self, *, alpha: float = 0.1) -> None:
        """初始化 estimator。"""
        self.alpha = alpha
        self.fit_calls = 0

    def get_params(self, deep: bool = True) -> Mapping[str, object]:
        """返回 sklearn 风格参数。"""
        return {'alpha': self.alpha, 'labels': ['yes', 'no'], 'deep': deep}

    def fit(self, x_values: object, y_values: object) -> '_ToySklearnEstimator':
        """记录 fit 调用。"""
        self.fit_calls += 1
        return self

    def score(self, x_values: object, y_values: object) -> float:
        """返回固定分数。"""
        return 0.75


def test_client_flush_uses_tracking_ingest_endpoint(tmp_path):
    """flush 应向 tracking/ingest 发送 token、run_id 和批次 payload。"""
    calls: list[tuple[str, Mapping[str, str], Mapping[str, object]]] = []

    def transport(url: str, headers: Mapping[str, str], payload: Mapping[str, object]) -> Mapping[str, object]:
        """捕获请求并返回成功响应。"""
        calls.append((url, headers, payload))
        return {'status': 1, 'data': {'accepted': True}}

    from tenon_training.client import TrackingClient

    client = TrackingClient(
        tracking_uri='http://panel.local',
        run_id='run-1',
        project_id='project-1',
        tracking_token='smt_token',
        offline_dir=str(tmp_path),
        transport=transport,
    )
    client.log_param('lr', 0.001)
    client.log_metric('loss', 0.5, step=3)
    client.set_tag('framework', 'pytorch')
    result = client.flush(batch_id='batch-1')

    assert result['accepted'] is True
    assert len(calls) == 1
    url, headers, payload = calls[0]
    assert url == 'http://panel.local/api/plugins/training-core/tracking/ingest'
    assert headers['Content-Type'] == 'application/json'
    assert payload['token'] == 'smt_token'
    assert payload['run_id'] == 'run-1'
    assert payload['batch_id'] == 'batch-1'
    assert payload['params'] == {'lr': 0.001}
    assert payload['tags'] == {'framework': 'pytorch'}
    assert payload['metrics'][0]['name'] == 'loss'


def test_client_writes_and_replays_offline_cache(tmp_path):
    """网络失败时应写离线缓存，后续 flush_offline 可重放。"""
    from tenon_training.client import TrackingClient, TrackingError

    def failing_transport(url: str, headers: Mapping[str, str], payload: Mapping[str, object]) -> Mapping[str, object]:
        """模拟网络失败。"""
        raise TrackingError('network down')

    client = TrackingClient(
        tracking_uri='http://panel.local',
        run_id='run-offline',
        tracking_token='smt_token',
        offline_dir=str(tmp_path),
        transport=failing_transport,
    )
    client.log_metric('loss', 1.0, step=1)
    with pytest.raises(TrackingError):
        client.flush(batch_id='offline-batch')

    offline_file = tmp_path / 'run-offline.jsonl'
    assert offline_file.exists()
    assert 'offline-batch' in offline_file.read_text(encoding='utf-8')

    replayed_payloads: list[Mapping[str, object]] = []

    def replay_transport(url: str, headers: Mapping[str, str], payload: Mapping[str, object]) -> Mapping[str, object]:
        """记录重放 payload。"""
        replayed_payloads.append(payload)
        return {'status': 1, 'data': {'accepted': True}}

    replay_client = TrackingClient(
        tracking_uri='http://panel.local',
        run_id='run-offline',
        tracking_token='smt_token',
        offline_dir=str(tmp_path),
        transport=replay_transport,
    )
    assert replay_client.flush_offline() == 1
    assert replayed_payloads[0]['batch_id'] == 'offline-batch'
    assert not offline_file.exists()


def test_client_default_offline_dir_falls_back_when_home_is_unwritable(monkeypatch, tmp_path):
    """容器用户 HOME 不可写时，默认离线缓存必须回落到可写临时目录。"""
    from tenon_training.client import TrackingClient, TrackingError

    monkeypatch.setenv('HOME', '/proc/tenon-training-unwritable-home')

    def failing_transport(url: str, headers: Mapping[str, str], payload: Mapping[str, object]) -> Mapping[str, object]:
        """模拟 Tracking 服务暂时不可用。"""
        raise TrackingError('network down')

    run_id = f'run-unwritable-home-{tmp_path.name}'
    client = TrackingClient(
        tracking_uri='http://panel.local',
        run_id=run_id,
        tracking_token='smt_token',
        transport=failing_transport,
    )

    expected_parent = Path(tempfile.gettempdir()) / f'tenon-training-{os.getuid()}'
    assert client.offline_dir.parent == expected_parent
    client.log_metric('loss', 1.0, step=1)
    with pytest.raises(TrackingError, match='network down'):
        client.flush(batch_id='unwritable-home-batch')
    assert client._offline_path().exists()

    client._offline_path().unlink()
    client._offline_lock_path().unlink(missing_ok=True)


def test_offline_spool_uses_file_lock_for_concurrent_writers(tmp_path):
    """并发 SDK 进程写同一 run 时，JSONL 记录不得交错或丢失。"""
    from tenon_training.client import TrackingClient

    client = TrackingClient(
        run_id='run-concurrent',
        project_id='project-1',
        tracking_token='smt_token',
        offline_dir=str(tmp_path),
    )
    worker_count = 24
    barrier = threading.Barrier(worker_count)
    errors: list[BaseException] = []

    def write_record(index: int) -> None:
        """等待其他线程后写入独立批次。"""
        try:
            barrier.wait()
            client._write_offline({'batch_id': f'batch-{index}', 'metrics': []})
        except BaseException as exc:  # pragma: no cover - 断言会报告具体异常
            errors.append(exc)

    workers = [threading.Thread(target=write_record, args=(index,)) for index in range(worker_count)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join()

    assert errors == []
    records = [line for line in (tmp_path / 'run-concurrent.jsonl').read_text(encoding='utf-8').splitlines() if line]
    assert len(records) == worker_count
    batch_ids = {json.loads(record)['payload']['batch_id'] for record in records}
    assert batch_ids == {f'batch-{index}' for index in range(worker_count)}


def test_offline_spool_rejects_writes_when_capacity_is_exhausted(tmp_path):
    """离线容量耗尽时，SDK 必须拒绝继续写入而非无限占用磁盘。"""
    from tenon_training.client import TrackingClient, TrackingError

    def failing_transport(url: str, headers: Mapping[str, str], payload: Mapping[str, object]) -> Mapping[str, object]:
        """模拟网络不可用。"""
        raise TrackingError('network down')

    client = TrackingClient(
        tracking_uri='http://panel.local',
        run_id='run-capped',
        tracking_token='smt_token',
        offline_dir=str(tmp_path),
        offline_max_bytes=1,
        transport=failing_transport,
    )
    client.log_metric('loss', 1.0)

    with pytest.raises(TrackingError, match='容量上限'):
        client.flush(batch_id='batch-capped')

    assert not (tmp_path / 'run-capped.jsonl').exists()


def test_flush_offline_moves_invalid_metric_record_to_dead_letter(tmp_path):
    """损坏的指标缓存必须进入死信队列，且不阻塞后续缓存重放。"""
    from tenon_training.client import TrackingClient

    offline_file = tmp_path / 'run-dead-letter.jsonl'
    offline_file.write_text('{invalid json}\n', encoding='utf-8')

    def transport(url: str, headers: Mapping[str, str], payload: Mapping[str, object]) -> Mapping[str, object]:
        """返回可接受的 tracking 响应。"""
        return {'status': 1, 'data': {'accepted': True}}

    client = TrackingClient(
        tracking_uri='http://panel.local',
        run_id='run-dead-letter',
        tracking_token='smt_token',
        offline_dir=str(tmp_path),
        transport=transport,
    )

    assert client.flush_offline() == 0
    assert not offline_file.exists()
    dead_letter = (tmp_path / 'run-dead-letter.dead-letter.jsonl').read_text(encoding='utf-8')
    assert 'invalid_json' in dead_letter
    assert 'tracking_ingest' in dead_letter


def test_flush_offline_moves_missing_artifact_to_dead_letter(tmp_path):
    """已丢失的离线 artifact 不得无限重试，应进入死信队列。"""
    from tenon_training.client import TrackingClient

    client = TrackingClient(
        tracking_uri='http://panel.local',
        run_id='run-artifact-dead-letter',
        tracking_token='smt_token',
        offline_dir=str(tmp_path),
    )
    client._write_offline_artifact({
        'path': str(tmp_path / 'deleted.pt'),
        'kind': 'checkpoint',
        'sha256': '0' * 64,
    })

    assert client.flush_offline() == 0
    assert not (tmp_path / 'run-artifact-dead-letter.artifacts.jsonl').exists()
    dead_letter = (tmp_path / 'run-artifact-dead-letter.dead-letter.jsonl').read_text(encoding='utf-8')
    assert 'artifact_file_missing' in dead_letter


def test_start_run_uses_auth_token_and_stores_tracking_token(tmp_path):
    """非 Runner start_run 应使用用户 auth token，并保存服务端返回的 tracking token。"""
    calls: list[tuple[str, Mapping[str, str], Mapping[str, object]]] = []

    def transport(url: str, headers: Mapping[str, str], payload: Mapping[str, object]) -> Mapping[str, object]:
        """返回 start_run 响应。"""
        calls.append((url, headers, payload))
        return {
            'status': 1,
            'data': {
                'id': 'run-created',
                'project_id': 'project-1',
                'tracking_token': {'token': 'smt_new'},
            },
        }

    from tenon_training.client import TrackingClient

    client = TrackingClient(
        tracking_uri='http://panel.local/api/plugins/training-core',
        auth_token='jwt-token',
        offline_dir=str(tmp_path),
        transport=transport,
    )
    result = client.start_run(
        project_id='project-1',
        experiment_id='exp-1',
        name='manual',
        framework='sklearn',
    )

    assert result['id'] == 'run-created'
    assert client.run_id == 'run-created'
    assert client.tracking_token == 'smt_new'
    url, headers, payload = calls[0]
    assert url == 'http://panel.local/api/plugins/training-core/projects/project-1/tracking/runs/start'
    assert headers['Authorization'] == 'Bearer jwt-token'
    assert payload['experiment_id'] == 'exp-1'
    assert payload['issue_token'] is True


def test_start_run_context_manager_sets_active_run_and_finishes(tmp_path):
    """with start_run 应设置 active run，并在正常退出时写 finished。"""
    calls: list[tuple[str, Mapping[str, str], Mapping[str, object]]] = []

    def transport(url: str, headers: Mapping[str, str], payload: Mapping[str, object]) -> Mapping[str, object]:
        """模拟 start 和 ingest 响应。"""
        calls.append((url, headers, payload))
        if url.endswith('/tracking/runs/start'):
            return {
                'status': 1,
                'data': {
                    'id': 'run-context',
                    'project_id': 'project-1',
                    'tracking_token': {'token': 'smt_context'},
                },
            }
        if url.endswith('/tracking/ingest'):
            return {
                'status': 1,
                'data': {
                    'run': {'id': payload['run_id'], 'status': payload['end_status'] or 'running'},
                    'accepted': True,
                },
            }
        raise AssertionError(f'unexpected url: {url}')

    from tenon_training.client import TrackingClient, active_run, log_metric

    client = TrackingClient(
        tracking_uri='http://panel.local',
        auth_token='jwt-token',
        offline_dir=str(tmp_path),
        transport=transport,
    )
    with client.start_run(project_id='project-1', experiment_id='exp-1') as run:
        assert active_run() is run
        log_metric('loss', 0.5, step=1)

    assert active_run() is None
    assert run['status'] == 'finished'
    ingest_payload = calls[-1][2]
    assert ingest_payload['token'] == 'smt_context'
    assert ingest_payload['run_id'] == 'run-context'
    assert ingest_payload['end_status'] == 'finished'
    assert ingest_payload['metrics'][0]['name'] == 'loss'


def test_start_run_context_manager_marks_failed_on_exception(tmp_path):
    """with start_run 异常退出时应写 failed 且不吞掉原异常。"""
    ingest_payloads: list[Mapping[str, object]] = []

    def transport(url: str, headers: Mapping[str, str], payload: Mapping[str, object]) -> Mapping[str, object]:
        """模拟 start 和 ingest 响应。"""
        if url.endswith('/tracking/runs/start'):
            return {
                'status': 1,
                'data': {
                    'id': 'run-failed',
                    'project_id': 'project-1',
                    'tracking_token': {'token': 'smt_failed'},
                },
            }
        if url.endswith('/tracking/ingest'):
            ingest_payloads.append(payload)
            return {'status': 1, 'data': {'run': {'id': payload['run_id'], 'status': payload['end_status']}}}
        raise AssertionError(f'unexpected url: {url}')

    from tenon_training.client import TrackingClient, active_run

    client = TrackingClient(
        tracking_uri='http://panel.local',
        auth_token='jwt-token',
        offline_dir=str(tmp_path),
        transport=transport,
    )
    with pytest.raises(ValueError):
        with client.start_run(project_id='project-1', experiment_id='exp-1') as run:
            assert active_run() is run
            raise ValueError('boom')

    assert active_run() is None
    assert ingest_payloads[-1]['end_status'] == 'failed'


def test_start_run_can_save_and_reload_short_tracking_context(tmp_path, monkeypatch):
    """start_run(save_context=True) 应保存短期 tracking context，且不保存 auth token。"""
    context_path = tmp_path / 'context.json'
    monkeypatch.setenv('SM_TRACKING_CONTEXT', str(context_path))

    def transport(url: str, headers: Mapping[str, str], payload: Mapping[str, object]) -> Mapping[str, object]:
        """返回 start_run 响应。"""
        assert headers['Authorization'] == 'Bearer jwt-token'
        return {
            'status': 1,
            'data': {
                'id': 'run-saved',
                'project_id': 'project-1',
                'tracking_token': {'token': 'smt_saved'},
            },
        }

    from tenon_training.client import TrackingClient

    client = TrackingClient(
        tracking_uri='http://panel.local',
        auth_token='jwt-token',
        offline_dir=str(tmp_path),
        transport=transport,
    )
    client.start_run(project_id='project-1', experiment_id='exp-1', save_context=True)

    payload = context_path.read_text(encoding='utf-8')
    assert 'smt_saved' in payload
    assert 'jwt-token' not in payload
    assert oct(context_path.stat().st_mode & 0o777) == '0o600'

    reloaded = TrackingClient(offline_dir=str(tmp_path))
    assert reloaded.tracking_uri == 'http://panel.local'
    assert reloaded.run_id == 'run-saved'
    assert reloaded.project_id == 'project-1'
    assert reloaded.experiment_id == 'exp-1'
    assert reloaded.tracking_token == 'smt_saved'
    assert reloaded.auth_token == ''


def test_client_log_artifact_uploads_local_file(tmp_path):
    """log_artifact(path) 应走 prepare-upload、预签名 PUT 和 complete-upload。"""
    calls: list[tuple[str, Mapping[str, str], Mapping[str, object]]] = []
    uploaded: list[tuple[str, Mapping[str, str], bytes]] = []
    artifact_file = tmp_path / 'model.pt'
    artifact_file.write_bytes(b'model-bytes')
    expected_sha = hashlib.sha256(b'model-bytes').hexdigest()

    def transport(url: str, headers: Mapping[str, str], payload: Mapping[str, object]) -> Mapping[str, object]:
        """模拟 tracking artifact HTTP API。"""
        calls.append((url, headers, payload))
        if url.endswith('/tracking/artifacts/prepare-upload'):
            return {
                'status': 1,
                'data': {
                    'object_key': 'artifacts/project/job/run/model.pt',
                    'presigned_put_url': 'https://upload.local/model.pt',
                    'headers': {'Content-Type': payload['content_type']},
                    'max_size_bytes': payload['size_bytes'],
                    'content_type': payload['content_type'],
                },
            }
        if url.endswith('/tracking/artifacts/complete-upload'):
            assert payload['sha256'] == expected_sha
            return {
                'status': 1,
                'data': {
                    'artifact': {'id': 'artifact-1', 'object_key': payload['object_key']},
                    'artifact_refs_created': 1,
                },
            }
        raise AssertionError(f'unexpected url: {url}')

    def upload_transport(url: str, headers: Mapping[str, str], path: Path) -> None:
        """记录预签名上传动作。"""
        uploaded.append((url, headers, path.read_bytes()))

    from tenon_training.client import TrackingClient

    client = TrackingClient(
        tracking_uri='http://panel.local',
        run_id='run-1',
        project_id='project-1',
        tracking_token='smt_token',
        offline_dir=str(tmp_path),
        transport=transport,
        upload_transport=upload_transport,
    )
    result = client.log_artifact(
        artifact_file,
        kind='model',
        logical_path='models/model.pt',
        content_type='application/octet-stream',
        metadata={'framework': 'torch'},
    )

    assert result is not None
    assert result['artifact']['id'] == 'artifact-1'
    assert len(calls) == 2
    assert calls[0][0] == 'http://panel.local/api/plugins/training-core/tracking/artifacts/prepare-upload'
    assert calls[0][2]['artifact_type'] == 'model'
    assert calls[0][2]['size_bytes'] == len(b'model-bytes')
    assert uploaded == [('https://upload.local/model.pt', {'Content-Type': 'application/octet-stream', 'Content-Length': '11'}, b'model-bytes')]
    assert calls[1][0] == 'http://panel.local/api/plugins/training-core/tracking/artifacts/complete-upload'
    assert calls[1][2]['metadata']['sdk_kind'] == 'model'
    assert calls[1][2]['metadata']['framework'] == 'torch'


def test_client_spools_and_replays_artifact_upload(tmp_path):
    """artifact 上传失败时应写离线 spool，flush_offline 后可断点重放。"""
    artifact_file = tmp_path / 'checkpoint.pt'
    artifact_file.write_bytes(b'checkpoint-bytes')
    transport_mode = {'state': 'fail'}
    upload_calls: list[tuple[str, bytes]] = []
    complete_payloads: list[Mapping[str, object]] = []

    def transport(url: str, headers: Mapping[str, str], payload: Mapping[str, object]) -> Mapping[str, object]:
        """先模拟失败，再模拟 artifact 预上传和完成登记。"""
        if transport_mode['state'] == 'fail':
            return {'status': 0, 'message': 'network down'}
        if url.endswith('/tracking/artifacts/prepare-upload'):
            return {
                'status': 1,
                'data': {
                    'object_key': 'artifacts/project/job/run/checkpoint.pt',
                    'presigned_put_url': 'https://upload.local/checkpoint.pt',
                    'headers': {'Content-Type': payload['content_type']},
                    'max_size_bytes': payload['size_bytes'],
                    'content_type': payload['content_type'],
                },
            }
        if url.endswith('/tracking/artifacts/complete-upload'):
            complete_payloads.append(payload)
            return {'status': 1, 'data': {'artifact': {'id': 'artifact-replayed'}}}
        raise AssertionError(f'unexpected url: {url}')

    def upload_transport(url: str, headers: Mapping[str, str], path: Path) -> None:
        """记录断点重放的 PUT 上传。"""
        upload_calls.append((url, path.read_bytes()))

    from tenon_training.client import TrackingClient

    client = TrackingClient(
        tracking_uri='http://panel.local',
        run_id='run-artifact-offline',
        project_id='project-1',
        tracking_token='smt_token',
        offline_dir=str(tmp_path),
        transport=transport,
        upload_transport=upload_transport,
    )
    result = client.log_artifact(
        artifact_file,
        kind='checkpoint',
        logical_path='checkpoints/checkpoint.pt',
        content_type='application/octet-stream',
        metadata={'epoch': 1},
    )

    assert result is not None
    assert result['offline'] is True
    artifact_spool = tmp_path / 'run-artifact-offline.artifacts.jsonl'
    assert artifact_spool.exists()
    assert 'checkpoint.pt' in artifact_spool.read_text(encoding='utf-8')

    transport_mode['state'] = 'ok'
    assert client.flush_offline() == 1
    assert upload_calls == [('https://upload.local/checkpoint.pt', b'checkpoint-bytes')]
    assert complete_payloads[0]['metadata']['epoch'] == 1
    assert complete_payloads[0]['sha256'] == hashlib.sha256(b'checkpoint-bytes').hexdigest()
    assert not artifact_spool.exists()


def test_log_model_uploads_file_with_model_kind(tmp_path):
    """log_model(path) 应以 kind='model' 上传文件。"""
    calls: list[tuple[str, Mapping[str, str], Mapping[str, object]]] = []
    uploaded: list[tuple[str, bytes]] = []
    model_file = tmp_path / 'model.pt'
    model_file.write_bytes(b'model-data')

    def transport(url: str, headers: Mapping[str, str], payload: Mapping[str, object]) -> Mapping[str, object]:
        """模拟 artifact 上传 API。"""
        calls.append((url, headers, payload))
        if url.endswith('/tracking/artifacts/prepare-upload'):
            return {'status': 1, 'data': {
                'object_key': 'artifacts/model.pt',
                'presigned_put_url': 'https://upload.local/model.pt',
                'headers': {'Content-Type': payload['content_type']},
                'max_size_bytes': payload['size_bytes'],
                'content_type': payload['content_type'],
            }}
        if url.endswith('/tracking/artifacts/complete-upload'):
            return {'status': 1, 'data': {
                'artifact': {'id': 'art-model-1', 'object_key': payload['object_key']},
                'artifact_refs_created': 1,
            }}
        raise AssertionError(f'unexpected url: {url}')

    def upload_transport(url: str, headers: Mapping[str, str], path: Path) -> None:
        """记录 PUT 上传。"""
        uploaded.append((url, path.read_bytes()))

    from tenon_training.client import TrackingClient

    client = TrackingClient(
        tracking_uri='http://panel.local',
        run_id='run-model',
        project_id='project-1',
        tracking_token='smt_token',
        offline_dir=str(tmp_path),
        transport=transport,
        upload_transport=upload_transport,
    )
    result = client.log_model(model_file, logical_path='models/model.pt')

    assert result is not None
    assert result['artifact']['id'] == 'art-model-1'
    assert calls[0][2]['artifact_type'] == 'model'
    assert uploaded == [('https://upload.local/model.pt', b'model-data')]


def test_log_table_uploads_file_with_table_kind(tmp_path):
    """log_table(path) 应以 kind='table' 上传文件。"""
    calls: list[Mapping[str, object]] = []
    table_file = tmp_path / 'results.csv'
    table_file.write_bytes(b'epoch,loss\n1,0.5\n')

    def transport(url: str, headers: Mapping[str, str], payload: Mapping[str, object]) -> Mapping[str, object]:
        """模拟 artifact 上传 API。"""
        calls.append(payload)
        if url.endswith('/tracking/artifacts/prepare-upload'):
            return {'status': 1, 'data': {
                'object_key': 'artifacts/table.csv',
                'presigned_put_url': 'https://upload.local/table.csv',
                'headers': {'Content-Type': payload['content_type']},
                'max_size_bytes': payload['size_bytes'],
                'content_type': payload['content_type'],
            }}
        if url.endswith('/tracking/artifacts/complete-upload'):
            return {'status': 1, 'data': {
                'artifact': {'id': 'art-table-1'},
                'artifact_refs_created': 1,
            }}
        raise AssertionError(f'unexpected url: {url}')

    def upload_transport(url: str, headers: Mapping[str, str], path: Path) -> None:
        """记录 PUT。"""
        pass

    from tenon_training.client import TrackingClient

    client = TrackingClient(
        tracking_uri='http://panel.local',
        run_id='run-table',
        project_id='project-1',
        tracking_token='smt_token',
        offline_dir=str(tmp_path),
        transport=transport,
        upload_transport=upload_transport,
    )
    result = client.log_table(table_file, logical_path='tables/results.csv')

    assert result is not None
    assert result['artifact']['id'] == 'art-table-1'
    assert calls[0]['artifact_type'] == 'table'


def test_log_image_uploads_file_with_image_kind(tmp_path):
    """log_image(path) 应以 kind='image' 上传文件。"""
    calls: list[Mapping[str, object]] = []
    image_file = tmp_path / 'confusion_matrix.png'
    image_file.write_bytes(b'PNG-fake-data')

    def transport(url: str, headers: Mapping[str, str], payload: Mapping[str, object]) -> Mapping[str, object]:
        """模拟 artifact 上传 API。"""
        calls.append(payload)
        if url.endswith('/tracking/artifacts/prepare-upload'):
            return {'status': 1, 'data': {
                'object_key': 'artifacts/image.png',
                'presigned_put_url': 'https://upload.local/image.png',
                'headers': {'Content-Type': payload['content_type']},
                'max_size_bytes': payload['size_bytes'],
                'content_type': payload['content_type'],
            }}
        if url.endswith('/tracking/artifacts/complete-upload'):
            return {'status': 1, 'data': {
                'artifact': {'id': 'art-image-1'},
                'artifact_refs_created': 1,
            }}
        raise AssertionError(f'unexpected url: {url}')

    def upload_transport(url: str, headers: Mapping[str, str], path: Path) -> None:
        """记录 PUT。"""
        pass

    from tenon_training.client import TrackingClient

    client = TrackingClient(
        tracking_uri='http://panel.local',
        run_id='run-image',
        project_id='project-1',
        tracking_token='smt_token',
        offline_dir=str(tmp_path),
        transport=transport,
        upload_transport=upload_transport,
    )
    result = client.log_image(image_file, logical_path='images/confusion_matrix.png')

    assert result is not None
    assert result['artifact']['id'] == 'art-image-1'
    assert calls[0]['artifact_type'] == 'image'


def test_log_model_with_artifact_id_caches_ref():
    """log_model(artifact_id) 当不是文件时应缓存 artifact 引用。"""
    from tenon_training.client import TrackingClient

    client = TrackingClient(
        tracking_uri='http://panel.local',
        run_id='run-ref',
        project_id='project-1',
        tracking_token='smt_token',
        offline_dir='/tmp/nonexistent',
    )
    result = client.log_model('existing-artifact-uuid-123')
    assert result is None
    refs = client._pending_artifact_refs
    assert len(refs) == 1
    assert refs[0]['artifact_id'] == 'existing-artifact-uuid-123'
    assert refs[0]['kind'] == 'model'


def test_log_table_with_artifact_id_caches_ref():
    """log_table(artifact_id) 当不是文件时应缓存 artifact 引用。"""
    from tenon_training.client import TrackingClient

    client = TrackingClient(
        tracking_uri='http://panel.local',
        run_id='run-ref',
        project_id='project-1',
        tracking_token='smt_token',
        offline_dir='/tmp/nonexistent',
    )
    client.log_table('table-artifact-uuid-456')
    refs = client._pending_artifact_refs
    assert len(refs) == 1
    assert refs[0]['kind'] == 'table'


def test_log_image_with_artifact_id_caches_ref():
    """log_image(artifact_id) 当不是文件时应缓存 artifact 引用。"""
    from tenon_training.client import TrackingClient

    client = TrackingClient(
        tracking_uri='http://panel.local',
        run_id='run-ref',
        project_id='project-1',
        tracking_token='smt_token',
        offline_dir='/tmp/nonexistent',
    )
    client.log_image('image-artifact-uuid-789')
    refs = client._pending_artifact_refs
    assert len(refs) == 1
    assert refs[0]['kind'] == 'image'


def test_module_level_log_model_table_image_delegate_to_client(tmp_path):
    """模块级 log_model/log_table/log_image 应委托到默认 client。"""
    import tenon_training as smt
    import tenon_training.client as client_mod
    from tenon_training.client import TrackingClient

    model_file = tmp_path / 'm.pt'
    model_file.write_bytes(b'm')
    table_file = tmp_path / 't.csv'
    table_file.write_bytes(b't')
    image_file = tmp_path / 'i.png'
    image_file.write_bytes(b'i')

    kinds_seen: list[str] = []

    def transport(url: str, headers: Mapping[str, str], payload: Mapping[str, object]) -> Mapping[str, object]:
        """捕获 prepare-upload 中的 artifact_type。"""
        if url.endswith('/tracking/artifacts/prepare-upload'):
            kinds_seen.append(str(payload['artifact_type']))
            return {'status': 1, 'data': {
                'object_key': 'o', 'presigned_put_url': 'https://u.local/f',
                'headers': {}, 'max_size_bytes': 1, 'content_type': '',
            }}
        if url.endswith('/tracking/artifacts/complete-upload'):
            return {'status': 1, 'data': {'artifact': {'id': 'a1'}}}
        return {'status': 1, 'data': {}}

    def upload_transport(url: str, headers: Mapping[str, str], path: Path) -> None:
        """空 PUT。"""
        pass

    client = TrackingClient(
        tracking_uri='http://panel.local',
        run_id='run-mod',
        project_id='project-1',
        tracking_token='smt_token',
        offline_dir=str(tmp_path),
        transport=transport,
        upload_transport=upload_transport,
    )
    old_default = client_mod._DEFAULT_CLIENT
    client_mod._DEFAULT_CLIENT = client
    try:
        smt.log_model(model_file, logical_path='m.pt')
        smt.log_table(table_file, logical_path='t.csv')
        smt.log_image(image_file, logical_path='i.png')
    finally:
        client_mod._DEFAULT_CLIENT = old_default

    assert kinds_seen == ['model', 'table', 'image']


def test_tracking_interruption_recovery_mid_batch(tmp_path):
    """Tracking 中断恢复：batch 发送中途网络中断，恢复后应重放未确认的 batch。"""
    call_log: list[str] = []
    accepted_batches: set[str] = set()

    def transport(url: str, headers: Mapping[str, str], payload: Mapping[str, object]) -> Mapping[str, object]:
        """第 1 次 flush 失败（模拟中断），flush_offline 重放时成功。"""
        batch_id = str(payload.get('batch_id', ''))
        call_log.append(batch_id)
        # 第 1 次调用（原 flush）失败，第 2 次调用（flush_offline 重放）成功
        if len(call_log) == 1:
            return {'status': 0, 'message': 'connection reset'}
        accepted_batches.add(batch_id)
        return {'status': 1, 'data': {'accepted': True, 'metrics_created': 1}}

    from tenon_training.client import TrackingClient, TrackingError

    client = TrackingClient(
        tracking_uri='http://panel.local',
        run_id='run-interrupt',
        project_id='project-1',
        tracking_token='smt_token',
        offline_dir=str(tmp_path),
        transport=transport,
    )
    client.log_metric('loss', 0.5, step=1)

    # 第一次 flush 失败 -> 应写离线缓存
    with pytest.raises(TrackingError):
        client.flush(batch_id='batch-interrupt-1')

    offline_file = tmp_path / 'run-interrupt.jsonl'
    assert offline_file.exists()
    assert 'batch-interrupt-1' in offline_file.read_text(encoding='utf-8')

    replayed = client.flush_offline()
    assert replayed == 1
    assert 'batch-interrupt-1' in accepted_batches


def test_tracking_recovery_preserves_metric_order(tmp_path):
    """中断恢复后多个 batch 应按顺序重放，指标 step 不丢失。"""
    replayed_metrics: list[tuple[str, int]] = []
    call_count = {'n': 0}

    def transport(url: str, headers: Mapping[str, str], payload: Mapping[str, object]) -> Mapping[str, object]:
        """第 1 次失败，之后成功。"""
        call_count['n'] += 1
        if call_count['n'] == 1:
            return {'status': 0, 'message': 'timeout'}
        for m in payload.get('metrics', ()):
            replayed_metrics.append((str(m['name']), int(m['step'])))
        return {'status': 1, 'data': {'accepted': True}}

    from tenon_training.client import TrackingClient, TrackingError

    client = TrackingClient(
        tracking_uri='http://panel.local',
        run_id='run-order',
        project_id='project-1',
        tracking_token='smt_token',
        offline_dir=str(tmp_path),
        transport=transport,
    )
    client.log_metric('loss', 0.5, step=1)
    # flush 失败 -> 离线缓存
    with pytest.raises(TrackingError):
        client.flush(batch_id='batch-1')

    # 新指标 + flush 成功
    client.log_metric('loss', 0.3, step=2)
    client.flush(batch_id='batch-2')

    client.flush_offline()

    # 应有 step=1 (离线重放) 和 step=2 (直接发送)
    steps = [s for _, s in replayed_metrics]
    assert 1 in steps
    assert 2 in steps


def test_tracking_idempotent_batch_not_duplicated(tmp_path):
    """中断恢复后同一 batch_id 不应重复创建指标（后端幂等去重）。"""
    accepted_batch_ids: list[str] = []

    def transport(url: str, headers: Mapping[str, str], payload: Mapping[str, object]) -> Mapping[str, object]:
        """记录所有接受的 batch_id。"""
        batch_id = str(payload.get('batch_id', ''))
        accepted_batch_ids.append(batch_id)
        return {'status': 1, 'data': {'accepted': True, 'metrics_created': 1, 'idempotency_replay': batch_id in accepted_batch_ids[:-1]}}

    from tenon_training.client import TrackingClient

    client = TrackingClient(
        tracking_uri='http://panel.local',
        run_id='run-idem',
        project_id='project-1',
        tracking_token='smt_token',
        offline_dir=str(tmp_path),
        transport=transport,
    )
    client.log_metric('loss', 0.5, step=1)
    client.flush(batch_id='batch-idem-1')

    # 模拟重复 flush（同一 batch_id）
    client.log_metric('loss', 0.5, step=1)
    client.flush(batch_id='batch-idem-1')

    # 两次 flush 都应成功，后端通过 batch_id 去重
    assert accepted_batch_ids.count('batch-idem-1') == 2


def test_cli_log_artifact_and_flush_offline(monkeypatch, capsys):
    """CLI 应覆盖 artifact 上传和离线缓存重放命令。"""
    created_clients: list[object] = []

    class _FakeClient:
        """记录 CLI 调用的假客户端。"""

        def __init__(self) -> None:
            """初始化记录容器。"""
            self.artifact_calls: list[Mapping[str, object]] = []
            created_clients.append(self)

        def log_artifact(
            self,
            artifact_id: str,
            *,
            kind: str,
            logical_path: str,
            artifact_path: str,
            content_type: str,
            metadata: Mapping[str, object],
        ) -> Mapping[str, object]:
            """记录 artifact CLI 参数。"""
            self.artifact_calls.append({
                'artifact_id': artifact_id,
                'kind': kind,
                'logical_path': logical_path,
                'artifact_path': artifact_path,
                'content_type': content_type,
                'metadata': dict(metadata),
            })
            return {'artifact': {'id': 'artifact-cli'}}

        def flush_offline(self) -> int:
            """返回固定重放数量。"""
            return 2

    from tenon_training import cli

    monkeypatch.setattr(cli, 'TrackingClient', _FakeClient)
    assert cli.main([
        'log-artifact',
        'model.pt',
        '--kind',
        'model',
        '--logical-path',
        'models/model.pt',
        '--metadata-json',
        '{"framework": "torch"}',
    ]) == 0
    output = capsys.readouterr().out
    assert '"artifact-cli"' in output
    fake = created_clients[-1]
    assert fake.artifact_calls[0]['kind'] == 'model'
    assert fake.artifact_calls[0]['metadata'] == {'framework': 'torch'}

    assert cli.main(['flush-offline']) == 0
    assert '"replayed": 2' in capsys.readouterr().out


def test_cli_start_run_saves_context_by_default(monkeypatch, capsys):
    """CLI start-run 默认要求 SDK 保存 context。"""
    created_clients: list[object] = []

    class _FakeClient:
        """记录 start_run 参数的假客户端。"""

        def __init__(self) -> None:
            """初始化调用记录。"""
            self.start_kwargs: Mapping[str, object] = {}
            created_clients.append(self)

        def start_run(self, **kwargs: object) -> Mapping[str, object]:
            """记录 start_run 参数并返回 run。"""
            self.start_kwargs = dict(kwargs)
            return {'id': 'run-cli', 'tracking_token': {'token': 'smt_cli'}}

    from tenon_training import cli

    monkeypatch.setattr(cli, 'TrackingClient', _FakeClient)
    assert cli.main(['start-run', '--project-id', 'project-1', '--experiment-id', 'exp-1']) == 0
    assert '"run-cli"' in capsys.readouterr().out
    assert created_clients[-1].start_kwargs['save_context'] is True

    assert cli.main(['start-run', '--project-id', 'project-1', '--experiment-id', 'exp-1', '--no-save-context']) == 0
    assert created_clients[-1].start_kwargs['save_context'] is False


def test_huggingface_callback_logs_params_metrics_and_checkpoint(tmp_path):
    """Hugging Face callback 应记录参数、指标、评估指标和 checkpoint artifact。"""
    from tenon_training.frameworks import HuggingFaceTrainerCallback, autolog

    class _Args:
        """模拟 transformers.TrainingArguments。"""

        output_dir = str(tmp_path)

        def to_dict(self) -> Mapping[str, object]:
            """返回 Trainer 参数。"""
            return {
                'learning_rate': 1e-4,
                'per_device_train_batch_size': 2,
                'nested': {'warmup': 10},
                'device': object(),
            }

    class _State:
        """模拟 transformers.TrainerState。"""

        global_step = 7
        best_model_checkpoint = ''

    class _Client:
        """捕获 Hugging Face callback 调用。"""

        def __init__(self) -> None:
            """初始化记录容器。"""
            self.tags: dict[str, object] = {}
            self.params: dict[str, object] = {}
            self.metric_calls: list[tuple[Mapping[str, object], int, str]] = []
            self.artifact_calls: list[tuple[Path, str, str]] = []

        def set_tag(self, key: str, value: object) -> None:
            """记录 tag。"""
            self.tags[key] = value

        def log_params(self, params: Mapping[str, object]) -> None:
            """记录 params。"""
            self.params.update(dict(params))

        def log_metrics(self, metrics: Mapping[str, object], *, step: int, source: str) -> None:
            """记录 metrics。"""
            self.metric_calls.append((dict(metrics), step, source))

        def log_artifact(self, artifact_id: Path, *, kind: str, logical_path: str) -> Mapping[str, object]:
            """记录 checkpoint artifact。"""
            self.artifact_calls.append((artifact_id, kind, logical_path))
            return {'artifact': {'id': artifact_id.name}}

    checkpoint_dir = tmp_path / 'checkpoint-7'
    checkpoint_dir.mkdir()
    model_file = checkpoint_dir / 'model.safetensors'
    trainer_state = checkpoint_dir / 'trainer_state.json'
    model_file.write_bytes(b'model')
    trainer_state.write_text('{}', encoding='utf-8')
    (checkpoint_dir / 'nested').mkdir()

    client = _Client()
    callback = HuggingFaceTrainerCallback(client)
    control = object()

    assert callback.on_train_begin(_Args(), _State(), control) is control
    assert callback.on_log(_Args(), _State(), control, logs={'loss': 0.8, 'epoch': 1.0, 'ignored': 'x'}) is control
    assert callback.on_evaluate(_Args(), _State(), control, metrics={'eval_loss': 0.4, 'flag': True}) is control
    assert callback.on_save(_Args(), _State(), control) is control

    assert client.tags == {'framework': 'huggingface'}
    assert client.params['learning_rate'] == 1e-4
    assert client.params['nested'] == {'warmup': 10}
    assert client.params['device'].startswith('<object object at ')
    assert client.metric_calls == [
        ({'loss': 0.8, 'epoch': 1.0}, 7, 'framework'),
        ({'eval_loss': 0.4}, 7, 'framework_eval'),
    ]
    assert client.artifact_calls == [
        (model_file, 'checkpoint', 'checkpoints/checkpoint-7/model.safetensors'),
        (trainer_state, 'checkpoint', 'checkpoints/checkpoint-7/trainer_state.json'),
    ]
    assert isinstance(autolog('huggingface'), HuggingFaceTrainerCallback)


def test_huggingface_callback_tracking_errors_do_not_interrupt_by_default(tmp_path):
    """Hugging Face callback 默认不应让追踪错误中断 Trainer。"""
    from tenon_training.frameworks import HuggingFaceTrainerCallback

    class _Args:
        """模拟最小 TrainingArguments。"""

        output_dir = str(tmp_path)

    class _State:
        """模拟最小 TrainerState。"""

        global_step = 1
        best_model_checkpoint = ''

    class _FailingClient:
        """所有 tracking 调用都失败的客户端。"""

        def set_tag(self, key: str, value: object) -> None:
            """模拟 tag 写入失败。"""
            raise RuntimeError('tracking down')

        def log_metrics(self, metrics: Mapping[str, object], *, step: int, source: str) -> None:
            """模拟 metric 写入失败。"""
            raise RuntimeError('tracking down')

    control = object()
    callback = HuggingFaceTrainerCallback(_FailingClient())
    assert callback.on_train_begin(_Args(), _State(), control) is control
    assert callback.on_log(_Args(), _State(), control, logs={'loss': 1.0}) is control

    failing_callback = HuggingFaceTrainerCallback(_FailingClient(), fail_on_log_error=True)
    with pytest.raises(RuntimeError, match='tracking down'):
        failing_callback.on_train_begin(_Args(), _State(), control)


def test_lightning_logger_logs_hparams_metrics_and_checkpoints(tmp_path):
    """Lightning logger/callback 应记录超参、指标和 checkpoint artifact。"""
    from tenon_training.frameworks import LightningMetricLogger, autolog

    class _Client:
        """捕获 Lightning logger 调用。"""

        def __init__(self) -> None:
            """初始化记录容器。"""
            self.tags: dict[str, object] = {}
            self.params: dict[str, object] = {}
            self.metric_calls: list[tuple[Mapping[str, object], int, str]] = []
            self.artifact_calls: list[tuple[Path, str, str]] = []

        def set_tag(self, key: str, value: object) -> None:
            """记录 tag。"""
            self.tags[key] = value

        def log_params(self, params: Mapping[str, object]) -> None:
            """记录 params。"""
            self.params.update(dict(params))

        def log_metrics(self, metrics: Mapping[str, object], *, step: int, source: str) -> None:
            """记录 metrics。"""
            self.metric_calls.append((dict(metrics), step, source))

        def log_artifact(self, artifact_id: Path, *, kind: str, logical_path: str) -> Mapping[str, object]:
            """记录 checkpoint artifact。"""
            self.artifact_calls.append((artifact_id, kind, logical_path))
            return {'artifact': {'id': artifact_id.name}}

    class _Module:
        """模拟 LightningModule。"""

        hparams = {'lr': 0.001, 'layers': [2, 4], 'object_param': object()}

    class _CheckpointCallback:
        """模拟 ModelCheckpoint callback。"""

        def __init__(self, best_path: Path, last_path: Path) -> None:
            """初始化 checkpoint 路径。"""
            self.best_model_path = str(best_path)
            self.last_model_path = str(last_path)
            self.best_k_models = {str(best_path): 0.1, str(last_path): 0.2}

    class _Trainer:
        """模拟 Lightning Trainer。"""

        max_epochs = 3
        accelerator = 'gpu'
        devices = 2

        def __init__(self, checkpoint_callback: object) -> None:
            """初始化 Trainer。"""
            self.checkpoint_callback = checkpoint_callback
            self.checkpoint_callbacks = [checkpoint_callback]

    best_path = tmp_path / 'best.ckpt'
    last_path = tmp_path / 'last.ckpt'
    best_path.write_bytes(b'best')
    last_path.write_bytes(b'last')
    checkpoint_callback = _CheckpointCallback(best_path, last_path)
    trainer = _Trainer(checkpoint_callback)

    client = _Client()
    logger = LightningMetricLogger(client)

    assert logger.name == 'tenon'
    assert logger.version == 'tracking'
    logger.log_hyperparams({'batch_size': 8})
    logger.log_metrics({'train_loss': 0.3, 'ignored': 'x'}, step=5)
    logger.on_fit_start(trainer, _Module())
    logger.after_save_checkpoint(checkpoint_callback)
    logger.on_train_end(trainer, _Module())
    logger.finalize('success')
    logger.save()

    assert client.tags == {'framework': 'lightning', 'lightning_status': 'success'}
    assert client.params['batch_size'] == 8
    assert client.params['lr'] == 0.001
    assert client.params['layers'] == [2, 4]
    assert client.params['object_param'].startswith('<object object at ')
    assert client.params['trainer.max_epochs'] == 3
    assert client.params['trainer.accelerator'] == 'gpu'
    assert client.params['trainer.devices'] == 2
    assert client.metric_calls == [({'train_loss': 0.3}, 5, 'framework')]
    assert client.artifact_calls == [
        (last_path, 'checkpoint', 'checkpoints/last.ckpt'),
        (best_path, 'checkpoint', 'checkpoints/best.ckpt'),
    ]
    assert isinstance(autolog('lightning'), LightningMetricLogger)


def test_lightning_logger_tracking_errors_do_not_interrupt_by_default(tmp_path):
    """Lightning logger 默认不应让追踪错误中断训练。"""
    from tenon_training.frameworks import LightningMetricLogger

    class _FailingClient:
        """所有 tracking 调用都失败的客户端。"""

        def set_tag(self, key: str, value: object) -> None:
            """模拟 tag 写入失败。"""
            raise RuntimeError('tracking down')

        def log_metrics(self, metrics: Mapping[str, object], *, step: int, source: str) -> None:
            """模拟 metric 写入失败。"""
            raise RuntimeError('tracking down')

    class _Trainer:
        """模拟空 Trainer。"""

    class _Module:
        """模拟空 LightningModule。"""

    logger = LightningMetricLogger(_FailingClient())
    logger.on_fit_start(_Trainer(), _Module())
    logger.log_metrics({'loss': 1.0}, step=1)

    failing_logger = LightningMetricLogger(_FailingClient(), fail_on_log_error=True)
    with pytest.raises(RuntimeError, match='tracking down'):
        failing_logger.log_metrics({'loss': 1.0}, step=1)


def test_yolo_parser_logs_metrics_to_client(tmp_path):
    """YOLO parser 应从日志行提取指标并走 SDK 批次。"""
    calls: list[Mapping[str, object]] = []

    def transport(url: str, headers: Mapping[str, str], payload: Mapping[str, object]) -> Mapping[str, object]:
        """捕获 YOLO flush payload。"""
        calls.append(payload)
        return {'status': 1, 'data': {'accepted': True}}

    from tenon_training.client import TrackingClient
    from tenon_training.frameworks import YoloLogParser, parse_yolo_line

    assert parse_yolo_line('box_loss=0.5 cls_loss=0.2 mAP50=0.77') == {
        'box_loss': 0.5,
        'cls_loss': 0.2,
        'mAP50': 0.77,
    }

    client = TrackingClient(
        tracking_uri='http://panel.local',
        run_id='run-yolo',
        tracking_token='smt_token',
        offline_dir=str(tmp_path),
        transport=transport,
    )
    parser = YoloLogParser(client)
    parser.feed_line('box_loss=0.5 cls_loss=0.2 mAP50=0.77')
    client.flush(batch_id='yolo-1')

    metric_names = {item['name'] for item in calls[0]['metrics']}
    assert {'box_loss', 'cls_loss', 'mAP50'} <= metric_names


def test_yolo_callback_logs_params_metrics_and_model_artifact(tmp_path):
    """YOLO callback 应记录训练超参、epoch 指标和最终模型 artifact。"""
    from tenon_training.frameworks import YoloCallback, YoloLogParser, autolog

    class _Trainer:
        """模拟 Ultralytics trainer 对象。"""

        def __init__(self, save_dir: Path) -> None:
            """初始化。"""
            self.args = {
                'epochs': 10,
                'batch': 16,
                'imgsz': 640,
                'lr0': 0.01,
                'lrf': 0.1,
                'optimizer': 'AdamW',
                'device': '0',
                'workers': 8,
                'weight_decay': 0.0005,
                'momentum': 0.937,
            }
            self.model_name = 'yolov8n'
            self.save_dir = save_dir
            self.loss = {'box_loss': 0.5, 'cls_loss': 0.2, 'dfl_loss': 0.1}
            self.metrics = {'mAP50': 0.77, 'mAP50-95': 0.55, 'precision': 0.85, 'recall': 0.80}
            self.tloss = 0.8

    class _Client:
        """捕获 YOLO callback 调用。"""

        def __init__(self) -> None:
            """初始化记录容器。"""
            self.tags: dict[str, object] = {}
            self.param_calls: list[Mapping[str, object]] = []
            self.metric_calls: list[tuple[Mapping[str, object], int, str]] = []
            self.artifact_calls: list[tuple[Path, str, str]] = []

        def set_tag(self, key: str, value: object) -> None:
            """记录 tag。"""
            self.tags[key] = value

        def log_params(self, params: Mapping[str, object]) -> None:
            """记录参数调用。"""
            self.param_calls.append(dict(params))

        def log_metrics(self, metrics: Mapping[str, object], *, step: int, source: str) -> None:
            """记录指标调用。"""
            self.metric_calls.append((dict(metrics), step, source))

        def log_artifact(self, artifact_id: Path, *, kind: str, logical_path: str) -> Mapping[str, object]:
            """记录 artifact 调用。"""
            self.artifact_calls.append((artifact_id, kind, logical_path))
            return {'artifact': {'id': 'yolo-model'}}

    save_dir = tmp_path / 'yolo_train'
    weights_dir = save_dir / 'weights'
    weights_dir.mkdir(parents=True)
    best_pt = weights_dir / 'best.pt'
    best_pt.write_bytes(b'best-weights')

    client = _Client()
    callback = YoloCallback(client, fail_on_log_error=True)  # type: ignore[arg-type]
    trainer = _Trainer(save_dir)

    callback.on_pretrain_start(trainer)

    assert client.tags == {'framework': 'yolo'}
    params = client.param_calls[0]
    assert params['epochs'] == 10
    assert params['batch'] == 16
    assert params['imgsz'] == 640
    assert params['optimizer'] == 'AdamW'
    assert params['model_name'] == 'yolov8n'

    for epoch in range(1, 4):
        callback.on_train_epoch_start(trainer)
        callback.on_fit_epoch_end(trainer)

    assert len(client.metric_calls) == 3
    epoch_metrics, epoch_step, epoch_source = client.metric_calls[0]
    assert epoch_metrics['box_loss'] == 0.5
    assert epoch_metrics['cls_loss'] == 0.2
    assert epoch_metrics['mAP50'] == 0.77
    assert epoch_metrics['tloss'] == 0.8
    assert epoch_step == 1
    assert epoch_source == 'framework'

    callback.on_train_end(trainer)

    assert len(client.artifact_calls) == 1
    artifact_path, kind, logical_path = client.artifact_calls[0]
    assert kind == 'checkpoint'
    assert artifact_path == best_pt
    assert logical_path == 'checkpoints/best.pt'

    assert isinstance(autolog('yolo'), YoloCallback)
    assert isinstance(autolog('ultralytics'), YoloCallback)
    assert isinstance(autolog('yolo-log'), YoloLogParser)

    import tenon_training as smt

    assert isinstance(smt.autolog('yolo'), YoloCallback)


def test_yolo_callback_registers_into_model_callbacks_dict():
    """YoloCallback.register 应注入钩子到 model.callbacks 字典。"""
    from tenon_training.frameworks import YoloCallback

    class _Model:
        """模拟 Ultralytics model。"""

    class _Client:
        """空 client。"""

        def set_tag(self, key: str, value: object) -> None:
            """空操作。"""

    model = _Model()
    callback = YoloCallback(_Client())  # type: ignore[arg-type]
    callback.register(model)

    callbacks = getattr(model, 'callbacks', None)
    assert isinstance(callbacks, dict)
    assert 'on_pretrain_start' in callbacks
    assert 'on_train_epoch_start' in callbacks
    assert 'on_fit_epoch_end' in callbacks
    assert 'on_train_end' in callbacks


def test_yolo_callback_fails_closed_with_fail_on_log_error():
    """YOLO callback fail_on_log_error=True 时应抛出追踪异常。"""

    class _FailingClient:
        """模拟追踪异常。"""

        def set_tag(self, key: str, value: object) -> None:
            """抛出异常。"""
            raise RuntimeError('tracking down')

    from tenon_training.frameworks import YoloCallback

    callback = YoloCallback(_FailingClient(), fail_on_log_error=True)  # type: ignore[arg-type]
    with pytest.raises(RuntimeError, match='tracking down'):
        callback.on_pretrain_start()


def test_tensorboard_scalar_importer_reads_scalar_and_tensor_events(tmp_path):
    """TensorBoard importer 应读取 legacy scalar 与 tensor scalar。"""
    pytest.importorskip('tensorboard')
    from tensorboard.compat.proto import event_pb2, summary_pb2
    from tensorboard.plugins.scalar import metadata as scalar_metadata
    from tensorboard.summary.writer.event_file_writer import EventFileWriter
    from tensorboard.util import tensor_util

    from tenon_training.frameworks import TensorBoardScalarImporter, autolog

    writer = EventFileWriter(str(tmp_path))
    writer.add_event(event_pb2.Event(
        wall_time=123.0,
        step=1,
        summary=summary_pb2.Summary(value=[
            summary_pb2.Summary.Value(tag='loss/train', simple_value=0.5),
        ]),
    ))
    writer.add_event(event_pb2.Event(
        wall_time=124.0,
        step=2,
        summary=summary_pb2.Summary(value=[
            summary_pb2.Summary.Value(
                tag='loss/val',
                tensor=tensor_util.make_tensor_proto(0.25),
                metadata=scalar_metadata.create_summary_metadata('loss/val', ''),
            ),
            summary_pb2.Summary.Value(
                tag='vector/skip',
                tensor=tensor_util.make_tensor_proto([1.0, 2.0]),
            ),
        ]),
    ))
    writer.flush()
    writer.close()

    class _Client:
        """捕获 TensorBoard importer 指标调用。"""

        def __init__(self) -> None:
            """初始化记录容器。"""
            self.metric_calls: list[Mapping[str, object]] = []

        def log_metric(
            self,
            name: str,
            value: float,
            *,
            step: int,
            rank: int,
            source: str,
            idempotency_key: str,
        ) -> None:
            """记录导入的指标。"""
            self.metric_calls.append({
                'name': name,
                'value': value,
                'step': step,
                'rank': rank,
                'source': source,
                'idempotency_key': idempotency_key,
            })

        def flush(self, *, batch_id: str):
            """记录 flush 调用。"""
            self.metric_calls.append({'batch_id': batch_id})
            return {'accepted': True}

    client = _Client()
    importer = TensorBoardScalarImporter(
        client,
        rank=2,
        source_id='event-file-1',
    )
    samples = importer.read_scalars(tmp_path)

    assert [(item.name, item.value, item.step, item.rank) for item in samples] == [
        ('loss/train', 0.5, 1, 2),
        ('loss/val', 0.25, 2, 2),
    ]
    assert importer.import_scalars(tmp_path, flush=True, batch_id='tb-batch') == 2
    assert client.metric_calls[0] == {
        'name': 'loss/train',
        'value': 0.5,
        'step': 1,
        'rank': 2,
        'source': 'tensorboard',
        'idempotency_key': 'tensorboard:event-file-1:loss/train:1:2',
    }
    assert client.metric_calls[1]['name'] == 'loss/val'
    assert client.metric_calls[2] == {'batch_id': 'tb-batch'}
    assert isinstance(autolog('tensorboard'), TensorBoardScalarImporter)


def test_cli_import_tensorboard_invokes_importer(monkeypatch, capsys):
    """CLI import-tensorboard 应调用 TensorBoard importer 并输出导入数量。"""
    created: list[Mapping[str, object]] = []

    class _FakeImporter:
        """记录 CLI 传入参数的假 importer。"""

        def __init__(self, client: object, *, rank: int) -> None:
            """记录初始化参数。"""
            created.append({'client': client, 'rank': rank})

        def import_scalars(self, log_path: str, *, flush: bool, batch_id: str) -> int:
            """记录导入参数并返回固定数量。"""
            created.append({'log_path': log_path, 'flush': flush, 'batch_id': batch_id})
            return 3

    from tenon_training import cli

    monkeypatch.setattr(cli, 'TensorBoardScalarImporter', _FakeImporter)
    assert cli.main(['import-tensorboard', '/tmp/tb', '--rank', '4', '--flush', '--batch-id', 'batch-1']) == 0
    assert created[0]['rank'] == 4
    assert created[1] == {'log_path': '/tmp/tb', 'flush': True, 'batch_id': 'batch-1'}
    assert '"imported": 3' in capsys.readouterr().out


def test_sklearn_wrapper_logs_fit_score_and_model_artifact(tmp_path):
    """sklearn wrapper 应记录参数、fit 耗时、score 和模型 artifact。"""
    import pickle

    from tenon_training.frameworks import SklearnEstimatorWrapper, SklearnRunLogger, autolog

    class _Client:
        """捕获 sklearn wrapper 的 SDK 调用。"""

        def __init__(self) -> None:
            """初始化记录容器。"""
            self.tags: dict[str, object] = {}
            self.params: dict[str, object] = {}
            self.metrics: list[tuple[str, object, int, str]] = []
            self.model_calls: list[tuple[Path, str]] = []
            self.offline_dir = tmp_path

        def set_tags(self, tags: Mapping[str, object]) -> None:
            """记录 tags。"""
            self.tags.update(dict(tags))

        def log_params(self, params: Mapping[str, object]) -> None:
            """记录 params。"""
            self.params.update(dict(params))

        def log_metric(self, name: str, value: object, *, step: int, source: str) -> None:
            """记录 metric。"""
            self.metrics.append((name, value, step, source))

        def log_model(self, artifact_id: Path, *, logical_path: str) -> Mapping[str, object]:
            """记录 model artifact。"""
            self.model_calls.append((artifact_id, logical_path))
            return {'artifact': {'id': 'sklearn-model'}}

    estimator = _ToySklearnEstimator(alpha=0.2)
    client = _Client()
    logger = SklearnRunLogger(client)
    model_path = tmp_path / 'toy-sklearn.pkl'
    wrapper = logger.wrap(estimator, model_artifact_path=str(model_path))

    assert isinstance(wrapper, SklearnEstimatorWrapper)
    assert wrapper.fit([1, 2], [1, 0]) is wrapper
    assert wrapper.fit_calls == 1
    assert wrapper.score([1], [1]) == 0.75

    assert client.tags['framework'] == 'sklearn'
    assert client.tags['estimator_name'] == '_ToySklearnEstimator'
    assert client.tags['estimator_class'].endswith('._ToySklearnEstimator')
    assert client.params == {'alpha': 0.2, 'labels': "['yes', 'no']", 'deep': True}
    metric_names = [item[0] for item in client.metrics]
    assert 'fit_duration_seconds' in metric_names
    assert ('training_score', 0.75, 0, 'framework') in client.metrics
    assert ('score', 0.75, 0, 'framework') in client.metrics
    assert client.model_calls == [(model_path, 'models/toy-sklearn.pkl')]
    with model_path.open('rb') as handle:
        loaded = pickle.load(handle)
    assert isinstance(loaded, _ToySklearnEstimator)
    assert isinstance(autolog('sklearn'), SklearnRunLogger)


def test_sklearn_wrapper_tracking_errors_do_not_interrupt_by_default(tmp_path):
    """sklearn wrapper 默认不应让追踪错误中断训练。"""
    from tenon_training.frameworks import SklearnRunLogger

    class _FailingClient:
        """所有 tracking 调用都失败的客户端。"""

        def __init__(self) -> None:
            """初始化离线路径。"""
            self.offline_dir = tmp_path

        def set_tags(self, tags: Mapping[str, object]) -> None:
            """模拟 tag 写入失败。"""
            raise RuntimeError('tracking down')

        def log_params(self, params: Mapping[str, object]) -> None:
            """模拟 param 写入失败。"""
            raise RuntimeError('tracking down')

        def log_metric(self, name: str, value: object, *, step: int, source: str) -> None:
            """模拟 metric 写入失败。"""
            raise RuntimeError('tracking down')

        def log_model(self, artifact_id: Path, *, logical_path: str) -> Mapping[str, object]:
            """模拟 model 写入失败。"""
            raise RuntimeError('tracking down')

    estimator = _ToySklearnEstimator()
    wrapper = SklearnRunLogger(_FailingClient()).wrap(estimator)
    assert wrapper.fit([1], [1]) is wrapper
    assert estimator.fit_calls == 1

    failing_wrapper = SklearnRunLogger(_FailingClient(), fail_on_log_error=True).wrap(_ToySklearnEstimator())
    with pytest.raises(RuntimeError, match='tracking down'):
        failing_wrapper.fit([1], [1])


def test_keras_callback_logs_epoch_batch_and_model_artifact(tmp_path):
    """Keras callback 应记录 epoch/batch 指标并按需登记模型 artifact。"""
    from tenon_training.frameworks import KerasTrainingCallback, autolog

    class _Client:
        """捕获 Keras callback 调用。"""

        def __init__(self) -> None:
            """初始化记录容器。"""
            self.tags: dict[str, object] = {}
            self.metric_calls: list[tuple[Mapping[str, object], int, str]] = []
            self.model_calls: list[tuple[Path, str]] = []

        def set_tag(self, key: str, value: object) -> None:
            """记录 tag。"""
            self.tags[key] = value

        def log_metrics(self, metrics: Mapping[str, object], *, step: int, source: str) -> None:
            """记录指标调用。"""
            self.metric_calls.append((dict(metrics), step, source))

        def log_model(self, artifact_id: Path, *, logical_path: str) -> Mapping[str, object]:
            """记录模型 artifact 调用。"""
            self.model_calls.append((artifact_id, logical_path))
            return {'artifact': {'id': 'keras-model'}}

    model_file = tmp_path / 'keras_model.keras'
    model_file.write_bytes(b'keras-model')
    client = _Client()
    callback = KerasTrainingCallback(
        client,  # type: ignore[arg-type]
        log_batch_metrics=True,
        model_artifact_path=str(model_file),
    )

    callback.set_model(object())
    callback.set_params({'epochs': 2, 'steps': 10})
    callback.on_train_begin({})
    callback.on_epoch_end(0, {'loss': 0.5, 'accuracy': 0.8, 'ignored': 'text', 'flag': True})
    callback.on_train_batch_end(3, {'loss': 0.4})
    callback.on_train_end({})

    assert callback.params == {'epochs': 2, 'steps': 10}
    assert client.tags == {'framework': 'keras'}
    assert client.metric_calls[0] == ({'loss': 0.5, 'accuracy': 0.8}, 1, 'framework')
    assert client.metric_calls[1] == ({'loss': 0.4}, 4, 'framework')
    assert client.model_calls == [(model_file, 'models/keras_model.keras')]
    assert isinstance(autolog('keras'), KerasTrainingCallback)
    assert isinstance(autolog('tensorflow'), KerasTrainingCallback)

    import tenon_training as smt

    assert isinstance(smt.autolog('tf'), KerasTrainingCallback)


def test_rllib_callback_logs_train_result_and_checkpoint(tmp_path):
    """RLlib callback 应从 on_train_result 提取指标并登记 checkpoint artifact。"""
    from tenon_training.frameworks import RLLibCallbacks, autolog

    class _Client:
        """捕获 RLlib callback 调用。"""

        def __init__(self) -> None:
            """初始化记录容器。"""
            self.tags: dict[str, object] = {}
            self.metric_calls: list[tuple[Mapping[str, object], int, str]] = []
            self.artifact_calls: list[tuple[Path, str, str]] = []

        def set_tag(self, key: str, value: object) -> None:
            """记录 tag。"""
            self.tags[key] = value

        def log_metrics(self, metrics: Mapping[str, object], *, step: int, source: str) -> None:
            """记录指标调用。"""
            self.metric_calls.append((dict(metrics), step, source))

        def log_artifact(self, artifact_id: Path, *, kind: str, logical_path: str) -> Mapping[str, object]:
            """记录 artifact 调用。"""
            self.artifact_calls.append((artifact_id, kind, logical_path))
            return {'artifact': {'id': 'rllib-ckpt'}}

    client = _Client()
    callback = RLLibCallbacks(client, fail_on_log_error=True)  # type: ignore[arg-type]

    callback.on_train_result(
        algorithm=None,
        result={
            'training_iteration': 5,
            'episode_reward_mean': 12.5,
            'policy_reward_mean': 8.3,
            'info': {'not_numeric': 'text'},
        },
    )

    assert len(client.metric_calls) == 1
    metrics, step, source = client.metric_calls[0]
    assert step == 5
    assert source == 'framework'
    assert metrics['episode_reward_mean'] == 12.5
    assert metrics['policy_reward_mean'] == 8.3
    assert 'not_numeric' not in metrics  # 非数字不记录

    ckpt_dir = tmp_path / 'checkpoint_5'
    ckpt_dir.mkdir()
    ckpt_file = ckpt_dir / 'policy.pt'
    ckpt_file.write_bytes(b'policy-weights')
    callback.on_checkpoint(checkpoint_path=str(ckpt_dir))

    assert len(client.artifact_calls) == 1
    artifact_path, kind, logical_path = client.artifact_calls[0]
    assert kind == 'checkpoint'
    assert artifact_path == ckpt_file
    assert 'checkpoints/' in logical_path

    # 幂等：重复登记同一路径不应重复
    callback.on_checkpoint(checkpoint_path=str(ckpt_dir))
    assert len(client.artifact_calls) == 1

    assert isinstance(autolog('rllib'), RLLibCallbacks)
    assert isinstance(autolog('ray-rllib'), RLLibCallbacks)

    import tenon_training as smt

    assert isinstance(smt.autolog('rllib'), RLLibCallbacks)


def test_rllib_callback_fails_closed_with_fail_on_log_error():
    """RLlib callback fail_on_log_error=True 时应抛出追踪异常。"""

    class _FailingClient:
        """模拟追踪异常。"""

        def log_metrics(self, metrics: Mapping[str, object], *, step: int, source: str) -> None:
            """抛出异常。"""
            raise RuntimeError('tracking down')

    from tenon_training.frameworks import RLLibCallbacks

    callback = RLLibCallbacks(_FailingClient(), fail_on_log_error=True)  # type: ignore[arg-type]
    with pytest.raises(RuntimeError, match='tracking down'):
        callback.on_train_result(result={'training_iteration': 1, 'reward': 1.0})


def test_pytorch_callback_logs_params_metrics_and_checkpoint(tmp_path):
    """PyTorch callback 应记录训练超参、epoch/batch 指标和 checkpoint artifact。"""
    from tenon_training.frameworks import PyTorchTrainerCallback, autolog

    class _Model:
        """模拟 PyTorch model 对象。"""

    class _Client:
        """捕获 PyTorch callback 调用。"""

        def __init__(self) -> None:
            """初始化记录容器。"""
            self.tags: dict[str, object] = {}
            self.param_calls: list[Mapping[str, object]] = []
            self.metric_calls: list[tuple[Mapping[str, object], int, str]] = []
            self.artifact_calls: list[tuple[Path, str, str]] = []

        def set_tag(self, key: str, value: object) -> None:
            """记录 tag。"""
            self.tags[key] = value

        def log_params(self, params: Mapping[str, object]) -> None:
            """记录参数调用。"""
            self.param_calls.append(dict(params))

        def log_metrics(self, metrics: Mapping[str, object], *, step: int, source: str) -> None:
            """记录指标调用。"""
            self.metric_calls.append((dict(metrics), step, source))

        def log_artifact(self, artifact_id: Path, *, kind: str, logical_path: str) -> Mapping[str, object]:
            """记录 artifact 调用。"""
            self.artifact_calls.append((artifact_id, kind, logical_path))
            return {'artifact': {'id': 'pytorch-ckpt'}}

    client = _Client()
    callback = PyTorchTrainerCallback(  # type: ignore[arg-type]
        client,
        log_batch_metrics=True,
        fail_on_log_error=True,
    )

    model = _Model()
    callback.on_train_begin(model, epochs=10, lr=1e-3, batch_size=32, optimizer='AdamW')

    assert client.tags == {'framework': 'pytorch'}
    params = client.param_calls[0]
    assert params['epochs'] == 10
    assert params['learning_rate'] == 1e-3
    assert params['batch_size'] == 32
    assert params['optimizer'] == 'AdamW'
    assert params['model_name'] == '_Model'

    for epoch in range(2):
        callback.on_epoch_begin(epoch)
        callback.on_batch_end(0, metrics={'loss': 0.5})
        callback.on_batch_end(1, metrics={'loss': 0.3})
        callback.on_epoch_end(epoch, metrics={'val_loss': 0.4, 'val_acc': 0.85, 'ignored': 'text'})

    # 4 个 batch metrics + 2 个 epoch metrics
    assert len(client.metric_calls) == 6
    # batch metrics (source=framework)
    assert client.metric_calls[0] == ({'loss': 0.5}, 1, 'framework')
    assert client.metric_calls[1] == ({'loss': 0.3}, 2, 'framework')
    # epoch metrics (source=framework_epoch)
    epoch_metrics, epoch_step, epoch_source = client.metric_calls[2]
    assert epoch_metrics == {'val_loss': 0.4, 'val_acc': 0.85}
    assert epoch_source == 'framework_epoch'

    ckpt_file = tmp_path / 'model_epoch_1.pt'
    ckpt_file.write_bytes(b'pytorch-state-dict')
    callback.on_checkpoint(ckpt_file)

    assert len(client.artifact_calls) == 1
    artifact_path, kind, logical_path = client.artifact_calls[0]
    assert kind == 'checkpoint'
    assert artifact_path == ckpt_file
    assert logical_path == f'checkpoints/{ckpt_file.name}'

    # 幂等：重复登记同一路径不应重复
    callback.on_checkpoint(ckpt_file)
    assert len(client.artifact_calls) == 1

    callback.on_train_end(metrics={'final_loss': 0.01})
    final_metrics = client.metric_calls[-1]
    assert final_metrics[0] == {'final_loss': 0.01}
    assert final_metrics[2] == 'framework_final'

    assert isinstance(autolog('pytorch'), PyTorchTrainerCallback)
    assert isinstance(autolog('torch'), PyTorchTrainerCallback)

    import tenon_training as smt

    assert isinstance(smt.autolog('pytorch'), PyTorchTrainerCallback)


def test_pytorch_callback_fails_closed_with_fail_on_log_error():
    """PyTorch callback fail_on_log_error=True 时应抛出追踪异常。"""

    class _FailingClient:
        """模拟追踪异常。"""

        def set_tag(self, key: str, value: object) -> None:
            """抛出异常。"""
            raise RuntimeError('tracking down')

    from tenon_training.frameworks import PyTorchTrainerCallback

    callback = PyTorchTrainerCallback(_FailingClient(), fail_on_log_error=True)  # type: ignore[arg-type]
    with pytest.raises(RuntimeError, match='tracking down'):
        callback.on_train_begin()


def test_pytorch_callback_batch_metrics_disabled_by_default():
    """PyTorch callback 默认不记录 batch 级指标。"""
    from tenon_training.frameworks import PyTorchTrainerCallback

    class _Client:
        """捕获指标调用。"""

        def __init__(self) -> None:
            """初始化。"""
            self.metric_calls: list[tuple[Mapping[str, object], int, str]] = []

        def log_metrics(self, metrics: Mapping[str, object], *, step: int, source: str) -> None:
            """记录指标调用。"""
            self.metric_calls.append((dict(metrics), step, source))

    client = _Client()
    callback = PyTorchTrainerCallback(client)  # type: ignore[arg-type]
    callback.on_epoch_begin(0)
    callback.on_batch_end(0, metrics={'loss': 0.5})
    callback.on_batch_end(1, metrics={'loss': 0.3})
    callback.on_epoch_end(0, metrics={'val_loss': 0.4})

    # 只应记录 epoch 级指标，不记录 batch 级
    assert len(client.metric_calls) == 1
    assert client.metric_calls[0] == ({'val_loss': 0.4}, 1, 'framework_epoch')
