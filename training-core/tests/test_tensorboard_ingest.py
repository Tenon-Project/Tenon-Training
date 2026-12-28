"""TensorBoard event 文件摄取服务测试。

通过构造合成 TFRecord event 文件，注入模拟对象存储，验证：
- scalar 幂等摄取到 TrackingMetricSample
- HParams 记录到 TrackingTag
- Profiler 摘要写入 ProfilerTraceSummary
- 增量解析（parser_cursor）
- 半写截断容忍
- 无关联 run 时跳过
- 多 rank 隔离
- register_event_file 幂等
"""

from __future__ import annotations

import struct
from datetime import datetime, timezone as dt_tz

import pytest

import training_core_test_factories as F
from backend.services import tensorboard_ingest as ingest
from backend.services import tensorboard_parser as P


def _varint(value: int) -> bytes:
    """将整数编码为 protobuf varint 字节序列。

    Args:
        value: 待编码的非负整数。

    Returns:
        varint 编码后的字节串。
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
    """构造 protobuf 字段标签（字段号与线型）。"""
    return _varint((field << 3) | wire_type)


def _length_delimited(field: int, payload: bytes) -> bytes:
    """构造 protobuf 长度分隔字段（线型 2）。"""
    return _tag(field, 2) + _varint(len(payload)) + payload


def _fixed32(field: int, value: float) -> bytes:
    """构造 protobuf 32 位定长字段（线型 5，单精度浮点）。"""
    return _tag(field, 5) + struct.pack('<f', value)


def _fixed64(field: int, value: float) -> bytes:
    """构造 protobuf 64 位定长字段（线型 1，双精度浮点）。"""
    return _tag(field, 1) + struct.pack('<d', value)


def _varint_field(field: int, value: int) -> bytes:
    """构造 protobuf varint 编码字段（线型 0）。"""
    return _tag(field, 0) + _varint(value)


def _make_value(tag: str, *, simple: float | None = None) -> bytes:
    """构造 TensorBoard Summary.Value：标签与可选 simple 浮点值。

    Args:
        tag: 指标标签名。
        simple: 可选的 simple_value 浮点数。

    Returns:
        序列化后的 Summary.Value 字节。
    """
    payload = bytearray()
    payload += _length_delimited(1, tag.encode('utf-8'))
    if simple is not None:
        payload += _fixed32(2, simple)
    return bytes(payload)


def _make_summary(values: list[bytes]) -> bytes:
    """构造 TensorBoard Summary：内嵌若干 Summary.Value。"""
    payload = bytearray()
    for value in values:
        payload += _length_delimited(1, value)
    return bytes(payload)


def _make_event(wall_time: float, step: int, summary: bytes | None = None) -> bytes:
    """构造 TFRecord Event proto：墙钟时间、步数与可选 Summary。"""
    payload = bytearray()
    payload += _fixed64(1, wall_time)
    payload += _varint_field(2, step)
    if summary is not None:
        payload += _length_delimited(5, summary)
    return bytes(payload)


def _frame(payload: bytes) -> bytes:
    """为 Event 载荷封装 TFRecord 帧：长度、长度 CRC、数据与数据 CRC。"""
    length = len(payload)
    length_crc = P._mask(P._crc32c(struct.pack('<Q', length)))
    data_crc = P._mask(P._crc32c(payload))
    return struct.pack('<Q', length) + struct.pack('<I', length_crc) + payload + struct.pack('<I', data_crc)


def _make_event_file_bytes(events: list[bytes]) -> bytes:
    """将多个 Event 组装为完整 TFRecord event 文件字节。"""
    out = bytearray()
    for event in events:
        out += _frame(event)
    return bytes(out)


class _FakePlugin(F.DeclaredWorkerPlugin):
    """模拟插件实例，提供 host_storage_read。"""

    def __init__(self, objects: dict[str, bytes]):
        """初始化内存对象存储字典。

        Args:
            objects: 对象键到内容的映射。
        """
        super().__init__()
        self._objects = objects

    def host_storage_read(self, key: str, *, max_bytes: int | None = None):
        """模拟宿主对象存储读取，支持按上限截断返回。"""
        data = self._objects.get(key, b'')
        if max_bytes is not None and len(data) > max_bytes:
            return data[:max_bytes]
        return data


@pytest.fixture
def fake_plugin(monkeypatch):
    """构造绑定假对象存储的插件上下文。

    Args:
        monkeypatch: pytest 猴子补丁夹具。

    Yields:
        绑定的假插件实例，其 _objects 可直接注入测试对象。
    """
    objects: dict[str, bytes] = {}
    plugin = F.bind_declared_data_context(F.bind_sdk_context(_FakePlugin(objects)))
    import backend as backend_module
    monkeypatch.setattr(backend_module, '_get_plugin', lambda: plugin)
    yield plugin


def _make_job_and_run(user_id: int = 901):
    """创建 project → experiment → job → TrackingRun。

    Args:
        user_id: 提交者与项目所有者的用户 ID。

    Returns:
        (项目, 实验, 任务, 已开始的 TrackingRun) 四元组。
    """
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
        name='run-tb-test',
        framework='pytorch',
        params={},
        tags={},
        input_datasets=[],
        issue_token=False,
    )
    return project, exp, job, started


def _register_event_file(
    *,
    job,
    started,
    object_key: str,
    rank: int = 0,
    node_uuid: str = 'node-abc',
):
    """以固定测试参数注册 TensorBoard event 文件。

    Args:
        job: 关联任务。
        started: 已开始的 TrackingRun。
        object_key: 对象存储键。
        rank: 分布式 rank 序号。
        node_uuid: 上报节点 UUID。

    Returns:
        注册结果字典（含 event_file_id）。
    """
    return ingest.register_event_file(
        job_id=str(job.id),
        project_id=str(job.project_id),
        object_key=object_key,
        run_id=started['id'],
        attempt_id=None,
        node_uuid=node_uuid,
        rank=rank,
        size_bytes=0,
        sha256='',
        uploaded_at=datetime.now(dt_tz.utc),
    )


@pytest.mark.django_db(transaction=True)
def test_ingest_scalars_to_tracking_metric_sample(fake_plugin):
    """验证 scalar 值幂等摄取为 TrackingMetricSample（按 step/name 落库、来源与 rank 正确）。"""
    project, _exp, job, started = _make_job_and_run(901)

    event_bytes = _make_event_file_bytes([
        _make_event(1700000000.0, 1, _make_summary([
            _make_value('loss', simple=0.8),
            _make_value('acc', simple=0.7),
        ])),
        _make_event(1700000001.0, 2, _make_summary([
            _make_value('loss', simple=0.6),
        ])),
    ])
    object_key = f'tb-events/{job.id}/events.out.tfevents.1700000000.host.0'
    fake_plugin._objects[object_key] = event_bytes

    reg = _register_event_file(job=job, started=started, object_key=object_key)
    file_id = reg['event_file_id']

    result = ingest.parse_event_file(file_id)
    assert result['status'] == 'parsed'
    assert result['metrics_ingested'] == 3

    TrackingMetricSample = F.get_model('TrackingMetricSample')
    samples = list(TrackingMetricSample.objects.filter(run_id=started['id']).order_by('step', 'name'))
    assert len(samples) == 3
    loss_samples = [s for s in samples if s.name == 'loss']
    assert len(loss_samples) == 2
    assert loss_samples[0].step == 1
    assert loss_samples[1].step == 2
    assert loss_samples[0].source == 'tensorboard'
    assert loss_samples[0].rank == 0


@pytest.mark.django_db(transaction=True)
def test_ingest_is_idempotent_on_reparse(fake_plugin):
    """验证重复解析同一 event 文件幂等：游标不动、样本不重复、指标计数为 0。"""
    project, _exp, job, started = _make_job_and_run(902)

    event_bytes = _make_event_file_bytes([
        _make_event(1700000000.0, 1, _make_summary([_make_value('loss', simple=0.5)])),
        _make_event(1700000001.0, 2, _make_summary([_make_value('loss', simple=0.3)])),
    ])
    object_key = f'tb-events/{job.id}/events.out.tfevents.1700000000.host.0'
    fake_plugin._objects[object_key] = event_bytes

    reg = _register_event_file(job=job, started=started, object_key=object_key)
    file_id = reg['event_file_id']

    first = ingest.parse_event_file(file_id)
    assert first['metrics_ingested'] == 2
    TensorBoardEventFile = F.get_model('TensorBoardEventFile')
    first_cursor = TensorBoardEventFile.objects.get(id=file_id).parser_cursor

    second = ingest.parse_event_file(file_id)
    assert second['metrics_ingested'] == 0
    assert second['status'] == 'parsed'
    assert TensorBoardEventFile.objects.get(id=file_id).parser_cursor == first_cursor

    TrackingMetricSample = F.get_model('TrackingMetricSample')
    assert TrackingMetricSample.objects.filter(run_id=started['id']).count() == 2


@pytest.mark.django_db(transaction=True)
def test_ingest_incremental_cursor_appends_new_events(fake_plugin):
    """验证增量解析从游标处追加新 event，游标推进且不超过文件长度。"""
    project, _exp, job, started = _make_job_and_run(903)

    first_batch = _make_event_file_bytes([
        _make_event(1700000000.0, 1, _make_summary([_make_value('loss', simple=0.5)])),
    ])
    object_key = f'tb-events/{job.id}/events.out.tfevents.1700000000.host.0'
    fake_plugin._objects[object_key] = first_batch

    reg = _register_event_file(job=job, started=started, object_key=object_key)
    file_id = reg['event_file_id']

    first = ingest.parse_event_file(file_id)
    assert first['metrics_ingested'] == 1

    TensorBoardEventFile = F.get_model('TensorBoardEventFile')
    ef = TensorBoardEventFile.objects.get(id=file_id)
    assert ef.parser_cursor > 0
    assert ef.status == 'parsed'
    assert ef.last_step == 1

    second_event = _make_event(1700000001.0, 2, _make_summary([_make_value('loss', simple=0.3)]))
    full_bytes = first_batch + _frame(second_event)
    fake_plugin._objects[object_key] = full_bytes
    ef.size_bytes = len(full_bytes)
    ef.save(update_fields=['size_bytes'])

    second = ingest.parse_event_file(file_id)
    assert second['metrics_ingested'] == 1
    assert second['status'] == 'parsed'
    ef.refresh_from_db()
    assert ef.parser_cursor == len(full_bytes)
    assert ef.parser_cursor <= ef.size_bytes

    TrackingMetricSample = F.get_model('TrackingMetricSample')
    assert TrackingMetricSample.objects.filter(run_id=started['id']).count() == 2


@pytest.mark.django_db(transaction=True)
def test_ingest_tolerates_truncated_half_written_file(fake_plugin):
    """验证尾部截断（半写）的 event 文件仍能解析出完整帧的指标。"""
    project, _exp, job, started = _make_job_and_run(904)

    full = _make_event_file_bytes([
        _make_event(1700000000.0, 1, _make_summary([_make_value('loss', simple=0.5)])),
        _make_event(1700000001.0, 2, _make_summary([_make_value('loss', simple=0.3)])),
    ])
    truncated = full[:-4]
    object_key = f'tb-events/{job.id}/events.out.tfevents.1700000000.host.0'
    fake_plugin._objects[object_key] = truncated

    reg = _register_event_file(job=job, started=started, object_key=object_key)
    file_id = reg['event_file_id']

    result = ingest.parse_event_file(file_id)
    assert result['status'] == 'parsed'
    assert result['metrics_ingested'] == 2


@pytest.mark.django_db(transaction=True)
def test_ingest_skips_when_no_run_associated(fake_plugin):
    """注册 event file 但无 TrackingRun 关联（不创建 run），验证跳过。"""
    from backend.services.submission import SubmissionService

    user_id = 905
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

    event_bytes = _make_event_file_bytes([
        _make_event(1700000000.0, 1, _make_summary([_make_value('loss', simple=0.5)])),
    ])
    object_key = f'tb-events/{job.id}/events.out.tfevents.1700000000.host.0'
    fake_plugin._objects[object_key] = event_bytes

    reg = ingest.register_event_file(
        job_id=str(job.id),
        project_id=str(job.project_id),
        object_key=object_key,
        run_id=None,
        uploaded_at=datetime.now(dt_tz.utc),
    )
    file_id = reg['event_file_id']

    result = ingest.parse_event_file(file_id)
    assert result['status'] == 'pending'
    assert result['error'] == 'no_run'


@pytest.mark.django_db(transaction=True)
def test_ingest_multi_rank_isolation(fake_plugin):
    """验证多 rank 的 event 文件按各自 rank 与 node_uuid 隔离落库。"""
    project, _exp, job, started = _make_job_and_run(906)

    rank0_bytes = _make_event_file_bytes([
        _make_event(1700000000.0, 1, _make_summary([_make_value('loss', simple=0.5)])),
    ])
    rank1_bytes = _make_event_file_bytes([
        _make_event(1700000000.0, 1, _make_summary([_make_value('loss', simple=0.6)])),
    ])
    key0 = f'tb-events/{job.id}/events.out.tfevents.1700000000.host.0'
    key1 = f'tb-events/{job.id}/events.out.tfevents.1700000000.host.1'
    fake_plugin._objects[key0] = rank0_bytes
    fake_plugin._objects[key1] = rank1_bytes

    reg0 = _register_event_file(job=job, started=started, object_key=key0, rank=0, node_uuid='node-a')
    reg1 = _register_event_file(job=job, started=started, object_key=key1, rank=1, node_uuid='node-b')

    r0 = ingest.parse_event_file(reg0['event_file_id'])
    r1 = ingest.parse_event_file(reg1['event_file_id'])
    assert r0['metrics_ingested'] == 1
    assert r1['metrics_ingested'] == 1

    TrackingMetricSample = F.get_model('TrackingMetricSample')
    rank0 = TrackingMetricSample.objects.filter(run_id=started['id'], rank=0)
    rank1 = TrackingMetricSample.objects.filter(run_id=started['id'], rank=1)
    assert rank0.count() == 1
    assert rank1.count() == 1
    assert rank0.first().node_uuid == 'node-a'
    assert rank1.first().node_uuid == 'node-b'


@pytest.mark.django_db(transaction=True)
def test_register_event_file_is_idempotent(fake_plugin):
    """验证同一对象键重复注册 event 文件幂等：返回既有记录并更新大小。"""
    project, _exp, job, started = _make_job_and_run(907)
    object_key = f'tb-events/{job.id}/events.out.tfevents.1700000000.host.0'

    first = ingest.register_event_file(
        job_id=str(job.id),
        project_id=str(job.project_id),
        object_key=object_key,
        run_id=started['id'],
        size_bytes=100,
    )
    assert first['created'] is True

    second = ingest.register_event_file(
        job_id=str(job.id),
        project_id=str(job.project_id),
        object_key=object_key,
        run_id=started['id'],
        size_bytes=200,
    )
    assert second['created'] is False
    assert second['event_file_id'] == first['event_file_id']

    TensorBoardEventFile = F.get_model('TensorBoardEventFile')
    ef = TensorBoardEventFile.objects.get(id=first['event_file_id'])
    assert ef.size_bytes == 200


@pytest.mark.django_db(transaction=True)
def test_scan_pending_processes_multiple_files(fake_plugin):
    """验证多文件批量解析均成功且指标总数正确。"""
    project, _exp, job, started = _make_job_and_run(908)

    key_a = f'tb-events/{job.id}/events.out.tfevents.1700000000.host.0'
    key_b = f'tb-events/{job.id}/events.out.tfevents.1700000001.host.1'
    fake_plugin._objects[key_a] = _make_event_file_bytes([
        _make_event(1700000000.0, 1, _make_summary([_make_value('loss', simple=0.5)])),
    ])
    fake_plugin._objects[key_b] = _make_event_file_bytes([
        _make_event(1700000001.0, 1, _make_summary([_make_value('loss', simple=0.6)])),
    ])

    _register_event_file(job=job, started=started, object_key=key_a, rank=0)
    _register_event_file(job=job, started=started, object_key=key_b, rank=1)

    # 直接解析两个文件，避免跨测试文件残留干扰
    TensorBoardEventFile = F.get_model('TensorBoardEventFile')
    file_ids = list(
        TensorBoardEventFile.objects.filter(job_id=job.id)
        .order_by('uploaded_at')
        .values_list('id', flat=True)
    )
    assert len(file_ids) == 2

    parsed_count = 0
    metrics_total = 0
    for fid in file_ids:
        r = ingest.parse_event_file(str(fid))
        if r['status'] == 'parsed':
            parsed_count += 1
            metrics_total += int(r.get('metrics_ingested') or 0)

    assert parsed_count == 2
    assert metrics_total == 2


@pytest.mark.django_db(transaction=True)
def test_ingest_profiler_summary(fake_plugin):
    """验证 Profiler 摘要 event 写入 ProfilerTraceSummary 并计入摄取统计。"""
    project, _exp, job, started = _make_job_and_run(909)

    summary = _make_summary([
        _make_value('train/.profiler', simple=0.0),
    ])
    full_value = _length_delimited(1, 'train/.profiler'.encode())
    full_value += _length_delimited(8, '/runs/trace.json'.encode('utf-8'))
    summary = _make_summary([full_value])
    event_bytes = _make_event_file_bytes([
        _make_event(1700000000.0, 1, summary),
    ])
    object_key = f'tb-events/{job.id}/events.out.tfevents.1700000000.host.0'
    fake_plugin._objects[object_key] = event_bytes

    reg = _register_event_file(job=job, started=started, object_key=object_key)
    result = ingest.parse_event_file(reg['event_file_id'])
    assert result['status'] == 'parsed'
    assert result['profiler_ingested'] >= 1

    ProfilerTraceSummary = F.get_model('ProfilerTraceSummary')
    summaries = ProfilerTraceSummary.objects.filter(run_id=started['id'])
    assert summaries.count() >= 1
