"""端到端集成测试。

模拟从 event 文件上传到对象存储 → 注册元数据 → 解析摄取 →
统一时间线投影 → TB 会话创建与访问的完整链路。
"""
from __future__ import annotations

import struct
import uuid as uuid_mod
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace

import pytest

import training_core_test_factories as F
from backend.services import tensorboard_ingest as ingest
from backend.services import tensorboard_parser as P


def _session_svc():
    """取回 TensorBoard 会话服务门面。

    Returns:
        object: 提供会话创建与生命周期操作的测试门面。
    """
    return F.TensorBoardLiveTestFacade()


def _timeline_svc():
    """惰性导入统一时间线服务。"""
    from backend.services import unified_timeline
    return unified_timeline


def _varint(value: int) -> bytes:
    """按 protobuf varint 规则编码整数。

    Args:
        value: 待编码的非负整数。

    Returns:
        bytes: varint 字节串。
    """
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            break
    return bytes(out)


def _tag(field: int, wire_type: int) -> bytes:
    """写出 protobuf 字段标签。

    Args:
        field: 字段编号。
        wire_type: 线型编号。

    Returns:
        bytes: 编码后的标签字节。
    """
    return _varint((field << 3) | wire_type)


def _length_delimited(field: int, payload: bytes) -> bytes:
    """写出长度前缀型（线型 2）字段。

    Args:
        field: 字段编号。
        payload: 字段内容。

    Returns:
        bytes: 标签、长度与内容拼接后的字节。
    """
    return _tag(field, 2) + _varint(len(payload)) + payload


def _fixed32(field: int, value: float) -> bytes:
    """写出 32 位定长浮点字段（线型 5）。

    Args:
        field: 字段编号。
        value: 待写入的单精度浮点数。

    Returns:
        bytes: 标签与 4 字节小端浮点拼接后的字节。
    """
    return _tag(field, 5) + struct.pack('<f', value)


def _fixed64(field: int, value: float) -> bytes:
    """写出 64 位定长浮点字段（线型 1）。

    Args:
        field: 字段编号。
        value: 待写入的双精度浮点数。

    Returns:
        bytes: 标签与 8 字节小端双精度浮点拼接后的字节。
    """
    return _tag(field, 1) + struct.pack('<d', value)


def _varint_field(field: int, value: int) -> bytes:
    """写出 varint 型整数字段（线型 0）。

    Args:
        field: 字段编号。
        value: 待写入的整数。

    Returns:
        bytes: 标签与 varint 内容拼接后的字节。
    """
    return _tag(field, 0) + _varint(value)


def _make_value(tag: str, *, simple: float | None = None) -> bytes:
    """构造单个 Tensor value，带指标名与可选的简单标量值。

    Args:
        tag: 指标名称。
        simple: 简单标量值；为 None 时不写入该字段。

    Returns:
        bytes: 编码后的 value 字节。
    """
    payload = bytearray()
    payload += _length_delimited(1, tag.encode('utf-8'))
    if simple is not None:
        payload += _fixed32(2, simple)
    return bytes(payload)


def _make_summary(values: list[bytes]) -> bytes:
    """把多个 value 组装为 Summary 消息。

    Args:
        values: 已编码的 value 字节列表。

    Returns:
        bytes: 编码后的 Summary 字节。
    """
    payload = bytearray()
    for value in values:
        payload += _length_delimited(1, value)
    return bytes(payload)


def _make_event(wall_time: float, step: int, summary: bytes | None = None) -> bytes:
    """构造一条 Event 消息，含墙钟时间、步数与可选 Summary。

    Args:
        wall_time: 事件墙钟时间。
        step: 训练步数。
        summary: 已编码的 Summary 字节；为 None 时不写入该字段。

    Returns:
        bytes: 编码后的 Event 字节。
    """
    payload = bytearray()
    payload += _fixed64(1, wall_time)
    payload += _varint_field(2, step)
    if summary is not None:
        payload += _length_delimited(5, summary)
    return bytes(payload)


def _frame(payload: bytes) -> bytes:
    """把 Event 包装成带长度与 CRC 校验的 TFRecord 风格帧。

    Args:
        payload: 帧内容。

    Returns:
        bytes: 长度、长度校验、内容与数据校验拼接后的帧字节。
    """
    length = len(payload)
    length_crc = P._mask(P._crc32c(struct.pack('<Q', length)))
    data_crc = P._mask(P._crc32c(payload))
    return struct.pack('<Q', length) + struct.pack('<I', length_crc) + payload + struct.pack('<I', data_crc)


def _make_event_file_bytes(events: list[bytes]) -> bytes:
    """把多条 Event 顺序封装为完整的 event 文件字节。

    Args:
        events: 已编码的 Event 字节列表。

    Returns:
        bytes: 逐帧拼接后的 event 文件内容。
    """
    out = bytearray()
    for event in events:
        out += _frame(event)
    return bytes(out)


class _FakePlugin(F.DeclaredWorkerPlugin):
    """提供异步准备链路所需的最小宿主端口替身。"""

    def __init__(self, objects: dict[str, bytes], data_dir: Path) -> None:
        """初始化对象存储、私有目录与本地服务状态。"""
        super().__init__()
        self._objects = objects
        self._data_dir = data_dir
        self.enqueued: list[tuple[str, str, dict[str, object], str | None]] = []
        self.running = False

    def host_enqueue_task(
        self,
        queue: str,
        task_type: str,
        payload: dict[str, object],
        idempotency_key: str | None = None,
    ) -> str:
        """记录异步准备任务。"""
        self.enqueued.append((queue, task_type, dict(payload), idempotency_key))
        return 'task-phase-b'

    def host_storage_list(self, prefix: str) -> list[str]:
        """列出属于指定逻辑前缀的测试对象。"""
        return [key for key in self._objects if key.startswith(prefix)]

    def host_storage_list_page(self, prefix, *, cursor=None, limit=1000):
        keys = sorted(key for key in self.host_storage_list(prefix) if cursor is None or key > cursor)
        return {"items": [{"key": key} for key in keys[:limit]],
                "next_cursor": keys[limit - 1] if len(keys) > limit else None}

    def host_storage_read(self, key: str, *, max_bytes: int | None = None) -> bytes:
        """读取测试对象并执行大小上限。"""
        data = self._objects.get(key, b'')
        if max_bytes is not None and len(data) > max_bytes:
            return data[:max_bytes]
        return data

    def ensure_data_dir(self, dirname: str = '') -> str:
        """创建并返回插件私有测试目录。"""
        target = self._data_dir / dirname
        target.mkdir(parents=True, exist_ok=True)
        return str(target)

    def write_file(self, filename: str, content: bytes, mode: str = 'wb') -> int:
        """把准备后的 event 文件写入插件私有目录。"""
        target = self._data_dir / filename
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open(mode) as output_file:
            return output_file.write(content)

    def host_start_local_service(self, service_id: str, **_kwargs: object) -> SimpleNamespace:
        """模拟宿主成功启动受管 TensorBoard 服务。"""
        self.running = True
        return SimpleNamespace(service_id=service_id, running=True, port=34567, pid=4567)

    def host_get_local_service_status(self, service_id: str) -> SimpleNamespace:
        """返回当前本地服务状态。"""
        return SimpleNamespace(service_id=service_id, running=self.running, port=34567, pid=4567)

    def host_stop_local_service(self, _service_id: str) -> bool:
        """停止测试本地服务。"""
        self.running = False
        return True


@pytest.fixture
def fake_plugin(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[_FakePlugin]:
    """注入可执行真实异步准备 handler 的插件替身。"""
    objects: dict[str, bytes] = {}
    plugin = F.bind_declared_data_context(
        F.bind_sdk_context(_FakePlugin(objects, tmp_path)),
    )
    import backend as backend_module
    monkeypatch.setattr(backend_module, '_get_plugin', lambda: plugin)
    yield plugin


def _make_full_setup(user_id: int = 1301):
    """创建 project → experiment → job → TrackingRun。"""
    from backend.services.submission import SubmissionService
    from backend.services import tracking

    F.make_user_pool(user_id=user_id, total=None)
    project = F.make_project(owner_user_id=user_id, pool_total='100')
    exp = F.make_experiment(project_id=project.id, created_by_id=user_id)
    env = F.make_env_preset_version(project_id=project.id, created_by_id=user_id)
    result = SubmissionService.submit(
        F.actor(user_id),
        F.make_job_spec(project_id=project.id, experiment_id=exp.id, env_version_id=env.id),
    )
    TrainingJob = F.get_model('TrainingJob')
    job = TrainingJob.objects.get(id=result.job_id)

    started = tracking.start_run(
        F.actor(user_id),
        str(project.id),
        str(exp.id),
        job_id=str(job.id),
        name='run-e2e-tb',
        framework='pytorch',
        params={},
        tags={},
        input_datasets=[],
        issue_token=False,
    )
    return project, exp, job, started


@pytest.mark.django_db(transaction=True)
def test_phase_b_end_to_end_event_to_timeline_and_session(fake_plugin):
    """完整链路：event 文件 → 注册 → 解析 → 统一时间线 → TB 会话。"""
    project, _exp, job, started = _make_full_setup(1301)
    actor = F.actor(1301)
    project_id = str(project.id)
    run_id = started['id']
    job_id = str(job.id)

    event_bytes = _make_event_file_bytes([
        _make_event(1700000000.0, 1, _make_summary([
            _make_value('train/loss', simple=0.5),
            _make_value('train/acc', simple=0.8),
        ])),
        _make_event(1700000001.0, 2, _make_summary([
            _make_value('train/loss', simple=0.3),
        ])),
    ])
    object_key = f'tb-events/{job_id}/events.out.tfevents.1700000000.host.0'
    fake_plugin._objects[object_key] = event_bytes

    reg = ingest.register_event_file(
        job_id=job_id,
        project_id=project_id,
        object_key=object_key,
        run_id=run_id,
        node_uuid='node-e2e',
        rank=0,
    )
    assert reg['created'] is True

    parse_result = ingest.parse_event_file(reg['event_file_id'])
    assert parse_result['status'] == 'parsed'
    assert parse_result['metrics_ingested'] == 3

    TrackingMetricSample = F.get_model('TrackingMetricSample')
    samples = TrackingMetricSample.objects.filter(run_id=run_id)
    assert samples.count() == 3
    assert all(s.source == 'tensorboard' for s in samples)

    sdk_event = _timeline_svc().record_unified_event(
        project_id=project_id,
        run_id=run_id,
        job_id=job_id,
        source='sdk',
        event_type='training.tracking.run.started',
        label='Run 启动',
        status='success',
        wall_time='2024-01-01T00:00:00Z',
        source_key='e2e:sdk:run.started',
    )
    assert sdk_event['created'] is True

    tb_event = _timeline_svc().record_unified_event(
        project_id=project_id,
        run_id=run_id,
        job_id=job_id,
        source='tensorboard',
        event_type='training.tensorboard.event.parsed',
        label='TB event 文件解析完成',
        status='success',
        wall_time='2024-01-01T00:01:00Z',
        payload={'metrics': 3, 'event_file_id': reg['event_file_id']},
        source_key='e2e:tb:event.parsed',
    )
    assert tb_event['created'] is True

    timeline = _timeline_svc().list_unified_timeline(actor, project_id=project_id, run_id=run_id)
    assert len(timeline['events']) == 2
    sources = {e['source'] for e in timeline['events']}
    assert sources == {'sdk', 'tensorboard'}

    tb_only = _timeline_svc().list_unified_timeline(actor, project_id=project_id, run_id=run_id, source='tensorboard')
    assert len(tb_only['events']) == 1
    assert tb_only['events'][0]['source'] == 'tensorboard'

    summary = _timeline_svc().get_unified_timeline_summary(actor, project_id=project_id, run_id=run_id)
    assert summary['total'] == 2
    assert summary['by_source'].get('sdk') == 1
    assert summary['by_source'].get('tensorboard') == 1

    session = _session_svc().create_session(
        actor,
        project_id=project_id,
        run_id=run_id,
        job_id=job_id,
        logdir_object_prefix=f'tb-events/{job_id}/',
        expires_seconds=3600,
    )
    assert session['status'] == 'preparing'
    prepared = _session_svc().prepare_tensorboard_session({'session_id': session['id']})
    assert prepared['status'] == 'active'
    session = _session_svc().get_session(actor, session['id'])
    assert session['status'] == 'active'
    assert session['proxy_path'].startswith(
        '/api/plugins/training-core/tensorboard-sessions/'
    )

    touched = _session_svc().touch_session(actor, session['id'])
    assert touched['status'] == 'active'

    other_actor = F.actor(9999)
    with pytest.raises(Exception):
        _session_svc().get_session(other_actor, session['id'])
    with pytest.raises(Exception):
        _timeline_svc().list_unified_timeline(other_actor, project_id=project_id)


@pytest.mark.django_db(transaction=True)
def test_phase_b_event_file_reparse_is_idempotent(fake_plugin):
    """重复解析 event 文件不产生重复 metric / 时间线事件。"""
    project, _exp, job, started = _make_full_setup(1302)
    event_bytes = _make_event_file_bytes([
        _make_event(1700000000.0, 1, _make_summary([_make_value('loss', simple=0.5)])),
    ])
    object_key = f'tb-events/{job.id}/events.out.tfevents.1700000000.host.0'
    fake_plugin._objects[object_key] = event_bytes

    reg = ingest.register_event_file(
        job_id=str(job.id), project_id=str(project.id),
        object_key=object_key, run_id=started['id'],
    )
    file_id = reg['event_file_id']

    first = ingest.parse_event_file(file_id)
    second = ingest.parse_event_file(file_id)
    assert first['metrics_ingested'] == 1
    assert second['metrics_ingested'] == 0

    TrackingMetricSample = F.get_model('TrackingMetricSample')
    assert TrackingMetricSample.objects.filter(run_id=started['id']).count() == 1


@pytest.mark.django_db(transaction=True)
def test_phase_b_session_lifecycle(fake_plugin):
    """TB 会话生命周期：创建 → touch → extend → stop。"""
    project, _exp, job, _started = _make_full_setup(1303)
    actor = F.actor(1303)

    session = _session_svc().create_session(
        actor,
        project_id=str(project.id),
        job_id=str(job.id),
        logdir_object_prefix=f'tb-events/{job.id}/',
        expires_seconds=3600,
    )
    assert session['status'] == 'preparing'
    prepared = _session_svc().prepare_tensorboard_session({'session_id': session['id']})
    assert prepared['status'] == 'active'
    session = _session_svc().get_session(actor, session['id'])
    assert session['status'] == 'active'

    touched = _session_svc().touch_session(actor, session['id'])
    assert touched['status'] == 'active'

    extended = _session_svc().extend_session(actor, session['id'], expires_seconds=7200)
    assert extended['status'] == 'active'

    stopped = _session_svc().stop_session(actor, session['id'])
    assert stopped['status'] == 'stopped'

    # 停止后不能再延长
    with pytest.raises(Exception):
        _session_svc().extend_session(actor, session['id'], expires_seconds=3600)


@pytest.mark.django_db(transaction=True)
def test_phase_b_path_traversal_rejected_in_session(fake_plugin):
    """路径穿越攻击在 TB 会话创建时被拒绝。"""
    project, _exp, job, _started = _make_full_setup(1304)
    actor = F.actor(1304)

    attack_vectors = [
        f'tb-events/{job.id}/../../../etc/passwd',
        f'tb-events/{job.id}/..%2F..%2F',
        '/absolute/tb-events/job/',
        f'tb-events/{job.id}\\evil',
    ]
    for prefix in attack_vectors:
        with pytest.raises(Exception):
            _session_svc().create_session(
                actor,
                project_id=str(project.id),
                job_id=str(job.id),
                logdir_object_prefix=prefix,
            )


@pytest.mark.django_db(transaction=True)
def test_phase_b_non_member_cannot_create_session(fake_plugin):
    """非项目成员不能创建 TB 会话。"""
    project, _exp, job, _started = _make_full_setup(1305)
    attacker = F.actor(8888)

    with pytest.raises(Exception):
        _session_svc().create_session(
            attacker,
            project_id=str(project.id),
            job_id=str(job.id),
            logdir_object_prefix=f'tb-events/{job.id}/',
        )


@pytest.mark.django_db(transaction=True)
def test_phase_b_unified_timeline_idempotent_projection(fake_plugin):
    """统一时间线从 outbox 投影幂等：重复投影不产生重复行。"""
    project, _exp, job, _started = _make_full_setup(1306)

    JobOutboxEvent = F.get_model('JobOutboxEvent')
    JobOutboxEvent.objects.create(
        id=uuid_mod.uuid4(),
        aggregate_id=job.id,
        project_id=project.id,
        event_type='training.job.submitted',
        payload_json={'label': '任务已提交'},
        published=False,
    )

    first = _timeline_svc().materialize_unified_timeline_from_outbox(
        job_id=str(job.id), project_id=str(project.id),
    )
    second = _timeline_svc().materialize_unified_timeline_from_outbox(
        job_id=str(job.id), project_id=str(project.id),
    )
    # 第一次至少投影 1 个（来自手动创建的 outbox）；可能还有 _make_full_setup 产生的
    assert first['projected'] >= 1
    # 第二次不应产生新行
    assert second['projected'] == 0
    assert second['skipped'] == first['projected']
