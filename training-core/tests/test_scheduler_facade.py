"""Tests for training-core scheduler HTTP facade."""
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


class _FakePlugin:
    def __init__(self, responses=None, error: Exception | None = None):
        self.responses = responses or {}
        self.error = error
        self.calls = []

    def call_plugin_api(self, plugin_id: str, api_name: str, *args, **kwargs):
        self.calls.append((plugin_id, api_name, args, kwargs))
        if self.error is not None:
            raise self.error
        return self.responses.get(api_name, {})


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


def test_queue_facade_delegates_to_scheduler_plugin_api(monkeypatch):
    plugin = _FakePlugin({
        "scheduler.queue.detailed_snapshot": {
            "items": [{"job_id": "job-1", "state": "waiting"}],
            "total": 1,
            "counts_by_state": {"waiting": 1},
        },
    })
    monkeypatch.setattr(facade, "_require_plugin", lambda: plugin)

    response = facade.list_queue(_request(permissions=("training.scheduler.read",)))

    assert response.status_code == 200
    body = _json(response)
    assert body["status"] == 1
    assert body["data"]["list"] == [{"job_id": "job-1", "state": "waiting"}]
    assert body["data"]["counts_by_state"] == {"waiting": 1}
    plugin_id, api_name, args, kwargs = plugin.calls[0]
    assert plugin_id == "training-scheduler"
    assert api_name == "scheduler.queue.detailed_snapshot"
    assert args[0]["user_id"] == 7
    assert args[0]["permissions"] == ("training.scheduler.read",)
    assert kwargs == {}


def test_resource_pool_upsert_rejects_unknown_fields_before_scheduler_call(monkeypatch):
    plugin = _FakePlugin()
    monkeypatch.setattr(facade, "_require_plugin", lambda: plugin)

    response = facade.upsert_resource_pool(_request(data={
        "slug": "main",
        "name": "Main",
        "unexpected": True,
    }))

    assert response.status_code == 400
    body = _json(response)
    assert body["status"] == 0
    assert plugin.calls == []


def test_resource_pool_allocations_preserves_pagination_contract(monkeypatch):
    plugin = _FakePlugin({
        "scheduler.resource_pool.allocations": {
            "items": [{"id": "alloc-1"}],
            "total": 3,
        },
    })
    monkeypatch.setattr(facade, "_require_plugin", lambda: plugin)

    response = facade.resource_pool_allocations(
        _request(query={"limit": "2", "offset": "2"}, permissions=("training.scheduler.read",)),
        slug="main",
    )

    assert response.status_code == 200
    body = _json(response)
    assert body["data"]["list"] == [{"id": "alloc-1"}]
    assert body["data"]["currentPage"] == 2
    assert body["data"]["maxPage"] == 2
    _, api_name, _, kwargs = plugin.calls[0]
    assert api_name == "scheduler.resource_pool.allocations"
    assert kwargs["slug"] == "main"
    assert kwargs["limit"] == 2
    assert kwargs["offset"] == 2


def test_scheduler_permission_error_maps_to_stable_http_error(monkeypatch):
    plugin = _FakePlugin(error=PermissionError("training.scheduler.admin permission required"))
    monkeypatch.setattr(facade, "_require_plugin", lambda: plugin)

    response = facade.set_gpu_device_state(_request(data={
        "node_uuid": "node-1",
        "state": "drain",
    }))

    assert response.status_code == 403
    body = _json(response)
    assert body["code"] == "training.scheduler.permission_denied"


def test_scheduler_unavailable_maps_to_503(monkeypatch):
    plugin = _FakePlugin(error=ValueError("目标插件 training-scheduler 未加载"))
    monkeypatch.setattr(facade, "_require_plugin", lambda: plugin)

    response = facade.list_resource_pools(_request())

    assert response.status_code == 503
    body = _json(response)
    assert body["code"] == "training.scheduler.unavailable"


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
    """跨插件类型化错误映射为对应 4xx 语义，文案使用本端固定安全文案，目标插件原文不泄露。"""
    plugin = _FakePlugin(error=error)
    monkeypatch.setattr(facade, "_require_plugin", lambda: plugin)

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
    plugin = _FakePlugin({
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
    monkeypatch.setattr(facade, "_require_plugin", lambda: plugin)

    response = facade.cluster_capacity(_request(permissions=("training.scheduler.read",)))

    assert response.status_code == 200
    body = _json(response)["data"]
    assert body["max_free_gpus_per_node"] == 3
    assert body["free_gpus_total"] == 6
    assert [item["node_name"] for item in body["by_node"]] == ["GPU-A", "GPU-B"]
    assert body["by_node"][0]["devices"][0]["model"] == "H100"


def test_cluster_capacity_accepts_typed_scheduler_dto(monkeypatch):
    """跨插件 API 返回冻结 DTO 时，HTTP facade 仍需保留真实容量。"""
    plugin = _FakePlugin({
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
    monkeypatch.setattr(facade, "_require_plugin", lambda: plugin)

    response = facade.cluster_capacity(_request(permissions=("training.scheduler.read",)))

    assert response.status_code == 200
    body = _json(response)["data"]
    assert body["free_gpus_total"] == 6
    assert body["by_node"][0]["node_name"] == "GPU-A"


def test_cluster_capacity_uses_safe_name_when_scheduler_name_is_empty(monkeypatch):
    """缺少展示名称时也不能把内部节点 UUID 泄露到 UI。"""
    plugin = _FakePlugin({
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
    monkeypatch.setattr(facade, "_require_plugin", lambda: plugin)

    response = facade.cluster_capacity(_request(permissions=("training.scheduler.read",)))

    assert response.status_code == 200
    body = _json(response)["data"]
    assert body["by_node"][0]["node_name"] == ""
    assert body["by_node"][0]["node_name"] != body["by_node"][0]["node_uuid"]


def test_cluster_capacity_projects_training_core_permission_for_scheduler_api(monkeypatch):
    """桥接层将本插件的容量权限投影为 scheduler 的本地 API 权限。"""
    plugin = _FakePlugin({"scheduler.cluster.capacity": {}})
    monkeypatch.setattr(facade, "_require_plugin", lambda: plugin)

    response = facade.cluster_capacity(_request(
        permissions=("plugin.training-core.training.scheduler.capacity.read",),
    ))

    assert response.status_code == 200
    _, api_name, args, _ = plugin.calls[0]
    assert api_name == "scheduler.cluster.capacity"
    assert args[0]["permissions"] == (
        "plugin.training-core.training.scheduler.capacity.read",
        "training.scheduler.capacity.read",
    )


def test_cluster_capacity_omits_pool_filter_when_project_has_no_default_pool(monkeypatch):
    """项目未配置默认资源池时必须不携带过滤条件，否则调度器按空池返回零容量。"""
    from backend.services import project as project_service

    plugin = _FakePlugin({
        "scheduler.cluster.capacity": {
            "total_gpus_by_vendor": {"nvidia": 1},
            "free_gpus_by_vendor": {"nvidia": 1},
            "by_node": [],
            "cpu_nodes": 2,
        },
    })
    monkeypatch.setattr(facade, "_require_plugin", lambda: plugin)
    monkeypatch.setattr(
        project_service,
        "get_project_for_user",
        lambda _actor, _project_id: SimpleNamespace(default_resource_pool_slug="   "),
    )

    response = facade.cluster_capacity(
        _request(
            query={"project_id": "6f1b1f78-6f4e-4a5f-8a45-2b0c1b0f0001"},
            permissions=("training.scheduler.read",),
        )
    )

    assert response.status_code == 200
    assert _json(response)["data"]["cpu_nodes"] == 2
    _, _, _, kwargs = plugin.calls[0]
    assert "project_pool_slug" not in kwargs


def test_cluster_capacity_forwards_configured_default_pool(monkeypatch):
    """项目配置了默认资源池时必须下发该 slug，容量范围收敛到项目池。"""
    from backend.services import project as project_service

    plugin = _FakePlugin({"scheduler.cluster.capacity": {}})
    monkeypatch.setattr(facade, "_require_plugin", lambda: plugin)
    monkeypatch.setattr(
        project_service,
        "get_project_for_user",
        lambda _actor, _project_id: SimpleNamespace(default_resource_pool_slug="main-pool"),
    )

    facade.cluster_capacity(
        _request(
            query={"project_id": "6f1b1f78-6f4e-4a5f-8a45-2b0c1b0f0001"},
            permissions=("training.scheduler.read",),
        )
    )

    assert plugin.calls[0][3]["project_pool_slug"] == "main-pool"


def test_scheduler_local_permission_declaration_is_exact_triple():
    """投影白名单必须恰好是显式声明的 3 个 scheduler 本地权限，防止隐式扩张。"""
    assert facade._SCHEDULER_LOCAL_PERMISSIONS == frozenset({
        "training.scheduler.read",
        "training.scheduler.capacity.read",
        "training.scheduler.admin",
    })


def test_scheduler_projection_only_projects_declared_local_permissions(monkeypatch):
    """未在投影白名单显式声明的权限一律不得跨插件泄漏，即使同前缀/近名。"""
    plugin = _FakePlugin({})
    monkeypatch.setattr(facade, "_require_plugin", lambda: plugin)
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

    _, _, args, _ = plugin.calls[0]
    projected = args[0]["permissions"]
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
    plugin = _FakePlugin({})
    monkeypatch.setattr(facade, "_require_plugin", lambda: plugin)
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

    _, _, args, _ = plugin.calls[0]
    projected = args[0]["permissions"]
    assert projected == (
        "plugin.training-core.training.scheduler.read",
        "plugin.training-core.training.scheduler.capacity.read",
        "plugin.training-core.training.scheduler.admin",
        "training.scheduler.read",
        "training.scheduler.capacity.read",
        "training.scheduler.admin",
    )


def test_scheduler_projection_dedupes_when_local_permission_already_present(monkeypatch):
    """actor 已持有本地权限时不重复追加，也不重复追加同一条目。"""
    plugin = _FakePlugin({})
    monkeypatch.setattr(facade, "_require_plugin", lambda: plugin)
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

    _, _, args, _ = plugin.calls[0]
    assert args[0]["permissions"] == (
        "plugin.training-core.training.scheduler.read",
        "training.scheduler.read",
    )


def test_scheduler_projection_without_training_core_permissions_is_unchanged(monkeypatch):
    """actor 完全不带 training-core 前缀权限时，投影结果与原权限逐位一致。"""
    plugin = _FakePlugin({})
    monkeypatch.setattr(facade, "_require_plugin", lambda: plugin)
    actor = {
        "user_id": 7,
        "username": "alice",
        "is_superuser": False,
        "permissions": ("training.scheduler.admin", "other.permission.read"),
    }

    facade._call_scheduler("scheduler.queue.detailed_snapshot", actor)

    _, _, args, _ = plugin.calls[0]
    assert args[0]["permissions"] == ("training.scheduler.admin", "other.permission.read")
