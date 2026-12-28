"""V3 归档仓储测试。

验证归档读取的项目作用域与稳定排序、UUID 主键格式归一与非法 ID 拒绝、
待归档扫描的事务性与有界分页重放安全（含中途失败整批回滚与已发布
事件重发），以及 handler 对非法 payload 的拒绝。
"""
from __future__ import annotations

from datetime import datetime, timezone
from uuid import uuid4

import pytest

from src.plugin_sdk.data import CreateRecord
from src.plugin_sdk.testing import FakeHost
from src.plugin_sdk.testing.fake_host import FakeHostGateway


pytestmark = pytest.mark.unit
NOW = datetime(2026, 7, 19, 6, 50, tzinfo=timezone.utc)


class _FailingOutboxGateway(FakeHostGateway):
    """可注入故障的宿主网关桩：在第 N 次 outbox 创建时抛错并计数。"""

    fail_outbox_create_at: int = 0
    outbox_create_count: int = 0

    def call_data(self, repository: str, operation: str, request: object):
        if repository == "JobOutboxEvent" and operation == "create" and self.fail_outbox_create_at:
            self.outbox_create_count += 1
            if self.outbox_create_count == self.fail_outbox_create_at:
                raise RuntimeError("injected outbox failure")
        return super().call_data(repository, operation, request)


def _host(gateway: FakeHostGateway | None = None) -> FakeHost:
    """构造声明项目、成员、归档、任务与 outbox 模型的 FakeHost。

    Args:
        gateway: 可选的自定义网关桩，缺省使用默认 FakeHostGateway。

    Returns:
        完成模型声明的 FakeHost 实例。
    """
    host = FakeHost(plugin_id="training-core", gateway=gateway)
    host.declare_model(
        "Project",
        fields={"id": "uuid", "owner_user_id": "int", "name": "str"},
        operations=("list", "create"),
        readable_fields=("owner_user_id", "name"),
        writable_fields=("owner_user_id", "name"),
        filters={"id": ("eq",), "owner_user_id": ("eq",)},
        ordering=("id",),
    ).declare_model(
        "ProjectMember",
        fields={"id": "uuid", "project_id": "uuid", "user_id": "int", "role": "str"},
        operations=("list", "create"),
        readable_fields=("project_id", "user_id", "role"),
        writable_fields=("project_id", "user_id", "role"),
        filters={"project_id": ("eq",), "user_id": ("eq",)},
        ordering=("id",),
    ).declare_model(
        "ExperimentArchive",
        fields={
            "id": "uuid", "experiment_id": "uuid", "project_id": "uuid",
            "job_id": "uuid", "bundle_object_key": "str",
            "bundle_size_bytes": "int", "bundle_sha256": "str",
            "summary_json": "json", "archived_at": "datetime", "idempotency_key": "str",
        },
        operations=("get", "list", "create"),
        readable_fields=(
            "experiment_id", "project_id", "job_id", "bundle_object_key",
            "bundle_size_bytes", "bundle_sha256", "summary_json", "archived_at",
        ),
        writable_fields=(
            "experiment_id", "project_id", "job_id", "bundle_object_key",
            "bundle_size_bytes", "bundle_sha256", "summary_json", "archived_at",
        ),
        filters={"id": ("eq",), "project_id": ("eq",), "job_id": ("eq",)},
        ordering=("id", "archived_at"),
        idempotency_field="idempotency_key",
    ).declare_model(
        "TrainingJob",
        fields={"id": "uuid", "experiment_id": "uuid", "project_id": "uuid", "state": "str"},
        operations=("list", "create"),
        readable_fields=("experiment_id", "project_id", "state"),
        writable_fields=("experiment_id", "project_id", "state"),
        filters={"state": ("in",)},
        ordering=("id",),
    ).declare_model(
        "JobOutboxEvent",
        fields={
            "id": "uuid", "aggregate_id": "uuid", "project_id": "uuid",
            "event_type": "str", "payload_json": "json", "published": "bool",
            "idempotency_key": "str",
        },
        operations=("list", "create"),
        readable_fields=(
            "aggregate_id", "project_id", "event_type", "payload_json",
            "published", "idempotency_key",
        ),
        writable_fields=(
            "aggregate_id", "project_id", "event_type", "payload_json",
            "published", "idempotency_key",
        ),
        filters={
            "aggregate_id": ("eq",), "event_type": ("eq",), "published": ("eq",),
            "idempotency_key": ("eq",),
        },
        ordering=("id",),
        idempotency_field="idempotency_key",
    )
    return host


def _project(host: FakeHost, *, owner: int = 7) -> str:
    """创建项目并返回其 ID 字符串。

    Args:
        host: FakeHost 实例。
        owner: 项目所有者用户 ID，缺省 7。

    Returns:
        项目 ID 字符串。
    """
    record = host.context().data.repository("Project").create(
        CreateRecord({"owner_user_id": owner, "name": "project"}),
        idempotency_key=f"project-{owner}",
    )
    return str(record.key.id)


def _job(host: FakeHost, project_id: str, *, state: str = "completed"):
    """在指定项目下创建任务记录。

    Args:
        host: FakeHost 实例。
        project_id: 所属项目 ID。
        state: 任务状态，缺省 completed。

    Returns:
        创建出的任务记录对象。
    """
    return host.context().data.repository("TrainingJob").create(
        CreateRecord({
            "experiment_id": str(uuid4()), "project_id": project_id, "state": state,
        }),
        idempotency_key=f"job-{uuid4()}",
    )


def _archive(host: FakeHost, project_id: str, job_id: str, *, at: str):
    """为指定任务创建实验归档记录。

    Args:
        host: FakeHost 实例。
        project_id: 所属项目 ID。
        job_id: 所属任务 ID。
        at: 归档时间（ISO 字符串）。

    Returns:
        创建出的 ExperimentArchive 记录对象。
    """
    return host.context().data.repository("ExperimentArchive").create(
        CreateRecord({
            "experiment_id": str(uuid4()), "project_id": project_id, "job_id": job_id,
            "bundle_object_key": f"archives/{job_id}.tar.gz", "bundle_size_bytes": 17,
            "bundle_sha256": "a" * 64, "summary_json": {"state": "completed"},
            "archived_at": at,
        }),
        idempotency_key=f"archive-{job_id}",
    )


def test_v3_archive_reads_are_project_scoped_and_stably_ordered() -> None:
    """验证归档读取限定项目作用域、按归档时间倒序稳定排序并拦截越权与不存在。"""
    from backend.dtos import ActorContext
    from backend.exceptions import IDORError, NotFound
    from backend.services.archive import get_archive, list_project_archives

    host = _host()
    project_id = _project(host)
    older_job = _job(host, project_id)
    newer_job = _job(host, project_id)
    older = _archive(host, project_id, str(older_job.key.id), at="2026-07-16T00:00:00+00:00")
    newer = _archive(host, project_id, str(newer_job.key.id), at="2026-07-17T00:00:00+00:00")
    data = host.context().data

    result = list_project_archives(
        data, ActorContext(user_id=7), project_id, page=1, page_size=20,
    )

    assert [item["id"] for item in result["items"]] == [str(newer.key.id), str(older.key.id)]
    assert get_archive(data, ActorContext(user_id=7), str(newer.key.id))["summary_json"] == {
        "state": "completed",
    }
    with pytest.raises(IDORError):
        list_project_archives(data, ActorContext(user_id=8), project_id, page=1, page_size=20)
    with pytest.raises(NotFound):
        get_archive(data, ActorContext(user_id=7), str(uuid4()))


def test_v3_archive_detail_get_normalizes_uuid_format_variants() -> None:
    """回归：归档详情曾以 `id` 过滤读取（宿主网关禁止主键过滤字段 → 生产 500），
    现改为主键 get 并在构造 RecordKey 前归一入参。

    注：FakeHost 主键查找为精确字符串匹配（key 以带连字符规范形存储），
    生产网关 RecordKey 经 ORM 宽容解析；归一先于 RecordKey 构造，
    故大写/无连字符变体均先转规范形再匹配，两侧行为一致。
    """
    from backend.dtos import ActorContext
    from backend.exceptions import NotFound
    from backend.services.archive import get_archive

    host = _host()
    project_id = _project(host)
    job = _job(host, project_id)
    archive = _archive(host, project_id, str(job.key.id), at="2026-07-16T00:00:00+00:00")
    data = host.context().data
    canonical = str(archive.key.id)

    for variant in (canonical, canonical.upper(), canonical.replace("-", "")):
        got = get_archive(data, ActorContext(user_id=7), variant)
        assert got["id"] == canonical
        assert got["bundle_size_bytes"] == 17

    with pytest.raises(NotFound):
        get_archive(data, ActorContext(user_id=7), str(uuid4()))


def test_v3_archive_repository_get_rejects_non_uuid_identifier() -> None:
    """回归：canonical_uuid_text 对不可解析为 UUID 的字符串原样透传，
    仓储层必须在构造 RecordKey 前显式拒绝，避免把非法主键打到宿主网关
    （HTTP 路由 uuid: 转换器已拦截，直调仓储层路径同样快速失败）。
    """
    from backend.repositories.archive import ArchiveRepository

    host = _host()
    repository = ArchiveRepository(host.context().data)

    for invalid in (
        "",
        "   ",
        "not-a-uuid",
        "abc",
        "0123456789abcdef0123456789abcdef1",  # 33 个字符，非法长度
        "zz456789-1234-5678-9abc-def012345678",  # 含非十六进制字符
    ):
        with pytest.raises(ValueError, match="archive_id 无效"):
            repository.get(invalid)


def test_v3_archive_scanner_is_transactional_bounded_and_replay_safe() -> None:
    """验证待归档扫描在单事务内有界批量入队且重放不产生重复 outbox 行。"""
    from backend.repositories.archive import ArchiveRepository

    host = _host()
    project_id = _project(host)
    archived_job = _job(host, project_id, state="completed")
    pending_job = _job(host, project_id, state="failed")
    new_job = _job(host, project_id, state="preempted")
    _job(host, project_id, state="running")
    _archive(host, project_id, str(archived_job.key.id), at="2026-07-17T00:00:00+00:00")
    host.context().data.repository("JobOutboxEvent").create(
        CreateRecord({
            "aggregate_id": str(pending_job.key.id), "project_id": project_id,
            "event_type": "training.archive.pending", "payload_json": {}, "published": False,
        }),
        idempotency_key=f"archive-pending:{pending_job.key.id}",
    )
    repository = ArchiveRepository(host.context().data)

    first = repository.enqueue_pending(now=NOW)
    second = repository.enqueue_pending(now=NOW)

    assert first == {"scanned": 3, "enqueued": 1}
    assert second == {"scanned": 3, "enqueued": 0}
    rows = host.gateway.declared_v3_models["JobOutboxEvent"].rows
    created = next(row for row in rows if row["aggregate_id"] == str(new_job.key.id))
    assert created["idempotency_key"].startswith(f"archive-pending:{new_job.key.id}:")
    assert created["payload_json"]["state"] == "preempted"


def test_v3_archive_scanner_reemits_after_published_event_without_archive() -> None:
    """验证无归档的已发布事件按时间桶推进后会被重新入队。"""
    from backend.repositories.archive import ArchiveRepository

    host = _host()
    project_id = _project(host)
    job = _job(host, project_id, state="completed")
    repository = ArchiveRepository(host.context().data)

    assert repository.enqueue_pending(now=NOW)["enqueued"] == 1
    rows = host.gateway.declared_v3_models["JobOutboxEvent"].rows
    rows[0]["published"] = True
    same_bucket = repository.enqueue_pending(now=NOW)
    next_bucket = repository.enqueue_pending(now=NOW.replace(minute=55))

    assert same_bucket["enqueued"] == 0
    assert next_bucket["enqueued"] == 1
    assert len(rows) == 2
    assert all(row["aggregate_id"] == str(job.key.id) for row in rows)


def test_v3_archive_scanner_rolls_back_all_outbox_rows_on_mid_batch_failure() -> None:
    """验证扫描中途 outbox 创建失败时整批入队回滚不留下部分行。"""
    from backend.repositories.archive import ArchiveRepository

    gateway = _FailingOutboxGateway(plugin_id="training-core")
    host = _host(gateway)
    project_id = _project(host)
    _job(host, project_id)
    _job(host, project_id, state="failed")
    gateway.fail_outbox_create_at = 2

    with pytest.raises(RuntimeError, match="injected"):
        ArchiveRepository(host.context().data).enqueue_pending(now=NOW)

    assert host.gateway.declared_v3_models["JobOutboxEvent"].rows == []


def test_v3_archive_scanner_rotates_bounded_pages() -> None:
    """验证扫描超量任务时按有界分页轮转覆盖全部目标且无重复入队。"""
    from backend.repositories.archive import ArchiveRepository

    host = _host()
    project_id = _project(host)
    for _ in range(201):
        _job(host, project_id)

    from datetime import timedelta

    repo = ArchiveRepository(host.context().data)
    scans = [repo.enqueue_pending(now=NOW + timedelta(minutes=offset)) for offset in (0, 5)]
    assert sorted(result["scanned"] for result in scans) == [1, 200]
    assert sum(result["enqueued"] for result in scans) == 201
    assert len({row["aggregate_id"] for row in host.gateway.declared_v3_models["JobOutboxEvent"].rows}) == 201


@pytest.mark.parametrize("payload", (None, [], {"limit": 1}))
def test_v3_archive_handler_rejects_nonempty_or_nonobject_payload(payload) -> None:
    """验证 handler 拒绝非空对象形式的 payload（None/列表/非空字典）。"""
    from backend.services.archive import archive_pending_handler

    with pytest.raises(ValueError, match="空对象"):
        archive_pending_handler(payload)
