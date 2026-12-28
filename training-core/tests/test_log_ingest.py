from __future__ import annotations

import base64
import json
import uuid
from decimal import Decimal
from types import SimpleNamespace

import pytest

import training_core_test_factories as F


class _StoragePlugin:
    def __init__(self, objects):
        self.objects = dict(objects)
        self.enqueued_tasks = []
        self.opened_streams: list[dict[str, object]] = []
        self.pushed_events: list[dict[str, object]] = []
        self.issued_tickets: list[dict[str, object]] = []

    def host_storage_read(self, key, *, max_bytes=None):
        data = self.objects[str(key)]
        if max_bytes is not None and len(data) > max_bytes:
            raise ValueError("too large")
        return data

    def host_storage_write(self, key, data, **_kwargs):
        """把测试对象写入 training-core 自有命名空间。"""
        self.objects[str(key)] = bytes(data)
        return {'object_key': str(key), 'size': len(data)}

    def host_storage_delete(self, key):
        self.objects.pop(str(key), None)

    def host_enqueue_task(self, queue, task_type, payload, idempotency_key=None, *, coalesce_key=None):
        record = {
            'queue': str(queue),
            'task_type': str(task_type),
            'payload': dict(payload or {}),
            'idempotency_key': str(idempotency_key or ''),
            'coalesce_key': str(coalesce_key or ''),
        }
        self.enqueued_tasks.append(record)
        return {'task_id': f'task-{len(self.enqueued_tasks)}'}

    def host_open_realtime_stream(
        self,
        stream_id: str,
        owner_actor_context: object,
        transport: str = 'ws',
        metadata: dict[str, object] | None = None,
        shared: bool = False,
    ) -> object:
        """记录 training-core 自己拥有的日志流。"""
        if any(item['stream_id'] == stream_id for item in self.opened_streams):
            raise ValueError(f'流已存在，禁止覆盖：{stream_id}')
        record = {
            'stream_id': stream_id,
            'owner_actor_context': owner_actor_context,
            'transport': transport,
            'metadata': dict(metadata or {}),
            'shared': shared,
        }
        self.opened_streams.append(record)
        return record

    def host_push_realtime_event(
        self,
        stream_id: str,
        event_type: str,
        data: dict[str, object],
        seq: int = 0,
        ts_ms: int | None = None,
    ) -> None:
        """记录推送到 Core 日志流的事件。"""
        self.pushed_events.append({
            'stream_id': stream_id,
            'event_type': event_type,
            'data': dict(data),
            'seq': seq,
            'ts_ms': ts_ms,
        })

    def host_issue_stream_subscription_ticket(
        self,
        stream_id: str,
        requester: object,
    ) -> object:
        """返回绑定 Core 日志流的 SSE 票据。"""
        from types import SimpleNamespace

        self.issued_tickets.append({'stream_id': stream_id, 'requester': requester})
        return SimpleNamespace(
            url=f'/api/plugins/training-core/streams/{stream_id}/sse?ws_ticket=test',
            expires_at=1710000300,
        )


def _make_running_job(*, user_id=3201):
    F.make_user_pool(user_id=user_id, total=None)
    project = F.make_project(owner_user_id=user_id, pool_total='100')
    exp = F.make_experiment(project_id=project.id, created_by_id=user_id)
    env = F.make_env_preset_version(project_id=project.id, created_by_id=user_id)
    TrainingJob = F.get_model('TrainingJob')
    job = TrainingJob.objects.create(
        id=uuid.uuid4(),
        experiment_id=exp.id,
        project_id=project.id,
        submitted_by_user_id=user_id,
        state='running',
        runner_kind='docker', runner_exec_handle='execution-1',
        gpu_request_json={'count': 1, 'kind': 'gpu'},
        estimated_gpu_hours=Decimal('1'),
        reserved_gpu_hours=Decimal('1'),
        actual_gpu_hours=None,
        max_runtime_seconds=3600,
        env_preset_version_id=env.id,
        dataset_version_ids_json=[],
        entrypoint='train.py',
        args_json=[],
        env_vars_json={},
        repro_bundle_json={'git_commit_sha': 'a' * 40, 'seed': 7},
        assigned_node_uuids_json=[],
        assigned_gpu_alloc_ids_json=[],
        idempotency_key=f'log-ingest-{uuid.uuid4()}',
    )
    return project, job


@pytest.mark.django_db(transaction=True)
def test_runner_log_chunk_event_persists_log_metadata_idempotently(monkeypatch):
    project, job = _make_running_job()
    object_key = f"jobs/{job.id}/logs/stdout/00000000000000000000.bin"
    plugin = F.bind_declared_data_context(F.bind_sdk_context(_StoragePlugin({
        object_key: b"hello\nworld\n",
    })))

    import backend as training_backend
    from backend.services import log_ingest

    monkeypatch.setattr(training_backend, '_get_plugin', lambda: plugin)

    payload = {
        'job_id': str(job.id),
        'stream': 'stdout',
        'offset': 0,
        'byte_size': 12,
        's3_key': object_key,
        'ts': 1710000000000,
    }

    first = log_ingest.on_runner_log_chunk(payload)
    second = log_ingest.on_runner_log_chunk({'data': dict(payload)})

    assert first['created'] is True
    assert second['created'] is False
    TrainingJobLogChunk = F.get_model('TrainingJobLogChunk')
    rows = list(TrainingJobLogChunk.objects.filter(job_id=job.id))
    assert len(rows) == 1
    assert rows[0].project_id == project.id
    assert rows[0].object_key == object_key
    assert rows[0].byte_size == 12
    assert rows[0].lines_count == 2
    assert rows[0].level == 'stdout'
    assert len(plugin.enqueued_tasks) == 1
    assert plugin.enqueued_tasks[0]['task_type'] == 'training_core.materialize_job_observability'
    assert plugin.enqueued_tasks[0]['payload']['job_id'] == str(job.id)
    assert plugin.enqueued_tasks[0]['coalesce_key'] == f'job-observability:{job.id}:log-chunk'


@pytest.mark.django_db(transaction=True)
def test_runner_log_chunk_event_ingests_json_metrics_from_stdout(monkeypatch):
    _, job = _make_running_job(user_id=3202)
    object_key = f"jobs/{job.id}/logs/stdout/00000000000000000000.bin"
    plugin = F.bind_declared_data_context(F.bind_sdk_context(_StoragePlugin({
        object_key: (
            b'{"e": "step", "i": 1, "loss": 0.75, "accuracy": 0.5}\n'
            b'plain text\n'
            b'{"step": 2, "metrics": {"loss": 0.5, "accuracy": 0.625}}\n'
            b'{"e": "done", "n": 3}\n'
        ),
    })))

    import backend as training_backend
    from backend.services import log_ingest

    monkeypatch.setattr(training_backend, '_get_plugin', lambda: plugin)

    result = log_ingest.on_runner_log_chunk({
        'job_id': str(job.id),
        'stream': 'stdout',
        'offset': 0,
        'byte_size': len(plugin.objects[object_key]),
        's3_key': object_key,
    })

    assert result['metrics_created'] == 4
    TrainingJobMetric = F.get_model('TrainingJobMetric')
    metrics = list(TrainingJobMetric.objects.filter(job_id=job.id).order_by('step', 'name'))
    assert [(m.step, m.name, str(m.value)) for m in metrics] == [
        (1, 'accuracy', '0.500000'),
        (1, 'loss', '0.750000'),
        (2, 'accuracy', '0.625000'),
        (2, 'loss', '0.500000'),
    ]


@pytest.mark.django_db(transaction=True)
def test_runner_log_chunk_event_uses_inline_metrics_when_object_unreadable(monkeypatch):
    _, job = _make_running_job(user_id=3203)
    object_key = f"jobs/{job.id}/logs/stdout/00000000000000000000.bin"
    plugin = F.bind_declared_data_context(F.bind_sdk_context(_StoragePlugin({})))

    import backend as training_backend
    from backend.services import log_ingest

    monkeypatch.setattr(training_backend, '_get_plugin', lambda: plugin)

    result = log_ingest.on_runner_log_chunk({
        'job_id': str(job.id),
        'stream': 'stdout',
        'offset': 0,
        'byte_size': 99,
        'lines_count': 2,
        's3_key': object_key,
        'metrics': [
            {'step': 7, 'name': 'loss', 'value': 0.125},
            {'step': 7, 'name': 'accuracy', 'value': 0.875},
        ],
    })

    assert result['created'] is True
    assert result['metrics_created'] == 2
    TrainingJobLogChunk = F.get_model('TrainingJobLogChunk')
    chunk = TrainingJobLogChunk.objects.get(job_id=job.id)
    assert chunk.byte_size == 99
    assert chunk.lines_count == 2
    TrainingJobMetric = F.get_model('TrainingJobMetric')
    metrics = list(TrainingJobMetric.objects.filter(job_id=job.id).order_by('name'))
    assert [(m.step, m.name, str(m.value)) for m in metrics] == [
        (7, 'accuracy', '0.875000'),
        (7, 'loss', '0.125000'),
    ]


@pytest.mark.django_db(transaction=True)
def test_runner_log_store_api_owns_object_and_metadata(monkeypatch):
    """Runner 必须通过 training-core API 把日志写入核心插件命名空间。"""
    _, job = _make_running_job(user_id=3204)
    plugin = F.bind_declared_data_context(F.bind_sdk_context(_StoragePlugin({})))

    import backend as training_backend
    from backend.services import log_ingest

    monkeypatch.setattr(training_backend, '_get_plugin', lambda: plugin)
    payload = b'{"e":"step","i":9,"loss":0.0625}\n'

    with F.sdk_call_context(caller_plugin_id='training-runner-docker'):
        result = log_ingest.api_store_runner_log_chunk(
            str(job.id),
            stream='stdout',
            offset=0,
            data_base64=base64.b64encode(payload).decode('ascii'),
            exec_handle_id='execution-1',
        )

    import hashlib
    object_key = f'jobs/{job.id}/executions/execution-1/logs/stdout/{hashlib.sha256(payload).hexdigest()}/00000000000000000000.bin'
    assert result['object_key'] == object_key
    assert plugin.objects[object_key] == payload
    TrainingJobLogChunk = F.get_model('TrainingJobLogChunk')
    TrainingJobMetric = F.get_model('TrainingJobMetric')
    assert TrainingJobLogChunk.objects.filter(job_id=job.id, object_key=object_key).count() == 1
    metric = TrainingJobMetric.objects.get(job_id=job.id, name='loss', step=9)
    assert str(metric.value) == '0.062500'
    assert plugin.opened_streams == [{
        'stream_id': f'jobs/{job.id}/{destination}',
        'owner_actor_context': {
            'user_id': 3204,
            'username': '',
            'is_superuser': False,
        },
        'transport': 'sse',
        'shared': True,
        'metadata': {'job_id': str(job.id), 'stream': destination},
    } for destination in ('stdout', 'all')]
    assert [event for event in plugin.pushed_events if event['event_type'] == 'training.log.chunk'] == [{
        'stream_id': f'jobs/{job.id}/{destination}',
        'event_type': 'training.log.chunk',
        'data': {
            'job_id': str(job.id),
            'stream': 'stdout',
            'offset': 0,
            'seq': 0,
            'text': payload.decode('utf-8'),
            'preparation': False,
            'preparation_kind': None,
        },
        'seq': 0,
        'ts_ms': None,
    } for destination in ('stdout', 'all')]
    telemetry = [event for event in plugin.pushed_events if event['event_type'] == 'training.telemetry.updated']
    assert len(telemetry) == 1
    assert telemetry[0]['stream_id'] == f'jobs/{job.id}/telemetry'
    assert telemetry[0]['data']['job_id'] == str(job.id)
    assert telemetry[0]['data']['kind'] == 'job_metric'
    assert len(plugin.pushed_events) == 3


@pytest.mark.django_db(transaction=True)
def test_job_log_stream_ticket_uses_training_core_owned_stream(monkeypatch):
    """Job 详情只能从 training-core 自有日志流获取短期 SSE 票据。"""
    _, job = _make_running_job(user_id=3206)
    plugin = F.bind_declared_data_context(F.bind_sdk_context(_StoragePlugin({})))

    import backend as training_backend
    from backend.services import log_ingest

    monkeypatch.setattr(training_backend, '_get_plugin', lambda: plugin)
    result = log_ingest.issue_job_log_stream_ticket(F.actor(3206), str(job.id))

    assert result == {
        'url': (
            '/api/plugins/training-core/streams/'
            f'jobs/{job.id}/stdout/sse?ws_ticket=test'
        ),
        'expires_at': 1710000300,
        'stream_id': f'jobs/{job.id}/stdout',
    }
    assert plugin.issued_tickets[0]['stream_id'] == f'jobs/{job.id}/stdout'
    assert plugin.issued_tickets[0]['requester'] == {
        'user_id': 3206,
        'is_superuser': False,
    }
    # 日志流必须声明为共享流：订阅授权由本插件的成员校验负责，
    # 宿主内置 owner 门禁不得叠加，否则非提交者的项目成员无法查看实时日志。
    assert plugin.opened_streams[0]['shared'] is True


@pytest.mark.django_db(transaction=True)
def test_job_log_stream_ticket_allows_non_submitter_project_member(monkeypatch):
    """非提交者的项目成员同样能获取实时日志票据（与历史日志同授权模型）。"""
    project, job = _make_running_job(user_id=3209)
    plugin = F.bind_declared_data_context(F.bind_sdk_context(_StoragePlugin({})))

    import backend as training_backend
    from backend.services import log_ingest

    ProjectMember = F.get_model('ProjectMember')
    ProjectMember.objects.create(project_id=project.id, user_id=7101, role='developer')
    monkeypatch.setattr(training_backend, '_get_plugin', lambda: plugin)
    result = log_ingest.issue_job_log_stream_ticket(F.actor(7101), str(job.id))

    assert result['stream_id'] == f'jobs/{job.id}/stdout'
    assert plugin.issued_tickets[0]['requester'] == {'user_id': 7101, 'is_superuser': False}
    assert plugin.opened_streams[0]['shared'] is True


@pytest.mark.django_db(transaction=True)
def test_job_log_stream_ticket_rejects_non_member(monkeypatch):
    """非项目成员不得获取实时日志票据。"""
    _, job = _make_running_job(user_id=3210)
    plugin = F.bind_declared_data_context(F.bind_sdk_context(_StoragePlugin({})))

    import backend as training_backend
    from backend import exceptions
    from backend.services import log_ingest

    monkeypatch.setattr(training_backend, '_get_plugin', lambda: plugin)
    with pytest.raises(exceptions.IDORError):
        log_ingest.issue_job_log_stream_ticket(F.actor(9999), str(job.id))


@pytest.mark.django_db(transaction=True)
def test_job_log_history_returns_latest_chunks_in_original_order(monkeypatch):
    """历史日志按尾部窗口读取，并保持 Runner offset 顺序。"""
    _, job = _make_running_job(user_id=3207)
    plugin = F.bind_declared_data_context(F.bind_sdk_context(_StoragePlugin({})))

    import backend as training_backend
    from backend.services import log_ingest

    monkeypatch.setattr(training_backend, '_get_plugin', lambda: plugin)
    with F.sdk_call_context(caller_plugin_id='training-runner-docker'):
        for offset, payload in (
            (0, b'first\n'),
            (6, b'second\n'),
            (13, b'third\n'),
        ):
            log_ingest.api_store_runner_log_chunk(
                str(job.id),
                stream='stdout',
                offset=offset,
                data_base64=base64.b64encode(payload).decode('ascii'),
                exec_handle_id='execution-1',
            )

    result = log_ingest.read_job_log_history(
        F.actor(3207),
        str(job.id),
        stream='stdout',
        limit=2,
    )

    assert result['total_chunks'] == 3
    assert result['truncated'] is True
    assert [chunk['offset'] for chunk in result['chunks']] == [6, 13]
    assert [chunk['text'] for chunk in result['chunks']] == ['second\n', 'third\n']
    assert result['has_more'] and result['next_before_seq'] == 1
    older = log_ingest.read_job_log_history(F.actor(3207), str(job.id), stream='stdout', limit=2, before_seq=1)
    assert [chunk['seq'] for chunk in older['chunks']] == [0] and not older['has_more']
    job.runner_exec_handle = 'execution-2'
    job.save(update_fields=['runner_exec_handle'])
    with F.sdk_call_context(caller_plugin_id='training-runner-docker'):
        log_ingest.api_store_runner_log_chunk(str(job.id), stream='stderr', offset=0,
            data_base64=base64.b64encode(b'late\n').decode('ascii'), exec_handle_id='execution-2')
    newer = log_ingest.read_job_log_history(F.actor(3207), str(job.id), stream='all', limit=2, after_seq=1)
    assert [(chunk['seq'], chunk['stream']) for chunk in newer['chunks']] == [(2, 'stdout'), (3, 'stderr')]
    assert not newer['has_more'] and newer['next_after_seq'] is None

    from django.test import RequestFactory
    from backend.api.jobs import get_job_log_history
    def request(path):
        req = RequestFactory().get(path)
        req.context = SimpleNamespace(principal=SimpleNamespace(user_id=3207, username='user3207',
            is_superuser=False, is_anonymous=False))
        return req
    response = get_job_log_history(request('/?stream=all&limit=2&after_seq=1'), str(job.id))
    assert response.status_code == 200
    assert [row['seq'] for row in json.loads(response.content)['data']['chunks']] == [2, 3]
    for path in ('/?before_seq=1&after_seq=0', '/?before_seq=-1', '/?after_seq=foo',
                 '/?exec_handle_id=execution-2&before_seq=1'):
        response = get_job_log_history(request(path), str(job.id))
        assert response.status_code == 400


@pytest.mark.django_db(transaction=True)
def test_job_log_history_rejects_cross_project_reader(monkeypatch):
    """非项目成员不得通过历史日志接口探测任务内容。"""
    _, job = _make_running_job(user_id=3208)
    plugin = F.bind_declared_data_context(F.bind_sdk_context(_StoragePlugin({})))

    import backend as training_backend
    from backend import exceptions
    from backend.services import log_ingest

    monkeypatch.setattr(training_backend, '_get_plugin', lambda: plugin)

    with pytest.raises(exceptions.IDORError):
        log_ingest.read_job_log_history(F.actor(9998), str(job.id))


@pytest.mark.django_db(transaction=True)
def test_runner_log_store_api_rejects_non_runner(monkeypatch):
    """非 Runner 插件不得写入训练日志对象。"""
    _, job = _make_running_job(user_id=3205)
    plugin = F.bind_declared_data_context(F.bind_sdk_context(_StoragePlugin({})))

    import backend as training_backend
    from backend import exceptions
    from backend.services import log_ingest

    monkeypatch.setattr(training_backend, '_get_plugin', lambda: plugin)

    with F.sdk_call_context(caller_plugin_id='training-agent-optimizer'):
        with pytest.raises(exceptions.CrossPluginAuthzError):
            log_ingest.api_store_runner_log_chunk(
                str(job.id),
                stream='stdout',
                offset=0,
                data_base64=base64.b64encode(b'blocked\n').decode('ascii'),
                exec_handle_id='execution-1',
            )
