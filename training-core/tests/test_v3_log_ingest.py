"""V3 日志摄入服务测试。

验证日志块摄入的幂等（含指标单次入库与提交后入队）、指标失败回滚、
对象读取失败回退内联指标、store 写对象与持久化推送、重放不覆盖既有
内容与元数据、offset 类型强制与溢出拒绝、历史查询的授权/有界/时序
语义、游标双向分页的对象读取预算、503 单块失败重试、导出流的正常/
损坏/字节上限/IDOR 边界，以及 HTTP 视图的响应头与参数校验。
"""
from __future__ import annotations

import base64
from datetime import datetime, timezone

import pytest

from src.plugin_sdk.data import CreateRecord
from src.plugin_sdk.testing import FakeHost
from src.plugin_sdk.testing.fake_host import FakeHostGateway


NOW = datetime(2026, 7, 17, 17, 0, tzinfo=timezone.utc)


class _FailingMetricGateway(FakeHostGateway):
    """可注入故障的宿主网关桩：按需让指标创建失败。"""

    fail_metric = False

    def call_data(self, repository: str, operation: str, request: object):
        if self.fail_metric and repository == "TrainingJobMetric" and operation == "create":
            raise RuntimeError("injected metric failure")
        return super().call_data(repository, operation, request)


def _host(gateway: FakeHostGateway | None = None) -> FakeHost:
    """构造声明日志摄入相关 v3 模型的 FakeHost。

    Args:
        gateway: 可选的自定义网关桩，缺省使用默认 FakeHostGateway。

    Returns:
        已声明游标、outbox、任务、日志块（含最大 seq 命名查询）、
        指标、项目与成员模型的 FakeHost。
    """
    return FakeHost(plugin_id="training-core", gateway=gateway).declare_model(
        "TrainingReliableOutputCursor",fields={"id":"uuid","job_id":"uuid","project_id":"uuid",
            "exec_handle_id":"str","node_uuid":"str","runner_kind":"str"},
        operations=("list",),readable_fields=("job_id","project_id","exec_handle_id","node_uuid","runner_kind"),
        writable_fields=(),
        filters={"job_id":("eq",),"project_id":("eq",),"exec_handle_id":("eq",)},
        ordering=("id",),version_field="",
    ).declare_model(
        "JobOutboxEvent",fields={"id":"uuid","aggregate_id":"uuid","event_type":"str"},
        operations=("list",),readable_fields=("event_type",),writable_fields=(),
        filters={"aggregate_id":("eq",),"event_type":("eq",)},ordering=("id",),version_field="",
    ).declare_model(
        "TrainingJob",
        fields={
            "id": "uuid", "project_id": "uuid", "submitted_by_user_id": "int",
            "idempotency_key": "str", "version": "int",
            "runner_kind": "str", "runner_exec_handle": "str",
        }, operations=("get", "create"),
        readable_fields=("project_id", "submitted_by_user_id", "runner_kind", "runner_exec_handle"),
        writable_fields=("project_id", "submitted_by_user_id", "runner_kind", "runner_exec_handle"), filters={},
        version_field="version", idempotency_field="idempotency_key",
    ).declare_model(
        "TrainingJobLogChunk",
        fields={
            "id": "uuid", "job_id": "uuid", "project_id": "uuid", "seq": "int",
            "object_key": "str", "byte_size": "int", "lines_count": "int", "level": "str",
            "content_text": "text", "created_at": "datetime", "idempotency_key": "str",
        }, operations=("list", "create"),
        readable_fields=(
            "project_id", "job_id", "seq", "object_key", "byte_size", "lines_count", "level",
            "content_text", "created_at", "idempotency_key",
        ), writable_fields=(
            "job_id", "project_id", "seq", "object_key", "byte_size", "lines_count", "level",
            "content_text",
        ), filters={"idempotency_key": ("eq",), "job_id": ("eq",), "level": ("eq", "in"), "object_key": ("startswith",), "seq": ("lt", "gt")},
        ordering=("seq", "id"), version_field="", idempotency_field="idempotency_key",
        auto_now_add_fields=("created_at",),
        named_queries=({
            "name": "log_max_seq_by_job", "result": "scalar",
            "filters": {"job_id": ("eq",)}, "aggregate": "max", "field": "seq",
        },),
    ).declare_model(
        "TrainingJobMetric",
        fields={
            "id": "uuid", "job_id": "uuid", "project_id": "uuid", "step": "int",
            "name": "str", "value": "decimal", "idempotency_key": "str",
        }, operations=("create",), readable_fields=("name",),
        writable_fields=("job_id", "project_id", "step", "name", "value"), filters={},
        version_field="", idempotency_field="idempotency_key",
    ).declare_model(
        "Project",
        fields={"id": "uuid", "owner_user_id": "int"},
        operations=("list", "create"), readable_fields=("owner_user_id",),
        writable_fields=("owner_user_id",),
        filters={"id": ("eq",), "owner_user_id": ("eq",)}, version_field="",
    ).declare_model(
        "ProjectMember",
        fields={"id": "uuid", "project_id": "uuid", "user_id": "int", "role": "str"},
        operations=("list", "create"), readable_fields=("project_id", "user_id", "role"),
        writable_fields=("project_id", "user_id", "role"),
        filters={"project_id": ("eq",), "user_id": ("eq",), "role": ("in",)}, version_field="",
    )


def _facts(host: FakeHost) -> str:
    """创建 docker 任务与项目成员存量事实数据。

    Args:
        host: FakeHost 实例。

    Returns:
        创建出的任务 ID 字符串。
    """
    data = host.context().data
    job = data.repository("TrainingJob").create(CreateRecord({
        "project_id": "project-a", "submitted_by_user_id": 7, "runner_kind": "docker", "runner_exec_handle": "execution-1",
    }), idempotency_key="job")
    data.repository("ProjectMember").create(CreateRecord({
        "project_id": "project-a", "user_id": 7, "role": "developer",
    }), idempotency_key="member")
    return str(job.key.id)


def _service(host: FakeHost, objects: dict[str, bytes], *, observability=None, pushes=None, writes=None):
    """构造 LogIngestV3Service 并注入内存对象存储与依赖桩。

    Args:
        host: FakeHost 实例，提供数据上下文。
        objects: 模拟对象存储的字典（键为对象键，值为内容字节）。
        observability: 收集可观测性入队调用的列表，缺省新建。
        pushes: 收集实时推送调用的列表，缺省新建。
        writes: 收集对象写入调用的列表，缺省新建。

    Returns:
        注入依赖桩后的 LogIngestV3Service 实例。
    """
    from backend.services.log_ingest_v3 import LogIngestDependencies, LogIngestV3Service

    observability = [] if observability is None else observability
    pushes = [] if pushes is None else pushes
    writes = [] if writes is None else writes
    return LogIngestV3Service(host.context().data, LogIngestDependencies(
        storage_delete=lambda key: objects.pop(key, None),
        storage_read=lambda key, _limit: objects.get(key, b""),
        storage_write=lambda key, data, content_type: (
            objects.__setitem__(key, bytes(data)), writes.append((key, content_type))
        ),
        enqueue_observability=lambda job_id, reason: observability.append((job_id, reason)),
        push_log=lambda *args: pushes.append(args),
        issue_ticket=lambda job_id, _owner, _actor, stream: {
            "url": f"/events/{job_id}", "expires_at": 99, "stream_id": f"jobs/{job_id}/{stream}",
        },
    ))


def test_v3_log_ingest_persists_chunk_metrics_once_and_enqueues_after_commit() -> None:
    """验证日志摄入幂等：块与指标各入库一次，重放不重复且提交后入队可观测。"""
    host = _host()
    job_id = _facts(host)
    key = f"jobs/{job_id}/logs/stdout/000.bin"
    objects = {key: b'{"step": 3, "metrics": {"loss": 0.25}}\n'}
    observability = []
    service = _service(host, objects, observability=observability)

    first = service.ingest_event({"job_id": job_id, "stream": "stdout", "object_key": key})
    replay = service.ingest_event({"data": {"job_id": job_id, "stream": "stdout", "object_key": key}})

    assert first["created"] is True and first["metrics_created"] == 1
    assert replay["created"] is False and replay["metrics_created"] == 0
    assert len(host.gateway.declared_v3_models["TrainingJobLogChunk"].rows) == 1
    assert len(host.gateway.declared_v3_models["TrainingJobMetric"].rows) == 1
    assert observability == [(job_id, "runner.log_chunk")]


def test_v3_log_ingest_metric_failure_rolls_back_chunk() -> None:
    """验证指标创建失败时日志块行整体回滚不残留。"""
    gateway = _FailingMetricGateway(plugin_id="training-core")
    host = _host(gateway)
    job_id = _facts(host)
    key = f"jobs/{job_id}/logs/stdout/000.bin"
    gateway.fail_metric = True

    with pytest.raises(RuntimeError, match="injected metric"):
        _service(host, {key: b'{"loss": 1}\n'}).ingest_event({
            "job_id": job_id, "stream": "stdout", "object_key": key,
        })
    assert host.gateway.declared_v3_models["TrainingJobLogChunk"].rows == []
    assert host.gateway.declared_v3_models["TrainingJobMetric"].rows == []


def test_v3_log_ingest_uses_inline_metrics_when_object_read_fails() -> None:
    """验证对象读取失败时回退使用事件内联指标入库。"""
    from backend.services.log_ingest_v3 import LogIngestDependencies, LogIngestV3Service

    host = _host()
    job_id = _facts(host)

    def fail_read(_key, _limit):
        raise RuntimeError("object storage unavailable")

    service = LogIngestV3Service(host.context().data, LogIngestDependencies(
        storage_delete=lambda _key: None,
        storage_read=fail_read,
        storage_write=lambda *_args: None,
        enqueue_observability=lambda *_args: None,
        push_log=lambda *_args: None,
        issue_ticket=lambda *_args: {},
    ))

    result = service.ingest_event({
        "job_id": job_id,
        "stream": "stdout",
        "object_key": f"jobs/{job_id}/logs/stdout/000.bin",
        "byte_size": 99,
        "lines_count": 2,
        "metrics": [
            {"step": 7, "name": "loss", "value": 0.125},
            {"step": 7, "name": "accuracy", "value": 0.875},
        ],
    })

    assert result["created"] is True and result["metrics_created"] == 2
    assert len(host.gateway.declared_v3_models["TrainingJobMetric"].rows) == 2


def test_v3_log_store_writes_owned_object_then_persists_and_pushes() -> None:
    """验证 store 写入自有命名对象、持久化日志块并实时推送。"""
    host = _host()
    job_id = _facts(host)
    objects, pushes, writes = {}, [], []
    result = _service(host, objects, pushes=pushes, writes=writes).store(
        job_id, stream="stderr", offset=12,
        data_base64=base64.b64encode(b"failure\n").decode(),
        exec_handle_id="execution-1", runner_kind="docker",
    )

    assert result["object_key"].endswith("/00000000000000000012.bin")
    assert writes == [(result["object_key"], "application/octet-stream")]
    assert pushes[0][0:4] == (job_id, 7, "stderr", 12)
    assert host.gateway.declared_v3_models["TrainingJobLogChunk"].rows[0]["level"] == "stderr"


def test_v3_log_replay_cannot_overwrite_persisted_content_or_metadata() -> None:
    """验证同 offset 重放不覆盖既有内容与元数据，变更内容冲突拒绝。"""
    from backend.exceptions import Conflict
    host = _host()
    job_id = _facts(host)
    objects = {}
    service = _service(host, objects)
    arguments = dict(stream='stdout', offset=0, exec_handle_id='execution-1', runner_kind='docker')
    original = service.store(job_id, data_base64=base64.b64encode(b'first\n').decode(), **arguments)
    replay = service.store(job_id, data_base64=base64.b64encode(b'first\n').decode(), **arguments)
    assert replay['ingest']['seq'] == original['ingest']['seq']
    with pytest.raises(Conflict):
        service.store(job_id, data_base64=base64.b64encode(b'changed and longer\n').decode(), **arguments)
    assert objects[original['object_key']] == b'first\n'
    rows = host.gateway.declared_v3_models['TrainingJobLogChunk'].rows
    assert len(rows) == 1 and rows[0]['byte_size'] == 6
    assert list(objects) == [original['object_key']]


@pytest.mark.parametrize('offset', [True, -1, 1.2, '1', 2**63])
def test_v3_log_offsets_reject_coercion_and_overflow(offset):
    """验证 offset 拒绝类型强制（bool/浮点/字符串）与 int64 溢出。"""
    from backend.exceptions import ValidationError
    host = _host()
    job_id = _facts(host)
    objects = {}
    with pytest.raises(ValidationError):
        _service(host, objects).store(job_id, stream='stdout', offset=offset,
            exec_handle_id='execution-1', runner_kind='docker', data_base64='YQ==')
    assert not objects


def test_v3_log_history_is_authorized_bounded_and_chronological() -> None:
    """验证历史查询经授权、受字节预算约束且按时间顺序返回。"""
    from backend.dtos import ActorContext
    from backend.exceptions import IDORError

    host = _host()
    job_id = _facts(host)
    objects = {}
    service = _service(host, objects)
    for offset, text in ((0, b"first\n"), (10, b"second\n")):
        service.store(
            job_id, stream="stdout", offset=offset,
            data_base64=base64.b64encode(text).decode(),
            exec_handle_id="execution-1", runner_kind="docker",
        )
    result = service.history(
        ActorContext(user_id=7), job_id, stream="stdout",
        limit=2, max_bytes=2 * 1024 * 1024,
    )
    assert [item["text"] for item in result["chunks"]] == ["first\n", "second\n"]
    assert result["total_chunks"] == 2 and result["truncated"] is False
    with pytest.raises(IDORError):
        service.history(ActorContext(user_id=8), job_id, max_bytes=2 * 1024 * 1024)


def test_v3_combined_logs_preserve_sequence_stream_and_scope() -> None:
    """验证合并流（all）保持序号与流归属、票据流名正确且 IDOR/非法流拒绝。"""
    from backend.dtos import ActorContext
    from backend.exceptions import IDORError, ValidationError

    host = _host()
    job_id = _facts(host)
    objects = {}
    service = _service(host, objects)
    for stream, text in (('stdout', b'out\n'), ('stderr', b'error\n')):
        service.store(job_id, stream=stream, offset=0,
            data_base64=base64.b64encode(text).decode(),
            exec_handle_id='execution-1', runner_kind='docker')
    actor = ActorContext(user_id=7)
    result = service.history(actor, job_id, stream='all')
    assert [(item['seq'], item['stream'], item['offset'], item['text']) for item in result['chunks']] == [
        (0, 'stdout', 0, 'out\n'), (1, 'stderr', 0, 'error\n'),
    ]
    assert service.ticket(actor, job_id, stream='all')['stream_id'] == f'jobs/{job_id}/all'
    assert service.history(actor, job_id, stream=' STDOUT ')['stream'] == 'stdout'
    with pytest.raises(IDORError):
        service.ticket(ActorContext(user_id=8), job_id, stream='all')
    with pytest.raises(IDORError):
        service.history(ActorContext(user_id=8), job_id, stream='all')
    for invalid in (True, 1, [], 'terminal'):
        with pytest.raises(ValidationError):
            service.ticket(actor, job_id, stream=invalid)
        with pytest.raises(ValidationError):
            service.history(actor, job_id, stream=invalid)
    with pytest.raises(ValidationError):
        service.store(job_id, stream='all', offset=0, data_base64='YQ==',
            exec_handle_id='execution-1', runner_kind='docker')
    assert len(objects) == 2


def test_job_history_cursor_paginates_both_directions_without_reading_extra_objects():
    """验证游标双向分页不读多余对象：热路径零读取、冷路径按需读取。"""
    from backend.dtos import ActorContext
    from backend.exceptions import IDORError, ValidationError

    class CountedObjects(dict):
        """记录对象读取次数的计数字典桩。"""

        reads = []

        def get(self, key, default=None):
            self.reads.append(key)
            return super().get(key, default)

    host = _host()
    job_id = _facts(host)
    objects = CountedObjects()
    service = _service(host, objects)
    actor = ActorContext(user_id=7)
    for offset in range(6):
        service.store(job_id, stream='stderr' if offset % 2 else 'stdout', offset=offset,
            data_base64=base64.b64encode(f'{offset}\n'.encode()).decode(), exec_handle_id='execution-1', runner_kind='docker')
    objects.reads.clear()
    latest = service.history(actor, job_id, stream='all', limit=2)
    assert [row['seq'] for row in latest['chunks']] == [4, 5]
    assert latest['has_more'] and latest['next_before_seq'] == 4 and latest['next_after_seq'] is None
    assert len(objects.reads) == 0
    for stored in host.gateway.declared_v3_models['TrainingJobLogChunk'].rows:
        stored['content_text'] = None
    cold_latest = service.history(actor, job_id, stream='all', limit=2)
    assert [row['seq'] for row in cold_latest['chunks']] == [4, 5]
    assert len(objects.reads) == 2
    older = service.history(actor, job_id, stream='all', limit=2, before_seq=4)
    assert [row['seq'] for row in older['chunks']] == [2, 3]
    service.store(job_id, stream='stdout', offset=9, data_base64='bmV3Cg==', exec_handle_id='execution-1', runner_kind='docker')
    oldest = service.history(actor, job_id, stream='all', limit=2, before_seq=2)
    assert [row['seq'] for row in oldest['chunks']] == [0, 1] and not oldest['has_more']
    newer = service.history(actor, job_id, stream='all', limit=2, after_seq=3)
    assert [row['seq'] for row in newer['chunks']] == [4, 5]
    assert newer['has_more'] and newer['next_after_seq'] == 5
    tail = service.history(actor, job_id, stream='all', limit=2, after_seq=5)
    assert [row['seq'] for row in tail['chunks']] == [6] and not tail['has_more']
    assert not service.history(actor, job_id, before_seq=0)['chunks']
    first = service.history(actor, job_id, stream='stderr', limit=1, after_seq=-1)
    assert [row['seq'] for row in first['chunks']] == [1] and first['next_after_seq'] == 1
    reads_before = len(objects.reads)
    with pytest.raises(IDORError):
        service.history(ActorContext(user_id=8), job_id, before_seq=4)
    for kwargs in ({'before_seq': True}, {'after_seq': -2}, {'before_seq': 1, 'after_seq': 0},
                   {'exec_handle_id': 'execution-1', 'after_seq': 0}):
        with pytest.raises(ValidationError):
            service.history(actor, job_id, **kwargs)
    assert len(objects.reads) == reads_before


def test_cursor_byte_budget_checks_metadata_before_next_object_read():
    """验证字节预算先检查元数据再读下一个对象，避免超预算读取。"""
    from backend.dtos import ActorContext
    from backend.repositories.log_ingest import LogIngestRepository

    class CountedObjects(dict):
        """记录对象读取次数的计数字典桩。"""

        reads = []

        def get(self, key, default=None):
            self.reads.append(key)
            return super().get(key, default)

    host = _host()
    job_id = _facts(host)
    objects = CountedObjects()
    service = _service(host, objects)
    repo = LogIngestRepository(host.context().data)
    content = b'x' * (1500 * 1024)
    for offset in range(3):
        key = f'jobs/{job_id}/logs/stdout/{offset}.bin'
        objects[key] = content
        repo.ingest(job_id=job_id, object_key=key, byte_size=len(content), lines_count=1, level='stdout', metrics=())
    page = service.history(ActorContext(user_id=7), job_id, stream='all', limit=3, max_bytes=2 * 1024 * 1024)
    assert [row['seq'] for row in page['chunks']] == [2] and page['has_more'] and page['next_before_seq'] == 2
    assert len(objects.reads) == 1


def test_job_history_rejects_mismatched_legacy_object_without_reading():
    """验证历史对象键与任务不匹配（跨任务）时按 IDOR 拒绝且不发起读取。"""
    from backend.dtos import ActorContext
    from backend.exceptions import IDORError
    from backend.repositories.log_ingest import LogIngestRepository

    class NoReads(dict):
        """禁止任何对象读取的字典桩（被读取即测试失败）。"""

        def get(self, *_):
            pytest.fail('cross-job object must not be requested')

    host = _host()
    job_id = _facts(host)
    repo = LogIngestRepository(host.context().data)
    repo.ingest(job_id=job_id, object_key='jobs/another-job/logs/stdout/0.bin',
                byte_size=1, lines_count=1, level='stdout', metrics=())
    with pytest.raises(IDORError):
        _service(host, NoReads()).history(ActorContext(user_id=7), job_id)


def test_v3_log_history_single_chunk_failure_retries_same_cursor_on_503() -> None:
    """验证单块对象读取失败返回脱敏 503，同游标重试后完整恢复内容。"""
    from backend.dtos import ActorContext
    from backend.exceptions import TrainingCoreError
    from backend.services.log_ingest_v3 import LogIngestDependencies, LogIngestV3Service

    host = _host()
    job_id = _facts(host)
    objects: dict[str, bytes] = {}
    failing_keys: set[str] = set()

    def read_obj(key: str, _limit: int) -> bytes:
        if key in failing_keys:
            raise RuntimeError("private-s3-internal-error")
        return objects[key]

    service = LogIngestV3Service(host.context().data, LogIngestDependencies(
        storage_delete=lambda key: objects.pop(key, None),
        storage_read=read_obj,
        storage_write=lambda key, data, _ct: objects.__setitem__(key, bytes(data)),
        enqueue_observability=lambda *_a: None,
        push_log=lambda *_a: None,
        issue_ticket=lambda *_a: {},
    ))
    stored_keys = []
    for offset, text in ((0, b"first\n"), (6, b"corrupted\n"), (16, b"third\n")):
        res = service.store(
            job_id, stream="stdout", offset=offset,
            data_base64=base64.b64encode(text).decode(),
            exec_handle_id="execution-1", runner_kind="docker",
        )
        stored_keys.append(res["object_key"])
    for stored in host.gateway.declared_v3_models['TrainingJobLogChunk'].rows:
        if stored['object_key'] == stored_keys[1]:
            stored['content_text'] = None
    failing_keys.add(stored_keys[1])

    with pytest.raises(TrainingCoreError) as failed:
        service.history(ActorContext(user_id=7), job_id, stream="all", limit=10, after_seq=-1)
    assert failed.value.http_status == 503
    assert "private-s3-internal-error" not in str(failed.value)
    failing_keys.clear()
    page = service.history(ActorContext(user_id=7), job_id, stream="all", limit=10, after_seq=-1)
    assert len(page["chunks"]) == 3
    assert [c["seq"] for c in page["chunks"]] == [0, 1, 2]
    assert [c["available"] for c in page["chunks"]] == [True, True, True]
    assert page["chunks"][0]["text"] == "first\n"
    assert page["chunks"][1]["text"] == "corrupted\n"
    assert page["chunks"][1]["offset"] == 6
    assert page["chunks"][1]["stream"] == "stdout"
    assert page["chunks"][1]["created_at"]
    assert page["chunks"][2]["text"] == "third\n"


def test_v3_log_export_stream_normal_corrupt_bounded_and_idor() -> None:
    """验证导出流按序合并、损坏对象不产成功部分附件、字节上限 413 与 IDOR 同步拒绝。"""
    from backend.dtos import ActorContext
    from backend.exceptions import IDORError, TrainingCoreError, UpstreamUnavailable, ValidationError
    from backend.services.log_ingest_v3 import LogIngestDependencies, LogIngestV3Service

    host = _host()
    job_id = _facts(host)
    objects: dict[str, bytes] = {}
    failing_keys: set[str] = set()

    def read_obj(key: str, _limit: int) -> bytes:
        if key in failing_keys:
            raise RuntimeError("disk-io-error")
        return objects[key]

    service = LogIngestV3Service(host.context().data, LogIngestDependencies(
        storage_delete=lambda key: objects.pop(key, None),
        storage_read=read_obj,
        storage_write=lambda key, data, _ct: objects.__setitem__(key, bytes(data)),
        enqueue_observability=lambda *_a: None,
        push_log=lambda *_a: None,
        issue_ticket=lambda *_a: {},
    ))
    k0 = service.store(
        job_id, stream="stdout", offset=0, data_base64=base64.b64encode(b"line-1\n").decode(),
        exec_handle_id="execution-1", runner_kind="docker",
    )["object_key"]
    k1 = service.store(
        job_id, stream="stderr", offset=0, data_base64=base64.b64encode(b"err-2\n").decode(),
        exec_handle_id="execution-1", runner_kind="docker",
    )["object_key"]
    k2 = service.store(
        job_id, stream="stdout", offset=7, data_base64=base64.b64encode(b"line-3\n").decode(),
        exec_handle_id="execution-1", runner_kind="docker",
    )["object_key"]

    # 正常时序全量导出
    exported_all = b"".join(service.export_stream(ActorContext(user_id=7), job_id, stream="all"))
    assert exported_all == b"line-1\nerr-2\nline-3\n"
    exported_stdout = b"".join(service.export_stream(ActorContext(user_id=7), job_id, stream="stdout"))
    assert exported_stdout == b"line-1\nline-3\n"

    # 对象读取失败绝不产生成功的部分附件。
    failing_keys.add(k1)
    with pytest.raises(UpstreamUnavailable) as failed:
        service.export_stream(ActorContext(user_id=7), job_id, stream="all")
    assert failed.value.http_status == 503
    assert "disk-io-error" not in str(failed.value)
    failing_keys.clear()
    assert b"".join(service.export_stream(ActorContext(user_id=7), job_id, stream="all")) == exported_all

    # 字节上限在暴露部分附件前即拒绝。
    with pytest.raises(TrainingCoreError) as bounded:
        service.export_stream(ActorContext(user_id=7), job_id, stream="all", max_bytes=10)
    assert bounded.value.http_status == 413

    # IDOR / 鉴权 / 校验在流式输出前同步失败
    with pytest.raises(IDORError):
        service.export_stream(ActorContext(user_id=999), job_id, stream="all")
    with pytest.raises(IDORError):
        service.export_stream(ActorContext(user_id=0), job_id, stream="all")
    with pytest.raises(ValidationError):
        service.export_stream(ActorContext(user_id=7), job_id, stream="invalid")
    assert k0 and k2


def test_export_job_logs_http_view_headers_and_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    """验证导出 HTTP 视图的附件响应头、未知参数拒绝与 IDOR 403 传播。"""
    from types import SimpleNamespace
    from backend.exceptions import IDORError
    from backend.api import jobs as jobs_api

    def _req(query: dict[str, str], *, user_id: int = 7):
        principal = SimpleNamespace(user_id=user_id, username="u", is_superuser=False, is_anonymous=False)
        return SimpleNamespace(GET=query, context=SimpleNamespace(principal=principal), jwt_payload=None)

    job_id = "11111111-1111-4111-8111-111111111111"
    monkeypatch.setattr(
        jobs_api.log_ingest_service,
        "export_job_logs_stream",
        lambda actor, jid, stream="all": iter([b"alpha\n", b"beta\n"]),
    )
    resp = jobs_api.export_job_logs(_req({"stream": "all"}), job_id)
    assert resp.status_code == 200
    assert resp.content == b"alpha\nbeta\n"
    assert resp["Content-Disposition"] == f'attachment; filename="job-{job_id}-logs.txt"'
    assert resp["X-Content-Type-Options"] == "nosniff"
    assert resp["Cache-Control"] == "no-store"

    # 未知查询参数被拒绝
    bad = jobs_api.export_job_logs(_req({"stream": "all", "extra": "1"}), job_id)
    assert bad.status_code == 400

    # IDOR 以 403 JSON 错误传播
    def _deny(*_a, **_kw):
        raise IDORError("无权读取任务日志")

    monkeypatch.setattr(jobs_api.log_ingest_service, "export_job_logs_stream", _deny)
    denied = jobs_api.export_job_logs(_req({"stream": "all"}), job_id)
    assert denied.status_code == 403
