"""真实宿主数据网关下的清单同步集成测试：ISO 时间戳与幂等语义。"""
from __future__ import annotations

from uuid import uuid4

import pytest

from src.apps.core.plugin_services.contracts import PluginInvocationIdentity
from src.apps.plugin.core.manifest_v2 import normalize_api_v2_data_contract
from src.apps.plugin.core.plugin_data import PluginDataGateway
from src.plugin_sdk.data import DataClient, PageDTO, RecordDTO
from src.plugin_sdk.time import parse_datetime_value


pytestmark = [pytest.mark.integration, pytest.mark.django_db(transaction=True)]


def _plugin_model_grants():
    """按调度器模型定义归一化出插件数据授权集合。"""
    from backend.scheduler.model_definitions import SCHEDULER_DATABASE_MODELS

    raw = {"api_version": 2, "database_models": SCHEDULER_DATABASE_MODELS}
    return normalize_api_v2_data_contract(raw).plugin_models


class _CapturingGateway:
    """把 SDK DataClient 接到真实 PluginDataRepository 并保留出站 DTO。"""

    def __init__(self) -> None:
        """以 training-core 调用方身份建立数据网关并初始化结果收集器。"""
        identity = PluginInvocationIdentity(
            caller_plugin_id="training-core",
            final_user_id=1,
            project_ids=(),
            invocation_id=str(uuid4()),
            source="event",
        )
        self._gateway = PluginDataGateway(
            plugin_id="training-core",
            identity=identity,
            grants=_plugin_model_grants(),
        )
        self.gpu_results: list[RecordDTO | PageDTO] = []

    def call_data(self, repository: str, operation: str, request: object) -> object:
        """转发到真实数据网关，并留存 GpuDevice 的出站 DTO 供断言。"""
        result = self._gateway.call(repository, operation, request)
        if repository == "GpuDevice" and type(result) in {RecordDTO, PageDTO}:
            self.gpu_results.append(result)
        return result


def _item(*, model: str):
    """构造一条指向真实宿主节点的清单条目。"""
    from backend.scheduler.repositories import GpuInventoryItem

    return GpuInventoryItem(
        node_uuid="node-real-host",
        accelerator_id="gpu-real-host",
        vendor="NVIDIA",
        model=model,
        total_memory_bytes=80 * 1024**2,
        mig_enabled=False,
        accelerator_backend="",
        architecture="",
        generation="",
        sdk_family="",
        sdk_version="",
        compute_capability="",
    )


def test_v3_inventory_consumes_real_host_iso_timestamps() -> None:
    """同步创建、更新与重放计数正确，且出站时间戳是带时区的 ISO 字符串。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    gateway = _CapturingGateway()
    repository = SchedulerDataRepository(DataClient(gateway))

    created = repository.sync_gpu_inventory(
        node_uuid="node-real-host",
        items=(_item(model="H100"),),
    )
    updated = repository.sync_gpu_inventory(
        node_uuid="node-real-host",
        items=(_item(model="H200"),),
    )
    replayed = repository.sync_gpu_inventory(
        node_uuid="node-real-host",
        items=(_item(model="H200"),),
    )

    records = tuple(
        result
        for item in gateway.gpu_results
        for result in (item.records if type(item) is PageDTO else (item,))
    )
    assert created.created == 1
    assert updated.updated == 1
    assert replayed.updated == 0
    assert records
    for record in records:
        for field_name in ("created_at", "updated_at"):
            raw_value = record.fields[field_name]
            parsed = parse_datetime_value(raw_value)
            assert type(raw_value) is str
            assert parsed is not None
            assert parsed.tzinfo is not None and parsed.utcoffset() is not None


def test_realtime_observed_partial_keeps_static_and_state():
    from dataclasses import replace
    from src.plugin_sdk.system.nodes import NodeAcceleratorObservation
    from backend.scheduler.repositories import SchedulerDataRepository
    repo=SchedulerDataRepository(DataClient(_CapturingGateway()))
    item=replace(_item(model="unknown"),total_memory_bytes=0)
    sibling=replace(_item(model="H100"),accelerator_id="sibling")
    repo.sync_gpu_inventory(node_uuid=item.node_uuid,items=(item,sibling))
    obs=NodeAcceleratorObservation(item.accelerator_id,"reported_id","GPU","NVIDIA","Tesla P4",0,8192)
    unseen=replace(obs,accelerator_id="new-unproven")
    result=repo.merge_observed_gpu_inventory(node_uuid=item.node_uuid,items=(obs,unseen))
    assert (result.matched,result.updated,result.deferred)==(1,1,1)
    assert repo.merge_observed_gpu_inventory(node_uuid=item.node_uuid,items=(obs,)).updated==0
    devices=repo.list_online_gpu_devices(node_uuid=item.node_uuid)
    assert len(devices)==2
    actual={device.accelerator_id:device for device in devices}
    assert actual[item.accelerator_id].model=="Tesla P4"
    assert actual[item.accelerator_id].total_memory_bytes==8192
    assert actual["sibling"].model=="H100"


def test_static_current_generation_restores_offline_not_unobserved():
    from src.plugin_sdk.events import PluginEvent
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.inventory_v3 import handle_accelerator_inventory_updated
    repo=SchedulerDataRepository(DataClient(_CapturingGateway()))
    gpu1="GPU-8fa1da64-201d-62cb-2dc5-cd1d5ceca4e8"
    gpu2="GPU-42ca1d1b-a063-f498-b334-3ed8b138d4ce"
    node="node-real-host"
    def event(mode,*gpus,source="system"):
        return PluginEvent(name="node.accelerator_inventory.updated",source_plugin=source,
            data={"node_uuid":node,"static_mode":mode,"accelerators":[
            {"gpu_uuid":gpu,"vendor":"NVIDIA","name":"Tesla P4","memory_total_mib":7680,
             "mig_mode":"disabled","slices":[]} for gpu in gpus]})
    result=handle_accelerator_inventory_updated(repo,event("legacy_partial",gpu1,gpu2))
    assert result.created==2
    assert repo.mark_node_offline(node)==2
    assert handle_accelerator_inventory_updated(repo,event("legacy_partial",gpu1)).updated==0
    assert not repo.list_online_gpu_devices(node_uuid=node)
    assert handle_accelerator_inventory_updated(repo,event("current_partial",gpu1)).updated==1
    assert [d.accelerator_id for d in repo.list_online_gpu_devices(node_uuid=node)]==[gpu1]
    assert handle_accelerator_inventory_updated(repo,event("current_partial",gpu2)).updated==1
    assert len(repo.list_online_gpu_devices(node_uuid=node))==2
    assert handle_accelerator_inventory_updated(repo,event("current_partial",gpu1)).offlined==0
    assert len(repo.list_online_gpu_devices(node_uuid=node))==2
    with pytest.raises(ValueError):
        handle_accelerator_inventory_updated(repo,event("current_partial",gpu1,source="other-plugin"))


def test_static_order_watermark_independent_committed_plugin_transaction(monkeypatch):
    from collections import defaultdict
    from datetime import datetime,timezone
    import hashlib
    import time
    from django.db import transaction,connection
    from src.apps.node_manager.models import Node,Node_BaseInfo
    from src.apps.node_manager.services.accelerator_static_order import publish_ordered_static_inventory,static_task_payload
    from src.apps.plugin.core.event_bus import EventBus
    from src.plugin_sdk.events import PluginEvent
    from src.util.cache_keys import CACHE_PREFIX_NODE_ROUTE
    from src.util.redis_client import get_redis_client
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.inventory_v3 import handle_accelerator_inventory_updated
    node=Node.objects.create(name="static-commit",token_hash=str(uuid4()),token_salt=str(uuid4()))
    Node_BaseInfo.objects.create(node=node,online=True)
    uid=str(node.uuid)
    redis=get_redis_client(write=True)
    now=int(time.time()*1000)
    route=CACHE_PREFIX_NODE_ROUTE+uid
    redis.hset(route,mapping={"gateway_id":"gw","conn_epoch":"epoch","owner_token":"owner",
        "connected_at":now-5000,"last_heartbeat_ms":now})
    redis.expire(route,300)
    mark="sm:gw:accelerator-static-watermark:"+uid
    bus=EventBus();monkeypatch.setattr(bus,"_subscribers",defaultdict(list))
    physical="GPU-8fa1da64-201d-62cb-2dc5-cd1d5ceca4e8"
    def callback(event):
        assert not connection.in_atomic_block  # host node lock is on another actual PG connection
        repo=SchedulerDataRepository(DataClient(_CapturingGateway()))
        handle_accelerator_inventory_updated(repo,PluginEvent(name=event.name,data=event.data,
                                                              source_plugin=event.source_plugin))
    bus.subscribe("node.accelerator_inventory.updated","training-core",callback)
    raw=[{"gpu_uuid":physical,"vendor":"NVIDIA","name":"P4","memory_total_mib":7680,"mig_mode":"disabled","slices":[]}]
    proof={"_gateway_stream_id":f"{now}-1","_gateway_stream_gateway_id":"gw","gateway_id":"gw",
        "conn_epoch":"epoch","owner_token_sha256":hashlib.sha256(b"owner").hexdigest()}
    payload,_=static_task_payload(uid,raw,proof)
    # Outer transaction rollback does not roll back the separate committed plugin transaction.
    with pytest.raises(RuntimeError,match="host lock rollback"):
        with transaction.atomic():
            assert publish_ordered_static_inventory(payload)["published"]
            raise RuntimeError("host lock rollback")
    repo=SchedulerDataRepository(DataClient(_CapturingGateway()))
    assert [d.accelerator_id for d in repo.list_online_gpu_devices(node_uuid=uid)]==[physical]
    assert redis.get(mark).decode()==proof["_gateway_stream_id"]
    assert not publish_ordered_static_inventory(payload)["published"]
    new,_=static_task_payload(uid,raw,{**proof,"_gateway_stream_id":f"{now}-2"})
    def failed(*args):raise RuntimeError("publish fails")
    monkeypatch.setattr(bus,"publish_sync_strict",failed)
    with pytest.raises(RuntimeError,match="publish fails"):publish_ordered_static_inventory(new)
    assert redis.get(mark).decode()==proof["_gateway_stream_id"]
