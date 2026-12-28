"""TensorBoard 会话服务 V3 的生命周期测试。

覆盖会话创建幂等与跨项目 IDOR 拒绝、代理票据签发与停止时的授权撤销回滚、
prepare 认领与超时接管、sweep 的重放/过期/归档回收，以及 UUID 书写变体的绑定归一。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from src.plugin_sdk.data import CreateRecord, RecordKey, UpdateRecord
from src.plugin_sdk.testing import FakeHost
from src.plugin_sdk.testing.fake_host import FakeHostGateway


NOW = datetime(2026, 7, 17, 21, 0, tzinfo=timezone.utc)


class _FailingSessionGateway(FakeHostGateway):
    """在开关打开时让 TensorBoardSession 更新失败的网关替身。"""

    fail_session_update = False

    def call_data(self, repository: str, operation: str, request: object):
        """仅拦截会话更新操作并注入失败，其余调用透传父类实现。"""
        if self.fail_session_update and repository == "TensorBoardSession" and operation == "update":
            raise RuntimeError("injected session update failure")
        return super().call_data(repository, operation, request)


class _Ports:
    """会话服务所需的运行时端口替身，记录入队、停止与审计调用。"""

    def __init__(self) -> None:
        """初始化调用记录容器、运行状态开关与入队异常注入位。"""
        self.enqueued: list[tuple[str, int]] = []
        self.stopped: list[str] = []
        self.audits: list[str] = []
        self.running = True
        self.enqueue_error: Exception | None = None

    def enqueue(self, session_id: str, attempt: int) -> None:
        """记录一次 prepare 入队，或在注入异常时直接抛出。"""
        if self.enqueue_error is not None:
            raise self.enqueue_error
        self.enqueued.append((session_id, attempt))

    def stop(self, session_id: str) -> None:
        """记录被停止的会话标识。"""
        self.stopped.append(session_id)

    def audit(self, action: str, _actor: object, _session_id: str) -> None:
        """记录审计动作名称。"""
        self.audits.append(action)


class _PreparePorts:
    """prepare 阶段的存储与本地服务端口替身。"""

    def __init__(self, objects: dict[str, bytes]) -> None:
        """绑定对象存储内容并初始化文件、启停记录容器。"""
        self.objects = objects
        self.files: dict[str, bytes] = {}
        self.started: list[str] = []
        self.stopped: list[str] = []
        self.running = True

    def storage_list(self, prefix: str):
        """按前缀子串匹配返回对象键列表。"""
        return [key for key in self.objects if prefix in key]

    def storage_read(self, key: str, _limit: int) -> bytes:
        """返回指定对象键的完整内容。"""
        return self.objects[key]

    def ensure_data_dir(self, path: str) -> str:
        """把逻辑路径映射为宿主数据目录路径。"""
        return f"/data/{path}"

    def write_file(self, path: str, content: bytes) -> None:
        """把内容记录到本地文件映射。"""
        self.files[path] = content

    def start(self, service_id: str, _logdir: str, _proxy_path: str) -> bool:
        """记录服务启动并按 running 开关返回是否进入运行态。"""
        self.started.append(service_id)
        return self.running

    def stop(self, service_id: str) -> None:
        """记录被停止的服务标识。"""
        self.stopped.append(service_id)


def _host(gateway: FakeHostGateway | None = None) -> FakeHost:
    """声明 TensorBoard 会话及其关联模型的门禁宿主。"""
    session_fields = {
        "id": "uuid", "version": "int", "idempotency_key": "str",
        "project_id": "uuid", "run_id": "uuid", "job_id": "uuid",
        "proxy_path": "str", "status": "str", "error_message": "str",
        "prepare_claim_token": "str", "prepare_claimed_at": "datetime",
        "prepare_attempt": "int",
        "owner_user_id": "int", "logdir_object_prefix": "str",
        "expires_at": "datetime", "last_accessed_at": "datetime",
        "created_at": "datetime", "updated_at": "datetime",
    }
    session_readable = tuple(
        name for name in session_fields if name not in {"id", "idempotency_key"}
    )
    session_writable = tuple(
        name for name in session_fields
        if name not in {"id", "version", "idempotency_key", "created_at", "updated_at"}
    )
    grant_fields = {
        "id": "uuid", "version": "int", "idempotency_key": "str",
        "session_id": "uuid", "project_id": "uuid", "user_id": "int",
        "token_hash": "str", "expires_at": "datetime", "last_used_at": "datetime",
        "revoked_at": "datetime", "created_at": "datetime",
    }
    grant_readable = tuple(
        name for name in grant_fields if name not in {"id", "idempotency_key"}
    )
    grant_writable = tuple(
        name for name in grant_fields
        if name not in {"id", "version", "idempotency_key", "created_at"}
    )
    return FakeHost(plugin_id="training-core", gateway=gateway).declare_model(
        "Project", fields={"id": "uuid", "owner_user_id": "int"},
        operations=("list", "create"), readable_fields=("owner_user_id",),
        writable_fields=("owner_user_id",),
        filters={"id": ("eq",), "owner_user_id": ("eq",)}, version_field="",
    ).declare_model(
        "ProjectMember",
        fields={"id": "uuid", "project_id": "uuid", "user_id": "int"},
        operations=("list", "create"), readable_fields=("project_id", "user_id"),
        writable_fields=("project_id", "user_id"),
        filters={"project_id": ("eq",), "user_id": ("eq",)}, version_field="",
    ).declare_model(
        "TrainingJob", fields={"id": "uuid", "project_id": "uuid"},
        operations=("get", "create"), readable_fields=("project_id",),
        writable_fields=("project_id",), filters={}, version_field="",
    ).declare_model(
        "TrackingRun",
        fields={"id": "uuid", "project_id": "uuid", "job_id": "uuid"},
        operations=("get", "create"), readable_fields=("project_id", "job_id"),
        writable_fields=("project_id", "job_id"), filters={}, version_field="",
    ).declare_model(
        "TensorBoardSession", fields=session_fields,
        operations=("get", "list", "create", "update"),
        readable_fields=session_readable, writable_fields=session_writable,
        filters={
            "project_id": ("eq",), "run_id": ("eq",), "job_id": ("eq",),
            "status": ("eq", "in"), "updated_at": ("lt",),
        }, ordering=("created_at", "id"), version_field="version",
        defaults={"prepare_attempt": 0},
        idempotency_field="idempotency_key", auto_now_add_fields=("created_at",),
        auto_now_fields=("updated_at",),
    ).declare_model(
        "TensorBoardProxyGrant", fields=grant_fields,
        operations=("list", "create", "update", "delete"),
        readable_fields=grant_readable, writable_fields=grant_writable,
        filters={
            "session_id": ("eq",), "token_hash": ("eq",),
            "revoked_at": ("is_null",), "expires_at": ("gt", "lte"),
        },
        ordering=("created_at", "id"), version_field="version",
        idempotency_field="idempotency_key", auto_now_add_fields=("created_at",),
    ).declare_model(
        "TensorBoardEventFile",
        fields={
            "id": "uuid", "project_id": "uuid", "object_key": "str",
            "job_id": "uuid", "run_id": "uuid", "status": "str",
            "idempotency_key": "str",
        },
        operations=("count", "create"),
        readable_fields=("project_id", "object_key", "job_id", "run_id", "status"),
        writable_fields=("project_id", "object_key", "job_id", "run_id", "status"),
        filters={
            "project_id": ("eq",), "object_key": ("startswith",),
            "job_id": ("eq",), "run_id": ("eq",), "status": ("eq",),
        }, version_field="", idempotency_field="idempotency_key",
    ).declare_model(
        "TrackingMetricSample",
        fields={
            "id": "uuid", "project_id": "uuid", "source": "str", "job_id": "uuid",
            "run_id": "uuid", "write_idempotency_key": "str",
        },
        operations=("count", "create"),
        readable_fields=("project_id", "source", "job_id", "run_id"),
        writable_fields=("project_id", "source", "job_id", "run_id"),
        filters={
            "project_id": ("eq",), "source": ("eq",), "job_id": ("eq",),
            "run_id": ("eq",),
        }, version_field="", idempotency_field="write_idempotency_key",
    )


def _fixture(gateway: FakeHostGateway | None = None):
    """铺设项目、作业与运行记录，返回宿主与各标识。"""
    host = _host(gateway)
    data = host.context().data
    project = data.repository("Project").create(
        CreateRecord({"owner_user_id": 7}), idempotency_key="project",
    )
    project_id = str(project.key.id)
    job = data.repository("TrainingJob").create(
        CreateRecord({"project_id": project_id}), idempotency_key="job",
    )
    run = data.repository("TrackingRun").create(CreateRecord({
        "project_id": project_id, "job_id": str(job.key.id),
    }), idempotency_key="run")
    return host, project_id, str(job.key.id), str(run.key.id)


def _service(host: FakeHost, ports: _Ports):
    """用固定时钟与给定端口替身构造会话服务。"""
    from backend.services.tensorboard_session_v3 import (
        TensorBoardSessionDependencies, TensorBoardSessionV3Service,
    )

    return TensorBoardSessionV3Service(host.context().data, TensorBoardSessionDependencies(
        now=lambda: NOW, enqueue_prepare=ports.enqueue, stop_runtime=ports.stop,
        runtime_running=lambda _session_id: ports.running, audit=ports.audit,
    ))


def _create(service, project_id: str, job_id: str, run_id: str | None = None):
    """以固定幂等键发起一次会话创建。"""
    from backend.dtos import ActorContext

    return service.create(
        ActorContext(user_id=7), project_id=project_id, job_id=job_id, run_id=run_id,
        logdir_object_prefix=f"tb-events/{job_id}/", idempotency_key="session-create-1",
    )


def _activate(host: FakeHost, session_id: str) -> None:
    """按当前版本号乐观地把会话状态推进到 active。"""
    repository = host.context().data.repository("TensorBoardSession")
    current = repository.get(key=RecordKey(session_id), select=("version",))
    repository.update(
        RecordKey(session_id), UpdateRecord({"status": "active"}),
        expected_version=current.version, select=("version",),
    )


def test_session_list_displays_authorized_owner_summary(monkeypatch) -> None:
    """验证会话列表返回经身份服务解析的归属人展示名。"""
    from backend.dtos import ActorContext

    host, project_id, job_id, run_id = _fixture()
    service = _service(host, _Ports())
    _create(service, project_id, job_id, run_id)
    monkeypatch.setattr("backend.services.identity.user_summary_map", lambda ids: {
        user_id: {"display_name": "测试用户"} for user_id in ids
    })
    rows = service.list(ActorContext(user_id=7), project_id=project_id)["items"]
    assert rows[0]["owner_name"] == "测试用户"


def test_v3_tensorboard_session_create_replay_binding_and_idor() -> None:
    """验证创建幂等重放返回同一会话，且跨项目列表与创建均被 IDOR 拒绝。"""
    from backend.dtos import ActorContext
    from backend.exceptions import IDORError

    host, project_id, job_id, run_id = _fixture()
    ports = _Ports()
    service = _service(host, ports)
    created = _create(service, project_id, job_id, run_id)
    replay = _create(service, project_id, job_id, run_id)

    assert created["id"] == replay["id"]
    assert created["proxy_path"].endswith(f"/{created['id']}/proxy")
    assert ports.enqueued == [(created["id"], 0)]
    assert ports.audits == ["training.tensorboard.session.created"]
    with pytest.raises(IDORError):
        service.list(ActorContext(user_id=8), project_id=project_id)

    other = host.context().data.repository("Project").create(
        CreateRecord({"owner_user_id": 7}), idempotency_key="other-project",
    )
    with pytest.raises(IDORError):
        service.create(
            ActorContext(user_id=7), project_id=str(other.key.id), job_id=job_id,
            logdir_object_prefix=f"tb-events/{job_id}/", idempotency_key="cross-project",
        )


def test_v3_tensorboard_ticket_stop_revokes_grant_and_is_idempotent() -> None:
    """验证票据签发、代理授权、事件摘要与停止撤销授权，且停止可重复调用。"""
    from backend.dtos import ActorContext

    host, project_id, job_id, _run_id = _fixture()
    ports = _Ports()
    service = _service(host, ports)
    created = _create(service, project_id, job_id)
    _activate(host, created["id"])

    ticket = service.issue_proxy_ticket(ActorContext(user_id=7), created["id"])
    data = host.context().data
    data.repository("TensorBoardEventFile").create(CreateRecord({
        "project_id": project_id, "object_key": f"tb-events/{job_id}/events",
        "job_id": job_id, "run_id": None, "status": "parsed",
    }), idempotency_key="event-summary")
    data.repository("TrackingMetricSample").create(CreateRecord({
        "project_id": project_id, "source": "tensorboard", "job_id": job_id,
        "run_id": None,
    }), idempotency_key="metric-summary")
    info = service.proxy_info(ActorContext(user_id=7), created["id"])
    raw_token = ticket["proxy_url"].split("proxy_token=", 1)[1]
    authorized, proxy_actor = service.authorize_proxy_ticket(created["id"], raw_token)
    stopped = service.stop(ActorContext(user_id=7), created["id"])
    replay = service.stop(ActorContext(user_id=7), created["id"])

    assert "proxy_token=tbp_" in ticket["proxy_url"]
    assert info["event_file_count"] == info["parsed_event_file_count"] == 1
    assert info["metrics_ingested"] == 1 and info["openable"] is True
    assert authorized["id"] == created["id"] and proxy_actor.user_id == 7
    assert stopped["status"] == replay["status"] == "stopped"
    assert ports.stopped == [created["id"]]
    grants = host.gateway.declared_v3_models["TensorBoardProxyGrant"].rows
    assert len(grants) == 1 and grants[0]["revoked_at"] == NOW


def test_v3_tensorboard_ticket_rejects_inactive_grant_owner() -> None:
    """票据归属账户被禁用时，代理授权必须 fail-closed 拒绝。"""
    from backend.dtos import ActorContext
    from backend.exceptions import Forbidden
    from backend.services.tensorboard_session_v3 import (
        TensorBoardSessionDependencies, TensorBoardSessionV3Service,
    )

    host, project_id, job_id, _run_id = _fixture()
    ports = _Ports()
    service = _service(host, ports)
    created = _create(service, project_id, job_id)
    _activate(host, created["id"])
    ticket = service.issue_proxy_ticket(ActorContext(user_id=7), created["id"])
    raw_token = ticket["proxy_url"].split("proxy_token=", 1)[1]

    denied_service = TensorBoardSessionV3Service(
        host.context().data,
        TensorBoardSessionDependencies(
            now=lambda: NOW, enqueue_prepare=ports.enqueue, stop_runtime=ports.stop,
            runtime_running=lambda _session_id: ports.running, audit=ports.audit,
            user_account_status=lambda _user_id: {"user_id": 7, "is_active": False},
        ),
    )
    with pytest.raises(Forbidden):
        denied_service.authorize_proxy_ticket(created["id"], raw_token)


def test_v3_tensorboard_stop_rolls_back_grant_revocation_on_session_failure() -> None:
    """验证会话更新失败时停止操作整体回滚，授权未被撤销、运行时未被停止。"""
    from backend.dtos import ActorContext

    gateway = _FailingSessionGateway(plugin_id="training-core")
    host, project_id, job_id, _run_id = _fixture(gateway)
    ports = _Ports()
    service = _service(host, ports)
    created = _create(service, project_id, job_id)
    _activate(host, created["id"])
    service.issue_proxy_ticket(ActorContext(user_id=7), created["id"])
    gateway.fail_session_update = True

    with pytest.raises(RuntimeError, match="injected session update"):
        service.stop(ActorContext(user_id=7), created["id"])
    assert host.gateway.declared_v3_models["TensorBoardProxyGrant"].rows[0]["revoked_at"] is None
    assert host.gateway.declared_v3_models["TensorBoardSession"].rows[0]["status"] == "active"
    assert ports.stopped == []


def test_v3_tensorboard_enqueue_failure_is_durable_and_extend_requeues() -> None:
    """验证入队失败被持久化为 failed，续期操作可重新入队并递增尝试次数。"""
    from backend.dtos import ActorContext

    host, project_id, job_id, _run_id = _fixture()
    ports = _Ports()
    ports.enqueue_error = RuntimeError("queue unavailable")
    service = _service(host, ports)
    created = _create(service, project_id, job_id)
    assert created["status"] == "failed"
    assert "queue unavailable" in created["error_message"]

    ports.enqueue_error = None
    extended = service.extend(ActorContext(user_id=7), created["id"], expires_seconds=7200)
    assert extended["status"] == "preparing"
    assert ports.enqueued == [(created["id"], 1)]
    row = host.gateway.declared_v3_models["TensorBoardSession"].rows[0]
    assert row["prepare_attempt"] == 1


def test_v3_tensorboard_prepare_claims_external_work_and_completes() -> None:
    """验证 prepare 认领外部任务、落地事件文件并在完成后清空认领信息。"""
    from backend.services.tensorboard_prepare_v3 import (
        TensorBoardPrepareDependencies, TensorBoardPrepareV3Service,
    )

    host, project_id, job_id, _run_id = _fixture()
    created = _create(_service(host, _Ports()), project_id, job_id)
    object_key = f"plugin/training-core/tb-events/{job_id}/events.out.tfevents.1"
    ports = _PreparePorts({object_key: b"event-data"})
    worker = TensorBoardPrepareV3Service(host.context().data, TensorBoardPrepareDependencies(
        now=lambda: NOW, storage_list=ports.storage_list, storage_read=ports.storage_read,
        ensure_data_dir=ports.ensure_data_dir, write_file=ports.write_file,
        start_runtime=ports.start, stop_runtime=ports.stop,
    ))

    result = worker.prepare(created["id"])

    assert result == {
        "session_id": created["id"], "status": "active", "event_files": 1,
        "size_bytes": 10,
    }
    assert ports.started == [f"tensorboard-{created['id']}"]
    row = host.gateway.declared_v3_models["TensorBoardSession"].rows[0]
    assert row["prepare_claim_token"] == "" and row["prepare_claimed_at"] is None


def test_v3_tensorboard_prepare_respects_fresh_claim_and_recovers_stale_claim() -> None:
    """验证新鲜认领返回 busy，认领超时后可被后续 worker 接管完成。"""
    from backend.repositories.tensorboard_sessions import TensorBoardSessionRepository
    from backend.services.tensorboard_prepare_v3 import (
        PREPARE_CLAIM_TIMEOUT, TensorBoardPrepareDependencies, TensorBoardPrepareV3Service,
    )

    host, project_id, job_id, _run_id = _fixture()
    created = _create(_service(host, _Ports()), project_id, job_id)
    repository = TensorBoardSessionRepository(host.context().data)
    disposition, _claim = repository.claim_prepare(
        created["id"], token="first-worker", now=NOW, timeout=PREPARE_CLAIM_TIMEOUT,
    )
    assert disposition == "claimed"
    ports = _PreparePorts({})
    current_now = [NOW]
    worker = TensorBoardPrepareV3Service(host.context().data, TensorBoardPrepareDependencies(
        now=lambda: current_now[0], storage_list=ports.storage_list,
        storage_read=ports.storage_read, ensure_data_dir=ports.ensure_data_dir,
        write_file=ports.write_file, start_runtime=ports.start, stop_runtime=ports.stop,
    ))

    assert worker.prepare(created["id"])["status"] == "busy"
    current_now[0] = NOW + timedelta(minutes=11)
    assert worker.prepare(created["id"])["status"] == "active"
    assert ports.started == [f"tensorboard-{created['id']}"]


def test_v3_tensorboard_sweep_requeues_missing_runtime() -> None:
    """验证 sweep 发现运行时缺失时重放 prepare 并递增尝试次数。"""
    from backend.dtos import ActorContext

    host, project_id, job_id, _run_id = _fixture()
    ports = _Ports()
    service = _service(host, ports)
    created = _create(service, project_id, job_id)
    _activate(host, created["id"])
    ports.enqueued.clear()
    ports.running = False

    result = service.sweep({})

    assert result["requeued"] == 1
    assert service.get(ActorContext(user_id=7), created["id"])["status"] == "preparing"
    assert ports.enqueued == [(created["id"], 1)]
    row = host.gateway.declared_v3_models["TensorBoardSession"].rows[0]
    assert row["prepare_attempt"] == 1


def test_v3_tensorboard_sweep_recovers_stuck_preparing_session() -> None:
    """E152：claim 为空的 preparing 会话（prepare 任务崩溃遗留）必须被 sweep 重放。

    重放携带递增的 prepare_attempt，使新幂等键不被首次 prepare 的
    24 小时幂等锁屏蔽，worker 重启后会话可自愈。
    """
    from backend.dtos import ActorContext

    host, project_id, job_id, _run_id = _fixture()
    ports = _Ports()
    service = _service(host, ports)
    created = _create(service, project_id, job_id)
    ports.enqueued.clear()
    ports.running = False

    result = service.sweep({})

    assert result["requeued"] == 1
    assert service.get(ActorContext(user_id=7), created["id"])["status"] == "preparing"
    assert ports.enqueued == [(created["id"], 1)]
    row = host.gateway.declared_v3_models["TensorBoardSession"].rows[0]
    assert row["prepare_attempt"] == 1


def test_v3_tensorboard_sweep_leaves_fresh_claim_untouched() -> None:
    """携带新鲜 claim 的 preparing 会话（prepare 任务运行中）不得被 sweep 重放。"""
    from backend.dtos import ActorContext
    from backend.repositories.tensorboard_sessions import TensorBoardSessionRepository
    from backend.services.tensorboard_prepare_v3 import PREPARE_CLAIM_TIMEOUT

    host, project_id, job_id, _run_id = _fixture()
    ports = _Ports()
    service = _service(host, ports)
    created = _create(service, project_id, job_id)
    ports.enqueued.clear()
    repository = TensorBoardSessionRepository(host.context().data)
    disposition, _claim = repository.claim_prepare(
        created["id"], token="running-worker", now=NOW, timeout=PREPARE_CLAIM_TIMEOUT,
    )
    assert disposition == "claimed"
    ports.running = False

    assert service.sweep({})["requeued"] == 0
    assert ports.enqueued == []
    assert service.get(ActorContext(user_id=7), created["id"])["status"] == "preparing"


def test_v3_tensorboard_sweep_expires_revokes_archives_and_deletes_grants() -> None:
    """验证 sweep 依次完成空闲过期停服、长期未更新归档与过期授权删除。"""
    from backend.dtos import ActorContext

    host, project_id, job_id, _run_id = _fixture()
    ports = _Ports()
    service = _service(host, ports)
    created = _create(service, project_id, job_id)
    _activate(host, created["id"])
    service.issue_proxy_ticket(ActorContext(user_id=7), created["id"])
    session_row = host.gateway.declared_v3_models["TensorBoardSession"].rows[0]
    session_row["last_accessed_at"] = NOW - timedelta(minutes=31)

    expired = service.sweep({})

    assert expired["expired"] == expired["idle_expired"] == 1
    assert ports.stopped == [created["id"]]
    grant_rows = host.gateway.declared_v3_models["TensorBoardProxyGrant"].rows
    grant_row = grant_rows[0]
    assert grant_row["revoked_at"] == NOW

    session_row = host.gateway.declared_v3_models["TensorBoardSession"].rows[0]
    grant_row = host.gateway.declared_v3_models["TensorBoardProxyGrant"].rows[0]
    session_row["updated_at"] = NOW - timedelta(hours=25)
    grant_row["expires_at"] = NOW - timedelta(seconds=1)
    archived = service.sweep({})

    assert archived["archived"] == 1
    assert archived["deleted_grants"] == 1
    assert session_row["status"] == "archived"
    assert host.gateway.declared_v3_models["TensorBoardProxyGrant"].rows == []


def test_v3_tensorboard_session_repository_binding_accepts_uuid_format_variants() -> None:
    """验证绑定校验接受 UUID 变体但不放宽项目边界与 job/run 一致性检查。"""
    from backend.exceptions import Conflict, IDORError
    from backend.repositories.tensorboard_sessions import TensorBoardSessionRepository

    host, project_id, job_id, run_id = _fixture()
    repository = TensorBoardSessionRepository(host.context().data)
    other = host.context().data.repository("Project").create(
        CreateRecord({"owner_user_id": 7}), idempotency_key="other-project",
    )

    # 规范形绑定（既有契约）
    repository.require_binding(project_id, run_id=run_id, job_id=job_id)
    # 项目 UUID 的无连字符和大写形式应与规范形式等价。
    # 注意：job_id/run_id 作为 RecordKey 走宿主主键查找，生产网关经 ORM 宽容解析；
    # FakeHost 主键为精确字符串匹配，故此处仅对 project_id 使用变体。
    repository.require_binding(
        project_id.replace("-", "").upper(), run_id=run_id, job_id=job_id,
    )
    # 外部项目的变体 project_id 仍被 IDOR 拒绝（归一化不放宽项目边界）
    with pytest.raises(IDORError):
        repository.require_binding(
            str(other.key.id).replace("-", ""), run_id=run_id, job_id=job_id,
        )
    # 变体 project_id 下 job_id 与 run 所属 job 不一致仍报 Conflict（归一化不放宽一致性检查）
    other_job = host.context().data.repository("TrainingJob").create(
        CreateRecord({"project_id": project_id}), idempotency_key="job-2",
    )
    with pytest.raises(Conflict):
        repository.require_binding(
            project_id.replace("-", ""), run_id=run_id, job_id=str(other_job.key.id),
        )


def test_v3_tensorboard_prepare_failure_does_not_bounce_back_to_preparing_on_retry() -> None:
    """U-28：prepare 失败写入 failed 后，Worker 重试不得把会话重新翻回 preparing。"""
    from backend.services.tensorboard_prepare_v3 import (
        TensorBoardPrepareDependencies, TensorBoardPrepareV3Service,
    )

    host, project_id, job_id, _run_id = _fixture()
    created = _create(_service(host, _Ports()), project_id, job_id)
    ports = _PreparePorts({})

    def failing_start(_service_id: str, _logdir: str, _proxy_path: str) -> bool:
        return False

    worker = TensorBoardPrepareV3Service(host.context().data, TensorBoardPrepareDependencies(
        now=lambda: NOW, storage_list=ports.storage_list, storage_read=ports.storage_read,
        ensure_data_dir=ports.ensure_data_dir, write_file=ports.write_file,
        start_runtime=failing_start, stop_runtime=ports.stop,
    ))

    with pytest.raises(RuntimeError, match="TensorBoard 本地服务未进入运行态"):
        worker.prepare(created["id"])

    row = host.gateway.declared_v3_models["TensorBoardSession"].rows[0]
    assert row["status"] == "failed"
    assert "未进入运行态" in row["error_message"]

    # 模拟 Worker 重试同一任务：claim_prepare 识别 failed 为终态，不再翻回 preparing
    retry_result = worker.prepare(created["id"])
    assert retry_result["status"] == "terminal"
    assert row["status"] == "failed"
    assert "未进入运行态" in row["error_message"]
