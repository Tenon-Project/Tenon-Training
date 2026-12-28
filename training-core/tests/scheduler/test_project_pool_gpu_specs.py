"""E144：项目池作用域 GPU 设备规格的服务身份容量读。

HPO 模板缺省 vendor 补全的数据源：项目默认资源池 ∩ 在线 GPU 设备
（与派发分配边界同源），不查询最终用户可见性端口，因此 worker tick
等无最终用户身份的上下文可以调用。
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from backend.scheduler.dtos import GpuDeviceSpecDTO
from backend.scheduler.repositories import SchedulerDataRepository
from backend.scheduler.services.plugin_apis_v3 import SchedulerPluginApiV3

pytestmark = pytest.mark.unit


def _device(
    node_uuid: str,
    vendor: str,
    model: str,
    memory_gb: float,
    backend: str = "cuda",
) -> SimpleNamespace:
    return SimpleNamespace(
        node_uuid=node_uuid,
        accelerator_id=model,
        vendor=vendor,
        model=model,
        total_memory_bytes=int(memory_gb * (1024 ** 3)),
        accelerator_backend=backend,
        state="online",
    )


class _SpecRepo(SchedulerDataRepository):
    """只覆写规格读使用的三个方法，不触达数据网关。"""

    def __init__(
        self,
        *,
        devices: tuple[SimpleNamespace, ...],
        pools: dict[str, SimpleNamespace],
        pool_nodes: dict[str, tuple[tuple[str, str], ...]],
    ) -> None:
        super().__init__(object())
        self._devices = devices
        self._pools = pools
        self._pool_nodes = pool_nodes

    def get_resource_pool_by_slug(self, slug: str):
        return self._pools.get(slug)

    def list_resource_pool_nodes(self, pool_id: object, *, limit: int = 5_000):
        return self._pool_nodes.get(str(pool_id), ())

    def list_resource_pool_devices(self, pool_id, *, limit=5_000):
        return ()

    def list_online_gpu_devices(self, *, node_uuid: str | None = None, limit: int = 5_000):
        return tuple(
            device for device in self._devices
            if node_uuid is None or device.node_uuid == node_uuid
        )


def _api(repo: _SpecRepo) -> SchedulerPluginApiV3:
    return SchedulerPluginApiV3(
        repo,
        call_training_core=lambda _name, **_kwargs: None,
        filter_visible_job_ids=lambda _actor, job_ids: job_ids,
    )


def _actor(permissions: tuple[str, ...]) -> dict[str, object]:
    return {
        "user_id": 9,
        "username": "hpo-controller",
        "is_superuser": False,
        "permissions": permissions,
    }


def test_pool_slug_scopes_specs_to_pool_nodes() -> None:
    """池 slug 非空：只返回池内在线节点的设备规格。"""
    repo = _SpecRepo(
        devices=(
            _device("node-a", "NVIDIA", "Tesla P4", 8.0),
            _device("node-a", "NVIDIA", "Tesla V100-SXM2-16GB", 16.0),
            _device("node-b", "NVIDIA", "Tesla A10", 24.0),
        ),
        pools={"p4-pool": SimpleNamespace(id="pool-1", enabled=True)},
        pool_nodes={"pool-1": (("node-a", ""),)},
    )
    specs = _api(repo).project_pool_gpu_specs(
        _actor(("training.scheduler.capacity.read",)), pool_slug="p4-pool",
    )
    assert specs == (
        GpuDeviceSpecDTO(vendor="NVIDIA", model="Tesla P4", memory_gb=8.0),
        GpuDeviceSpecDTO(vendor="NVIDIA", model="Tesla V100-SXM2-16GB", memory_gb=16.0),
    )


def test_device_only_pool_excludes_other_cards_on_same_node(monkeypatch):
    repo = _SpecRepo(
        devices=(_device("node-a", "NVIDIA", "P4", 8), _device("node-a", "NVIDIA", "V100", 16)),
        pools={"p4": SimpleNamespace(id="p", enabled=True)}, pool_nodes={},
    )
    monkeypatch.setattr(repo, "list_resource_pool_devices", lambda pool_id: (("node-a", "P4", ""),))
    specs = _api(repo).project_pool_gpu_specs(_actor(("training.scheduler.capacity.read",)), pool_slug="p4")
    assert [item.model for item in specs] == ["P4"]
    monkeypatch.setattr(repo, "list_online_gpu_capacity_slots", lambda: tuple(
        SimpleNamespace(**vars(device), busy=device.model == "P4") for device in repo.list_online_gpu_devices()
    ))
    monkeypatch.setattr(repo, "node_compute_usage", lambda: {})
    api = SchedulerPluginApiV3(
        repo, call_training_core=lambda _name, **_kwargs: None,
        filter_visible_job_ids=lambda _actor, job_ids: job_ids,
        list_visible_nodes=lambda: (SimpleNamespace(
            node_id="node-a", name="A", status="online", cpu_model="CPU", cpu_count=4, memory_bytes=1024,
        ),),
    )
    capacity = api.cluster_capacity(_actor(("training.scheduler.capacity.read",)), project_pool_slug="p4")
    assert capacity.total_gpus_by_vendor == {"NVIDIA": 1}
    assert capacity.free_gpus_by_vendor.get("NVIDIA", 0) == 0
    assert [device.model for device in capacity.by_node[0].devices] == ["P4"]


def test_blank_pool_slug_returns_all_online_specs() -> None:
    """池未配置：返回全部在线设备规格（与派发全局边界同源）。"""
    repo = _SpecRepo(
        devices=(
            _device("node-a", "NVIDIA", "Tesla P4", 8.0),
            _device("node-b", "NVIDIA", "Tesla A10", 24.0),
        ),
        pools={},
        pool_nodes={},
    )
    specs = _api(repo).project_pool_gpu_specs(
        _actor(("training.scheduler.capacity.read",)),
    )
    assert specs == (
        GpuDeviceSpecDTO(vendor="NVIDIA", model="Tesla A10", memory_gb=24.0),
        GpuDeviceSpecDTO(vendor="NVIDIA", model="Tesla P4", memory_gb=8.0),
    )


def test_missing_or_disabled_pool_returns_empty() -> None:
    """池不存在或已禁用：显式空（与派发分配边界一致，fail fast）。"""
    devices = (_device("node-a", "NVIDIA", "Tesla P4", 8.0),)
    for pools in ({}, {"gone-pool": SimpleNamespace(id="pool-x", enabled=False)}):
        repo = _SpecRepo(devices=devices, pools=pools, pool_nodes={"pool-x": (("node-a", ""),)})
        specs = _api(repo).project_pool_gpu_specs(
            _actor(("training.scheduler.capacity.read",)), pool_slug="gone-pool",
        )
        assert specs == ()


def test_non_cuda_backend_excluded() -> None:
    """专用加速器栈不参与 CUDA 语义补全（与派发候选选择同口径）。"""
    repo = _SpecRepo(
        devices=(
            _device("node-a", "NVIDIA", "Tesla P4", 8.0),
            _device("node-a", "Ascend", "Atlas 300I", 24.0, backend="npu"),
        ),
        pools={},
        pool_nodes={},
    )
    specs = _api(repo).project_pool_gpu_specs(
        _actor(("training.scheduler.capacity.read",)),
    )
    assert specs == (GpuDeviceSpecDTO(vendor="NVIDIA", model="Tesla P4", memory_gb=8.0),)


@pytest.mark.parametrize("memory", [(40, 80), (80, 40)])
def test_trial_respects_model_and_maximum_matching_memory(monkeypatch, memory):
    from backend.services import hpo_controller
    from backend.schemas.hpo import parse_job_template

    repo = _SpecRepo(
        devices=tuple(_device("node-a", "NVIDIA", "A100", gb) for gb in memory)
        + (_device("node-b", "NVIDIA", "P4", 8),),
        pools={}, pool_nodes={},
    )
    from backend.scheduler.services import plugin_apis_v3
    monkeypatch.setattr(plugin_apis_v3, "api_project_pool_gpu_specs", _api(repo).project_pool_gpu_specs)
    monkeypatch.setattr(hpo_controller, "_get_plugin", lambda: SimpleNamespace(ctx=SimpleNamespace(data=None)))
    monkeypatch.setattr(hpo_controller, "ProjectManagementRepository", lambda data: SimpleNamespace(
        project=lambda key: SimpleNamespace(default_resource_pool_slug="", resource_pool_slugs=()),
    ))
    study = SimpleNamespace(created_by_user_id=9, project_id="project")

    def complete(**kwargs):
        template = parse_job_template({"gpu_request": {"count": 1, **kwargs}})
        return hpo_controller._complete_trial_gpu_request(template["gpu_request"], study)

    assert complete(min_memory_gb=60)["model"] == "A100"
    assert complete(model="p4")["vendor"] == "NVIDIA"
    assert complete(model="p4")["model"].casefold() == "p4"
    for spec in ({"model": "V100", "min_memory_gb": 30}, {"model": "P4", "min_memory_gb": 32},
                 {"min_memory_gb": 81}):
        with pytest.raises(hpo_controller.TrialPreparationError) as error:
            complete(**spec)
        assert error.value.failure_code == "gpu_unavailable"
    with pytest.raises(hpo_controller.TrialPreparationError) as error:
        complete()
    assert error.value.failure_code == "gpu_ambiguous"


def test_duplicate_specs_deduped() -> None:
    """同 (vendor, model) 的多卡去重为单条规格。"""
    repo = _SpecRepo(
        devices=(
            _device("node-a", "NVIDIA", "Tesla P4", 8.0),
            _device("node-b", "NVIDIA", "Tesla P4", 8.0),
        ),
        pools={},
        pool_nodes={},
    )
    specs = _api(repo).project_pool_gpu_specs(
        _actor(("training.scheduler.capacity.read",)),
    )
    assert specs == (GpuDeviceSpecDTO(vendor="NVIDIA", model="Tesla P4", memory_gb=8.0),)


def test_missing_capacity_permission_rejected() -> None:
    """权限边界：无 capacity 读取权限的 actor 被拒绝。"""
    from src.plugin_sdk import PluginPermissionError

    repo = _SpecRepo(
        devices=(_device("node-a", "NVIDIA", "Tesla P4", 8.0),),
        pools={},
        pool_nodes={},
    )
    with pytest.raises(PluginPermissionError):
        _api(repo).project_pool_gpu_specs(_actor(("plugin.training-core.hpo.write",)))


def test_multi_pool_union_is_exact_and_never_falls_back(monkeypatch):
    repo=_SpecRepo(devices=(_device("node-a","NVIDIA","P4",8),_device("node-a","NVIDIA","V100",16),_device("node-a","NVIDIA","A10",24),_device("node-b","NVIDIA","H100",80)),
        pools={"p4":SimpleNamespace(id="a",enabled=True),"v100":SimpleNamespace(id="b",enabled=True),"disabled":SimpleNamespace(id="c",enabled=False)},pool_nodes={})
    monkeypatch.setattr(repo,"list_resource_pool_devices",lambda pool_id: {"a":(("node-a","P4",""),), "b":(("node-a","V100",""),), "c":(("node-b","H100",""),)}[pool_id])
    monkeypatch.setattr(repo,"list_online_gpu_capacity_slots",lambda: tuple(SimpleNamespace(**vars(d),busy=d.model=="P4") for d in repo.list_online_gpu_devices()))
    monkeypatch.setattr(repo,"node_compute_usage",lambda:{})
    api=SchedulerPluginApiV3(repo,call_training_core=lambda _name,**_kwargs:None,filter_visible_job_ids=lambda _actor,ids:ids,list_visible_nodes=lambda:(SimpleNamespace(node_id="node-a",name="A",status="online",cpu_model="CPU",cpu_count=4,memory_bytes=1024),SimpleNamespace(node_id="node-b",name="B",status="online",cpu_model="CPU",cpu_count=4,memory_bytes=1024)))
    actor=_actor(("training.scheduler.capacity.read",))
    specs=api.project_pool_gpu_specs(actor,pool_slugs=["p4","v100","disabled"])
    assert {x.model for x in specs}=={"P4","V100"}
    capacity=api.cluster_capacity(actor,project_pool_slugs=["p4","v100","disabled"])
    assert capacity.total_gpus_by_vendor=={"NVIDIA":2}
    assert capacity.free_gpus_by_vendor=={"NVIDIA":1}
    assert capacity.cpu_nodes==1
    assert api.project_pool_gpu_specs(actor,pool_slugs=["disabled","missing"])==()
    assert api.cluster_capacity(actor,project_pool_slugs=["disabled","missing"]).by_node==()
