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
