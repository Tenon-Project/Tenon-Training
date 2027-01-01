"""venv 依赖 wheelhouse 缓存的构建、复用与日志推送测试。

覆盖架构与允许列表校验、requirements 摘要的服务端计算、构建入队与强制重建的
幂等键世代、打包落盘与实时日志流，以及日志截断、快照降级与票据签发边界。
"""

from __future__ import annotations

import hashlib
import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest

pytestmark = pytest.mark.usefixtures("enabled_env_preset_runners")

import training_core_test_factories as F


def test_venv_cache_selection_and_isolation(monkeypatch):
    """验证 venv 预设按架构选缓存，且缺失架构、非法变量名时被拒绝。"""
    from backend.services import wheelhouse as W
    from backend.services.envpreset import _validate_spec_json
    from backend.exceptions import ValidationError
    from src.plugin_sdk.errors import PluginValidationError

    spec = {'requirements_text': 'numpy'}
    with pytest.raises(ValidationError, match='架构'):
        _validate_spec_json(None, F.actor(1), 'p', 'venv', spec)
    spec['architecture'] = 'x86_64'
    with pytest.raises(ValidationError, match='变量'):
        _validate_spec_json(None, F.actor(1), 'p', 'venv', {
            **spec, 'isolation': {'env_allowlist': ['BAD=VALUE']},
        })
    rows = [SimpleNamespace(architecture='aarch64', status='ready', requirements_object_key='req')]
    monkeypatch.setattr(W, '_repository', lambda: SimpleNamespace(list_for_version=lambda *a, **kw: rows))
    with pytest.raises(PluginValidationError, match='x86_64'):
        W.require_ready_dependencies('v', spec)
    version = SimpleNamespace(id='v', kind='venv')
    with pytest.raises(ValidationError, match='x86_64'):
        W.enrich_spec_for_runner(version, spec)
    rows.append(SimpleNamespace(architecture='x86_64', status='ready', requirements_object_key='req'))
    W.require_ready_dependencies('v', spec)
    assert W.ready_wheelhouse_for_architecture(version, 'x86_64') is rows[1]


def test_preset_env_allowlist_rejects_platform_namespace():
    """允许列表里的 SM_ 变量在运行时会被丢弃，预设保存阶段即拒绝。"""
    from backend.services.envpreset import _validate_spec_json
    from backend.exceptions import ValidationError

    spec = {'requirements_text': 'numpy', 'architecture': 'x86_64'}
    with pytest.raises(ValidationError, match='SM_ASSETS_DIR'):
        _validate_spec_json(None, F.actor(1), 'p', 'venv', {
            **spec, 'isolation': {'env_allowlist': ['DATA_DIR', 'SM_ASSETS_DIR']},
        })
    validated = _validate_spec_json(None, F.actor(1), 'p', 'venv', {
        **spec, 'isolation': {'env_allowlist': ['DATA_DIR']},
    })
    assert validated['isolation']['env_allowlist'] == ['DATA_DIR']


class _StoragePlugin:
    """存储、任务队列与实时流端口替身，用于观察 wheelhouse 的全部副作用。"""

    def __init__(self):
        """初始化对象存储、入队记录、构建记录与实时流状态容器。"""
        self.objects: dict[str, bytes] = {}
        self.enqueued = []
        self.wheelhouse_builds = []
        self.realtime_streams: dict[str, dict] = {}
        self.realtime_events: list[tuple[str, str, dict, int]] = []
        self.closed_streams: list[str] = []
        self.realtime_ticket_calls: list[tuple[str, dict]] = []

    def host_storage_write(self, key, data, *, content_type):
        """写入对象并返回键、大小与内容类型元数据。"""
        self.objects[str(key)] = bytes(data)
        return SimpleNamespace(key=str(key), size_bytes=len(data), content_type=content_type)

    def host_storage_read(self, key, *, max_bytes=None):
        """读取对象内容，超过 max_bytes 时抛出过大错误。"""
        data = self.objects[str(key)]
        if max_bytes is not None and len(data) > max_bytes:
            raise ValueError('too large')
        return data

    def host_storage_presigned_get(self, key, *, expires_seconds, absolute=False):
        """返回带过期参数的固定测试预签名地址。"""
        return f'https://s3.test/{key}?exp={expires_seconds}'

    def host_enqueue_task(self, queue, task_type, payload, idempotency_key=None, *, delay_seconds=0):
        """记录入队任务并返回递增的任务标识。"""
        task_id = f'task-{len(self.enqueued) + 1}'
        self.enqueued.append((queue, task_type, dict(payload), idempotency_key))
        return task_id

    def host_open_realtime_stream(
        self, stream_id, owner_actor_context, transport='ws', metadata=None, shared=False,
    ):
        """打开实时流并登记归属者、传输方式与元数据；重复打开报错。"""
        if stream_id in self.realtime_streams:
            raise ValueError(f'流已存在: {stream_id}')
        self.realtime_streams[stream_id] = {
            'owner': dict(owner_actor_context),
            'transport': transport,
            'metadata': dict(metadata or {}),
            'shared': shared,
        }
        return SimpleNamespace(stream_id=stream_id, opened_at=1)

    def host_push_realtime_event(self, stream_id, event_type, data, seq=0, ts_ms=None):
        """向已打开的流推送事件；流不存在时报错。"""
        if stream_id not in self.realtime_streams:
            raise ValueError(f'流不存在: {stream_id}')
        self.realtime_events.append((stream_id, event_type, dict(data), int(seq)))
        return None

    def host_close_realtime_stream(self, stream_id):
        """关闭并移除实时流，同时记录已关闭的流标识。"""
        self.realtime_streams.pop(stream_id, None)
        self.closed_streams.append(stream_id)

    def host_issue_stream_subscription_ticket(self, stream_id, requester):
        """记录票据请求者并返回 SSE 订阅地址。"""
        self.realtime_ticket_calls.append((stream_id, dict(requester)))
        return SimpleNamespace(url=f'/api/plugins/training-core/streams/{stream_id}/sse', expires_at=2 ** 31)

    def preheat(self, **kwargs):
        self.wheelhouse_builds.append(kwargs)
        return {'job_id': str(uuid.uuid4())}

    def preheat_status(self, job_id):
        return {'status': 'succeeded', 'items': [
            {'result': 'skipped', 'filename': 'numpy-1.26.4-py3-none-any.whl'},
        ]}

    def preheat_files(self, job_id, *, operation):
        return {'sha256': 'a' * 64, 'size_bytes': 5, 'files': [
            {'filename': 'numpy-1.26.4-py3-none-any.whl', 'size': 5, 'sha256': 'b' * 64},
        ]}


def _declared_storage_plugin(monkeypatch):
    """绑定 SDK 与声明式数据上下文，并把全局取插件入口指向该替身。"""
    import backend

    plugin = F.bind_declared_data_context(F.bind_sdk_context(_StoragePlugin()))
    plugin.ctx.packages = plugin
    monkeypatch.setattr(backend, '_get_plugin', lambda: plugin)
    return plugin


@pytest.mark.django_db(transaction=True)
def test_create_venv_env_preset_writes_requirements_and_enqueues_wheelhouse(monkeypatch):
    """验证创建 venv 预设时落盘 requirements 并按任务类型入队构建。"""
    from backend.services import wheelhouse as W
    from backend.services.envpreset import create_env_preset

    plugin = _declared_storage_plugin(monkeypatch)
    project = F.make_project(owner_user_id=701)
    actor = F.actor(701)

    with patch.object(W, '_resolve_plugin', return_value=plugin):
        dto = create_env_preset(
            actor,
            project_id=str(project.id),
            name='py311',
            kind='venv',
            spec_json={
                'python_version': '3.11',
                'platform': 'linux',
                'architecture': 'x86_64',
                'requirements_text': 'numpy==1.26.4\n',
            },
            idempotency_key=str(uuid.uuid4()),
        )

    EnvWheelhouseBuild = F.get_model('EnvWheelhouseBuild')
    build = EnvWheelhouseBuild.objects.get(env_preset_version_id=dto.id)
    assert build.status == W.WHEELHOUSE_STATUS_PENDING
    assert build.requirements_sha256 == hashlib.sha256(b'numpy==1.26.4\n').hexdigest()
    assert build.requirements_object_key in plugin.objects
    assert plugin.enqueued
    assert plugin.enqueued[0][1] == W.WHEELHOUSE_TASK_TYPE


@pytest.mark.django_db(transaction=True)
def test_force_rebuild_uses_a_new_worker_idempotency_generation(monkeypatch):
    """验证强制重建产生新的入队记录且幂等键世代不同。"""
    from backend.services import wheelhouse as W
    from backend.services.envpreset import create_env_preset

    plugin = _declared_storage_plugin(monkeypatch)
    project = F.make_project(owner_user_id=706)
    actor = F.actor(706)

    with patch.object(W, '_resolve_plugin', return_value=plugin):
        dto = create_env_preset(
            actor,
            project_id=str(project.id),
            name='py311-force-rebuild',
            kind='venv',
            spec_json={
                'python_version': '3.11',
                'platform': 'linux',
                'architecture': 'x86_64',
                'requirements_text': 'numpy==1.26.4\n',
            },
            idempotency_key=str(uuid.uuid4()),
        )
        first_idempotency_key = plugin.enqueued[-1][3]
        W.ensure_wheelhouse_build(
            actor,
            env_preset_version_id=str(dto.id),
            force=True,
        )

    second_idempotency_key = plugin.enqueued[-1][3]
    assert len(plugin.enqueued) == 2
    assert first_idempotency_key != second_idempotency_key


@pytest.mark.django_db(transaction=True)
def test_second_ready_on_same_build_uses_versioned_outbox_key(monkeypatch):
    """层 8 回归钉键：同一 build 行两次 ready 不得撞 outbox 幂等键。

    部署镜像曾以无版本键 ``wheelhouse-ready:{id}`` 提交 ready 事件：同一
    build 行第二次 ready（失败后 force 重建）必撞首次 ready 键 → 事务回滚
    → build 被误标 failed（掩盖性报错「幂等键已被不同请求使用」）。此处
    完整跑「构建 ready → force 重建 → 再构建 ready」，钉住 ready 键带
    版本后缀且两次键不冲突。
    """
    from backend.services import wheelhouse as W

    plugin = _declared_storage_plugin(monkeypatch)
    project = F.make_project(owner_user_id=707)
    env = F.make_env_preset_version(
        project_id=project.id,
        created_by_id=707,
        kind='venv',
        spec={'python_version': '3.11', 'architecture': 'x86_64',
              'requirements_text': 'numpy==1.26.4\n'},
    )
    req_body = b'numpy==1.26.4\n'
    req_sha = hashlib.sha256(req_body).hexdigest()
    req_key = f'env-requirements/{env.id}/{req_sha}.txt'
    plugin.objects[req_key] = req_body
    EnvWheelhouseBuild = F.get_model('EnvWheelhouseBuild')
    build = EnvWheelhouseBuild.objects.create(
        id=uuid.uuid4(),
        env_preset_version_id=env.id,
        preset_id=env.preset_id,
        project_id=project.id,
        status=W.WHEELHOUSE_STATUS_PENDING,
        cache_key=W.build_cache_key(
            requirements_sha=req_sha,
            python_version='3.11',
            platform='linux',
            architecture='x86_64',
            cuda_version='',
        ),
        python_version='3.11',
        platform='linux',
        architecture='x86_64',
        cuda_version='',
        requirements_object_key=req_key,
        requirements_sha256=req_sha,
        created_by_id=707,
    )

    actor = F.actor(707)
    with patch.object(W, '_resolve_plugin', return_value=plugin):
        W.run_wheelhouse_build(str(build.id))
        W.ensure_wheelhouse_build(
            actor, env_preset_version_id=str(env.id), force=True
        )
        W.run_wheelhouse_build(str(build.id))

    build.refresh_from_db()
    assert build.status == W.WHEELHOUSE_STATUS_READY
    ready_events = list(
        F.get_model('JobOutboxEvent').objects.filter(
            aggregate_id=build.id,
            event_type='training.env.wheelhouse.ready',
        ).order_by('created_at')
    )
    assert len(ready_events) == 2
    first_key, second_key = (event.idempotency_key for event in ready_events)
    assert first_key != second_key
    assert first_key.startswith(f'wheelhouse-ready:{build.id}:')
    assert second_key.startswith(f'wheelhouse-ready:{build.id}:')
    first_version = int(first_key.rsplit(':', 1)[-1])
    second_version = int(second_key.rsplit(':', 1)[-1])
    assert second_version > first_version
    assert build.version == second_version
    releases = F.get_model('JobOutboxEvent').objects.filter(
        aggregate_id=build.id, event_type='training.env.preheat.release',
    )
    assert releases.count() == 1
    assert releases.get().payload_json['job_id'] != build.wheelhouse_object_key[8:]


@pytest.mark.django_db(transaction=True)
def test_requirements_text_hash_is_computed_server_side(monkeypatch):
    """验证 requirements 摘要由服务端计算，客户端传入的摘要被忽略。"""
    from backend.services import wheelhouse as W
    from backend.services.envpreset import create_env_preset

    plugin = _declared_storage_plugin(monkeypatch)
    project = F.make_project(owner_user_id=704)
    actor = F.actor(704)

    with patch.object(W, '_resolve_plugin', return_value=plugin):
        dto = create_env_preset(
            actor,
            project_id=str(project.id),
            name='py311-server-hash',
            kind='venv',
            spec_json={
                'python_version': '3.11',
                'architecture': 'x86_64',
                'requirements_text': 'torch==2.2.2\n',
                'requirements_sha256': '0' * 64,
            },
            idempotency_key=str(uuid.uuid4()),
        )

    EnvWheelhouseBuild = F.get_model('EnvWheelhouseBuild')
    build = EnvWheelhouseBuild.objects.get(env_preset_version_id=dto.id)
    assert build.requirements_sha256 == hashlib.sha256(b'torch==2.2.2\n').hexdigest()
    assert build.requirements_object_key in plugin.objects
    assert plugin.objects[build.requirements_object_key] == b'torch==2.2.2\n'


@pytest.mark.django_db(transaction=True)
def test_requirements_url_is_not_auto_enqueued_for_wheelhouse_cache(monkeypatch):
    """验证仅提供 requirements_url 时不自动入队构建，显式请求则报错。"""
    from backend.exceptions import ValidationError
    from backend.services import wheelhouse as W
    from backend.services.envpreset import create_env_preset

    project = F.make_project(owner_user_id=703)
    actor = F.actor(703)
    _declared_storage_plugin(monkeypatch)
    dto = create_env_preset(
        actor,
        project_id=str(project.id),
        name='py311-url-only',
        kind='venv',
        spec_json={
            'python_version': '3.11',
            'requirements_url': 'https://example.invalid/requirements.txt',
        },
        idempotency_key=str(uuid.uuid4()),
    )

    EnvWheelhouseBuild = F.get_model('EnvWheelhouseBuild')
    assert not EnvWheelhouseBuild.objects.filter(env_preset_version_id=dto.id).exists()
    with pytest.raises(ValidationError, match='requirements_url'):
        W.ensure_wheelhouse_build(actor, env_preset_version_id=str(dto.id))


def test_preheat_progress_formats_measured_transfer():
    from backend.services import wheelhouse as W

    progress = {'stage': 'fetch_file', 'filename': 'torch.whl',
                'received_bytes': 32 * 1024**2, 'total_bytes': 768 * 1024**2,
                'download_bps': 4 * 1024**2, 'download_workers': 4}
    line = W._preheat_progress_line(progress)
    assert '32.00 MiB / 768.00 MiB (4.2%)' in line
    assert '[█' + '░' * 23 + ']' in line
    assert '4.00 MiB/s' in line and '并发' not in line
    progress.pop('download_bps')
    progress.pop('download_workers')
    progress['received_bytes'] = 0
    progress['downloaded_bytes'] = 1024
    line = W._preheat_progress_line(progress)
    assert '0 B / 768.00 MiB (0.0%)' in line
    assert '/s' not in line and '并发' not in line


@pytest.mark.django_db(transaction=True)
def test_run_wheelhouse_build_locks_central_files_and_marks_ready(monkeypatch):
    """验证预热完成后锁定 wheel、置为 ready，并推送增量日志与终态事件。"""
    from backend.services import wheelhouse as W

    plugin = _declared_storage_plugin(monkeypatch)
    project = F.make_project(owner_user_id=702)
    env = F.make_env_preset_version(
        project_id=project.id,
        created_by_id=702,
        kind='venv',
        spec={'python_version': '3.11', 'requirements_text': 'numpy==1.26.4\n'},
    )
    req_body = b'numpy==1.26.4\n'
    req_sha = hashlib.sha256(req_body).hexdigest()
    req_key = f'env-requirements/{env.id}/{req_sha}.txt'
    plugin.objects[req_key] = req_body
    EnvWheelhouseBuild = F.get_model('EnvWheelhouseBuild')
    build = EnvWheelhouseBuild.objects.create(
        id=uuid.uuid4(),
        env_preset_version_id=env.id,
        preset_id=env.preset_id,
        project_id=project.id,
        status=W.WHEELHOUSE_STATUS_PENDING,
        cache_key=W.build_cache_key(
            requirements_sha=req_sha,
            python_version='3.11',
            platform='linux',
            architecture='x86_64',
            cuda_version='',
        ),
        python_version='3.11',
        platform='linux',
        architecture='x86_64',
        cuda_version='',
        requirements_object_key=req_key,
        requirements_sha256=req_sha,
        created_by_id=702,
    )

    with patch.object(W, '_resolve_plugin', return_value=plugin):
        with patch.object(plugin, 'preheat_status', return_value={
            'status': 'downloading', 'progress': {'stage': 'fetch_file', 'package': 'numpy',
                                                  'received_bytes': 2, 'total_bytes': 5},
        }):
            assert W.run_wheelhouse_build(str(build.id))['status'] == 'building'
        payload = plugin.enqueued[-1][2]
        result = W.build_wheelhouse_handler(payload)
        assert W.build_wheelhouse_handler(payload)['reason'] == 'superseded'
        spec = W.enrich_spec_for_runner(env, {}, architecture='x86_64')
        assert spec['wheel_files'][0]['size'] == 5
        assert not spec['wheelhouse_url']
    build.refresh_from_db()
    assert build.status == W.WHEELHOUSE_STATUS_READY
    assert build.wheelhouse_object_key.startswith('preheat:')
    assert not any(k.startswith('env-wheelhouses/') for k in plugin.objects)
    assert result['wheel_count'] == 1
    assert plugin.wheelhouse_builds[0]['target']['python_version'] == '3.11'

    # 构建日志：增量推送到实时流，终态事件随后发出，流最终关闭。
    stream_id = f'wheelhouse/{build.id}'
    assert stream_id in plugin.closed_streams
    log_events = [
        data for (sid, event_type, data, _seq) in plugin.realtime_events
        if sid == stream_id and event_type == 'training.wheelhouse.log'
    ]
    assert log_events, 'expected incremental log events'
    joined = ''.join(str(event.get('text') or '') for event in log_events)
    assert 'numpy-1.26.4-py3-none-any.whl' in joined
    status_events = [
        data for (sid, event_type, data, _seq) in plugin.realtime_events
        if sid == stream_id and event_type == 'training.wheelhouse.status'
    ]
    assert status_events and status_events[-1]['status'] == 'ready'
    # 快照落盘：刷新页面后仍能回看完整日志。
    snapshot = plugin.objects[f'env-wheelhouse-logs/{build.project_id}/{build.id}.json']
    assert b'numpy 2 B / 5 B (40.0%)' in snapshot
    assert b'numpy-1.26.4-py3-none-any.whl' in snapshot
    from backend.repositories.env_presets import EnvPresetRepository
    versions = EnvPresetRepository(plugin.ctx.data)
    versions.delete_version(versions.get_version(str(env.id)), approval_id=str(uuid.uuid4()), actor_user_id=702)
    release = F.get_model('JobOutboxEvent').objects.get(
        aggregate_id=build.id, event_type='training.env.preheat.release',
    )
    assert release.payload_json['job_id'] == build.wheelhouse_object_key[8:]


@pytest.mark.django_db(transaction=True)
def test_run_wheelhouse_build_does_not_reclaim_active_worker(monkeypatch):
    """验证处于 building 状态的构建不被再次抢占，也不发出 ready 事件。"""
    from backend.services import wheelhouse as W

    plugin = _declared_storage_plugin(monkeypatch)
    project = F.make_project(owner_user_id=707)
    env = F.make_env_preset_version(
        project_id=project.id, created_by_id=707, kind='venv',
        spec={'python_version': '3.11', 'requirements_text': 'numpy==1.26.4\n'},
    )
    build = F.get_model('EnvWheelhouseBuild').objects.create(
        id=uuid.uuid4(), env_preset_version_id=env.id, preset_id=env.preset_id,
        project_id=project.id, status=W.WHEELHOUSE_STATUS_BUILDING,
        cache_key='wheelhouse-active', python_version='3.11', platform='linux',
        architecture='x86_64', cuda_version='', requirements_object_key='requirements.txt',
        requirements_sha256='a' * 64, created_by_id=707,
    )

    with patch.object(W, '_resolve_plugin', return_value=plugin):
        result = W.run_wheelhouse_build(str(build.id))

    assert result == {
        'built': False, 'reason': 'build_busy', 'build_id': str(build.id),
    }
    assert plugin.wheelhouse_builds == []
    assert not F.get_model('JobOutboxEvent').objects.filter(
        aggregate_id=build.id, event_type='training.env.wheelhouse.ready',
    ).exists()


@pytest.mark.django_db(transaction=True)
def test_enrich_spec_for_runner_presigns_requirements_when_wheelhouse_failed(monkeypatch):
    """验证 wheelhouse 构建失败时改为预签名 requirements 且不带 wheelhouse 地址。"""
    from backend.services import wheelhouse as W

    plugin = _declared_storage_plugin(monkeypatch)
    project = F.make_project(owner_user_id=705)
    env = F.make_env_preset_version(
        project_id=project.id,
        created_by_id=705,
        kind='venv',
        spec={
            'python_version': '3',
            'requirements_text': '# smoke\n',
            'platform': 'linux',
            'architecture': 'x86_64',
        },
    )
    req_body = b'# smoke\n'
    req_sha = hashlib.sha256(req_body).hexdigest()
    req_key = f'env-requirements/{env.id}/{req_sha}.txt'
    plugin.objects[req_key] = req_body
    EnvWheelhouseBuild = F.get_model('EnvWheelhouseBuild')
    EnvWheelhouseBuild.objects.create(
        id=uuid.uuid4(),
        env_preset_version_id=env.id,
        preset_id=env.preset_id,
        project_id=project.id,
        status=W.WHEELHOUSE_STATUS_FAILED,
        cache_key=W.build_cache_key(
            requirements_sha=req_sha,
            python_version='3',
            platform='linux',
            architecture='x86_64',
            cuda_version='',
        ),
        python_version='3',
        platform='linux',
        architecture='x86_64',
        cuda_version='',
        requirements_object_key=req_key,
        requirements_sha256=req_sha,
        error_message='pip wheel failed',
        created_by_id=705,
    )

    with patch.object(W, '_resolve_plugin', return_value=plugin):
        enriched = W.enrich_spec_for_runner(env, env.spec_json)

    assert enriched['requirements_object_key'] == req_key
    assert enriched['requirements_sha256'] == req_sha
    assert enriched['requirements_url'].startswith(f'https://s3.test/{req_key}')
    assert enriched.get('wheelhouse_url', '') == ''


def test_wheelhouse_log_sink_truncates_beyond_limit(monkeypatch):
    """超过上限的输出必须被截断并置 truncated，而不是无限增长撑爆内存。"""
    from backend.services import wheelhouse_log as L

    build = SimpleNamespace(
        id='build-1', env_preset_version_id='ver-1', preset_id='preset-1',
        project_id='project-1', status='building', created_by_id=9,
    )
    plugin = _StoragePlugin()
    sink = L.WheelhouseBuildLogSink(plugin, build)
    monkeypatch.setattr(L, 'MAX_LOG_CHARS', 32)

    sink.feed('stdout', 'a' * 40)
    sink.feed('stdout', 'b' * 40)

    assert sink.truncated is True
    # 尾部窗口：保留最新内容，丢弃最旧的头部。
    assert sink.text == 'b' * 32
    assert len(sink.text) == 32


def test_wheelhouse_log_sink_keeps_trailing_error_lines(monkeypatch):
    """超限后必须保留末尾的失败原因，而不是把它截掉。"""
    from backend.services import wheelhouse_log as L

    build = SimpleNamespace(
        id='build-1b', env_preset_version_id='ver-1b', preset_id='preset-1b',
        project_id='project-1b', status='building', created_by_id=9,
    )
    plugin = _StoragePlugin()
    sink = L.WheelhouseBuildLogSink(plugin, build)
    monkeypatch.setattr(L, 'MAX_LOG_CHARS', 64)

    sink.feed('stdout', 'collecting many packages...\n' * 5)
    sink.feed('stderr', 'ERROR: No matching distribution found for torch==99.0\n')

    assert sink.truncated is True
    assert 'ERROR: No matching distribution found' in sink.text


def test_wheelhouse_log_sink_writes_snapshot_on_finish():
    """finish 必须落最终快照并推送终态事件，随后关闭流。"""
    import json

    from backend.services import wheelhouse_log as L

    build = SimpleNamespace(
        id='build-2', env_preset_version_id='ver-2', preset_id='preset-2',
        project_id='project-2', status='ready', created_by_id=9,
    )
    plugin = _StoragePlugin()
    sink = L.WheelhouseBuildLogSink(plugin, build)
    sink.feed('stdout', 'Saved numpy.whl\n')
    sink.finish(status='ready')

    snapshot = json.loads(plugin.objects[L.log_object_key(build)].decode('utf-8'))
    assert snapshot['build_id'] == 'build-2'
    assert snapshot['status'] == 'ready'
    assert 'Saved numpy.whl' in snapshot['text']
    assert plugin.closed_streams == ['wheelhouse/build-2']
    status_events = [
        data for (_sid, event_type, data, _seq) in plugin.realtime_events
        if event_type == L.WHEELHOUSE_STATUS_EVENT
    ]
    assert status_events and status_events[-1]['status'] == 'ready'


def test_wheelhouse_log_sink_failure_keeps_error_message():
    """失败终态必须把失败原因带进终态事件，前端才能就地提示。"""
    from backend.services import wheelhouse_log as L

    build = SimpleNamespace(
        id='build-3', env_preset_version_id='ver-3', preset_id='preset-3',
        project_id='project-3', status='failed', created_by_id=9,
    )
    plugin = _StoragePlugin()
    sink = L.WheelhouseBuildLogSink(plugin, build)
    sink.finish(status='failed', error_message='pip wheel failed: no matching distribution')

    status_events = [
        data for (_sid, event_type, data, _seq) in plugin.realtime_events
        if event_type == L.WHEELHOUSE_STATUS_EVENT
    ]
    assert status_events[-1]['status'] == 'failed'
    assert 'no matching distribution' in status_events[-1]['error_message']


def test_read_build_log_returns_empty_when_snapshot_missing():
    """没有快照时必须返回空日志，而不是抛异常打断页面。"""
    from backend.services import wheelhouse_log as L

    build = SimpleNamespace(
        id='build-4', env_preset_version_id='ver-4', preset_id='preset-4',
        project_id='project-4', status='pending', created_by_id=9, error_message='',
    )
    plugin = _StoragePlugin()
    result = L.read_build_log(plugin, build)
    assert result['build_id'] == 'build-4'
    assert result['text'] == ''
    assert result['truncated'] is False


def test_read_build_log_ignores_corrupt_snapshot():
    """快照损坏（非法 JSON）时降级为空日志，不得抛出解析异常。"""
    from backend.services import wheelhouse_log as L

    build = SimpleNamespace(
        id='build-5', env_preset_version_id='ver-5', preset_id='preset-5',
        project_id='project-5', status='ready', created_by_id=9, error_message='',
    )
    plugin = _StoragePlugin()
    plugin.objects[L.log_object_key(build)] = b'{not json'
    result = L.read_build_log(plugin, build)
    assert result['text'] == ''


def test_issue_log_stream_ticket_rejects_finished_build():
    """构建已结束时不签发票据：不会有进程再推送，空转订阅必须被拒绝。"""
    from backend.exceptions import NotFound
    from backend.services import wheelhouse_log as L

    build = SimpleNamespace(
        id='build-6', env_preset_version_id='ver-6', preset_id='preset-6',
        project_id='project-6', status='ready', created_by_id=9,
    )
    plugin = _StoragePlugin()
    actor = SimpleNamespace(user_id=7, is_superuser=False)
    with pytest.raises(NotFound):
        L.issue_log_stream_ticket(plugin, actor, build)
    assert plugin.realtime_ticket_calls == []


def test_issue_log_stream_ticket_for_building_build():
    """构建中必须签发票据，并带上项目归属元数据供订阅前复核。"""
    from backend.services import wheelhouse_log as L

    build = SimpleNamespace(
        id='build-7', env_preset_version_id='ver-7', preset_id='preset-7',
        project_id='project-7', status='building', created_by_id=9,
    )
    plugin = _StoragePlugin()
    actor = SimpleNamespace(user_id=7, is_superuser=False)
    ticket = L.issue_log_stream_ticket(plugin, actor, build)

    assert ticket['stream_id'] == 'wheelhouse/build-7'
    assert ticket['url'].endswith('/sse')
    stream = plugin.realtime_streams['wheelhouse/build-7']
    assert stream['transport'] == 'sse'
    assert stream['shared'] is True
    assert stream['metadata']['project_id'] == 'project-7'
    assert plugin.realtime_ticket_calls[-1][1]['user_id'] == 7
