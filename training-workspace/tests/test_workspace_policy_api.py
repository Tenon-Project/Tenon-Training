"""工作区运行策略调整的服务层与 HTTP 路由契约测试。"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from test_v3_lifecycle import _host

pytestmark = pytest.mark.unit

NOW = datetime(2026, 8, 21, 10, 0, tzinfo=timezone.utc)


def _actor(user_id: int, *, superuser: bool = False):
    """构造指定用户标识与超级用户标志的行动者上下文。"""
    from backend.dtos import ActorContext

    return ActorContext(
        user_id=user_id,
        username=f"user-{user_id}",
        is_superuser=superuser,
    )


def _workspace_row(
    host,
    *,
    workspace_id: str,
    project_id: str,
    state: str = "running",
    version: int = 1,
    idle_timeout: int = 1800,
    max_runtime: int = 43200,
    last_activity_at: datetime | None = None,
    last_started_at: datetime | None = None,
    deleted_at: datetime | None = None,
) -> None:
    """向声明的 Workspace 模型行集合追加一条工作区种子记录。"""
    rows = host.gateway.declared_v3_models["Workspace"].rows
    rows.append({
        "id": workspace_id,
        "owner_user_id": 7,
        "project_id": project_id,
        "name": f"workspace-{workspace_id[:8]}",
        "state": state,
        "desired_state": "running" if state in {"running", "idle"} else "stopped",
        "runtime_pool_id": str(uuid4()),
        "runtime_template_version_id": str(uuid4()),
        "resource_class": "cpu-small",
        "repository_name": "workspace",
        "volume_ref": f"workspace-volume://{workspace_id}",
        "idle_timeout_seconds": idle_timeout,
        "max_runtime_seconds": max_runtime,
        "last_activity_at": last_activity_at,
        "last_started_at": last_started_at,
        "idle_deadline": None,
        "max_run_deadline": None,
        "storage_logical_bytes": 0,
        "storage_physical_bytes": 0,
        "storage_inodes": 0,
        "storage_usage_generation": 0,
        "storage_measured_at": None,
        "storage_status": "unknown",
        "storage_over_limit_since": None,
        "stopped_at": None,
        "deleted_at": deleted_at,
        "version": version,
        "idempotency_key": f"workspace:seed:{workspace_id[:8]}",
    })


def _service(host, *, role: str = "admin", user_summaries=None, resolve_runtime_placement=None):
    """构造带固定项目角色与可选归属/放置解析的工作区访问服务。"""
    from backend.repositories import WorkspaceAccessRepository
    from backend.services.access import WorkspaceAccessService

    return WorkspaceAccessService(
        WorkspaceAccessRepository(host.context().data),
        lifecycle=None,
        resolve_project_role=lambda _actor, _project: role,
        list_runtime_pools=lambda _actor: [],
        list_user_summaries=user_summaries,
        require_code_access=lambda _project, _user: 1,
        resolve_runtime_placement=resolve_runtime_placement,
    )


def _policy_kwargs(**overrides) -> dict[str, object]:
    """生成策略更新默认请求参数并应用测试覆盖项。"""
    kwargs: dict[str, object] = {
        "workspace_id": "",
        "expected_version": 1,
        "idempotency_key": "workspace-policy:test",
        "idle_timeout_minutes": 60,
        "max_runtime_minutes": 720,
        "reason": "验收调整运行策略",
    }
    kwargs.update(overrides)
    return kwargs


def _updated_workspace_row(host, workspace_id: str) -> dict[str, object]:
    """按工作区标识取回当前行并返回独立副本。"""
    row = next(
        item for item in host.gateway.declared_v3_models["Workspace"].rows
        if item["id"] == workspace_id
    )
    return dict(row)


def test_policy_update_requires_project_admin_role() -> None:
    """策略更新必须由项目管理员角色执行，普通成员被拒绝且不产生操作记录。"""
    from backend.exceptions import WorkspaceForbidden

    host = _host()
    project_id, workspace_id = str(uuid4()), str(uuid4())
    _workspace_row(host, workspace_id=workspace_id, project_id=project_id)

    member_service = _service(host, role="member")
    with pytest.raises(WorkspaceForbidden):
        member_service.update_workspace_policy(
            _actor(7), project_id=project_id, **_policy_kwargs(workspace_id=workspace_id)
        )
    assert len(host.gateway.declared_v3_models["WorkspaceOperation"].rows) == 0


@pytest.mark.parametrize(
    ("overrides", "message"),
    (
        ({"workspace_id": "not-a-uuid"}, "UUID"),
        ({"expected_version": 0}, "expected_version"),
        ({"expected_version": True}, "expected_version"),
        ({"idempotency_key": "short"}, "idempotency_key"),
        ({"idle_timeout_minutes": 4}, "idle_timeout_minutes"),
        ({"idle_timeout_minutes": 1441}, "idle_timeout_minutes"),
        ({"idle_timeout_minutes": "60"}, "idle_timeout_minutes"),
        ({"idle_timeout_minutes": True}, "idle_timeout_minutes"),
        ({"max_runtime_minutes": 29}, "max_runtime_minutes"),
        ({"max_runtime_minutes": 4321}, "max_runtime_minutes"),
        ({"max_runtime_minutes": 3.5}, "max_runtime_minutes"),
        ({"reason": ""}, "policy reason"),
        ({"reason": "x" * 201}, "policy reason"),
        ({"reason": " 未去除首尾空白 "}, "policy reason"),
        ({"reason": 120}, "policy reason"),
    ),
)
def test_policy_update_validates_fields_before_any_write(
    overrides: dict[str, object], message: str
) -> None:
    """非法字段在写入前被拒绝，工作区与操作记录均保持不变。"""
    from backend.exceptions import WorkspaceValidationError

    host = _host()
    project_id, workspace_id = str(uuid4()), str(uuid4())
    _workspace_row(host, workspace_id=workspace_id, project_id=project_id)
    service = _service(host)
    kwargs = _policy_kwargs(workspace_id=workspace_id)
    kwargs.update(overrides)

    with pytest.raises(WorkspaceValidationError, match=message):
        service.update_workspace_policy(
            _actor(9),
            project_id=project_id,
            **kwargs,
        )

    row = _updated_workspace_row(host, workspace_id)
    assert row["idle_timeout_seconds"] == 1800
    assert row["max_runtime_seconds"] == 43200
    assert len(host.gateway.declared_v3_models["WorkspaceOperation"].rows) == 0


def test_policy_update_rejects_dead_states_and_missing_workspaces() -> None:
    """已过期/删除中状态返回冲突，已删除或跨项目工作区返回不存在。"""
    from backend.exceptions import WorkspaceConflictError, WorkspaceNotFound

    host = _host()
    project_id = str(uuid4())
    expired_id, deleting_id, deleted_id, other_project_id = (
        str(uuid4()) for _ in range(4)
    )
    _workspace_row(host, workspace_id=expired_id, project_id=project_id, state="expired")
    _workspace_row(host, workspace_id=deleting_id, project_id=project_id, state="deleting")
    _workspace_row(
        host, workspace_id=deleted_id, project_id=project_id,
        state="deleted", deleted_at=NOW,
    )
    _workspace_row(host, workspace_id=other_project_id, project_id=str(uuid4()))
    service = _service(host)

    for workspace_id in (expired_id, deleting_id):
        with pytest.raises(WorkspaceConflictError, match="state"):
            service.update_workspace_policy(
                _actor(9),
                project_id=project_id,
                **_policy_kwargs(
                    workspace_id=workspace_id,
                    idempotency_key=f"workspace-policy:{workspace_id[:8]}",
                ),
            )

    for workspace_id in (deleted_id, other_project_id):
        with pytest.raises(WorkspaceNotFound):
            service.update_workspace_policy(
                _actor(9),
                project_id=project_id,
                **_policy_kwargs(
                    workspace_id=workspace_id,
                    idempotency_key=f"workspace-policy:{workspace_id[:8]}",
                ),
            )


def test_policy_update_rejects_no_op_and_version_conflict() -> None:
    """无实际变更与乐观版本冲突分别被校验错误和冲突错误拒绝。"""
    from backend.exceptions import WorkspaceConflictError, WorkspaceValidationError

    host = _host()
    project_id, workspace_id = str(uuid4()), str(uuid4())
    _workspace_row(host, workspace_id=workspace_id, project_id=project_id)
    service = _service(host)

    with pytest.raises(WorkspaceValidationError, match="must change"):
        service.update_workspace_policy(
            _actor(9),
            project_id=project_id,
            **_policy_kwargs(
                workspace_id=workspace_id,
                idle_timeout_minutes=30,
                max_runtime_minutes=720,
            ),
        )

    with pytest.raises(WorkspaceConflictError, match="version"):
        service.update_workspace_policy(
            _actor(9),
            project_id=project_id,
            **_policy_kwargs(workspace_id=workspace_id, expected_version=99),
        )


def test_policy_update_recomputes_active_deadlines_and_records_operation() -> None:
    """运行中工作区按新策略重算空闲与最长运行截止时间，并记录成功操作。"""
    host = _host()
    project_id, workspace_id = str(uuid4()), str(uuid4())
    started = NOW - timedelta(hours=1)
    active = NOW - timedelta(minutes=5)
    _workspace_row(
        host,
        workspace_id=workspace_id,
        project_id=project_id,
        state="running",
        last_activity_at=active,
        last_started_at=started,
    )
    service = _service(host)

    result = service.update_workspace_policy(
        _actor(9),
        project_id=project_id,
        **_policy_kwargs(
            workspace_id=workspace_id,
            idle_timeout_minutes=60,
            max_runtime_minutes=1440,
        ),
    )
    assert result["_replayed"] is False

    row = _updated_workspace_row(host, workspace_id)
    assert row["idle_timeout_seconds"] == 3600
    assert row["max_runtime_seconds"] == 1440 * 60
    assert row["idle_deadline"] == active + timedelta(hours=1)
    assert row["max_run_deadline"] == started + timedelta(hours=24)
    assert row["version"] == 2

    operations = host.gateway.declared_v3_models["WorkspaceOperation"].rows
    assert len(operations) == 1
    operation = operations[0]
    assert operation["kind"] == "policy_update"
    assert operation["state"] == "succeeded"
    assert operation["actor_user_id"] == 9
    assert operation["expected_workspace_version"] == 1
    assert operation["request_json"] == {
        "previous_idle_timeout_seconds": 1800,
        "previous_max_runtime_seconds": 43200,
        "idle_timeout_seconds": 3600,
        "max_runtime_seconds": 86400,
        "reason": "验收调整运行策略",
    }
    assert operation["result_json"]["reason"] == "验收调整运行策略"
    assert operation["result_json"]["idle_deadline"] == (active + timedelta(hours=1)).isoformat()
    assert result["operation"]["result"]["reason"] == "验收调整运行策略"


def test_policy_update_idle_recomputes_and_inactive_keeps_deadlines() -> None:
    """空闲工作区重算空闲截止，停止工作区保留空截止时间但更新策略值。"""
    host = _host()
    project_id, idle_id, stopped_id = str(uuid4()), str(uuid4()), str(uuid4())
    active = NOW - timedelta(minutes=10)
    _workspace_row(
        host,
        workspace_id=idle_id,
        project_id=project_id,
        state="idle",
        last_activity_at=active,
        last_started_at=NOW - timedelta(hours=2),
    )
    _workspace_row(
        host, workspace_id=stopped_id, project_id=project_id, state="stopped"
    )
    service = _service(host)

    service.update_workspace_policy(
        _actor(9),
        project_id=project_id,
        **_policy_kwargs(
            workspace_id=idle_id,
            idempotency_key="workspace-policy:idle",
            idle_timeout_minutes=120,
        ),
    )
    service.update_workspace_policy(
        _actor(9),
        project_id=project_id,
        **_policy_kwargs(
            workspace_id=stopped_id,
            idempotency_key="workspace-policy:stopped",
            max_runtime_minutes=360,
        ),
    )

    idle_row = _updated_workspace_row(host, idle_id)
    assert idle_row["idle_deadline"] == active + timedelta(minutes=120)
    stopped_row = _updated_workspace_row(host, stopped_id)
    assert stopped_row["idle_deadline"] is None
    assert stopped_row["max_run_deadline"] is None
    assert stopped_row["idle_timeout_seconds"] == 3600
    assert stopped_row["max_runtime_seconds"] == 360 * 60


def test_policy_update_is_idempotent_and_detects_replay_conflicts() -> None:
    """相同幂等键重放返回同一操作；键被异类操作占用时检测冲突。"""
    from backend.exceptions import WorkspaceConflictError

    host = _host()
    project_id, workspace_id = str(uuid4()), str(uuid4())
    _workspace_row(
        host,
        workspace_id=workspace_id,
        project_id=project_id,
        state="running",
        last_activity_at=NOW - timedelta(minutes=1),
        last_started_at=NOW - timedelta(hours=1),
    )
    service = _service(host)
    kwargs = _policy_kwargs(workspace_id=workspace_id, idempotency_key="workspace-policy:replay")

    first = service.update_workspace_policy(_actor(9), project_id=project_id, **kwargs)
    replay = service.update_workspace_policy(_actor(9), project_id=project_id, **kwargs)

    assert first["_replayed"] is False
    assert replay["_replayed"] is True
    assert replay["operation"]["id"] == first["operation"]["id"]
    assert len(host.gateway.declared_v3_models["WorkspaceOperation"].rows) == 1
    row = _updated_workspace_row(host, workspace_id)
    assert row["version"] == 2

    with pytest.raises(WorkspaceConflictError, match="conflicts"):
        service.update_workspace_policy(
            _actor(9),
            project_id=project_id,
            **_policy_kwargs(
                workspace_id=workspace_id,
                idempotency_key="workspace-policy:replay",
                idle_timeout_minutes=90,
            ),
        )

    resize_workspace_id = str(uuid4())
    _workspace_row(host, workspace_id=resize_workspace_id, project_id=project_id)
    host.gateway.declared_v3_models["WorkspaceOperation"].rows.append({
        "id": str(uuid4()),
        "workspace_id": workspace_id,
        "actor_user_id": 9,
        "kind": "resize",
        "idempotency_key": "workspace-policy:foreign",
        "state": "succeeded",
        "expected_workspace_version": 1,
        "request_json": {"disk_bytes": 1},
        "result_json": {},
        "error_code": "",
        "error_message": "",
        "attempts": 0,
        "version": 1,
        "started_at": NOW,
        "completed_at": NOW,
    })
    with pytest.raises(WorkspaceConflictError, match="conflicts"):
        service.update_workspace_policy(
            _actor(9),
            project_id=project_id,
            **_policy_kwargs(
                workspace_id=resize_workspace_id,
                idempotency_key="workspace-policy:foreign",
            ),
        )


def test_policy_update_missing_activity_timestamps_fall_back_to_now() -> None:
    """活动/启动时间缺失时以当前时钟回退计算截止时间。"""
    host = _host()
    project_id, workspace_id = str(uuid4()), str(uuid4())
    _workspace_row(
        host,
        workspace_id=workspace_id,
        project_id=project_id,
        state="running",
        last_activity_at=None,
        last_started_at=None,
    )
    service = _service(host)
    service._clock = lambda: NOW

    service.update_workspace_policy(
        _actor(9),
        project_id=project_id,
        **_policy_kwargs(
            workspace_id=workspace_id,
            idle_timeout_minutes=10,
            max_runtime_minutes=60,
        ),
    )
    row = _updated_workspace_row(host, workspace_id)
    assert row["idle_deadline"] == NOW + timedelta(minutes=10)
    assert row["max_run_deadline"] == NOW + timedelta(minutes=60)


def test_list_and_detail_attach_owner_summaries() -> None:
    """列表与详情附加所有者摘要，摘要缺失时回退为空字符串。"""
    host = _host()
    project_id, workspace_id, other_workspace_id = (
        str(uuid4()) for _ in range(3)
    )
    _workspace_row(host, workspace_id=workspace_id, project_id=project_id)
    _workspace_row(
        host,
        workspace_id=other_workspace_id,
        project_id=project_id,
        state="stopped",
    )
    host.gateway.declared_v3_models["Workspace"].rows[1]["owner_user_id"] = 8

    calls: list[tuple[int, ...]] = []

    def summaries(user_ids: tuple[int, ...]):
        calls.append(user_ids)
        table = {
            7: {"username": "zhang.wei", "real_name": "张伟", "email": "zhangwei@example.com"},
            8: {"username": "li.na", "real_name": "", "email": "lina@example.com"},
        }
        return {user_id: table[user_id] for user_id in user_ids if user_id in table}

    service = _service(host, role="admin", user_summaries=summaries)
    rows = service.list_workspaces(_actor(9), project_id=project_id)
    by_id = {row["id"]: row for row in rows}
    assert by_id[workspace_id]["owner_name"] == "张伟"
    assert by_id[workspace_id]["owner_email"] == "zhangwei@example.com"
    assert by_id[other_workspace_id]["owner_name"] == "li.na"
    assert by_id[other_workspace_id]["owner_email"] == "lina@example.com"
    assert calls and set(calls[0]) == {7, 8}

    detail = service.get_workspace(
        _actor(9), project_id=project_id, workspace_id=workspace_id
    )
    assert detail["owner_name"] == "张伟"
    assert detail["owner_email"] == "zhangwei@example.com"

    missing_service = _service(
        host, role="admin", user_summaries=lambda _ids: {}
    )
    missing = missing_service.get_workspace(
        _actor(9), project_id=project_id, workspace_id=workspace_id
    )
    assert missing["owner_name"] == ""
    assert missing["owner_email"] == ""


def test_workspace_detail_reports_only_matching_verified_storage_metric() -> None:
    """详情仅在放置指标、资源池与硬配额均匹配时上报已验证的存储后端。"""
    host = _host()
    project_id, workspace_id = str(uuid4()), str(uuid4())
    _workspace_row(host, workspace_id=workspace_id, project_id=project_id)
    row = host.gateway.declared_v3_models["Workspace"].rows[0]
    row.update(storage_logical_bytes=8192, storage_physical_bytes=4096, storage_measured_at=NOW)
    placement = {"workspace_id": workspace_id, "pool_id": row["runtime_pool_id"],
                 "architecture": "x86_64", "disk_hard_quota": True,
                 "storage_backend": "zfs_dataset", "disk_quota_metric": "referenced_bytes",
                 "storage_backend_verified_at": int(NOW.timestamp())}
    service = _service(host, resolve_runtime_placement=lambda _id: placement)
    def detail():
        return service.get_workspace(_actor(9), project_id=project_id, workspace_id=workspace_id)
    facts = detail()
    assert facts["storage_backend"] == "zfs_dataset" and facts["disk_hard_quota"] is True
    assert facts["disk_quota_metric"] == "referenced_bytes"
    assert facts["storage_referenced_usage_verified"] is False
    assert (facts["storage_logical_bytes"], facts["storage_physical_bytes"]) == (8192, 4096)
    row["storage_measured_at"] = NOW + timedelta(seconds=2)
    assert detail()["storage_referenced_usage_verified"] is True
    placement["disk_quota_metric"] = "logical_bytes"
    assert "storage_backend" not in detail()
    placement["disk_quota_metric"] = "referenced_bytes"
    placement["pool_id"] = str(uuid4())
    assert "storage_backend" not in detail()
    placement["pool_id"] = row["runtime_pool_id"]
    placement["disk_hard_quota"] = None
    assert "storage_backend" not in detail()


def _local_request_helper():
    """按文件路径加载同目录的 ``test_http_api._request``。

    多个插件都发布 ``tests/test_http_api.py``，裸名导入在同进程跨插件运行时
    可能解析到其它插件的同名模块（其没有 ``_request``）。按 ``__file__``
    相邻路径显式加载可消除这种歧义。
    """
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().with_name("test_http_api.py")
    spec = importlib.util.spec_from_file_location(
        f"{__name__}._sibling_test_http_api", path,
    )
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module._request


def test_http_workspace_policy_route_is_strict_scoped_and_audited(monkeypatch):
    """HTTP 策略路由严格限定请求字段、校验归属并写入审计，重放不重复审计。"""
    _request = _local_request_helper()

    from backend.api import _helpers as H
    from backend.api.workspaces import update_workspace_policy

    project_id, workspace_id, operation_id = (str(uuid4()) for _ in range(3))
    calls: list[tuple[int, dict[str, object]]] = []
    audits: list[tuple[int, str, str, dict[str, object]]] = []

    class Access:
        def update_workspace_policy(self, actor, **kwargs):
            calls.append((actor.user_id, kwargs))
            return {
                "workspace": {"id": workspace_id, "version": kwargs["expected_version"] + 1},
                "operation": {"id": operation_id, "result_json": {"reason": kwargs["reason"]}},
                "_replayed": False,
            }

    class Plugin:
        @staticmethod
        def write_audit(user, action, module, content):
            audits.append((user, action, module, json.loads(content)))

    monkeypatch.setattr(H, "access_service", lambda: Access())
    monkeypatch.setattr(H, "plugin_service", lambda: Plugin())

    body = {
        "expected_version": 3,
        "idempotency_key": "workspace-policy:workspace",
        "idle_timeout_minutes": 60,
        "max_runtime_minutes": 720,
        "reason": "调整运行策略",
    }
    response = update_workspace_policy(
        _request("POST", body, user_id=9), project_id, workspace_id
    )
    assert response.status_code == 200
    payload = json.loads(response.content)
    assert payload["status"] == 1
    assert payload["data"]["workspace"]["id"] == workspace_id
    assert calls == [
        (9, {
            "project_id": project_id,
            "workspace_id": workspace_id,
            "expected_version": 3,
            "idempotency_key": "workspace-policy:workspace",
            "idle_timeout_minutes": 60,
            "max_runtime_minutes": 720,
            "reason": "调整运行策略",
        })
    ]
    assert audits == [
        (
            9,
            "training.workspace.policy_updated",
            "TrainingWorkspace",
            {
                "operation_id": operation_id,
                "project_id": project_id,
                "workspace_id": workspace_id,
                "idle_timeout_minutes": 60,
                "max_runtime_minutes": 720,
                "reason": "调整运行策略",
            },
        )
    ]

    assert update_workspace_policy(
        _request("POST", {**body, "owner_user_id": 1}, user_id=9),
        project_id,
        workspace_id,
    ).status_code == 400
    assert update_workspace_policy(
        _request("POST", {k: v for k, v in body.items() if k != "reason"}, user_id=9),
        project_id,
        workspace_id,
    ).status_code == 400
    assert update_workspace_policy(_request("POST", body), project_id, workspace_id).status_code == 403

    class ReplayedAccess:
        def update_workspace_policy(self, actor, **kwargs):
            return {
                "workspace": {"id": workspace_id, "version": 4},
                "operation": {"id": operation_id, "result_json": {}},
                "_replayed": True,
            }

    monkeypatch.setattr(H, "access_service", lambda: ReplayedAccess())
    assert update_workspace_policy(
        _request("POST", body, user_id=9), project_id, workspace_id
    ).status_code == 200
    assert len(audits) == 1
