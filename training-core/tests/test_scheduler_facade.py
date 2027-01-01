"""Tests for training-core scheduler HTTP facade.

调度器 2026-12 并入 training-core 后，facade 改为进程内直调
``backend/scheduler/services/plugin_apis_v3`` 的显式注册表（未知 API 拒绝）。
测试通过替换该模块的函数捕获调用：actor（含权限投影）作为首个位置参数、
业务参数以 kwargs 传递；审计走 ``backend._require_plugin``（函数内导入）。
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from types import SimpleNamespace

import pytest
from src.plugin_sdk import (
    PluginConflictError,
    PluginNotFoundError,
    PluginPermissionError,
    PluginValidationError,
    PluginUnavailableError,
)

from backend.api import scheduler_facade as facade


_FACADE_API_FUNCTIONS = {
    "scheduler.queue.detailed_snapshot": "api_queue_detailed_snapshot",
    "scheduler.queue.adjust_priority": "api_queue_adjust_priority",
    "scheduler.queue.requeue": "api_queue_requeue",
    "scheduler.queue.cancel": "api_queue_cancel",
    "scheduler.queue.dispatch_reset": "api_job_dispatch_reset",
    "scheduler.resource_pool.list": "api_resource_pool_list",
    "scheduler.resource_pool.upsert": "api_resource_pool_upsert",
    "scheduler.resource_pool.delete": "api_resource_pool_delete",
    "scheduler.resource_pool.capacity": "api_resource_pool_capacity",
    "scheduler.resource_pool.allocations": "api_resource_pool_allocations",
    "scheduler.cluster.capacity": "api_cluster_capacity",
    "scheduler.gpu_device.set_state": "api_gpu_device_set_state",
    "scheduler.gpu.inventory": "api_gpu_inventory",
    "scheduler.gpu.catalog": "api_resource_pool_catalog",
}


class _FakeScheduler:
    """替换 plugin_apis_v3 的服务函数并记录 (api_name, actor, kwargs)。"""

    def __init__(self, responses=None, error: Exception | None = None):
        self.responses = responses or {}
        self.error = error
        self.calls: list[tuple[str, dict, dict]] = []

    def install(self, monkeypatch) -> None:
        from backend.scheduler.services import plugin_apis_v3

        for api_name, function_name in _FACADE_API_FUNCTIONS.items():
            monkeypatch.setattr(
                plugin_apis_v3,
                function_name,
                self._recorder(api_name),
            )

    def _recorder(self, api_name: str):
        def handler(actor, **kwargs):
            self.calls.append((api_name, dict(actor), dict(kwargs)))
            if self.error is not None:
                raise self.error
            return self.responses.get(api_name, {})

        return handler


class _AuditSink:
    def __init__(self) -> None:
        self.records: list[tuple[int, str, str, str]] = []

    def write_audit(self, user_id, action, resource, payload) -> None:
        self.records.append((user_id, action, resource, payload))


def _install_audit_sink(monkeypatch) -> _AuditSink:
    import backend

    sink = _AuditSink()
    monkeypatch.setattr(backend, "_require_plugin", lambda: sink)
    return sink


def _request(*, data=None, query=None, permissions=()):
    principal = SimpleNamespace(
        user_id=7,
        username="alice",
        is_superuser=False,
        is_anonymous=False,
        permissions=tuple(permissions),
    )
    return SimpleNamespace(
        data=data,
        body=b"",
        GET=query or {},
        context=SimpleNamespace(principal=principal),
    )


def _json(response):
    return json.loads(response.content.decode("utf-8"))


@dataclass(frozen=True)
class _CapacityNodeDTO:
    node_uuid: str
    total_by_vendor: dict[str, int]
    free_by_vendor: dict[str, int]
    node_name: str = ""
    devices: tuple[object, ...] = ()


@dataclass(frozen=True)
class _CapacityDTO:
    total_gpus_by_vendor: dict[str, int]
    free_gpus_by_vendor: dict[str, int]
    by_node: tuple[_CapacityNodeDTO, ...]


def test_queue_facade_delegates_to_scheduler_service(monkeypatch):
    scheduler = _FakeScheduler({
        "scheduler.queue.detailed_snapshot": {
            "items": [{"job_id": "job-1", "state": "waiting"}],
            "total": 1,
            "counts_by_state": {"waiting": 1},
        },
    })
    scheduler.install(monkeypatch)

    response = facade.list_queue(_request(permissions=("training.scheduler.read",)))

    assert response.status_code == 200
    body = _json(response)
    assert body["status"] == 1
    assert body["data"]["list"] == [{
        "job_id": "job-1", "state": "waiting",
        "can_open_job_detail": False, "unscheduled_reason": "等待调度",
    }]
    assert body["data"]["counts_by_state"] == {"waiting": 1}
    api_name, actor, kwargs = scheduler.calls[0]
    assert api_name == "scheduler.queue.detailed_snapshot"
    assert actor["user_id"] == 7
    assert actor["permissions"] == ("training.scheduler.read",)
    assert kwargs == {"page": 1, "page_size": None, "state": None}


def test_queue_facade_rejects_unknown_query_before_scheduler_call(monkeypatch):
    scheduler = _FakeScheduler()
    scheduler.install(monkeypatch)

    response = facade.list_queue(_request(
        query={"unknown_state": "waiting"},
        permissions=("training.scheduler.read",),
    ))

    assert response.status_code == 400
    body = _json(response)
    assert body["status"] == 0
    assert body["code"] == "training.scheduler.unknown_field"
    assert scheduler.calls == []


def test_resource_pool_upsert_rejects_unknown_fields_before_scheduler_call(monkeypatch):
    scheduler = _FakeScheduler()
    scheduler.install(monkeypatch)
    _install_audit_sink(monkeypatch)

    response = facade.upsert_resource_pool(_request(data={
        "slug": "main",
        "name": "Main",
        "unexpected": True,
    }))

    assert response.status_code == 400
    body = _json(response)
    assert body["status"] == 0
    assert scheduler.calls == []


def test_resource_pool_allocations_preserves_pagination_contract(monkeypatch):
    scheduler = _FakeScheduler({
        "scheduler.resource_pool.allocations": {
            "items": [{"id": "alloc-1"}],
            "total": 3,
        },
    })
    scheduler.install(monkeypatch)

    response = facade.resource_pool_allocations(
        _request(query={"limit": "2", "offset": "2"}, permissions=("training.scheduler.read",)),
        slug="main",
    )

    assert response.status_code == 200
    body = _json(response)
    assert body["data"]["list"] == [{"id": "alloc-1"}]
    assert body["data"]["currentPage"] == 2
    assert body["data"]["maxPage"] == 2
    _, _, kwargs = scheduler.calls[0]
    assert kwargs["slug"] == "main"
    assert kwargs["limit"] == 2
    assert kwargs["offset"] == 2


def test_scheduler_permission_error_maps_to_stable_http_error(monkeypatch):
    scheduler = _FakeScheduler(error=PermissionError("training.scheduler.admin permission required"))
    scheduler.install(monkeypatch)

    response = facade.set_gpu_device_state(_request(data={
        "node_uuid": "node-1",
        "state": "drain",
    }))

    assert response.status_code == 403
    body = _json(response)
    assert body["code"] == "training.scheduler.permission_denied"


def test_scheduler_runtime_failure_maps_to_503(monkeypatch):
    """进程内直调时的运行时失败（原「目标插件未加载」）保持 503 语义。"""
    scheduler = _FakeScheduler(error=RuntimeError("plugin runtime unavailable"))
    scheduler.install(monkeypatch)

    response = facade.list_resource_pools(_request())

    assert response.status_code == 503
    body = _json(response)
    assert body["code"] == "training.scheduler.facade_unavailable"


@pytest.mark.parametrize(
    ("error", "status_code", "code", "message"),
    (
        (
            PluginPermissionError("sensitive upstream detail"),
            403,
            "training.scheduler.permission_denied",
            "权限不足",
        ),
        (
            PluginConflictError("sensitive upstream detail"),
            409,
            "training.scheduler.conflict",
            "队列条目当前状态不允许该操作",
        ),
        (
            PluginNotFoundError("sensitive upstream detail"),
            404,
            "training.scheduler.not_found",
            "队列条目不存在",
        ),
        (
            PluginValidationError("sensitive upstream detail"),
            400,
            "training.scheduler.validation_error",
            "请求参数无效",
        ),
        (
            PluginUnavailableError('sensitive upstream detail'),
            503,
            'training.scheduler.unavailable',
            '调度服务暂不可用',
        ),
    ),
)
def test_scheduler_typed_errors_map_to_stable_http_semantics(
    monkeypatch,
    error: Exception,
    status_code: int,
    code: str,
    message: str,
):
    """调度服务类型化错误映射为对应 4xx 语义，文案使用本端固定安全文案，服务原文不泄露。"""
    scheduler = _FakeScheduler(error=error)
    scheduler.install(monkeypatch)

    response = facade.requeue_job(
        _request(permissions=("training.scheduler.admin",)),
        job_id="job-1",
    )

    assert response.status_code == status_code
    body = _json(response)
    assert body["status"] == 0
    assert body["code"] == code
    assert body["message"] == message
    assert "sensitive upstream detail" not in json.dumps(body, ensure_ascii=False)


def test_cluster_capacity_preserves_scheduler_node_names(monkeypatch):
    """容量桥接必须保留调度器提供的展示名称，前端不得展示裸 UUID。"""
    scheduler = _FakeScheduler({
        "scheduler.cluster.capacity": {
            "total_gpus_by_vendor": {"nvidia": 8},
            "free_gpus_by_vendor": {"nvidia": 6},
            "by_node": [
                {
                    "node_uuid": "node-a",
                    "node_name": "GPU-A",
                    "total_by_vendor": {"nvidia": 4},
                    "free_by_vendor": {"nvidia": 3},
                    "devices": [{
                        "vendor": "nvidia",
                        "model": "H100",
                        "memory_gb": 80,
                        "busy": False,
                    }],
                },
                {
                    "node_uuid": "node-b",
                    "node_name": "GPU-B",
                    "total_by_vendor": {"nvidia": 4},
                    "free_by_vendor": {"nvidia": 3},
                },
            ],
        },
    })
    scheduler.install(monkeypatch)
    _install_audit_sink(monkeypatch)

    response = facade.cluster_capacity(_request(permissions=("training.scheduler.read",)))

    assert response.status_code == 200
    body = _json(response)["data"]
    assert body["max_free_gpus_per_node"] == 3
    assert body["free_gpus_total"] == 6
    assert [item["node_name"] for item in body["by_node"]] == ["GPU-A", "GPU-B"]
    assert body["by_node"][0]["devices"][0]["model"] == "H100"


def test_cluster_capacity_accepts_typed_scheduler_dto(monkeypatch):
    """服务返回冻结 DTO 时，HTTP facade 仍需保留真实容量。"""
    scheduler = _FakeScheduler({
        "scheduler.cluster.capacity": _CapacityDTO(
            total_gpus_by_vendor={"nvidia": 8},
            free_gpus_by_vendor={"nvidia": 6},
            by_node=(_CapacityNodeDTO(
                node_uuid="node-a",
                total_by_vendor={"nvidia": 8},
                free_by_vendor={"nvidia": 6},
                node_name="GPU-A",
                devices=(
                    {
                        "vendor": "nvidia",
                        "model": "H100",
                        "memory_gb": 80,
                        "busy": False,
                    },
                ),
            ),),
        ),
    })
    scheduler.install(monkeypatch)
    _install_audit_sink(monkeypatch)

    response = facade.cluster_capacity(_request(permissions=("training.scheduler.read",)))

    assert response.status_code == 200
    body = _json(response)["data"]
    assert body["free_gpus_total"] == 6
    assert body["by_node"][0]["node_name"] == "GPU-A"


def test_cluster_capacity_uses_safe_name_when_scheduler_name_is_empty(monkeypatch):
    """缺少展示名称时也不能把内部节点 UUID 泄露到 UI。"""
    scheduler = _FakeScheduler({
        "scheduler.cluster.capacity": {
            "total_gpus_by_vendor": {"nvidia": 1},
            "free_gpus_by_vendor": {"nvidia": 1},
            "by_node": [{
                "node_uuid": "0905712e9eff480d9e3af43cd716208c",
                "total_by_vendor": {"nvidia": 1},
                "free_by_vendor": {"nvidia": 1},
            }],
        },
    })
    scheduler.install(monkeypatch)
    _install_audit_sink(monkeypatch)

    response = facade.cluster_capacity(_request(permissions=("training.scheduler.read",)))

    assert response.status_code == 200
    body = _json(response)["data"]
    assert body["by_node"][0]["node_name"] == ""
    assert body["by_node"][0]["node_name"] != body["by_node"][0]["node_uuid"]


def test_cluster_capacity_projects_training_core_permission_for_scheduler_api(monkeypatch):
    """桥接层将本插件的容量权限投影为 scheduler 的本地 API 权限。"""
    scheduler = _FakeScheduler({"scheduler.cluster.capacity": {}})
    scheduler.install(monkeypatch)
    _install_audit_sink(monkeypatch)

    response = facade.cluster_capacity(_request(
        permissions=("plugin.training-core.training.scheduler.capacity.read",),
    ))

    assert response.status_code == 200
    api_name, actor, _ = scheduler.calls[0]
    assert api_name == "scheduler.cluster.capacity"
    assert actor["permissions"] == (
        "plugin.training-core.training.scheduler.capacity.read",
        "training.scheduler.capacity.read",
    )


def test_cluster_capacity_omits_pool_filter_when_project_has_no_default_pool(monkeypatch):
    """项目未配置默认资源池时必须不携带过滤条件，否则调度器按空池返回零容量。"""
    from backend.services import project as project_service

    scheduler = _FakeScheduler({
        "scheduler.cluster.capacity": {
            "total_gpus_by_vendor": {"nvidia": 1},
            "free_gpus_by_vendor": {"nvidia": 1},
            "by_node": [],
            "cpu_nodes": 2,
        },
    })
    scheduler.install(monkeypatch)
    _install_audit_sink(monkeypatch)
    monkeypatch.setattr(
        project_service,
        "get_project_for_user",
        lambda _actor, _project_id: SimpleNamespace(default_resource_pool_slug="   ", resource_pool_slugs=()),
    )

    response = facade.cluster_capacity(
        _request(
            query={"project_id": "6f1b1f78-6f4e-4a5f-8a45-2b0c1b0f0001"},
            permissions=("training.scheduler.read",),
        )
    )

    assert response.status_code == 200
    assert _json(response)["data"]["cpu_nodes"] == 2
    _, _, kwargs = scheduler.calls[0]
    assert "project_pool_slug" not in kwargs


def test_cluster_capacity_forwards_configured_default_pool(monkeypatch):
    """项目配置了默认资源池时必须下发该 slug，容量范围收敛到项目池。"""
    from backend.services import project as project_service

    scheduler = _FakeScheduler({"scheduler.cluster.capacity": {}})
    scheduler.install(monkeypatch)
    _install_audit_sink(monkeypatch)
    monkeypatch.setattr(
        project_service,
        "get_project_for_user",
        lambda _actor, _project_id: SimpleNamespace(default_resource_pool_slug="main-pool", resource_pool_slugs=("main-pool",)),
    )

    facade.cluster_capacity(
        _request(
            query={"project_id": "6f1b1f78-6f4e-4a5f-8a45-2b0c1b0f0001"},
            permissions=("training.scheduler.read",),
        )
    )

    assert scheduler.calls[0][2]["project_pool_slug"] == "main-pool"


def test_scheduler_local_permission_declaration_is_exact_triple():
    """投影白名单必须恰好是显式声明的 3 个 scheduler 本地权限，防止隐式扩张。"""
    assert facade._SCHEDULER_LOCAL_PERMISSIONS == frozenset({
        "training.scheduler.read",
        "training.scheduler.capacity.read",
        "training.scheduler.admin",
    })


def test_scheduler_projection_only_projects_declared_local_permissions(monkeypatch):
    """未在投影白名单显式声明的权限一律不得跨层泄漏，即使同前缀/近名。"""
    scheduler = _FakeScheduler({})
    scheduler.install(monkeypatch)
    actor = {
        "user_id": 7,
        "username": "alice",
        "is_superuser": False,
        "permissions": (
            "plugin.training-core.training.scheduler.capacity.write",  # 同前缀但未声明 → 不得投影
            "plugin.training-core.training.scheduler.readz",           # 前缀近名 → 不得投影
            "plugin.training-core.project.read",                       # 非调度域 → 原样透传
            "plugin.other-plugin.training.scheduler.read",             # 错误插件前缀 → 不得投影
        ),
    }

    facade._call_scheduler("scheduler.cluster.capacity", actor)

    _, projected_actor, _ = scheduler.calls[0]
    projected = projected_actor["permissions"]
    assert "training.scheduler.capacity.write" not in projected
    assert "training.scheduler.readz" not in projected
    assert "training.scheduler.read" not in projected
    # 原有权限保持原样透传，不被改写或删除
    assert projected == (
        "plugin.training-core.training.scheduler.capacity.write",
        "plugin.training-core.training.scheduler.readz",
        "plugin.training-core.project.read",
        "plugin.other-plugin.training.scheduler.read",
    )
    # 原始 actor 不被就地修改
    assert actor["permissions"] == (
        "plugin.training-core.training.scheduler.capacity.write",
        "plugin.training-core.training.scheduler.readz",
        "plugin.training-core.project.read",
        "plugin.other-plugin.training.scheduler.read",
    )


def test_scheduler_projection_covers_exactly_the_three_declared_permissions(monkeypatch):
    """三个显式声明的本地权限全部被投影，且各自恰好追加一次。"""
    scheduler = _FakeScheduler({})
    scheduler.install(monkeypatch)
    actor = {
        "user_id": 7,
        "username": "alice",
        "is_superuser": False,
        "permissions": (
            "plugin.training-core.training.scheduler.read",
            "plugin.training-core.training.scheduler.capacity.read",
            "plugin.training-core.training.scheduler.admin",
        ),
    }

    facade._call_scheduler("scheduler.cluster.capacity", actor)

    _, projected_actor, _ = scheduler.calls[0]
    assert projected_actor["permissions"] == (
        "plugin.training-core.training.scheduler.read",
        "plugin.training-core.training.scheduler.capacity.read",
        "plugin.training-core.training.scheduler.admin",
        "training.scheduler.read",
        "training.scheduler.capacity.read",
        "training.scheduler.admin",
    )


def test_scheduler_projection_dedupes_when_local_permission_already_present(monkeypatch):
    """actor 已持有本地权限时不重复追加，也不重复追加同一条目。"""
    scheduler = _FakeScheduler({})
    scheduler.install(monkeypatch)
    actor = {
        "user_id": 7,
        "username": "alice",
        "is_superuser": False,
        "permissions": (
            "plugin.training-core.training.scheduler.read",
            "training.scheduler.read",
        ),
    }

    facade._call_scheduler("scheduler.queue.detailed_snapshot", actor)

    _, projected_actor, _ = scheduler.calls[0]
    assert projected_actor["permissions"] == (
        "plugin.training-core.training.scheduler.read",
        "training.scheduler.read",
    )


def test_scheduler_projection_without_training_core_permissions_is_unchanged(monkeypatch):
    """actor 完全不带 training-core 前缀权限时，投影结果与原权限逐位一致。"""
    scheduler = _FakeScheduler({})
    scheduler.install(monkeypatch)
    actor = {
        "user_id": 7,
        "username": "alice",
        "is_superuser": False,
        "permissions": ("training.scheduler.admin", "other.permission.read"),
    }

    facade._call_scheduler("scheduler.queue.detailed_snapshot", actor)

    _, projected_actor, _ = scheduler.calls[0]
    assert projected_actor["permissions"] == ("training.scheduler.admin", "other.permission.read")
